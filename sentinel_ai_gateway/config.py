"""Loading of the gateway configuration (YAML).

Default path /etc/sentinel/ai-gateway.yaml, another one via
SENTINEL_AI_GATEWAY_CONFIG. A broken or missing configuration must not take
the gateway down with an obscure traceback: the problem is printed and the
service exits with a clear message.
"""
import datetime
import difflib
import hashlib
import ipaddress
import json
import os
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx
import yaml

DEFAULT_PATH = "/etc/sentinel/ai-gateway.yaml"
BACKEND_TYPES = ("ollama", "openai")
ROUTE_KINDS = ("chat", "batch", "embeddings")
_LOCAL_SUFFIXES = (".localhost", ".localdomain", ".local", ".lan", ".internal", ".home.arpa")


def _is_external(url: str) -> bool:
    """Whether the address leaves the local network: a public IP address or a full domain name."""
    host = (urlsplit(url).hostname or "").rstrip(".").lower()
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return "." in host and not host.endswith(_LOCAL_SUFFIXES)


def _model_key(name) -> str:
    """One spelling of a model name: Ollama treats "x" and "x:latest" as the same model."""
    return str(name or "").strip().lower().removesuffix(":latest")


@dataclass
class Backend:
    name: str
    url: str                       # base URL of the OpenAI API, e.g. http://localhost:11434/v1
    model: str = ""                # default model of the backend
    type: str = "openai"           # ollama | openai (both speak the OpenAI API)
    api_key: str = ""
    max_concurrency: int = 1       # an NPU card typically handles only 1
    timeout: float = 120.0         # one connect or read
    total_timeout: float = 1800.0  # the whole answer, however slowly it drips (0 = no limit)
    models: list = field(default_factory=list)   # models the backend serves (empty = only `model`)
    # Backend quirks in one place
    no_response_format: bool = False   # backend ignores response_format (e.g. hailo-ollama)
    no_stream: bool = False            # backend cannot stream; the answer is sent as one chunk
    strip_think: bool = True           # remove <think>…</think> from answers
    strip_control_tokens: bool = True  # remove control tokens <|…|>
    extra_body: dict = field(default_factory=dict)
    embeddings: bool = False           # serves /embeddings
    # Generation limits. A client that sends no max_tokens lets a CPU model generate without end, so the
    # gateway can fill it in (default) and clamp what a client asks for (cap). 0 = no limit.
    max_tokens_default: int = 0
    max_tokens_cap: int = 0
    # Ask streaming backends for token usage (stream_options.include_usage) so that streamed answers are counted.
    stream_usage: bool = True
    # Another provider: never gets a request that names a model only other backends serve.
    # None = by the address (see _is_external).
    external: bool = None
    allow_http: bool = False           # an external backend over plain http (its key and the texts in the clear)
    # Non-empty: only these parameters of a client are passed on, besides the ones every request needs.
    allowed_params: list = field(default_factory=list)
    extra_body_force: bool = False     # extra_body wins over what the client sent
    # Other names clients may ask for: {name of the client: model on this backend}.
    aliases: dict = field(default_factory=dict)
    max_prompt_chars: int = 0          # a longer prompt goes to another backend (0 = no limit)
    # How many requests may wait for this backend and for how long; over it the next backend is tried (0 = no limit).
    max_queue: int = 0
    queue_timeout: float = 0.0

    def __post_init__(self):
        if self.external is None:
            self.external = _is_external(self.url)

    def serves(self, model) -> bool:
        return _model_key(model) in {_model_key(m) for m in [self.model, *self.models, *self.aliases] if m}


@dataclass
class Rights:
    """What one client key may do."""
    allow_external: bool = True     # have its requests sent to an external backend
    admin: bool = True              # read /status and /metrics
    routes: tuple = ROUTE_KINDS     # kinds of requests
    interactive: bool = True        # may go ahead of batch jobs in a backend's queue
    networks: tuple = ()            # `from:` the only source addresses the key works from (empty = any)
    expires: datetime.date = None   # the last day the key works
    models: tuple = ()              # the only models the key may use (empty = any)
    max_tokens: int = 0             # the most it may ask to generate (0 = only the backend's limit)
    maintain: bool = False          # /drain and /undrain: only a key with `admin: true` written, never by default

    def expired(self) -> bool:
        return self.expires is not None and datetime.date.today() > self.expires

    def days_left(self):
        return None if self.expires is None else (self.expires - datetime.date.today()).days


