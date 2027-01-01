"""Backend quirks in one place: adjusting requests and cleaning answers."""
import re

from .config import _model_key

# Only at the start of an answer: further in, "<think>" is what the model quotes (from a log an attacker may write),
# and removing from there would cut the analysis short.
_THINK_RE = re.compile(r"\A(?:\s*<think>.*?</think>)+\s*", re.S)
_THINK_OPEN_RE = re.compile(r"\A\s*<think>.*\Z", re.S)   # reasoning cut off by max_tokens: no closing tag
_CTRL_RE = re.compile(r"<\|[^|>]{1,40}\|>")
# The end of a chunk that may be the start of such a token.
_CTRL_START_RE = re.compile(r"<(?:\|[^|>]{0,40}\|?)?\Z")

_JSON_INSTRUCTION = ("Respond ONLY with a single valid JSON object, no markdown fences "
                     "and no text before or after it.")


def model_name(wanted, backend) -> str:
    """The model to ask this backend for: the asked one in the configured spelling, else the backend's default."""
    names = [m for m in ([*backend.models, backend.model] if backend.models else [backend.model]) if m]
    if wanted in names:
        return wanted
    key = _model_key(wanted)
    return next((m for m in names if _model_key(m) == key), backend.model or wanted)


# What passes to a backend with `allowed_params` besides the listed ones.
_ALWAYS = ("model", "messages", "input", "stream", "stream_options", "max_tokens", "max_completion_tokens")


def allowed(body: dict, backend) -> dict:
    """The request without the parameters the backend's `allowed_params` does not list (no list: all of them)."""
    if not backend.allowed_params:
        return body
    return {k: v for k, v in body.items() if k in _ALWAYS or k in backend.allowed_params}


def request(body: dict, backend) -> dict:
    """Copy of the request adjusted for the backend (model, response_format, extra_body)."""
    b = dict(allowed(body, backend))      # a shallow copy: nothing below changes a value in place
    b["model"] = model_name(b.get("model") or "", backend)
    if backend.no_response_format and b.get("response_format"):
        b.pop("response_format", None)
        b["messages"] = [{"role": "system", "content": _JSON_INSTRUCTION}, *(b.get("messages") or [])]
    for k, v in (backend.extra_body or {}).items():
        b.setdefault(k, v)
    _limit_tokens(b, backend)
    return b


def _limit_tokens(b: dict, backend):
    """Fill in max_tokens when the client sent none and clamp it to the backend's cap (0 = off)."""
    default, cap = getattr(backend, "max_tokens_default", 0), getattr(backend, "max_tokens_cap", 0)
    if not default and not cap:
        return
    key = "max_completion_tokens" if b.get("max_completion_tokens") is not None and b.get("max_tokens") is None else "max_tokens"
    if cap:
        other = "max_tokens" if key == "max_completion_tokens" else "max_completion_tokens"
        b.pop(other, None)                      # a second limit field would pass through unclamped
        if "n" in b:
            b["n"] = 1                          # every extra choice multiplies the generated tokens
    asked = b.get(key)
    try:
        asked = int(asked) if asked is not None else None
    except (TypeError, ValueError):
        asked = None
    if asked is None or asked <= 0:
        asked = default or cap
    if cap:
        asked = min(asked, cap)
    b[key] = asked


def text(t: str, backend) -> str:
    if not isinstance(t, str):
        return t
    if backend.strip_control_tokens:
        t = _CTRL_RE.sub("", t)
    if backend.strip_think:
        t = _THINK_OPEN_RE.sub("", _THINK_RE.sub("", t))
    return t


def response(data: dict, backend) -> dict:
    """Clean the message content of a non-streamed answer."""
    for ch in data.get("choices") or []:
        msg = ch.get("message") or {}
        if isinstance(msg.get("content"), str):   # null with tool calls and with some reasoning models
            msg["content"] = text(msg["content"], backend).strip()
    return data


class StreamFilter:
    """Cleaning of the streamed chunks of one choice: a <think> block can be split over several
    chunks, so the filter remembers whether it is inside one."""

    def __init__(self, backend):
        self.b = backend
        self.inside = False
        self.start = True       # no text of the answer yet: only here a reasoning block is looked for
        self.skipped = False    # a block was removed, the white space after it goes too
        self.rest = ""
        self.token = ""         # held back: a control token may be split between chunks

    def flush(self) -> str:
        """The held back end of the answer; inside a reasoning block there is nothing to give back."""
        rest, self.rest = self.rest + self.token, ""
        self.token = ""
        return "" if self.inside else rest

    def chunk(self, t: str) -> str:
        if not isinstance(t, str) or not t:
            return t
        if self.b.strip_control_tokens:
            t = _CTRL_RE.sub("", self.token + t)
            held = _CTRL_START_RE.search(t, max(0, len(t) - 44))
            cut = held.start() if held else len(t)
            t, self.token = t[:cut], t[cut:]
        if not self.b.strip_think:
            return t
        t = self.rest + t
        self.rest = ""
        while self.start:
            if self.inside:
                i = t.find("</think>")
                if i < 0:
                    # the closing tag may be split between chunks
                    self.rest = t[-7:] if "<" in t[-7:] else ""
                    return ""
                t = t[i + len("</think>"):]
                self.inside, self.skipped = False, True
            head = t.lstrip()
            if head.startswith("<think>"):
                t = head[len("<think>"):]
                self.inside = True
            elif "<think>".startswith(head):        # nothing yet, or a possible start of the tag
                self.rest = t if head or not self.skipped else ""
                return ""
            else:
                self.start = False
                if self.skipped:
                    t = head
        return t
