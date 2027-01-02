"""Run: python -m sentinel_ai_gateway [--check-config | --probe | --status | --drain NAME | --undrain NAME |
--new-key | --version]"""
import argparse
import hashlib
import os
import secrets
import stat
import sys

import httpx

from . import __version__
from .config import DEFAULT_PATH, EXPIRY_WARNING_DAYS, ROUTE_KINDS, ConfigError, HashedKey, Rights, _model_key, load


def probe_one(client, b) -> tuple:
    """(passed, what was found) for one backend: reachable, its key accepted, its models there."""
    headers = {"Authorization": f"Bearer {b.api_key}"} if b.api_key else {}
    try:
        r = client.get(b.url + "/models", headers=headers)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as e:
        return False, f"not reachable ({type(e).__name__})"
    if r.status_code in (401, 403):
        return False, f"the key is refused (HTTP {r.status_code})"
    if r.status_code >= 500:
        return False, f"HTTP {r.status_code}"
    try:
        listed = {_model_key(m["id"]) for m in r.json()["data"]} if r.status_code == 200 else None
    except (ValueError, KeyError, TypeError):
        listed = None
    if listed is None:
        return True, f"reachable, no list of models (HTTP {r.status_code}): key and model not checked"
    missing = [m for m in [b.model, *b.models] if m and _model_key(m) not in listed]
    if missing:
        return False, "model not there: " + ", ".join(missing)
    return True, "reachable, models there"


def probe(cfg, transport=None) -> bool:
    good = True
    with httpx.Client(timeout=10.0, transport=transport) as client:
        for b in cfg.backends:
            passed, found = probe_one(client, b)
            good = good and passed
            print(f"{'OK   ' if passed else 'ERROR'} {b.name}: {found}")
    return good


