"""A bounded, recoverable local workflow; media and models run in child processes."""
from __future__ import annotations

import hashlib
import json
import os
import queue
import signal
import shutil
import tempfile
import subprocess
from runtime_process import no_window_flags, worker_python_executable
import sys
import threading
import time
import uuid
from pathlib import Path

from config import DATA_DIR, MAX_SOURCE_SECONDS, ROOT, atomic_json, job_directory, read_json, redact_error, runtime_settings
from job_store import JobStore, now
from schemas import EditPlan, Metadata, Settings, StageResult, validate_transcript


def fingerprint(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def source_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def transcript_for_clip(words: list[dict], clip: dict) -> list[dict]:
    overrides = clip.get("word_overrides", {})
    return [{**word, "display_text": overrides.get(word["id"], word.get("display_text"))} for word in words]


def new_clip(job: dict, candidate: dict, words: list[dict], manual=False) -> dict:
    lookup = {w["id"]: w for w in words}
    start, end = lookup[candidate["start_word_id"]], lookup[candidate["end_word_id"]]
    return {
        "id": uuid.uuid4().hex[:16], "job_id": job["id"],
        "title": candidate.get("title", "Manual selection"),
        "start_word_id": start["id"], "end_word_id": end["id"],
        "source_start": start["start"], "source_end": end["end"],
        "score": None if manual else max(1, min(100, sum(candidate.get("scores", {}).values()))),
        "scores": candidate.get("scores", {}), "reasons": candidate.get("reasons", {}),
        "theme": candidate.get("theme", "Manual selection"),
        "confidence": candidate.get("confidence", "low"),
        "context_note": candidate.get("context_note", "Selected by you; no AI editorial assessment.") if manual else candidate.get("context_note", ""),
        "evidence": candidate.get("evidence", ""), "metadata": Metadata().model_dump(),
        "settings": dict(job["settings"]), "word_overrides": {}, "excluded_word_ids": [],
        "revision": 1, "preview_revision": None, "export_revision": None,
        "duration": end["end"] - start["start"], "status": "pending",
        "warnings": [], "error": None, "qa": None,
        "_candidate": candidate, "_manual": manual,
    }


class Runner:
    def __init__(self, job_id: str):
        self.store = JobStore()
        self.job_id = job_id
        self.directory = job_directory(job_id)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.runtime = runtime_settings()
        self._last_progress = 0.0
        self.engine = None

    @property
    def job(self):
        return self.store.get(self.job_id)

    def stage(self, stage, progress, message):
        self.store.update(self.job_id, status="running", stage=stage, progress=progress, error=None, _detail=message, _progress_at=now())
        self.store.event(self.job_id, stage, message)

    def progress(self, start, span):
        def report(fraction, message):
            current = time.monotonic()
            if fraction in (0, 1) or current - self._last_progress >= .7:
                self.store.update(self.job_id, progress=round(start + max(0, min(1, fraction)) * span, 1), _detail=str(message)[:250], _progress_at=now())
                self._last_progress = current
        return report

    def warn(self, message):
        message = str(message)
        def update(job):
            if message not in job["warnings"]:
                job["warnings"].append(message)
        self.store.mutate(self.job_id, update)

    def checkpoint(self, name, input_key, path, rationale=""):
        from prompts import PROMPT_VERSION
        self.store.checkpoint(self.job_id, name, StageResult(
            status="complete", job_id=self.job_id, input_version=input_key,
            outputs=[str(path.name)], rationale=rationale,
            model=self.runtime["model"] if name in ("scout", "critic") else None,
            prompt_version=PROMPT_VERSION if name in ("scout", "critic") else None,
        ).model_dump())

    def cached(self, name, key, filename):
        stage = self.job.get("_stages", {}).get(name, {})
        path = self.directory / filename
        if stage.get("status") == "complete" and stage.get("input_version") == key and path.is_file():
            return read_json(path)
        return None

    def get_engine(self):
        if self.engine is None:
            from llm_client import LLMClient
            from psychology_engine import PsychologyEngine
            starting = self.job.get("llm_calls", 0)
            # Budget is per explicitly requested run, bounded independently of retries.
            def on_call(role, attempt):
                self.store.mutate(self.job_id, lambda j: j.update(llm_calls=j.get("llm_calls", 0) + 1))
            self.engine = PsychologyEngine(LLMClient(self.runtime, total_budget=80, on_call=on_call))
        return self.engine

    def reuse_youtube_source(self, url, processor):
        """Reuse only a previously validated local file for exactly this video."""
        canonical = processor._canonical_youtube_url(url)
        if canonical is None:
            return None
        for previous in self.store.list(limit=1000):
            if previous["id"] == self.job_id or not previous.get("_source_hash"):
                continue
            if not previous.get("source_url") or not previous.get("_source_path"):
                continue
            try:
                if processor._canonical_youtube_url(previous["source_url"]) != canonical:
                    continue
                source = Path(previous["_source_path"]).resolve()
                if not source.is_relative_to(job_directory(previous["id"]).resolve()):
                    continue
                if not source.is_file():
                    continue
                info = processor.probe_media(source)
                if not info.get("has_audio") or not 0 < info["duration"] <= MAX_SOURCE_SECONDS:
                    continue
                if source_hash(source) != previous["_source_hash"]:
                    continue
                target = self.directory / ("source-reused" + source.suffix)
                if target.exists() and source_hash(target) == previous["_source_hash"]:
                    return {"path": str(target), "title": previous["source_name"]}
                fd, name = tempfile.mkstemp(prefix=".reuse-", dir=self.directory)
                os.close(fd)
                staged = Path(name)
                try:
                    staged.unlink()
                    try:
                        os.link(source, staged)
                    except OSError:
                        shutil.copyfile(source, staged)
                    os.replace(staged, target)
                finally:
                    staged.unlink(missing_ok=True)
                return {"path": str(target), "title": previous["source_name"]}
            except (OSError, ValueError, processor.MediaError):
                continue
        return None

    def ingest(self):
        import processor
        job = self.job
        if job.get("_source_path") and Path(job["_source_path"]).is_file() and job.get("source_info") and job.get("_source_hash"):
            return Path(job["_source_path"])
        self.stage("ingest", 1, "Inspecting source media and preparing a local project.")
        path = Path(job["_source_path"]) if job.get("_source_path") else None
        if path is None:
            result = self.reuse_youtube_source(job["source_url"], processor)
            if result:
                self.store.event(self.job_id, "ingest", "Reused the verified local copy of this YouTube video.")
            else:
                result = processor.download_video(job["source_url"], self.directory, self.progress(1, 10))
            path = Path(result["path"]).resolve()
            if not path.is_relative_to(self.directory.resolve()):
                raise ValueError("Downloaded source must remain inside the project folder.")
            source_title = result.get("title", path.name)
            updates = {"_source_path": str(path), "source_name": source_title}
            if not job.get("_name_custom"):
                updates["name"] = source_title[:150]
            self.store.update(self.job_id, **updates)
        info = processor.probe_media(path)
        if not info.get("has_audio"):
            raise ValueError("This source has no audio track. Choose a video with spoken audio.")
        if not 0 < info["duration"] <= MAX_SOURCE_SECONDS:
            raise ValueError(f"Source duration must be between 0 and {MAX_SOURCE_SECONDS // 60} minutes.")
        self.store.update(self.job_id, source_info=info, _source_hash=source_hash(path))
        return path

    def transcript(self, source):
        import processor
        job = self.job
        imported = job.get("_transcript_input_file")
        legacy_key = fingerprint({"source": job["_source_hash"], "language": job["settings"].get("language"), "model": self.runtime["whisper_model"], "imported": imported})
        key = fingerprint({"previous_inputs": legacy_key, "device": self.runtime["whisper_device"], "compute_type": self.runtime["whisper_compute_type"]})
        cached = self.cached("transcribe", key, "transcript.json")
        if cached:
            return validate_transcript(cached["words"], job["source_info"]["duration"])
        self.stage("transcribe", 12, "Loading supplied word timings." if imported else "Transcribing speech locally with word timestamps.")
        cache_path = DATA_DIR / "cache" / f"transcript-{key}.json"
        cached_global = read_json(cache_path)
        if imported:
            data = read_json(self.directory / imported)
            raw = data.get("words") if isinstance(data, dict) else data
        elif cached_global:
            raw = cached_global["words"]
            self.store.event(self.job_id, "transcribe", "Reused a verified transcript for this source and transcription settings.")
        else:
            checkpoint = self.directory / f"speech-partial-{key}.json"
            legacy = self.directory / f"speech-partial-{legacy_key}.json"
            # The processor independently verifies the source fingerprint and
            # model/device/compute parameters before using any saved chunk.
            if not checkpoint.exists() and legacy.is_file():
                checkpoint = legacy
            raw = processor.transcribe(source, model=self.runtime["whisper_model"], device=self.runtime["whisper_device"], compute_type=self.runtime["whisper_compute_type"], language=job["settings"].get("language"), progress=self.progress(12, 23), checkpoint_path=checkpoint)
        words = validate_transcript(raw, job["source_info"]["duration"])
        data = {"words": words, "duration": job["source_info"]["duration"], "source_hash": job["_source_hash"], "origin": "imported" if imported else "faster-whisper"}
        atomic_json(self.directory / "transcript.json", data)
        if not imported:
            atomic_json(cache_path, data)
        self.checkpoint("transcribe", key, self.directory / "transcript.json")
        self.store.update(self.job_id, word_count=len(words))
        if not (self.directory / "waveform.json").exists():
            try:
                atomic_json(self.directory / "waveform.json", processor.extract_waveform(source))
            except Exception as exc:
                self.warn("Waveform display unavailable; clip processing can continue.")
        return words

    def analyze(self):
        from prompts import PROMPT_VERSION
        source = self.ingest()
        words = self.transcript(source)
        job = self.job
        if job.get("_manual"):
            self.store.update(self.job_id, status="review", stage="review", progress=100, error=None)
            self.store.event(self.job_id, "review", "Transcript ready. Select start and end words to create a manual clip.")
            return
        params = {k: job["settings"][k] for k in ("clip_count", "min_duration", "max_duration")}
        key = fingerprint({"words": words, "settings": params, "model": self.runtime["model"], "provider": self.runtime["provider"], "base_url": self.runtime["base_url"], "prompts": PROMPT_VERSION})
        if job.get("clips"):
            if job.get("_selection_key") != key:
                self.warn("Analysis settings changed. This recovery keeps your existing clip selections and edits. Create a new project with the same source for a fresh AI-selected batch; the transcript cache will be reused.")
            self.prepare_clips(source, words)
            return
        scout = self.cached("scout", key, "scout.json")
        if scout is None:
            self.stage("scout", 36, "Psychology Scout is reviewing transcript evidence across the full source.")
            scout = self.get_engine().scout(words, job["settings"], progress=self.progress(36, 17))
            atomic_json(self.directory / "scout.json", scout)
            self.checkpoint("scout", key, self.directory / "scout.json", "Candidates reference validated transcript words.")
        for warning in scout.get("warnings", []):
            self.warn(warning)
        selection = self.cached("critic", key, "selection.json")
        if selection is None:
            self.stage("critic", 54, "Editorial Critic is checking context, duplicate ideas and standalone clarity.")
            selection = self.get_engine().critique(scout["candidates"], words, job["settings"])
            atomic_json(self.directory / "selection.json", selection)
            self.checkpoint("critic", key, self.directory / "selection.json", "Batch selected without padding or invented moments.")
        for warning in selection.get("warnings", []):
            self.warn(warning)
        if not selection["selected"]:
            self.warn("No qualifying clips met the niche and quality rules. You can create a manual selection from the transcript.")
            self.store.update(self.job_id, status="review", stage="review", progress=100, error=None)
            return
        if not job.get("clips"):
            clips = [new_clip(job, candidate, words) for candidate in selection["selected"]]
            self.store.update(self.job_id, clips=clips, _selection_key=key)
        self.prepare_clips(source, words)

    def prepare_clips(self, source, words):
        self.stage("prepare", 62, "Preparing editable clips and platform copy.")
        for index, clip in enumerate(self.job["clips"]):
            if not clip.get("_metadata_done") and not clip.get("_metadata_user_edited"):
                self.generate_metadata(clip, words, strict=False)
            self.store.update(self.job_id, progress=62 + 10 * (index + 1) / len(self.job["clips"]))
        self.render("preview", [c["id"] for c in self.job["clips"]], source=source, words=words, finish=False)
        if self.job["settings"].get("auto_render"):
            self.render("render", [c["id"] for c in self.job["clips"]], source=source, words=words)
        else:
            self.strategy()
            self.store.update(self.job_id, status="review", stage="review", progress=100, error=None)
            self.store.event(self.job_id, "review", "Batch ready for review. Final exports use your current edits.")

    def silences(self, source):
        import processor
        path = self.directory / "silences.json"
        threshold = min(c.get("settings", {}).get("silence_threshold", .4) for c in self.job["clips"]) if self.job["clips"] else .4
        data = read_json(path)
        if data and data.get("threshold") <= threshold:
            return data["silences"]
        intervals = processor.detect_silences(source, threshold=threshold)
        atomic_json(path, {"threshold": threshold, "silences": intervals})
        return intervals

    def plan(self, clip, words, silences=None):
        import processor
        plan = processor.build_edit_plan(transcript_for_clip(words, clip), clip["start_word_id"], clip["end_word_id"], clip["settings"], excluded_word_ids=clip.get("excluded_word_ids"), silences=silences)
        EditPlan.model_validate(plan)
        return plan

    def generate_metadata(self, clip, words, strict=False):
        try:
            plan = self.plan(clip, words)
            candidate = {**clip.get("_candidate", {}), "id": clip["id"], "title": clip["title"], "start_word_id": clip["start_word_id"], "end_word_id": clip["end_word_id"]}
            result = self.get_engine().write_metadata(plan["words"], candidate, clip["settings"])
            value = Metadata.model_validate({k: v for k, v in result.items() if k in Metadata.model_fields}).model_dump()
            provenance = {k: result[k] for k in ("evidence_quote", "hook_support", "model", "provider", "prompt_version") if k in result}
            provenance["input_fingerprint"] = fingerprint({"words": plan["words"], "model": self.runtime["model"], "prompt_version": result.get("prompt_version")})
            changes = {"metadata": value, "_metadata_done": True, "_metadata_error": None, "_metadata_user_edited": False, "_metadata_provenance": provenance}
            if value.get("hook") != clip["metadata"].get("hook") and clip["settings"].get("hook_overlay"):
                changes["revision"] = clip["revision"] + 1
                changes.update(status="pending", qa=None, error=None)
            self.store.clip(self.job_id, clip["id"], **changes)
        except Exception as exc:
            if strict:
                raise
            message = "Metadata could not be generated: " + redact_error(exc)
            self.store.clip(self.job_id, clip["id"], _metadata_error=message)
            self.warn(message)

    def metadata(self, clip_ids=None):
        words = read_json(self.directory / "transcript.json")["words"]
        selected = [c for c in self.job["clips"] if not clip_ids or c["id"] in clip_ids]
        self.stage("prepare", 0, "Regenerating copy from the current edited transcript.")
        failures = []
        for index, clip in enumerate(selected):
            try:
                self.generate_metadata(clip, words, strict=True)
            except Exception as exc:
                message = redact_error(exc)
                failures.append(message)
                self.store.clip(self.job_id, clip["id"], _metadata_error=message)
                self.warn(message)
            self.store.update(self.job_id, progress=100 * (index + 1) / max(1, len(selected)))
        if failures and len(failures) == len(selected):
            raise ValueError(failures[0])
        self.strategy()
        self.store.update(self.job_id, status="review", stage="review", progress=100)

    def strategy(self):
        job = self.job
        if job.get("_manual") or not job["clips"]:
            return
        try:
            words = read_json(self.directory / "transcript.json")["words"]
            current_clips = []
            for clip in job["clips"]:
                current_plan = self.plan(clip, words)
                current_text = " ".join(w.get("display_text") or w["text"] for w in current_plan["words"])
                current_clips.append({**clip, "evidence": current_text, "score": None if clip.get("editorial_stale") else clip.get("score")})
            # Manually added clips can extend a project beyond the automatic batch size.
            if len(current_clips) > 10:
                self.warn("Posting advice covers the first ten clips in this project.")
            plan = self.get_engine().posting_plan(current_clips[:10], job["settings"], analytics=self.store.analytics())
            self.store.update(self.job_id, strategy=plan)
        except Exception as exc:
            self.warn("Posting advice unavailable: " + redact_error(exc))

    def render(self, action, clip_ids=None, source=None, words=None, finish=True):
        import processor
        job = self.job
        source = source or Path(job["_source_path"])
        words = words or read_json(self.directory / "transcript.json")["words"]
        clips = [c for c in job["clips"] if not clip_ids or c["id"] in clip_ids]
        if not clips:
            raise ValueError("Create or select at least one clip before rendering.")
        preview = action == "preview"
        self.stage("prepare" if preview else "render", 73 if not finish else 0, "Rendering lightweight review previews." if preview else "Rendering and decoding your current 1080 × 1920 exports.")
        silences = None
        if any(c["settings"].get("remove_silence") for c in clips):
            silences = self.silences(source)
        errors = []
        for index, clip in enumerate(clips):
            kind = "preview" if preview else "export"
            existing = clip.get(f"_{kind}_file")
            if clip.get(f"{kind}_revision") == clip["revision"] and existing and (self.directory / existing).is_file():
                continue
            self.store.clip(self.job_id, clip["id"], status="rendering", error=None)
            self.store.event(self.job_id, "prepare" if preview else "render", f"Rendering {clip['title']} ({index + 1}/{len(clips)}).")
            try:
                plan = self.plan(clip, words, silences)
                stem = f"{clip['id']}-r{clip['revision']}-{kind}"
                output = self.directory / f"{stem}.mp4"
                atomic_json(self.directory / f"{stem}-edl.json", plan)
                start = 73 + 22 * index / len(clips) if not finish else 95 * index / len(clips)
                span = (22 if not finish else 95) / len(clips)
                rendered = processor.render_clip(source, plan, output, clip["settings"], clip["metadata"], preview=preview, progress=self.progress(start, span))
                if not rendered.get("qa", {}).get("passed"):
                    raise ValueError("Output did not pass media verification.")
                changes = {
                    "status": "ready" if preview else "rendered", "error": None,
                    f"{kind}_revision": clip["revision"], f"_{kind}_file": output.name,
                    "duration": plan["duration"], "qa": rendered["qa"], "_plan_file": f"{stem}-edl.json",
                    "_thumbnail_file": Path(rendered["thumbnail_path"]).name if rendered.get("thumbnail_path") else None,
                }
                if not preview:
                    changes["export_verified_at"] = now()
                    changes["export_qa"] = rendered["qa"]
                    changes["_srt_file"] = Path(rendered["srt_path"]).name if rendered.get("srt_path") else None
                    changes["_ass_file"] = Path(rendered["subtitle_path"]).name if rendered.get("subtitle_path") else None
                self.store.clip(self.job_id, clip["id"], **changes)
                self.store.event(self.job_id, "prepare" if preview else "render", f"Verified {clip['title']}: {plan['duration']:.1f}s, {'preview' if preview else '1080 × 1920 export'}.")
            except Exception as exc:
                message = redact_error(exc)
                errors.append(message)
                self.store.clip(self.job_id, clip["id"], status="failed", error=message)
                self.store.event(self.job_id, "render", message, "error")
        if finish:
            current = self.job
            all_current = all(c.get("export_revision") == c["revision"] for c in current["clips"])
            if not preview:
                self.strategy()
            if errors:
                self.warn(f"{len(errors)} clip(s) need attention. Verified exports from successful clips were preserved.")
            self.store.update(self.job_id, status="failed" if len(errors) == len(clips) else ("completed" if all_current else "review"), stage="complete" if all_current else "review", progress=100, error=errors[0] if len(errors) == len(clips) else None)

    def run(self, action, clip_ids):
        if action == "analyze":
            self.analyze()
        elif action == "metadata":
            self.metadata(clip_ids)
        elif action in ("preview", "render"):
            self.render(action, clip_ids)
        else:
            raise ValueError("Unknown workflow action.")


class JobManager:
    """One heavyweight child at a time. Cancelling kills the entire process tree."""
    def __init__(self, store: JobStore):
        self.store = store
        self.queue = queue.Queue(maxsize=50)
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.process = None
        self.active_job = None
        self.thread = threading.Thread(target=self._loop, name="mindcut-worker", daemon=True)

    def start(self):
        self.store.recover_interrupted()
        self.thread.start()

    def submit(self, job_id, action="analyze", clip_ids=None):
        with self.lock:
            job = self.store.get(job_id)
            if job["status"] in ("running", "queued") and job.get("_task_id"):
                raise ValueError("This project already has queued or running work.")
            if self.queue.full():
                raise ValueError("The local queue is full. Let a project finish before adding more work.")
            token = uuid.uuid4().hex
            self.store.update(job_id, status="queued", error=None, progress=0, _task_id=token, _action=action, _target_clips=clip_ids,
                              operation_started_at=now(), operation_finished_at=None, _detail="Waiting for the local worker.", _progress_at=now())
            self.queue.put_nowait((job_id, action, clip_ids, token))
            self.store.event(job_id, "queued", f"Queued {action}; one heavyweight task runs at a time.")

    def _loop(self):
        while not self.stop_event.is_set():
            try:
                job_id, action, clip_ids, token = self.queue.get(timeout=.4)
            except queue.Empty:
                continue
            try:
                with self.lock:
                    job = self.store.get(job_id)
                    if job["status"] != "queued" or job.get("_task_id") != token:
                        continue
                    self.active_job = job_id
                    self.store.update(job_id, status="running")
                    args = [worker_python_executable(), "-B", str(ROOT / "workflow.py"), job_id, action, "--watch-parent"]
                    if clip_ids:
                        args += ["--clips", ",".join(clip_ids)]
                    kwargs = {"cwd": str(ROOT), "stdin": subprocess.PIPE, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
                    if os.name == "nt":
                        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | no_window_flags()
                    else:
                        kwargs["start_new_session"] = True
                    self.process = subprocess.Popen(args, **kwargs)
                    child = self.process
                code = self._wait_for_worker(child, job_id, token)
                if child.stdin:
                    child.stdin.close()
                with self.lock:
                    job = self.store.get(job_id)
                    if job["status"] == "running":
                        self.store.update(job_id, status="failed", error=f"Worker exited before completing the current stage (code {code}). Retry to use the saved checkpoint.")
                    if job.get("_task_id") == token:
                        self.store.update(job_id, operation_finished_at=now())
                    self.process, self.active_job = None, None
            except Exception as exc:
                try:
                    self.store.update(job_id, status="failed", error=redact_error(exc), operation_finished_at=now())
                except Exception:
                    pass
                self.process, self.active_job = None, None
            finally:
                self.queue.task_done()

    def _wait_for_worker(self, child, job_id, token):
        """Stop a stuck child, not merely its progress spinner. Reset only on real updates."""
        limits = {"ingest": 30*60, "transcribe": 20*60, "prepare": 25*60, "render": 25*60,
                  "scout": 35*60, "critic": 35*60, "review": 35*60, "complete": 35*60}
        last_marker, last_change = None, time.monotonic()
        while True:
            try:
                return child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            with self.lock:
                job = self.store.get(job_id)
                if job.get("_task_id") != token or job["status"] in ("cancelled", "interrupted"):
                    self._kill(child)
                    return child.wait(timeout=15)
                marker = (job["stage"], job.get("_progress_at"), job["progress"], job.get("llm_calls"))
                if marker != last_marker:
                    last_marker, last_change = marker, time.monotonic()
                limit = limits.get(job["stage"], 35*60)
                if job["stage"] == "transcribe" and str(job.get("_detail", "")).startswith("Loading speech model"):
                    limit = 45 * 60
                if time.monotonic() - last_change >= limit:
                    self._kill(child)
                    message = (f"No processing progress for {limit//60} minutes. Worker stopped safely; completed checkpoints and exports are preserved. "
                               + ("Resume transcription. If model loading stalls again, choose tiny or base, CPU, int8 in Settings and retry." if job["stage"] == "transcribe" else "Retry the stage and check the project activity log."))
                    def fail(j):
                        j.update(status="failed", error=message, _detail=message, operation_finished_at=now())
                        for clip in j["clips"]:
                            if clip["status"] == "rendering":
                                clip["status"] = "pending"
                    self.store.mutate(job_id, fail)
                    self.store.event(job_id, job["stage"], message, "error")
                    return child.wait(timeout=15)

    @staticmethod
    def _kill(process):
        if process is None or process.poll() is not None:
            return
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True, timeout=15, creationflags=no_window_flags())
        else:
            try:
                os.killpg(process.pid, signal.SIGTERM)
                process.wait(timeout=4)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def cancel(self, job_id, interrupted=False):
        with self.lock:
            job = self.store.get(job_id)
            if job["status"] not in ("queued", "running"):
                return
            status = "interrupted" if interrupted else "cancelled"
            self.store.update(job_id, status=status, operation_finished_at=now())
            if self.active_job == job_id:
                self._kill(self.process)
            def finish(j):
                j["status"] = status
                j["error"] = None
                for clip in j["clips"]:
                    if clip["status"] == "rendering":
                        clip["status"] = "pending"
            self.store.mutate(job_id, finish)
            self.store.event(job_id, status, "Stopped work. Completed checkpoints and exports were preserved.")

    def close(self):
        self.stop_event.set()
        if self.active_job:
            self.cancel(self.active_job, interrupted=True)
        self.thread.join(timeout=6)


def worker_main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("job_id")
    parser.add_argument("action", choices=("analyze", "render", "preview", "metadata"))
    parser.add_argument("--clips", default="")
    parser.add_argument("--watch-parent", action="store_true")
    args = parser.parse_args()
    if args.watch_parent:
        def parent_watch():
            # Only the coordinator holds this pipe's write end. EOF means it died.
            sys.stdin.buffer.read(1)
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(os.getpid()), "/T", "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=no_window_flags())
                os._exit(90)
            else:
                os.killpg(os.getpgrp(), signal.SIGTERM)
        threading.Thread(target=parent_watch, name="parent-watch", daemon=True).start()
    runner = Runner(args.job_id)
    try:
        runner.run(args.action, args.clips.split(",") if args.clips else None)
    except Exception as exc:
        message = redact_error(exc)
        job = runner.job
        runner.store.update(args.job_id, status="failed", error=message)
        runner.store.event(args.job_id, job["stage"], message, "error")
        sys.exit(1)


if __name__ == "__main__":
    worker_main()
