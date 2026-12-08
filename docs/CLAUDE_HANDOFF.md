# MindCut Studio handoff — 2026-11-27

## What this archive is
Complete source handoff, reconstructed from the saved 1.2.2 full source archive plus the 29 application files from the verified 1.3.0 repair manifest. All 29 payload hashes and sizes were checked against the repair manifest. The newer package.json and creator regression test were copied from the recovered 1.3.0 working tree. No functional fixes were made in this handoff. No user's installed files, personal projects, tokens, settings, real accounts, bundled Windows runtime or model weights are included. The sample video and test fixtures are part of the original source. The two ZIPs in release_history are historical update artifacts (not independent applications); do not treat them as the active source tree.

Read MASTER_PROMPT.md for the current user request. Earlier docs and requirements are retained for reference and may describe obsolete behavior. In particular, old release notes/test receipts/build receipt are historical, not proof of a successful installation of the current source.

## Current observed symptoms
- Screenshot: app footer still reads MindCut Studio 1.2.2 with a simple channel scanning AI assistant. Public channel scan listed three Shorts (median two views). The assistant failed after three attempts: Cannot connect to the model server. Start your model service and check the configured API URL. In Docker, use host.docker.internal to reach a service on your computer. The channel discovery worked independently of inference. Actual installed files and actual running FreeLLMAPI endpoint/key are not available for this handoff. Do not infer them from the screenshot.
- Earlier updater rejected four different files (processor.py, main.py, static/app.js, static/index.html). Repair was then supplied; the screenshot does not establish whether it ran successfully or updated the active installation. Diagnose the actual running installation and frontend/backend version, not just the footer.
- Earlier project hung at 12% during transcription for 11 hours, source was a 30:20 1080p video. Existing new code attempts chunking/checkpointing/watchdog. Native Windows speed and real router auth have not been verified.
- Earlier reports: FreeLLMAPI and Buffer key persistence/application problems, Python icon; source preview requested. The new source contains fixes/attempted fixes. Verify in the target runtime rather than assuming success.

## Important actual source locations
- config.py: VERSION 1.3.0; runtime_settings/save_runtime; data directory and public settings.
- desktop.py: native pywebview/EdgeChromium launcher; default OpenAI-compatible endpoint http://localhost:3001/v1, auto route and json_object response mode. Actual router port must be verified. Native Windows and container networking are different.
- model_endpoint.py and llm_client.py: URL validation, /models and /chat/completions, bearer auth and retry/JSON handling. Generic connection errors currently mention Docker even in native mode.
- assistant_studio.py, static/assistant-ui.js: newer chat/research/autopilot logic; integrated in main.py and static/index.html. Public research requires YouTube Data API key in this source; private analytics are not automatically available. Historical screenshot UI does not match these source files.
- processor.py, workflow.py, runtime_process.py: media tasks, 60-second chunk ASR, checkpoints and timeout watchdog.
- publishing*.py and static/publishing-ui.js: Buffer, credential and scheduling logic.
- static/app.js, static/index.html and static/style.css: native window UI, version and connection settings; preview modules are separate.
- windows/packaging/build_windows.py, installer.nsi and launcher.nsi: still hardcode 1.2.2 despite active Python/JS 1.3.0. Fix before shipping a new release. This is a confirmed mismatch in recovered source, not a confirmed diagnosis of the user's PC.
- Windows install: %LOCALAPPDATA%\Programs\MindCut Studio (app/, runtime/, MindCut-Studio.exe, marker, installed-files.json). Personal data: %LOCALAPPDATA%\MindCut Studio (data, models, logs, webview). Logs: logs/desktop.log. Respect overrides and preserve all user data.
- Historical repair ZIP includes the exact repair script and manifest. It is not a full installer. A future full release should be built from the active source, not merely the patch payload.

## Tests and release
The source has existing Python tests and Node .mjs tests, plus tests/test_creator_update.py. Previous reported checks were 204 Python tests, 61 JavaScript tests and seven simulated repair tests; those counts refer to prior execution, not a new test run of this archive or real Windows installation. Re-run all tests in a clean environment. Follow the Windows packaging README for locked dependency downloads and Linux NSIS cross-build; adapt as needed for a Windows build host. Review the prior build-receipt.json as historical. Never claim live authentication or native Windows verification without executing it. This archive was validated for ZIP integrity, file presence, and repair payload parity only.