EXPIRY_WARNING_DAYS = 14


class HashedKey(str):
    """A client key of which the configuration holds only the SHA-256 (the value, in hex)."""


@dataclass
class Config:
    host: str = "127.0.0.1"
    port: int = 5057
    api_keys: list = field(default_factory=list)
    backends: list = field(default_factory=list)
    # Backend order per kind of request (names). Empty = the order of `backends`.
    routes: dict = field(default_factory=dict)
    # How many failures in a row take a backend out for a while, and for how long.
    fail_threshold: int = 3
    cooldown_seconds: int = 60
    # Key -> client name (for metrics and logs); keys given as plain strings are named "client1", "client2" ...
    key_names: dict = field(default_factory=dict)
    key_rights: dict = field(default_factory=dict)     # key -> Rights; a key not listed may do everything
    # Largest request body accepted, in bytes (0 = no limit).
    max_body_bytes: int = 4 * 1024 * 1024
    # How often every backend is probed with GET <url>/models (0 = never). A probe failure counts like a failed
    # request; a successful probe brings a backend back from its cooldown at once.
    health_probe_seconds: int = 30
    # Largest number of requests a single API key may have running at once, across all
    # backends (0 = no limit). Protects the shared queue from a single key starving
    # every other client; a key over the limit gets 429, not an endless wait.
    max_concurrent_per_key: int = 8
    audit_log: bool = False     # one line per call of a backend: who, where, how it ended; never what was said
    # Limits on one request (0 = no limit): what fits into max_body_bytes can still keep a CPU model busy for hours.
    max_messages: int = 2000
    max_text_chars: int = 1000000
    max_inputs: int = 2048
    max_response_bytes: int = 64 * 1024 * 1024   # of a backend's answer, or of one line of its stream
    request_timeout: float = 0.0    # the whole request with all queues and backends, until a stream starts
    limit_concurrency: int = 256    # connections and requests at once, over it uvicorn answers 503
    keep_alive_seconds: int = 5     # an idle connection is closed after this
    # {"backend": name, "percent": n}: a copy of some batch chat requests, its answers are thrown away.
    shadow: dict = field(default_factory=dict)

    def order(self, kind: str) -> list:
        names = self.routes.get(kind) or [b.name for b in self.backends]
        names = [n for n in names if n != self.shadow.get("backend")]
        by_name = {b.name: b for b in self.backends}
        out = [by_name[n] for n in names if n in by_name]
        if kind == "embeddings":
            out = [b for b in out if b.embeddings]
        return out

    def candidates(self, kind: str, model) -> tuple:
        """Backends for one request in their order, and the names of those left out: an external backend
        does not get a request that names a model which only other backends serve."""
        order = self.order(kind)
        if not any(b.serves(model) for b in self.backends):
            return order, []            # no model or an unknown one: every backend uses its default
        left_out = [b.name for b in order if b.external and not b.serves(model)]
        return [b for b in order if b.name not in left_out], left_out


class ConfigError(Exception):
    def __init__(self, message: str, key: str = ""):
        super().__init__(message)
        self.key = key          # a setting to find the line of


_TOP_KEYS = ("host", "port", "api_keys", "backends", "routes", "fail_threshold", "cooldown_seconds",
             "max_body_bytes", "health_probe_seconds", "max_concurrent_per_key",
             "audit_log", "max_messages", "max_text_chars", "max_inputs", "max_response_bytes", "request_timeout",
             "limit_concurrency", "keep_alive_seconds", "shadow")
_NUMBERS = ("port", "max_body_bytes", "health_probe_seconds", "max_concurrent_per_key", "fail_threshold",
            "cooldown_seconds", "max_messages", "max_text_chars", "max_inputs", "max_response_bytes",
            "limit_concurrency", "keep_alive_seconds")


def _known_keys(data: dict, known, where: str):
    """A mistyped name must not be ignored: the limit it was meant to set would silently be off."""
    unknown = [str(k) for k in data if k not in known]
    if unknown:
        hints = []
        for name in unknown:
            close = difflib.get_close_matches(name, [str(k) for k in known], 1)
            hints.append(name + (f" (did you mean {close[0]}?)" if close else ""))
        raise ConfigError(f"{where}unknown setting {', '.join(hints)}", unknown[0])


