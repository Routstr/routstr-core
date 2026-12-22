"""Compact JSON for per-chunk streaming paths."""

import json
import math

_encoder = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def loads(data: bytes | str) -> object | None:
    """Parse JSON, returning ``None`` when the payload is not valid JSON."""
    try:
        return json.loads(data)
    except ValueError:
        return None


def _replace_nonfinite(obj: object) -> object:
    if isinstance(obj, float) and not math.isfinite(obj):
        return None
    if isinstance(obj, dict):
        return {key: _replace_nonfinite(value) for key, value in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_replace_nonfinite(value) for value in obj]
    return obj


def dumps(obj: object) -> bytes:
    """Serialize to compact UTF-8 JSON bytes."""
    try:
        text = _encoder.encode(obj)
    except ValueError as exc:
        if not str(exc).startswith("Out of range float values"):
            raise
        # Preserve null for nonfinite values without walking every normal chunk.
        text = _encoder.encode(_replace_nonfinite(obj))
    # Escaped lone surrogates accepted by loads must stay escaped on the wire.
    return text.encode("utf-8", errors="backslashreplace")
