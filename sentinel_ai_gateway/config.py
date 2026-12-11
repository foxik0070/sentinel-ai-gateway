"""Loading of the gateway configuration (YAML).

Default path /etc/sentinel/ai-gateway.yaml, another one via
SENTINEL_AI_GATEWAY_CONFIG. A broken or missing configuration must not take
the gateway down with an obscure traceback: the problem is printed and the
service exits with a clear message.
"""
import ipaddress
import os
from dataclasses import dataclass, field

import yaml

DEFAULT_PATH = "/etc/sentinel/ai-gateway.yaml"
BACKEND_TYPES = ("ollama", "openai")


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

    def order(self, kind: str) -> list:
        names = self.routes.get(kind) or [b.name for b in self.backends]
        by_name = {b.name: b for b in self.backends}
        out = [by_name[n] for n in names if n in by_name]
        if kind == "embeddings":
            out = [b for b in out if b.embeddings]
        return out


class ConfigError(Exception):
    pass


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
        known["max_concurrency"] = max(1, int(known.get("max_concurrency", 1)))
        backends.append(Backend(**known))
    if not backends:
        raise ConfigError("backends are missing: at least one model is needed")
    names = [b.name for b in backends]
    if len(set(names)) != len(names):
        raise ConfigError("backend names repeat")

    cfg = Config(
        host=str(data.get("host", "127.0.0.1")),
        port=int(data.get("port", 5057)),
        api_keys=[str(k) for k in (data.get("api_keys") or []) if str(k).strip()],
        backends=backends,
        routes={str(k): list(v or []) for k, v in (data.get("routes") or {}).items()},
        fail_threshold=max(1, int(data.get("fail_threshold", 3))),
        cooldown_seconds=max(1, int(data.get("cooldown_seconds", 60))),
    )
    for kind, listed in cfg.routes.items():
        unknown = [n for n in listed if n not in names]
        if unknown:
            raise ConfigError(f"routes.{kind}: unknown backend {', '.join(unknown)}")
    # From the network only with a key: otherwise the gateway would let anyone
    # use the models (and somebody else's API keys).
    if not _loopback(cfg.host) and not cfg.api_keys:
        raise ConfigError(f"host {cfg.host} is not local and api_keys are missing: network access needs a key")
    return cfg