def _number(value, name: str, kind=int):
    """A number, also one written in quotes."""
    if not isinstance(value, bool):
        try:
            number = kind(value)
            if not isinstance(value, float) or number == value:
                return number
        except (TypeError, ValueError, OverflowError):
            pass
    raise ConfigError(f"{name} must be a {'whole ' if kind is int else ''}number")


def _names(value, name: str) -> list:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConfigError(f"{name} must be a list of names")
    return value


def _check_url(url: str, where: str):
    """A wrong address must stop the start, not every request."""
    try:
        parts = urlsplit(url)
        parts.port                          # raises for a port that is no number from 0 to 65535
        good = parts.scheme.lower() in ("http", "https") and parts.hostname and httpx.URL(url).host
    except (ValueError, httpx.InvalidURL):
        good = False
    if not good:
        raise ConfigError(f"{where}url must be an http:// or https:// address with a host, "
                          "for example http://localhost:11434/v1")


def _backend_values(b: dict) -> dict:
    """The settings of one backend with their types checked; an empty value counts as not given."""
    where = f"backend {b['name']}: "
    _known_keys(b, Backend.__dataclass_fields__, where)
    known = {k: v for k, v in b.items() if v is not None}
    for name, f in Backend.__dataclass_fields__.items():
        if name not in known:
            continue
        value = known[name]
        if f.type is bool and not isinstance(value, bool):
            raise ConfigError(f"{where}{name} must be true or false")
        if f.type is str and not isinstance(value, str):
            raise ConfigError(f"{where}{name} must be text (put it in quotes)")
        if f.type is int:
            known[name] = _number(value, where + name)
        if f.type is float:
            known[name] = _number(value, where + name, float)
            if name in ("total_timeout", "queue_timeout"):
                if not 0 <= known[name] < float("inf"):
                    raise ConfigError(f"{where}{name} must not be below 0")
            elif not 0 < known[name] < float("inf"):
                raise ConfigError(f"{where}{name} must be above 0")
    _names(known.get("models", []), where + "models")
    _names(known.get("allowed_params", []), where + "allowed_params")
    aliases = known.get("aliases", {})
    if not isinstance(aliases, dict) or not all(isinstance(k, str) and isinstance(v, str) and k and v
                                                for k, v in aliases.items()):
        raise ConfigError(f"{where}aliases must be a mapping of names to models")
    if not isinstance(known.get("extra_body", {}), dict):
        raise ConfigError(f"{where}extra_body must be a mapping")
    # Both go into every request: what cannot be sent would look like the client's fault.
    try:
        json.dumps(known.get("extra_body", {}), allow_nan=False, ensure_ascii=False).encode()
    except (ValueError, TypeError):
        raise ConfigError(f"{where}extra_body must hold only values JSON can carry") from None
    if not str(known.get("api_key", "")).isascii():
        raise ConfigError(f"{where}api_key must be plain ASCII")
    _check_url(str(known.get("url", "")), where)
    return known


def _rights(entry: dict, where: str) -> Rights:
    given = {k: v for k, v in entry.items() if k in Rights.__dataclass_fields__ and v is not None}
    given["maintain"] = given.get("admin") is True
    for name in ("allow_external", "admin", "interactive"):
        if not isinstance(given.get(name, True), bool):
            raise ConfigError(f"{where}{name} must be true or false")
    if "routes" in given:
        routes = _names(given["routes"], where + "routes")
        if not set(routes) <= set(ROUTE_KINDS):
            raise ConfigError(f"{where}routes may hold {', '.join(ROUTE_KINDS)}")
        given["routes"] = tuple(routes)
    if "models" in given:
        given["models"] = tuple(_names(given["models"], where + "models"))
    if "max_tokens" in given:
        given["max_tokens"] = _number(given["max_tokens"], where + "max_tokens")
        if given["max_tokens"] < 0:
            raise ConfigError(f"{where}max_tokens must not be below 0")
    if "expires" in given:
        try:        # YAML reads a plain date itself, a quoted one is text
            given["expires"] = datetime.date.fromisoformat(str(given["expires"]))
        except ValueError:
            raise ConfigError(f"{where}expires must be a date like 2027-03-31") from None
    if entry.get("from") is not None:
        try:
            given["networks"] = tuple(ipaddress.ip_network(n, strict=False)
                                      for n in _names(entry["from"], where + "from"))
        except ValueError:
            raise ConfigError(f"{where}from must list addresses or networks like 192.0.2.0/24") from None
    return Rights(**given)


