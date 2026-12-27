"""Sentinel AI Gateway: an OpenAI-compatible gateway in front of several language-model backends."""
import os

_VERSION_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "VERSION")
try:
    with open(_VERSION_FILE) as _f:
        __version__ = _f.read().strip()
except OSError:
    __version__ = "0"