def table(rows: list) -> list:
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    return ["  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip() for row in rows]


def warnings(cfg, path: str) -> list:
    """What works but should be changed."""
    out = []
    for key in cfg.api_keys:
        name = cfg.key_names[key]
        if not isinstance(key, HashedKey):
            out.append(f"client {name}: the key itself is in the configuration; write its SHA-256 instead "
                       f"(sha256: \"...\", from `printf %s KEY | sha256sum`, or a new key from --new-key)")
        rights = cfg.key_rights.get(key) or Rights()
        left = rights.days_left()
        if left is not None and left <= EXPIRY_WARNING_DAYS:
            out.append(f"client {name}: its key " + ("has expired" if left < 0 else f"expires in {left} day(s)"))
    try:
        open_file = stat.S_IMODE(os.stat(path).st_mode) & 0o077
    except OSError:
        open_file = 0
    if open_file and (any(b.api_key for b in cfg.backends)
                      or not all(isinstance(k, HashedKey) for k in cfg.api_keys)):
        out.append(f"{path} holds keys and others than its owner can read it: chmod 600 {path}")
    return out


def call(cfg, method: str, path: str, key_file: str = None, transport=None):
    """Asks the running gateway as a client with the admin right; returns the JSON of the answer."""
    if key_file:
        with open(key_file, encoding="utf-8") as f:
            key = f.read().strip()
    else:
        right = "maintain" if method == "POST" else "admin"      # a POST drains or undrains
        key = next((k for k in cfg.api_keys if not isinstance(k, HashedKey)
                    and getattr(cfg.key_rights.get(k) or Rights(), right)), None)
    if cfg.api_keys and not key:
        raise ValueError("the configuration holds no usable admin key; give one with --key-file")
    host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(cfg.host, cfg.host)
    url = f"http://{f'[{host}]' if ':' in host else host}:{cfg.port}{path}"
    with httpx.Client(timeout=10.0, transport=transport, trust_env=False) as client:
        r = client.request(method, url, headers={"Authorization": f"Bearer {key}"} if key else {})
    if r.status_code != 200:
        raise ValueError(f"the gateway answered HTTP {r.status_code}")
    return r.json()


def status_table(found: dict) -> str:
    rows = [("BACKEND", "STATE", "RUNNING", "QUEUED", "OK", "ERRORS", "DROPPED", "AVG S", "NOTE")]
    for b in found["backends"]:
        state = "drained" if b["drained"] else "up" if b["available"] else f"out {b['unavailable_for_s']} s"
        note = b["probe"]["warning"] or ("" if b["available"] else b["last_error"][:60])
        rows.append((b["name"], state, str(b["running"]), str(b["queued"]), str(b["requests"]["ok"]),
                     str(b["requests"]["error"]), str(sum(b["dropped"].values())), str(b["avg_latency_s"] or "-"), note))
    lines = [f"version {found['version']}, up {found['uptime_s']} s, wrong keys {found['refused_keys']}, "
             f"cancelled {found['cancelled']}"] + table(rows)
    lines += [f"fallback {f['from']} -> {f['to']}: {f['count']}" for f in found["fallbacks"]]
    return "\n".join(lines)


def summary(cfg) -> str:
    """What the configuration means, without any key."""
    lines = [f"configuration OK: {len(cfg.backends)} backends, listening on {cfg.host}:{cfg.port}",
             f"client keys: {len(cfg.api_keys)}" + (f", at most {cfg.max_concurrent_per_key} requests of one at once"
                                                   if cfg.max_concurrent_per_key else "")]
    rows = [("BACKEND", "MODEL", "WHERE", "AT ONCE", "MAX TOKENS", "TIMEOUT", "QUEUE", "QUEUE WAIT")]
    rows += [(b.name, b.model or "-", "external" if b.external else "local", str(b.max_concurrency),
              str(b.max_tokens_cap or "-"), f"{b.timeout:g} s", str(b.max_queue or "-"),
              f"{b.queue_timeout:g} s" if b.queue_timeout else "-") for b in cfg.backends]
    lines += table(rows)
    if cfg.api_keys:
        rows = [("CLIENT", "ROUTES", "RIGHTS")]
        for key in cfg.api_keys:
            r = cfg.key_rights.get(key) or Rights()
            may = [w for w, on in (("admin", r.admin), ("external", r.allow_external), ("interactive", r.interactive)) if on]
            if r.models:
                may.append("models=" + ",".join(r.models))
            if r.max_tokens:
                may.append(f"max_tokens={r.max_tokens}")
            if r.networks:
                may.append("from=" + ",".join(str(n) for n in r.networks))
            if r.expires:
                may.append(f"expires={r.expires}")
            rows.append((cfg.key_names[key], ",".join(r.routes) or "-", " ".join(may) or "-"))
        lines += table(rows)
    if cfg.shadow:
        lines.append(f"shadow: {cfg.shadow['percent']:g} % of batch chat requests copied to {cfg.shadow['backend']}")
    lines += [f"route {kind}: {', '.join(b.name for b in cfg.order(kind)) or '-'}" for kind in ROUTE_KINDS]
    return "\n".join(lines)


def new_key() -> str:
    key = secrets.token_urlsafe(32)
    digest = hashlib.sha256(key.encode()).hexdigest()
    return (f"key (for the client): {key}\n"
            "line for api_keys (holds only its SHA-256, set the name):\n"
            f'  - {{name: client, sha256: "{digest}"}}')


def main():
    p = argparse.ArgumentParser(description="Sentinel AI Gateway")
    p.add_argument("--config", help="path to the configuration (default /etc/sentinel/ai-gateway.yaml)")
    p.add_argument("--check-config", action="store_true", help="only validate the configuration and exit")
    p.add_argument("--probe", action="store_true", help="ask every backend once and exit (1 when one fails)")
    p.add_argument("--status", action="store_true", help="show the state of the running gateway")
    p.add_argument("--drain", metavar="NAME", help="maintenance: the running gateway sends the backend nothing new")
    p.add_argument("--undrain", metavar="NAME", help="use a drained backend again")
    p.add_argument("--key-file", help="file with a client key that has the admin right (for --status; --drain needs admin: true)")
    p.add_argument("--new-key", action="store_true", help="print a new client key with its configuration line")
    p.add_argument("--version", action="version", version=__version__)
    a = p.parse_args()
    if a.new_key:
        print(new_key())
        return
    # /usr/bin/sentinel-ai-gateway changes the directory: a relative path means the caller's one.
    caller = os.environ.get("SENTINEL_AI_GATEWAY_CALLER_DIR")
    if caller:
        a.config = os.path.join(caller, a.config) if a.config else None
        a.key_file = os.path.join(caller, a.key_file) if a.key_file else None
    try:
        cfg = load(a.config)
    except ConfigError as e:
        print(f"sentinel-ai-gateway: configuration ERROR: {e}", file=sys.stderr)
        sys.exit(78)        # EX_CONFIG: the unit does not restart it in a loop (RestartPreventExitStatus=78)
    if a.check_config:
        print(summary(cfg))
        path = a.config or os.environ.get("SENTINEL_AI_GATEWAY_CONFIG") or DEFAULT_PATH
        for line in warnings(cfg, path):
            print("WARNING " + line)
        return
    if a.status or a.drain or a.undrain:
        from urllib.parse import quote
        try:
            if a.status:
                print(status_table(call(cfg, "GET", "/status", a.key_file)))
            else:
                done = call(cfg, "POST", f"/{'drain' if a.drain else 'undrain'}/{quote(a.drain or a.undrain, safe='')}",
                            a.key_file)
                print(f"{done['backend']}: {'drained' if done['drained'] else 'in use'}, "
                      f"{done['running']} request(s) still running")
        except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError, KeyError) as e:
            print(f"sentinel-ai-gateway: {e if isinstance(e, ValueError) else type(e).__name__}", file=sys.stderr)
            sys.exit(1)
        return
    if a.probe:
        sys.exit(0 if probe(cfg) else 1)
    import uvicorn
    from .app import create
    print(f"Sentinel AI Gateway {__version__} on {cfg.host}:{cfg.port}", flush=True)
    uvicorn.run(create(cfg), host=cfg.host, port=cfg.port, log_level="info", access_log=False,
                server_header=False, limit_concurrency=cfg.limit_concurrency or None,
                timeout_keep_alive=cfg.keep_alive_seconds)


if __name__ == "__main__":
    main()
