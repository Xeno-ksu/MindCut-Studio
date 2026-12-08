"""Shared endpoint rules for model settings and actual network requests."""
from __future__ import annotations

import os
from urllib.parse import urlsplit


def containerized() -> bool:
    return os.environ.get("MINDCUT_CONTAINER", "").lower() in {"1", "true"}


def local_model_host(hostname: str | None) -> bool:
    return hostname in {"localhost", "127.0.0.1", "::1"} or (
        containerized() and hostname == "host.docker.internal"
    )


def validate_model_url(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Enter the model API base URL in Settings before connecting.")
    value = value.strip().rstrip("/")
    if len(value) > 2048 or any(c.isspace() or ord(c) < 32 for c in value):
        raise ValueError("Model base URL must be a valid HTTP(S) URL without whitespace.")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise ValueError("Model base URL has an invalid hostname or port.") from None
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment or parsed.netloc.endswith(":")
            or (port is not None and port == 0)):
        raise ValueError("Model base URL must use HTTP(S), without credentials, query parameters or a fragment.")
    if parsed.scheme == "http" and not local_model_host(parsed.hostname):
        raise ValueError(
            "Remote model providers require HTTPS. HTTP is allowed for localhost "
            "and, in the Docker build, the exact host.docker.internal hostname."
        )
    return value
