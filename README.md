# MindCut Studio

MindCut Studio is a local video editor for turning longer recordings into captioned vertical clips. Import a video you have permission to use, choose a passage, adjust the cut and captions, then export a 9:16 MP4 for YouTube Shorts or TikTok.

> **Development snapshot (1.3.0 source).** This repository is the November 27 source snapshot, not the later Claude checkout or a verified standalone Windows release. No installer is included. Live publishing, model connectivity, and native Windows installation have not been reverified for this snapshot.

## What the source includes

- Local transcription with faster-whisper and a word-level clip editor.
- Manual clip selection, plus optional editorial suggestions with an OpenAI-compatible endpoint such as FreeLLMAPI.
- Fixed portrait crop or blurred background, caption styles, preview, and vertical MP4 export.
- Optional Buffer scheduling and S3-compatible media handoff. Review the publishing settings and channel permissions before connecting anything.

## Run the source on Windows

1. Install Python 3.11 or 3.12 and a build of [FFmpeg](https://ffmpeg.org/download.html) that includes `ffmpeg`, `ffprobe`, and libass. Add both executables to PATH.
2. In the repository folder, open PowerShell and run:

   ```powershell
   py -3.12 -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   Copy-Item .env.example .env
   .\.venv\Scripts\python.exe serve.py --open
   ```

   Use `py -3.11` if that is your installed version. Copy the example only on a fresh setup. The source launcher uses a local browser interface. Docker files remain in the repository as a separate option.
3. Import a short recording you own and try **manual mode** first. An editorial model is optional; the transcription model downloads on first use. If you use FreeLLMAPI, set its actual base URL in Settings rather than assuming a port.

## Developer notes

- [Architecture](docs/ARCHITECTURE.md) and [API interfaces](docs/INTERFACES.md)
- [Windows packaging](windows/packaging/README.md) and [prior validation](docs/VALIDATION.md)
- [Publishing configuration](docs/PUBLISHING_SETUP.md)
- [Contributing and test commands](CONTRIBUTING.md)
- [Reporting security issues](SECURITY.md)

Keep API keys, account data, downloaded recordings and exports out of commits and issue reports. Public source availability does not supply a project license; dependencies and bundled components are governed by their respective terms.
