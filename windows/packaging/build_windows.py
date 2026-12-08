"""Build a genuine Windows installer from vendored Windows binaries on Linux.

prepare: verify/download locked inputs, vendor the private runtime and wheels.
assemble: refresh application sources after tests; compile the launcher/installer.
verify: inspect PE headers and the exact installed payload without executing it.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import email
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import struct
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
import zlib

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent.parent
VERSION = json.loads((PROJECT / "package.json").read_text(encoding="utf-8"))["version"]
PYTHON = "3.14.10"


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def fetch(url: str, destination: Path, expected: str | None = None) -> None:
    if destination.is_file() and (not expected or sha256(destination) == expected):
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(destination.suffix + ".part")
    with urllib.request.urlopen(url, timeout=90) as response, temporary.open("wb") as stream:
        shutil.copyfileobj(response, stream, 1024 * 1024)
    if expected and sha256(temporary) != expected:
        raise RuntimeError(f"Checksum mismatch for {destination.name}; refusing this input.")
    temporary.replace(destination)


def safe_member(name: str) -> PurePosixPath:
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or any(":" in part or "\\" in part for part in path.parts):
        raise RuntimeError(f"Unsafe archive member: {name!r}")
    return path


def unpack_zip(path: Path, destination: Path) -> None:
    with zipfile.ZipFile(path) as archive:
        for info in archive.infolist():
            member = safe_member(info.filename)
            if info.is_dir():
                continue
            target = destination.joinpath(*member.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as source, target.open("wb") as stream:
                shutil.copyfileobj(source, stream)


def wheel_metadata(path: Path) -> tuple[str, str]:
    with zipfile.ZipFile(path) as archive:
        entry = next(n for n in archive.namelist() if n.endswith(".dist-info/METADATA"))
        metadata = email.message_from_bytes(archive.read(entry))
    return str(metadata["Name"]), str(metadata["Version"])


def create_download_lock(build: Path) -> dict:
    """Capture exact versions/hashes after the initial pip resolution."""
    sources = json.loads((build / "downloads/primary-manifest.json").read_text())
    for name in ("ffmpeg-manifest.json", "webview2-manifest.json"):
        sources.append(json.loads((build / "downloads" / name).read_text()))

    def inspect(path: Path) -> dict:
        name, version = wheel_metadata(path)
        url = f"https://pypi.org/pypi/{name}/{version}/json"
        with urllib.request.urlopen(url, timeout=45) as response:
            metadata = json.load(response)
        digest = sha256(path)
        remote = next((f for f in metadata["urls"] if f["filename"] == path.name), None)
        result = {"name": name, "version": version, "filename": path.name, "sha256": digest, "bytes": path.stat().st_size, "metadata_url": url}
        if remote:
            if remote["digests"]["sha256"] != digest:
                raise RuntimeError(f"PyPI hash mismatch: {path.name}")
            result["url"] = remote["url"]
        elif name.lower().replace("-", "_") == "proxy_tools":
            source = next(f for f in metadata["urls"] if f["packagetype"] == "sdist")
            result["built_from"] = {"url": source["url"], "sha256": source["digests"]["sha256"], "filename": source["filename"]}
            result["build_note"] = "Pure Python wheel built from this PyPI source with pip wheel --no-deps."
        else:
            raise RuntimeError(f"Wheel origin not found: {path.name}")
        return result

    with ThreadPoolExecutor(max_workers=10) as pool:
        wheels = list(pool.map(inspect, sorted((build / "wheels").glob("*.whl"))))
    result = {"app_version": VERSION, "python": PYTHON, "platform": "win_amd64", "sources": sources, "wheels": wheels}
    (HERE / "downloads.lock.json").write_text(json.dumps(result, indent=2) + "\n")
    (HERE / "windows-dependencies.lock").write_text("# Resolved Windows package versions; archives are SHA-256 pinned in downloads.lock.json.\n" + "\n".join(sorted(f"{w['name']}=={w['version']}" for w in wheels)) + "\n")
    return result


def load_inputs(build: Path) -> dict:
    lock_path = HERE / "downloads.lock.json"
    lock = json.loads(lock_path.read_text()) if lock_path.is_file() else create_download_lock(build)
    for source in lock["sources"]:
        # Prefer the exact version URL over mutable 'latest' aliases when available.
        fetch(source.get("resolved_url", source["url"]), build / "downloads" / source["filename"], source["sha256"])
    for wheel in lock["wheels"]:
        destination = build / "wheels" / wheel["filename"]
        if "url" in wheel:
            fetch(wheel["url"], destination, wheel["sha256"])
        else:
            # A pure-Python wheel rebuilt from the pinned source tarball can
            # differ in ZIP timestamps. Rebuild mismatches from that verified
            # source rather than trusting arbitrary local wheel bytes.
            if destination.is_file() and sha256(destination) == wheel["sha256"]:
                continue
            source = wheel["built_from"]
            archive = build / "downloads" / source["filename"]
            fetch(source["url"], archive, source["sha256"])
            with tempfile.TemporaryDirectory(prefix="mindcut-wheel-") as temporary:
                subprocess.run([sys.executable, "-m", "pip", "wheel", "--no-deps", "--wheel-dir", temporary, str(archive)], check=True)
                built = Path(temporary) / wheel["filename"]
                if not built.is_file():
                    raise RuntimeError(f"Verified source did not produce {wheel['filename']}.")
                candidate = destination.with_suffix(".candidate")
                try:
                    shutil.copyfile(built, candidate)
                    os.replace(candidate, destination)
                finally:
                    candidate.unlink(missing_ok=True)
            wheel["sha256"] = sha256(destination)
            wheel["bytes"] = destination.stat().st_size
    return lock


def prepare(build: Path) -> None:
    lock = load_inputs(build)
    stage = build / "stage"
    runtime = stage / "runtime"
    if runtime.exists():
        shutil.rmtree(runtime)
    runtime.mkdir(parents=True)
    unpack_zip(build / "downloads" / f"python-{PYTHON}-embed-amd64.zip", runtime)
    packages = runtime / "Lib/site-packages"
    packages.mkdir(parents=True)
    binary_dir = runtime / "bin"
    binary_dir.mkdir()
    for wheel in lock["wheels"]:
        with zipfile.ZipFile(build / "wheels" / wheel["filename"]) as archive:
            for info in archive.infolist():
                member = safe_member(info.filename)
                if info.is_dir():
                    continue
                parts = member.parts
                if len(parts) >= 3 and parts[0].endswith(".data"):
                    if parts[1] in ("purelib", "platlib"):
                        target = packages.joinpath(*parts[2:])
                    elif parts[1] == "scripts":
                        target = binary_dir.joinpath(*parts[2:])
                    elif parts[1] == "data":
                        target = runtime.joinpath(*parts[2:])
                    else:
                        continue
                else:
                    target = packages.joinpath(*parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(info) as source, target.open("wb") as stream:
                    shutil.copyfileobj(source, stream)
    (runtime / "python314._pth").write_text("python314.zip\n.\nLib/site-packages\n../app\nimport site\n", encoding="utf-8")
    shutil.copy2(HERE / "validate_install.py", runtime / "validate_install.py")
    licenses = stage / "licenses"
    licenses.mkdir(exist_ok=True)
    shutil.copy2(runtime / "LICENSE.txt", licenses / "Python-LICENSE.txt")
    with zipfile.ZipFile(build / "downloads/ffmpeg-release-essentials.zip") as archive:
        for info in archive.infolist():
            member = safe_member(info.filename)
            if info.is_dir():
                continue
            if member.name in ("ffmpeg.exe", "ffprobe.exe"):
                target = binary_dir / member.name
            elif member.name.lower().startswith(("license", "readme")):
                target = licenses / ("FFmpeg-" + member.name)
            else:
                continue
            with archive.open(info) as source, target.open("wb") as stream:
                shutil.copyfileobj(source, stream)
    (licenses / "FFmpeg-SOURCES.txt").write_text(
        "FFmpeg and ffprobe are unmodified Gyan Doshi Windows essentials binaries, version 9.1.\n"
        "License: GNU GPL version 3. The included FFmpeg license applies to these separate executables.\n"
        "Binary origin and dependency/build information: https://www.gyan.dev/ffmpeg/builds/\n"
        "Binary archive: https://www.gyan.dev/ffmpeg/builds/packages/ffmpeg-9.1-essentials_build.zip\n"
        "Upstream source revision: https://github.com/FFmpeg/FFmpeg/commit/74e4393595\n"
        "Build project and support: https://github.com/GyanD/codexffmpeg\n"
        "Libraries include libass, libfreetype, libx264 and other components listed on the build page.\n"
        "MindCut invokes these tools as separate processes. Consult the upstream source/build and license information before further redistribution.\n"
    )
    nsis_copyright = build / "tools/nsis/usr/share/doc/nsis-common/copyright"
    if nsis_copyright.is_file():
        shutil.copy2(nsis_copyright, licenses / "NSIS-COPYRIGHT.txt")
    write_release_metadata(stage, lock)
    print(f"Prepared private Windows runtime: {len(lock['wheels'])} wheels", flush=True)


def write_release_metadata(stage: Path, lock: dict | None = None) -> None:
    """Refresh versioned notices even when reusing a prepared Windows runtime."""
    if lock is None:
        lock = json.loads((stage / "dependency-origins.json").read_text())
    lock = dict(lock, app_version=VERSION)
    (stage / "THIRD_PARTY_NOTICES.txt").write_text(
        f"MindCut Studio {VERSION} bundles Python, Windows Python packages, FFmpeg/ffprobe and Deno.\n"
        "Python and FFmpeg notices are under licenses/. Python package licenses and metadata remain\n"
        "in runtime/Lib/site-packages/*dist-info/. Deno's license is retained there too.\n"
        "Exact package versions, download origins, sizes and SHA-256 hashes are in dependency-origins.json.\n"
        "The Microsoft WebView2 bootstrapper is used only after consent when the runtime is absent.\n"
        "Microsoft Visual C++ runtime files are not bundled. If required, Setup asks before downloading\n"
        "the signed Microsoft installer directly and lets you review Microsoft's license.\n"
        "Models are downloaded separately on first use, under their respective model licenses.\n"
    )
    (stage / "dependency-origins.json").write_text(json.dumps(lock, indent=2) + "\n")
    (stage / "mindcut-install.marker").write_text(f"MindCut Studio managed application files\nversion={VERSION}\n")


def nsis_escape(value: str) -> str:
    return value.replace("$", "$$").replace('"', '$\\"').replace("\r", "").replace("\n", "$\\n")


def assemble(build: Path) -> None:
    stage = build / "stage"
    write_release_metadata(stage)
    app = stage / "app"
    if app.exists():
        shutil.rmtree(app)
    app.mkdir()
    for source in PROJECT.glob("*.py"):
        shutil.copy2(source, app / source.name)
    for name in ("static", "docs", "examples"):
        shutil.copytree(PROJECT / name, app / name, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for name in ("README.md", "requirements.txt"):
        shutil.copy2(PROJECT / name, app / name)
    shutil.copytree(PROJECT / "windows/assets", app / "windows/assets", dirs_exist_ok=True)
    shutil.copy2(HERE / "validate_install.py", stage / "runtime/validate_install.py")
    shutil.copy2(HERE / "credential_selfcheck.py", stage / "runtime/credential_selfcheck.py")
    nsis_root = build / "tools/nsis"
    compiler = nsis_root / "usr/bin/makensis"
    if not compiler.is_file():
        nsis_root.mkdir(parents=True, exist_ok=True)
        for filename in ("nsis_3.11-1_amd64.deb", "nsis-common_3.11-1_all.deb"):
            subprocess.run(["dpkg-deb", "-x", str(build / "downloads" / filename), str(nsis_root)], check=True)
    nsis_copyright = nsis_root / "usr/share/doc/nsis-common/copyright"
    if nsis_copyright.is_file():
        (stage / "licenses").mkdir(exist_ok=True)
        shutil.copy2(nsis_copyright, stage / "licenses/NSIS-COPYRIGHT.txt")
    env = dict(os.environ, NSISDIR=str(nsis_root / "usr/share/nsis"))
    icon = PROJECT / "windows/assets/mindcut.ico"
    subprocess.run([str(compiler), "-V2", f"-DAPP_VERSION={VERSION}", f"-DOUTPUT={stage / 'MindCut-Studio.exe'}", f"-DICON={icon}", str(HERE / "launcher.nsi")], env=env, check=True)
    payload_files = sorted(p for p in stage.rglob("*") if p.is_file() and p != stage / "installed-files.json")
    manifest = [{"path": p.relative_to(stage).as_posix(), "bytes": p.stat().st_size, "sha256": sha256(p)} for p in payload_files]
    (stage / "installed-files.json").write_text(json.dumps(manifest, indent=2) + "\n")
    payload_files.append(stage / "installed-files.json")
    directories = sorted({p.parent for p in stage.rglob("*")}, key=lambda p: len(p.parts), reverse=True)
    uninstall = build / "uninstall-files.nsh"
    lines = ['Delete "$INSTDIR\\' + nsis_escape(p.relative_to(stage).as_posix().replace("/", "\\")) + '"' for p in payload_files]
    lines.extend('RMDir "$INSTDIR\\' + nsis_escape(p.relative_to(stage).as_posix().replace("/", "\\")) + '"' for p in directories if p != stage)
    uninstall.write_text("\n".join(lines) + "\n")
    # Invoke an inline, auditable PowerShell command; do not change execution policy,
    # load a downloaded script, suppress certificate errors, or bypass signature checks.
    ps = (HERE / "install_vc_runtime.ps1").read_text()
    ps = "\n".join(line for line in ps.splitlines() if not line.lstrip().startswith("#"))
    if '"' in ps:
        raise RuntimeError("Use single-quoted PowerShell strings so inline command quoting remains unambiguous.")
    command = '"$SYSDIR\\WindowsPowerShell\\v1.0\\powershell.exe" -NoProfile -NonInteractive -Command "& {' + ps.strip() + '}"'
    # Standard NSIS uses a 1024-character stack string. Reserve a full 260-character
    # system-directory expansion instead of measuring only the short build token.
    maximum_expanded_length = len(command.replace("$SYSDIR", "X" * 260))
    if maximum_expanded_length >= 1024:
        raise RuntimeError(f"VC runtime command exceeds the NSIS stack limit: {maximum_expanded_length}")
    escaped = nsis_escape(command).replace("$$SYSDIR", "$SYSDIR")
    vc_command = build / "vc-runtime-command.nsh"
    vc_command.write_text('nsExec::ExecToLog "' + escaped + '"\n')
    output = build / "MindCut-Studio-Setup.exe"
    subprocess.run([str(compiler), "-V2", f"-DAPP_VERSION={VERSION}", f"-DOUTPUT={output}", f"-DSTAGE={stage}", f"-DICON={icon}", f"-DBOOTSTRAPPER={build / 'downloads/MicrosoftEdgeWebview2Setup.exe'}", f"-DUNINSTALL_FILES={uninstall}", f"-DVC_COMMAND={vc_command}", str(HERE / "installer.nsi")], env=env, check=True)
    verify(build)


def pe_info(path: Path) -> dict:
    with path.open("rb") as stream:
        if stream.read(2) != b"MZ":
            raise RuntimeError(f"Not a PE executable: {path}")
        stream.seek(0x3C)
        offset = struct.unpack("<I", stream.read(4))[0]
        stream.seek(offset)
        if stream.read(4) != b"PE\0\0":
            raise RuntimeError(f"Invalid PE signature: {path}")
        machine = struct.unpack("<H", stream.read(2))[0]
    return {"filename": path.name, "bytes": path.stat().st_size, "sha256": sha256(path), "pe_machine": hex(machine)}


def nsis_crc(path: Path) -> str:
    """Unsigned NSIS output carries CRC32 from byte 512 through its final dword."""
    size = path.stat().st_size
    crc = 0
    with path.open("rb") as stream:
        stream.seek(512)
        remaining = size - 512 - 4
        while remaining:
            block = stream.read(min(1024 * 1024, remaining))
            if not block:
                raise RuntimeError(f"Truncated installer: {path.name}")
            crc = zlib.crc32(block, crc)
            remaining -= len(block)
        expected = struct.unpack("<I", stream.read(4))[0]
    if crc != expected:
        raise RuntimeError(f"NSIS archive CRC mismatch: {path.name}")
    return f"{crc:08x}"


def verify(build: Path) -> None:
    stage = build / "stage"
    for path in (stage / "runtime/python.exe", stage / "runtime/pythonw.exe", stage / "runtime/bin/ffmpeg.exe", stage / "runtime/bin/ffprobe.exe", stage / "runtime/bin/deno.exe"):
        if pe_info(path)["pe_machine"] != "0x8664":
            raise RuntimeError(f"Expected Windows AMD64 binary: {path.name}")
    for file in ("desktop.py", "windows_identity.py", "main.py", "config.py", "runtime_process.py", "workflow.py",
                 "publishing_config.py", "publishing_api.py", "youtube_preview.py", "static/app.js",
                 "static/publishing-ui.js", "static/youtube-preview.js", "static/style.css", "static/index.html",
                 "windows/assets/mindcut.ico"):
        if sha256(stage / "app" / file) != sha256(PROJECT / file):
            raise RuntimeError(f"Staged application is stale: {file}")
    for file in ("validate_install.py", "credential_selfcheck.py"):
        if sha256(stage / "runtime" / file) != sha256(HERE / file):
            raise RuntimeError(f"Staged installer check is stale: {file}")
    manifest = json.loads((stage / "installed-files.json").read_text())
    for item in manifest:
        if sha256(stage / item["path"]) != item["sha256"]:
            raise RuntimeError(f"Payload hash changed: {item['path']}")
    receipt = {
        "version": VERSION, "python": PYTHON, "windows_executed": False,
        "checks": ["Windows PE signatures and AMD64 runtime/tool architecture", "NSIS archive CRC32 checks for installer and launcher", "SHA-256 verification of the staged payload", "current application source matches the staged files", "NSIS installer and named launcher compiled successfully"],
        "installer": pe_info(build / "MindCut-Studio-Setup.exe"),
        "launcher": pe_info(stage / "MindCut-Studio.exe"),
        "installer_crc32": nsis_crc(build / "MindCut-Studio-Setup.exe"),
        "launcher_crc32": nsis_crc(stage / "MindCut-Studio.exe"),
        "payload_files": len(manifest),
        "payload_bytes": sum(x["bytes"] for x in manifest),
        "limitations": "The installer and desktop window were not executed on Windows in this Linux build environment. Setup performs actual dependency/tool, icon, isolated credential persistence, bundled timezone and shortcut identity checks on Windows before its completion screen."
    }
    (build / "build-receipt.json").write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps(receipt, indent=2), flush=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("prepare", "assemble", "verify"))
    parser.add_argument("--build-dir", type=Path, default=PROJECT.parent / "desktop-build")
    args = parser.parse_args()
    args.build_dir.mkdir(parents=True, exist_ok=True)
    {"prepare": prepare, "assemble": assemble, "verify": verify}[args.action](args.build_dir.resolve())


if __name__ == "__main__":
    main()