MIN_KEY_LENGTH = 16     # a client key that guards network access must not be guessable


def _loopback(host: str) -> bool:
    if host in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def load(path: str = None) -> Config:
    path = path or os.environ.get("SENTINEL_AI_GATEWAY_CONFIG") or DEFAULT_PATH
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
        data = yaml.safe_load(text) or {}
    except FileNotFoundError:
        raise ConfigError(f"configuration {path} does not exist (example: config.example.yaml)")
    except PermissionError:
        raise ConfigError(f"configuration {path} cannot be read: permission denied (run the command with sudo)")
    except (OSError, UnicodeDecodeError) as e:
        raise ConfigError(f"configuration {path} cannot be read: {e}")
    except yaml.YAMLError as e:
        raise ConfigError(f"configuration {path} is not valid YAML: {e}")
    if not isinstance(data, dict):
        raise ConfigError("the configuration must be a mapping")
    try:
        return _config(data)
    except ConfigError as e:
        found = e.key and re.search(rf"(?<![\w-]){re.escape(e.key)}[\"']?\s*:", text)
        if not found:
            raise
        raise ConfigError(f"{e} (line {text.count(chr(10), 0, found.start()) + 1})") from None


def _config(data: dict) -> Config:
    _known_keys(data, _TOP_KEYS, "")
    data = {k: v for k, v in data.items() if v is not None}
    for name, kind in (("backends", list), ("api_keys", list), ("routes", dict)):
        if not isinstance(data.get(name, kind()), kind):
            raise ConfigError(f"{name} must be a {'list' if kind is list else 'mapping'}")
    numbers = {k: _number(data.get(k, getattr(Config, k)), k) for k in _NUMBERS}
    request_timeout = _number(data.get("request_timeout", 0), "request_timeout", float)
    if not 0 <= request_timeout < float("inf"):
        raise ConfigError("request_timeout must not be below 0")
    if not 1 <= numbers["port"] <= 65535:
        raise ConfigError("port must be 1 to 65535")
    if not isinstance(data.get("audit_log", False), bool):
        raise ConfigError("audit_log must be true or false")

    backends = []
    for i, b in enumerate(data.get("backends") or []):
        if not isinstance(b, dict) or not b.get("name") or not b.get("url"):
            raise ConfigError(f"backend #{i + 1}: name and url are required")
        typ = str(b.get("type", "openai")).lower()
        if typ not in BACKEND_TYPES:
            raise ConfigError(f"backend {b['name']}: type must be one of {BACKEND_TYPES}")
        known = _backend_values(b)
        known["type"] = typ
        known["url"] = known["url"].rstrip("/")
        known["max_concurrency"] = max(1, known.get("max_concurrency", 1))
        for lim in ("max_tokens_default", "max_tokens_cap", "max_queue", "max_prompt_chars"):
            known[lim] = max(0, known.get(lim, 0))
        if known["max_tokens_cap"] and known["max_tokens_default"] > known["max_tokens_cap"]:
            raise ConfigError(f"backend {b['name']}: max_tokens_default is above max_tokens_cap")
        backend = Backend(**known)
        if backend.external:
            if not backend.model:       # without one the client would choose what the provider runs and bills
                raise ConfigError(f"backend {backend.name}: an external backend needs model")
            if urlsplit(backend.url).scheme.lower() == "http" and not backend.allow_http:
                raise ConfigError(f"backend {backend.name}: an external backend needs https "
                                  "(or allow_http: true, to send its key and the texts unencrypted)")
        backends.append(backend)
    if not backends:
        raise ConfigError("backends are missing: at least one model is needed")
    names = [b.name for b in backends]
    if len(set(names)) != len(names):
        raise ConfigError("backend names repeat")

    keys, key_names, key_rights = [], {}, {}
    given_names = {str(k.get("name") or "").strip() for k in data.get("api_keys") or [] if isinstance(k, dict)}
    digests = set()
    for i, k in enumerate(data.get("api_keys") or []):
        if isinstance(k, dict):
            _known_keys(k, ("key", "sha256", "name", "from", *(f for f in Rights.__dataclass_fields__ if f not in ("networks", "maintain"))),
                        f"api_keys #{i + 1}: ")
            key, name = str(k.get("key") or "").strip(), str(k.get("name") or "").strip()
            hashed = str(k.get("sha256") or "").strip().lower()
            if hashed:
                if key or not re.fullmatch(r"[0-9a-f]{64}", hashed):
                    raise ConfigError(f"api_keys #{i + 1}: give either key, or sha256 with 64 hex characters")
                key = HashedKey(hashed)
            if not key:
                raise ConfigError(f"api_keys #{i + 1}: key is missing")
        else:       # an empty item of the list must not become the key "None"
            key, name = "" if k is None else str(k).strip(), ""
        if not key:
            raise ConfigError(f"api_keys #{i + 1}: key is missing")
        digest = key if isinstance(key, HashedKey) else hashlib.sha256(key.encode()).hexdigest()
        if digest in digests:
            raise ConfigError(f"api_keys #{i + 1}: the same key is listed twice")
        digests.add(digest)
        if not isinstance(key, HashedKey) and len(key) < MIN_KEY_LENGTH \
                and not _loopback(str(data.get("host", "127.0.0.1"))):
            raise ConfigError(f"api_keys #{i + 1}: the key is shorter than {MIN_KEY_LENGTH} characters "
                              "and the gateway listens on the network (generate one, e.g. `openssl rand -hex 24`)")
        if not name:        # an automatic name must not be one somebody else was given: they would share the limit
            number = len(keys) + 1
            while f"client{number}" in given_names or f"client{number}" in key_names.values():
                number += 1
            name = f"client{number}"
        key_names[key] = name
        keys.append(key)
        if isinstance(k, dict):
            key_rights[key] = _rights(k, f"api_keys #{i + 1}: ")

    shadow = data.get("shadow") or {}
    if shadow:
        if not isinstance(shadow, dict):
            raise ConfigError("shadow must be a mapping")
        _known_keys(shadow, ("backend", "percent"), "shadow: ")
        percent = _number(shadow.get("percent"), "shadow.percent", float)
        if shadow.get("backend") not in names or not 0 < percent <= 100 or len(names) < 2:
            raise ConfigError("shadow needs backend (one of the backends, not the only one) and percent above 0, "
                              "at most 100")
        shadow = {"backend": shadow["backend"], "percent": percent}

    cfg = Config(
        shadow=shadow,
        request_timeout=request_timeout,
        host=str(data.get("host", "127.0.0.1")),
        port=numbers["port"],
        api_keys=keys,
        key_names=key_names,
        key_rights=key_rights,
        **{k: max(0, numbers[k]) for k in ("max_body_bytes", "max_messages", "max_text_chars", "max_inputs",
                                           "max_response_bytes", "limit_concurrency")},
        keep_alive_seconds=max(1, numbers["keep_alive_seconds"]),
        health_probe_seconds=max(0, numbers["health_probe_seconds"]),
        max_concurrent_per_key=max(0, numbers["max_concurrent_per_key"]),
        audit_log=data.get("audit_log", False),
        backends=backends,
        routes={str(k): _names(v or [], f"routes.{k}") for k, v in data.get("routes", {}).items()},
        fail_threshold=max(1, numbers["fail_threshold"]),
        cooldown_seconds=max(1, numbers["cooldown_seconds"]),
    )
    for kind, listed in cfg.routes.items():
        if kind not in ROUTE_KINDS:
            raise ConfigError(f"routes.{kind}: unknown route, use one of {', '.join(ROUTE_KINDS)}")
        unknown = [n for n in listed if n not in names]
        if unknown:
            raise ConfigError(f"routes.{kind}: unknown backend {', '.join(unknown)}")
    # From the network only with a key: otherwise the gateway would let anyone
    # use the models (and somebody else's API keys).
    if not _loopback(cfg.host) and not cfg.api_keys:
        raise ConfigError(f"host {cfg.host} is not local and api_keys are missing: network access needs a key")
    return cfg
