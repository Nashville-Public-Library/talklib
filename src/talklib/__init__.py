"""Local audio processing does not need the server or notification settings."""
from importlib import import_module

__all__ = ["TLShow", "Syslog", "FFMPEG", "TLPod", "TLAudio"]
_modules = {
    "TLShow": "show",
    "Syslog": "notify",
    "FFMPEG": "ffmpeg",
    "TLPod": "pod",
    "TLAudio": "audio",
}


def __getattr__(name):
    if name not in _modules:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(f".{_modules[name]}", __name__), name)
    globals()[name] = value
    return value
