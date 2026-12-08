import json
import subprocess
import threading
import types
from pathlib import Path
from unittest.mock import patch

import pytest
import processor
import workflow
from assistant_studio import AssistantService, ResearchSettings, Ask, Reply, youtube_scan, rank_rows
from config import read_json


def test_chunks_save_and_resume_with_original_times(tmp_path, monkeypatch):
    video=tmp_path/'source.mp4'; video.write_bytes(b'fixture')
    partial=tmp_path/'partial.json'
    monkeypatch.setattr(processor,'probe_media',lambda _: {'duration':125.,'has_audio':True})
    calls=[]
    fail=[True]
    def fake_run(args,**kw):
        calls.append(float(args[args.index('-ss')+1]))
        Path(args[-1]).write_bytes(b'wav')
    monkeypatch.setattr(processor,'_run',fake_run)
    monkeypatch.setattr(processor,'_binary',lambda _:'ffmpeg')
    class Model:
        def __init__(self,*args,**kwargs): pass
        def transcribe(self,*args,**kwargs):
            assert kwargs['beam_size']==1 and kwargs['best_of']==1
            if fail[0] and len(calls)==2: raise RuntimeError('test interrupted chunk')
            word=types.SimpleNamespace(start=3.,end=3.5,word='Hello',probability=.9)
            return iter([types.SimpleNamespace(words=[word],end=4.)]),types.SimpleNamespace(language='en',language_probability=.99)
    monkeypatch.setitem(__import__('sys').modules,'faster_whisper',types.SimpleNamespace(WhisperModel=Model))
    messages=[]
    with pytest.raises(processor.MediaError): processor.transcribe(video,checkpoint_path=partial,progress=lambda f,m:messages.append(m))
    assert read_json(partial)['next_chunk']==1
    fail[0]=False
    calls.clear()
    words=processor.transcribe(video,checkpoint_path=partial,progress=lambda f,m:messages.append(m))
    assert calls==[58.,118.]
    assert [w['start'] for w in words]==[3.,61.,121.]
    assert len({w['id'] for w in words})==3
    assert read_json(partial)['next_chunk']==3
    assert 'Saved speech chunk 3/3' in ' '.join(messages)


def test_watchdog_terminates_stalled_worker():
    job={'stage':'transcribe','status':'running','_task_id':'t','progress':12,'clips':[]}
    class Store:
        def get(self,*args):return job
        def mutate(self,j,func):func(job)
        def event(self,*args):pass
    child=types.SimpleNamespace(wait=lambda timeout: (_ for _ in ()).throw(subprocess.TimeoutExpired('worker',timeout)))
    m=object.__new__(workflow.JobManager);m.store=Store();m.lock=threading.RLock()
    killed=[]
    def kill(p):killed.append(p);p.wait=lambda timeout:1
    m._kill=kill
    with patch.object(workflow.time,'monotonic',side_effect=[0,0,0,1201,1201,1201]):
        assert m._wait_for_worker(child,'j','t')==1
    assert killed and job['status']=='failed' and '20 minutes' in job['error']


def youtube_fixture(views):
    cid='UC'+'a'*22; vid='a'*11
    class Client:
        def __init__(self,**kw):pass
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def get(self,url,params):
            assert url.startswith('https://www.googleapis.com/youtube/v3/')
            method=url.split('/')[-1]
            if method=='channels':items=[{'id':cid,'snippet':{'title':'Channel'},'contentDetails':{'relatedPlaylists':{'uploads':'UUtest'}}}]
            elif method=='playlistItems':items=[{'contentDetails':{'videoId':vid}}]
            else:items=[{'id':vid,'snippet':{'title':'Clip','channelId':cid,'publishedAt':'2026-11-24T00:00:00Z'},'contentDetails':{'duration':'PT32S'},'statistics':{'viewCount':str(views)}}]
            return types.SimpleNamespace(status_code=200,json=lambda:{'items':items})
    return Client


def test_youtube_snapshots_and_no_fake_growth():
    old=youtube_scan('@creator','test-key',[],youtube_fixture(100),'2026-11-26T00:00:00Z')
    assert old[0]['growth_per_hour'] is None
    new=youtube_scan('@creator','test-key',old,youtube_fixture(220),'2026-11-26T02:00:00Z')
    assert new[0]['growth_per_hour']==60
    assert rank_rows(new)[0]['relative_performance'] is None
    assert 'test-key' not in json.dumps(new)


def test_research_settings_and_assistant_use_saved_router(tmp_path, monkeypatch):
    captured=[]
    class FakeLLM:
        def __init__(self,cfg,total_budget):captured.append(cfg['api_key']);assert total_budget==3
        def generate(self,system,payload,model,role):
            assert 'secret-key' not in json.dumps(payload)
            return Reply(answer='Fixture answer',evidence=[],hypotheses=[],improvements=[],limitations=[])
    monkeypatch.setattr('assistant_studio.runtime_settings',lambda:{'api_key':'secret-key','timeout':180,'max_tokens':4096})
    svc=AssistantService(None,None,tmp_path,llm_factory=FakeLLM)
    settings=svc.save(ResearchSettings(channel='@creator',youtube_api_key='private-test-value',auto_scan=True,auto_analyze=True))
    assert settings['key_saved'] and 'youtube_api_key' not in settings
    assert 'private-test-value' not in (tmp_path/'research-settings.json').read_text()
    assert svc.settings()['youtube_api_key']=='private-test-value'
    assert svc.ask(Ask(question='How to edit?'))['answer']=='Fixture answer'
    assert captured==['secret-key']


def test_owned_import_is_bounded_and_never_autorenders(tmp_path,monkeypatch):
    from schemas import Settings
    class Store:
        def __init__(self):self.jobs=[]
        def list(self,limit=100):return self.jobs
        def create(self,name,source_name,source_type,settings,**kw):
            job={'id':'a'*32,'name':name,'settings':settings,'status':'queued',**kw};self.jobs.append(job);return job
    store=Store();queued=[]
    manager=types.SimpleNamespace(lock=threading.RLock(),submit=lambda j:queued.append(j))
    svc=AssistantService(store,None,tmp_path,manager=manager)
    svc.save(ResearchSettings(channel='@creator',youtube_api_key='fixture',auto_scan=True,auto_import_owned=True))
    monkeypatch.setattr('assistant_studio.runtime_settings',lambda:{'defaults':Settings(auto_render=True).model_dump()})
    row={'source':'youtube_public','url':'https://www.youtube.com/watch?v=aaaaaaaaaaa','title':'Test clip','rank':1,'views_per_day':200}
    report={'rows':[row],'notices':[]}
    svc._queue_owned_import(report,svc.settings())
    assert queued==['a'*32] and store.jobs[0]['_manual'] and store.jobs[0]['_research_only']
    assert not store.jobs[0]['settings']['auto_render']
    svc._queue_owned_import(report,svc.settings())
    assert len(queued)==1
