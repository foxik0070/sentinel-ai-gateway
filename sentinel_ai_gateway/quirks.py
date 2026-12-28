"""Backend quirks in one place: adjusting requests and cleaning answers."""
import copy
import re

_THINK_RE = re.compile(r"<think>.*?</think>\s*", re.S)
_THINK_OPEN_RE = re.compile(r"<think>.*\Z", re.S)   # reasoning cut off by max_tokens: no closing tag
_CTRL_RE = re.compile(r"<\|[^|>]{1,40}\|>")

_JSON_INSTRUCTION = ("Respond ONLY with a single valid JSON object, no markdown fences "
                     "and no text before or after it.")


def request(body: dict, backend) -> dict:
    """Copy of the request adjusted for the backend (model, response_format, extra_body)."""
    b = copy.deepcopy(body)
    wanted = b.get("model") or ""
    if not wanted or (backend.models and wanted not in backend.models) or \
            (not backend.models and wanted != backend.model):
        b["model"] = backend.model or wanted
    if backend.no_response_format and b.get("response_format"):
        b.pop("response_format", None)
        messages = b.setdefault("messages", [])
        messages.insert(0, {"role": "system", "content": _JSON_INSTRUCTION})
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
    if backend.strip_think:
        t = _THINK_OPEN_RE.sub("", _THINK_RE.sub("", t))
    if backend.strip_control_tokens:
        t = _CTRL_RE.sub("", t)
    return t


def response(data: dict, backend) -> dict:
    """Clean the message content of a non-streamed answer."""
    for ch in data.get("choices") or []:
        msg = ch.get("message") or {}
        if isinstance(msg.get("content"), str):   # null with tool calls and with some reasoning models
            msg["content"] = text(msg["content"], backend).strip()
    return data


class StreamFilter:
    """Cleaning of streamed chunks: a <think> block can be split over several
    chunks, so the filter remembers whether it is inside one."""

    def __init__(self, backend):
        self.b = backend
        self.inside = False
        self.rest = ""

    def flush(self) -> str:
        """The held back end of the answer; inside a reasoning block there is nothing to give back."""
        rest, self.rest = self.rest, ""
        return "" if self.inside else rest

    def chunk(self, t: str) -> str:
        if not isinstance(t, str) or not t:
            return t
        if self.b.strip_control_tokens:
            t = _CTRL_RE.sub("", t)
        if not self.b.strip_think:
            return t
        t = self.rest + t
        self.rest = ""
        out = []
        while t:
            if self.inside:
                i = t.find("</think>")
                if i < 0:
                    # the closing tag may be split between chunks
                    self.rest = t[-7:] if "<" in t[-7:] else ""
                    return "".join(out)
                t = t[i + len("</think>"):].lstrip()
                self.inside = False
            else:
                i = t.find("<think>")
                if i < 0:
                    # keep a possible start of the tag at the end of the chunk for next time
                    j = t.rfind("<")
                    if j >= 0 and "<think>".startswith(t[j:]):
                        self.rest = t[j:]
                        t = t[:j]
                    out.append(t)
                    return "".join(out)
                out.append(t[:i])
                t = t[i + len("<think>"):]
                self.inside = True
        return "".join(out)
