"""Run: python -m sentinel_ai_gateway [--check-config]"""
import argparse
import sys

from . import __version__
from .config import ConfigError, load


def main():
    p = argparse.ArgumentParser(description="Sentinel AI Gateway")
    p.add_argument("--config", help="path to the configuration (default /etc/sentinel/ai-gateway.yaml)")
    p.add_argument("--check-config", action="store_true", help="only validate the configuration and exit")
    a = p.parse_args()
    try:
        cfg = load(a.config)
    except ConfigError as e:
        print(f"sentinel-ai-gateway: configuration ERROR: {e}", file=sys.stderr)
        sys.exit(2)
    if a.check_config:
        print(f"configuration OK: {len(cfg.backends)} backends, listening on {cfg.host}:{cfg.port}")
        return
    import uvicorn
    from .app import create
    print(f"Sentinel AI Gateway {__version__} on {cfg.host}:{cfg.port}", flush=True)
    uvicorn.run(create(cfg), host=cfg.host, port=cfg.port, log_level="info", access_log=False)


if __name__ == "__main__":
    main()
