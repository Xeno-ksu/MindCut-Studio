"""Local configuration. Secrets stay in the backend and are never returned to UI."""
from __future__ import annotations

import base64
import json
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from schemas import Settings
from model_endpoint import validate_model_url

ROOT = Path(__file__).resolve().parent
VERSION = "1.3.2"
_SETTINGS_LOCK = threading.RLock()
MODEL_FIELDS = {"provider", "base_url", "model", "api_key", "clear_api_key", "response_mode", "timeout", "max_tokens", "temperature"}
PUBLIC_RUNTIME_FIELDS = {"api_key_configured", "api_key_persisted", "api_key_saved_at", "local_mode"}


def _load_env():
    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env", override=False)
    except ImportError:
        pass


_load_env()
DATA_DIR = Path(os.environ.get("MINDCUT_DATA_DIR", str(ROOT / "data"))).expanduser().resolve()
MAX_UPLOAD_BYTES = int(os.environ.get("MINDCUT_MAX_UPLOAD_MB", "4096")) * 1024 * 1024
MAX_SOURCE_SECONDS = int(os.environ.get("MINDCUT_MAX_SOURCE_MINUTES", "240")) * 60


def atomic_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".write-", suffix=".json", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def _dpapi_enabled() -> bool:
    return os.name == "nt"


def _dpapi(data: bytes, protect: bool) -> bytes:
    """Encrypt/decrypt for the current Windows user, with no prompt or key file."""
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    pointer = ctypes.POINTER(Blob)
    buffer = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    src, dst = Blob(len(data), buffer), Blob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    func = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    func.argtypes = [pointer, wintypes.LPCWSTR if protect else ctypes.c_void_p,
                     pointer, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, pointer]
    func.restype = wintypes.BOOL
    try:
        # CRYPTPROTECT_UI_FORBIDDEN; deliberately not LOCAL_MACHINE.
        if not func(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(dst)):
            raise ctypes.WinError(ctypes.get_last_error())
        return ctypes.string_at(dst.data, dst.size)
    finally:
        if dst.data:
            ctypes.memset(dst.data, 0, dst.size)
            kernel.LocalFree(ctypes.cast(dst.data, ctypes.c_void_p))
        ctypes.memset(buffer, 0, len(data))


def _decode_saved_settings(saved: dict | None) -> dict | None:
    if saved is None or "_api_key_dpapi" not in saved:
        return saved
    settings = dict(saved)
    encoded = settings.pop("_api_key_dpapi")
    try:
        if not _dpapi_enabled():
            raise ValueError("Windows user required")
        settings["api_key"] = _dpapi(base64.b64decode(encoded, validate=True), False).decode("utf-8")
    except (OSError, TypeError, ValueError):
        # A backup from another Windows account is still useful for non-secret
        # settings. Do not send an environment credential to its saved endpoint.
        settings["api_key"] = ""
        settings["_api_key_unavailable"] = True
    return settings


def _encode_saved_settings(settings: dict) -> dict:
    saved = {k: v for k, v in settings.items() if k != "_api_key_unavailable"}
    if _dpapi_enabled() and saved.get("api_key"):
        secret = saved.pop("api_key").encode("utf-8")
        saved["_api_key_dpapi"] = base64.b64encode(_dpapi(secret, True)).decode("ascii")
    return saved


def migrate_saved_windows_key() -> None:
    """Upgrade an old plaintext settings file in place, without deleting its backup data."""
    if not _dpapi_enabled():
        return
    path = DATA_DIR / "settings.json"
    with _SETTINGS_LOCK:
        saved = read_json(path, {})
        if saved.get("api_key") and "_api_key_dpapi" not in saved:
            encoded = _encode_saved_settings(saved)
            if _decode_saved_settings(encoded) != saved:
                raise OSError("Windows could not verify protection for the saved model key.")
            atomic_json(path, encoded)


def runtime_settings() -> dict:
    provider = os.environ.get("LLM_PROVIDER", "ollama")
    base = {
        "provider": provider,
        "base_url": os.environ.get("LLM_BASE_URL", "http://127.0.0.1:11434" if provider == "ollama" else "https://api.openai.com/v1"),
        "model": os.environ.get("LLM_MODEL", "llama3.2:3b" if provider == "ollama" else "auto"),
        "api_key": os.environ.get("LLM_API_KEY", ""),
        "response_mode": os.environ.get("LLM_RESPONSE_MODE", "auto"),
        "timeout": int(os.environ.get("LLM_TIMEOUT", "180")),
        "max_tokens": int(os.environ.get("LLM_MAX_TOKENS", "4096")),
        "temperature": .2,
        "whisper_model": os.environ.get("WHISPER_MODEL", "base"),
        "whisper_device": os.environ.get("WHISPER_DEVICE", "cpu"),
        "whisper_compute_type": os.environ.get("WHISPER_COMPUTE_TYPE", "int8"),
        "defaults": Settings().model_dump(),
    }
    saved = _decode_saved_settings(read_json(DATA_DIR / "settings.json", {}))
    base.update(saved)
    return base


