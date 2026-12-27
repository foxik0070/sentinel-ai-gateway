"""Loading of the gateway configuration (YAML).

Default path /etc/sentinel/ai-gateway.yaml, another one via
SENTINEL_AI_GATEWAY_CONFIG. A broken or missing configuration must not take
the gateway down with an obscure traceback: the problem is printed and the
service exits with a clear message.
"""
import ipaddress
import os
from dataclasses import dataclass, field
from urllib.parse import urlsplit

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
    timeout: float = 120.0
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

    def __post_init__(self):
        if self.external is None:
            self.external = _is_external(self.url)

    def serves(self, model) -> bool:
        return _model_key(model) in {_model_key(m) for m in [self.model, *self.models] if m}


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
    # Largest request body accepted, in bytes (0 = no limit).
    max_body_bytes: int = 4 * 1024 * 1024
    # How often every backend is probed with GET <url>/models (0 = never). A probe failure counts like a failed
    # request; a successful probe brings a backend back from its cooldown at once.
    health_probe_seconds: int = 30
    # Largest number of requests a single API key may have running at once, across all
    # backends (0 = no limit). Protects the shared queue from a single key starving
    # every other client; a key over the limit gets 429, not an endless wait.
    max_concurrent_per_key: int = 8

    def order(self, kind: str) -> list:
        names = self.routes.get(kind) or [b.name for b in self.backends]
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
    pass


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
            data = yaml.safe_load(f) or {}
    except FileNotFoundError:
        raise ConfigError(f"configuration {path} does not exist (example: config.example.yaml)")
    except yaml.YAMLError as e:
        raise ConfigError(f"configuration {path} is not valid YAML: {e}")
    if not isinstance(data, dict):
        raise ConfigError("the configuration must be a mapping")

    backends = []
    for i, b in enumerate(data.get("backends") or []):
        if not isinstance(b, dict) or not b.get("name") or not b.get("url"):
            raise ConfigError(f"backend #{i + 1}: name and url are required")
        typ = str(b.get("type", "openai")).lower()
        if typ not in BACKEND_TYPES:
            raise ConfigError(f"backend {b['name']}: type must be one of {BACKEND_TYPES}")
        known = {k: b[k] for k in Backend.__dataclass_fields__ if k in b}
        known["type"] = typ
        known["url"] = str(b["url"]).rstrip("/")
        if not isinstance(known.get("external"), (bool, type(None))):
            raise ConfigError(f"backend {b['name']}: external must be true or false")
        known["max_concurrency"] = max(1, int(known.get("max_concurrency", 1)))
        for lim in ("max_tokens_default", "max_tokens_cap"):
            known[lim] = max(0, int(known.get(lim, 0) or 0))
        if known["max_tokens_cap"] and known["max_tokens_default"] > known["max_tokens_cap"]:
            raise ConfigError(f"backend {b['name']}: max_tokens_default is above max_tokens_cap")
        backends.append(Backend(**known))
    if not backends:
        raise ConfigError("backends are missing: at least one model is needed")
    names = [b.name for b in backends]
    if len(set(names)) != len(names):
        raise ConfigError("backend names repeat")

    keys, key_names = [], {}
    for i, k in enumerate(data.get("api_keys") or []):
        if isinstance(k, dict):
            key, name = str(k.get("key") or "").strip(), str(k.get("name") or "").strip()
            if not key:
                raise ConfigError(f"api_keys #{i + 1}: key is missing")
        else:
            key, name = str(k).strip(), ""
        if not key:
            continue
        if key in key_names:
            raise ConfigError(f"api_keys #{i + 1}: the same key is listed twice")
        if len(key) < MIN_KEY_LENGTH and not _loopback(str(data.get("host", "127.0.0.1"))):
            raise ConfigError(f"api_keys #{i + 1}: the key is shorter than {MIN_KEY_LENGTH} characters "
                              "and the gateway listens on the network (generate one, e.g. `openssl rand -hex 24`)")
        key_names[key] = name or f"client{len(keys) + 1}"
        keys.append(key)

    cfg = Config(
        host=str(data.get("host", "127.0.0.1")),
        port=int(data.get("port", 5057)),
        api_keys=keys,
        key_names=key_names,
        max_body_bytes=max(0, int(data.get("max_body_bytes", 4 * 1024 * 1024))),
        health_probe_seconds=max(0, int(data.get("health_probe_seconds", 30))),
        max_concurrent_per_key=max(0, int(data.get("max_concurrent_per_key", 8))),
        backends=backends,
        routes={str(k): list(v or []) for k, v in (data.get("routes") or {}).items()},
        fail_threshold=max(1, int(data.get("fail_threshold", 3))),
        cooldown_seconds=max(1, int(data.get("cooldown_seconds", 60))),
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
