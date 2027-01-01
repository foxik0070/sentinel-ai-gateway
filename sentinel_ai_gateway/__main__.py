"""Run: python -m sentinel_ai_gateway [--check-config | --probe | --new-key | --version]"""
import argparse
import hashlib
import secrets
import sys

import httpx

from . import __version__
from .config import ROUTE_KINDS, ConfigError, _model_key, load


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


def summary(cfg) -> str:
    """What the configuration means, without any key."""
    lines = [f"configuration OK: {len(cfg.backends)} backends, listening on {cfg.host}:{cfg.port}",
             f"client keys: {len(cfg.api_keys)}" + (f", at most {cfg.max_concurrent_per_key} requests of one at once"
                                                   if cfg.max_concurrent_per_key else "")]
    rows = [("BACKEND", "MODEL", "WHERE", "AT ONCE", "MAX TOKENS", "TIMEOUT")]
    rows += [(b.name, b.model or "-", "external" if b.external else "local", str(b.max_concurrency),
              str(b.max_tokens_cap or "-"), f"{b.timeout:g} s") for b in cfg.backends]
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    lines += ["  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip() for row in rows]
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
    p.add_argument("--new-key", action="store_true", help="print a new client key with its configuration line")
    p.add_argument("--version", action="version", version=__version__)
    a = p.parse_args()
    if a.new_key:
        print(new_key())
        return
    try:
        cfg = load(a.config)
    except ConfigError as e:
        print(f"sentinel-ai-gateway: configuration ERROR: {e}", file=sys.stderr)
        sys.exit(78)        # EX_CONFIG: the unit does not restart it in a loop (RestartPreventExitStatus=78)
    if a.check_config:
        print(summary(cfg))
        return
    if a.probe:
        sys.exit(0 if probe(cfg) else 1)
    import uvicorn
    from .app import create
    print(f"Sentinel AI Gateway {__version__} on {cfg.host}:{cfg.port}", flush=True)
    uvicorn.run(create(cfg), host=cfg.host, port=cfg.port, log_level="info", access_log=False,
                server_header=False)


if __name__ == "__main__":
    main()