def validate_runtime(values: dict) -> dict:
    if not isinstance(values, dict):
        raise ValueError("Settings must be an object.")
    values = dict(values)
    for field in PUBLIC_RUNTIME_FIELDS:
        values.pop(field, None)
    allowed = {"provider", "base_url", "model", "api_key", "response_mode", "timeout", "max_tokens", "temperature", "whisper_model", "whisper_device", "whisper_compute_type", "defaults", "clear_api_key"}
    unknown = set(values) - allowed
    if unknown:
        raise ValueError(f"Unknown settings: {', '.join(sorted(unknown))}")
    current = runtime_settings()
    model_only = bool(values) and set(values) <= MODEL_FIELDS
    if "api_key" in values:
        if not isinstance(values["api_key"], str):
            raise ValueError("Enter the API key as plain text.")
        values["api_key"] = values["api_key"].strip()
        if len(values["api_key"]) > 8192 or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in values["api_key"]):
            raise ValueError("The API key contains invalid whitespace or is too long. Copy only the unified key from your provider.")
    clearing_key = values.pop("clear_api_key", False)
    if not isinstance(clearing_key, bool):
        raise ValueError("Remove saved API key must be selected or unselected.")
    destination_changed = (
        values.get("provider", current["provider"]) != current["provider"]
        or str(values.get("base_url", current["base_url"])).strip().rstrip("/")
        != str(current["base_url"]).strip().rstrip("/")
    )
    if destination_changed and current.get("api_key") and not clearing_key and not values.get("api_key"):
        raise ValueError("Changing the provider or base URL requires a new API key or selecting Remove saved API key.")
    if current.get("_api_key_unavailable") and not clearing_key and not values.get("api_key"):
        raise ValueError("This Windows account cannot unlock the saved model key. Enter the key again or select Remove saved API key.")
    current.pop("_api_key_unavailable", None)
    if clearing_key:
        current["api_key"] = ""
    if not values.get("api_key"):
        values.pop("api_key", None)
    current.update(values)
    if current["provider"] not in ("ollama", "openai_compatible"):
        raise ValueError("Choose Ollama or an OpenAI-compatible provider.")
    current["base_url"] = validate_model_url(current["base_url"])
    if current.get("response_mode", "auto") not in {"auto", "json_schema", "json_object", "prompt_json"}:
        raise ValueError("Choose automatic, JSON schema, JSON object, or prompt JSON response mode.")
    if not isinstance(current["model"], str) or not 1 <= len(current["model"].strip()) <= 150:
        raise ValueError("Enter a model name of 1 to 150 characters.")
    current["model"] = current["model"].strip()
    if not 10 <= float(current["timeout"]) <= 600:
        raise ValueError("Model timeout must be between 10 and 600 seconds.")
    if not 256 <= int(current["max_tokens"]) <= 16000:
        raise ValueError("Maximum model output must be 256 to 16,000 tokens.")
    # A connection-only save must not depend on an older project's defaults or
    # transcription choices. Preserve those values; validate them when edited.
    if not model_only:
        if current["whisper_device"] not in ("cpu", "cuda", "auto"):
            raise ValueError("Whisper device must be cpu, cuda or auto.")
        if current["whisper_compute_type"] not in ("int8", "float16", "float32", "int8_float16", "default", "auto"):
            raise ValueError("Unsupported Whisper compute type.")
        current["defaults"] = Settings.model_validate(current["defaults"]).model_dump()
    return current


def _public_runtime(current: dict, persisted: dict | None) -> dict:
    value = {key: item for key, item in current.items() if not key.startswith("_")}
    secret = value.pop("api_key", "")
    saved = isinstance(persisted, dict) and bool(secret) and persisted.get("api_key") == secret
    value["api_key_configured"] = bool(secret)
    value["api_key_persisted"] = bool(saved)
    value["api_key_saved_at"] = persisted.get("_api_key_saved_at") if saved else None
    return value


def public_settings() -> dict:
    with _SETTINGS_LOCK:
        return _public_runtime(runtime_settings(), _decode_saved_settings(read_json(DATA_DIR / "settings.json", None)))


def save_runtime(values: dict) -> dict:
    # Serialize read/merge/write so a key autosave cannot overwrite a simultaneous
    # change to another setting. Readers see either complete atomic version.
    with _SETTINGS_LOCK:
        current = validate_runtime(values)
        previous = _decode_saved_settings(read_json(DATA_DIR / "settings.json", {}))
        if current.get("api_key") != previous.get("api_key") or bool(values.get("api_key", "").strip()):
            current["_api_key_saved_at"] = datetime.now(timezone.utc).isoformat() if current.get("api_key") else None
        try:
            encoded = _encode_saved_settings(current)
            if _decode_saved_settings(encoded) != current:
                raise OSError("Could not verify protected credentials")
            atomic_json(DATA_DIR / "settings.json", encoded)
        except OSError as exc:
            raise ValueError("MindCut could not save settings on this computer. Check available disk space and access to the app data folder, then try again.") from exc
        try:
            (DATA_DIR / "settings.json").chmod(0o600)
        except OSError:
            pass
        try:
            persisted = _decode_saved_settings(read_json(DATA_DIR / "settings.json", None))
        except (OSError, ValueError) as exc:
            raise ValueError("Settings could not be read back from this computer. Your key is not confirmed saved. Retry Save model connection.") from exc
        if persisted != current:
            raise ValueError("The saved settings did not match the requested update. Your key is not confirmed saved. Retry Save model connection.")
        return _public_runtime(current, persisted)


def job_directory(job_id: str) -> Path:
    if len(job_id) != 32 or any(c not in "0123456789abcdef" for c in job_id):
        raise ValueError("Invalid project ID.")
    return DATA_DIR / "jobs" / job_id


def redact_error(exc: Exception | str) -> str:
    message = str(exc)[:1200]
    secret = runtime_settings().get("api_key")
    if secret:
        message = message.replace(secret, "[redacted]")
    import re
    message = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9_.-]+", r"\1[redacted]", message)
    return message
