# Windows installer build

This directory builds a genuine NSIS Windows installer and a named Windows launcher from Linux. The app uses an official private Windows Python runtime and vendored Windows wheels. It does not invoke pip on the user's computer.

## Rebuild from the locked inputs

The build host needs Python 3, pip, `dpkg-deb`, and internet access to the origins in `downloads.lock.json`. NSIS is obtained from the recorded Debian packages and extracted into the build directory; system installation or administrator access is not required.

```bash
python3 windows/packaging/build_windows.py prepare --build-dir /absolute/path/desktop-build
python3 windows/packaging/build_windows.py assemble --build-dir /absolute/path/desktop-build
```

`prepare` verifies/downloads input archives, extracts the private Python runtime, vendors wheels, relocates wheel script binaries into `runtime/bin`, writes `python314._pth`, and retains dependency licenses and provenance. `assemble` refreshes the application source, compiles the named launcher and installer, generates the exact uninstall manifest, and verifies the staged hashes and Windows PE headers.

For an application-only update with an already verified build directory, run only `assemble`. It reuses the bundled Windows runtime, wheels, media tools and NSIS compiler; no dependency downloads are needed. Versioned notices, the install marker, launcher metadata and installer metadata are refreshed. The source-freshness check includes the settings and publishing JavaScript along with their backend configuration files.

The resulting files are:

- `desktop-build/MindCut-Studio-Setup.exe`: installer to deliver.
- `desktop-build/stage/MindCut-Studio.exe`: installed launcher; it requires the adjacent `app` and `runtime` folders and is not a standalone copy.
- `desktop-build/build-receipt.json`: actual compiler output identity and static verification.
- `desktop-build/stage/dependency-origins.json`: sources, package versions, download sizes and SHA-256 hashes.
- `desktop-build/stage/installed-files.json`: exact payload file hashes.

`windows-dependencies.lock` records all resolved versions. `tested-constraints.txt` retains the main application versions exercised in the Python 3.14 validation environment. `requirements-windows.txt` also explicitly declares Windows-only dependencies that a Linux pip resolver would otherwise omit.

The sole locally built wheel is the pure Python `proxy_tools` dependency; its PyPI source archive and hash are recorded. A rebuild can have different ZIP timestamps, so its rebuilt wheel hash is recorded in the output provenance. Other wheels are checked against their recorded distribution hashes.

## Windows installation behavior

The install location is fixed at `%LOCALAPPDATA%\Programs\MindCut Studio`. A shared `Local\MindCutStudio` mutex prevents the app, installer and uninstaller from modifying the installation concurrently. The installer releases it before allowing the app to launch.

The installer includes an unmodified Microsoft WebView2 bootstrapper and offers its interactive installation only when the runtime is absent. It does not include third-party extracted Microsoft Visual C++ runtime DLLs. When the actual native dependency check indicates a missing C++ component, it asks before downloading Microsoft's current x64 redistributable directly. It verifies a valid Microsoft Authenticode signature and opens Microsoft's interactive installer so the user controls license acceptance and any administrator prompt. PowerShell is invoked with an inline command; execution policy, signature validation and certificate validation are not changed.

Before Setup reports completion, the bundled Python runs `validate_install.py`. This loads actual native processing modules, Python.NET, Windows Forms and both WebView2 assemblies, and runs the FFmpeg, ffprobe and Deno version commands. It makes no AI or social-service requests. Failure stops Setup with a log path. Microsoft prerequisite installation can require an administrator even though MindCut itself installs per user.

The check also decodes the actual MindCut icon, writes deliberately unusable model and Buffer fixture keys through the application's real save functions, then starts a second Python process to verify that both keys and their saved timestamps survive a restart. Both processes use a new temporary directory, with explicit environment isolation; existing user settings and credentials are never loaded or modified by this check. The temporary data is removed afterward. System timezone paths are disabled for the check so `Asia/Manila`, UTC and daylight-saving rules must load from the bundled `tzdata` package.

`desktop.py` sets the stable `MindCut.Studio.Desktop` AppUserModelID before UI startup and passes the bundled `.ico` through `webview.start(icon=...)`. In the pinned pywebview 6.2.1 WinForms backend, that option sets `Form.Icon` during native construction on its GUI thread. Without it, that backend extracts the icon from `sys.executable`, which is the private `pythonw.exe`. The launcher also sets the same process ID. Setup applies it to both existing `.lnk` files through the documented Shell `IPropertyStore`, commits them and reads them back before completion. Python binaries are not renamed or modified. See Microsoft's [AppUserModelID guidance](https://learn.microsoft.com/en-us/windows/win32/shell/appids) and [process identity API](https://learn.microsoft.com/en-us/windows/win32/api/shobjidl_core/nf-shobjidl_core-setcurrentprocessexplicitappusermodelid).

Uninstallation uses a generated list of installed files and nonrecursive directory removal. It verifies the installation marker/path and preserves `%LOCALAPPDATA%\MindCut Studio`, including projects, credentials, models and logs. Python launches use `-B` to avoid creating bytecode files under the installation folder.

## Validation limits

The Linux builder verifies actual PE signatures, x64 runtime/tool architecture, input hashes, payload integrity and source freshness. It cannot validate Windows native execution or desktop behavior without a Windows test machine. Do not describe static package checks as a completed Windows installation test.

FFmpeg source/build and license information is copied into the installed `licenses` directory. All package license metadata is retained. Verify the applicable terms before redistributing the installer outside its intended personal use.


## Release checklist for v1.3.2 and later

The installer stages and validates the new application before replacing the installed app, and attempts to restore the prior folder if the final move fails. The previous managed folder is retained on a successful upgrade and its location is printed in Setup details. Per-user projects, settings and models are not moved. The Windows user account is needed to decrypt model credentials; re-enter a key after restoring settings to a different account rather than sharing the key.

Before publishing the EXE, test the exact checksum on a clean Windows x64 machine with Docker stopped. Test an upgrade from the previous release and a staged-validation failure with disposable project data. Then verify import, real speech transcription, cut/caption playback, and a 1080×1920 export. Repeat a YouTube import with its equivalent URL, then interrupt/resume a longer job. Model listing and generation are separate checks. No publication to a real social channel is part of installer QA.
