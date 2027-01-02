#!/usr/bin/env python3
"""Manual check against a real Ollama, for instance after it was updated. It starts the gateway in this
process in front of it and sends a chat request without and with streaming, and one embedding request.

    python3 tools/ollama_check.py --model llama3.2 --embedding-model nomic-embed-text [--url http://localhost:11434/v1]
"""
import argparse
import json
import os
import sys

from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sentinel_ai_gateway.app import create  # noqa: E402
from sentinel_ai_gateway.config import Backend, Config  # noqa: E402


def check(client, model: str, embedding_model: str) -> list:
    """(what, passed, what came back) for every request."""
    chat = {"model": model, "messages": [{"role": "user", "content": "Answer with one word: ready"}],
            "max_tokens": 200}
    results = []
    r = client.post("/v1/chat/completions", json=chat)
    text = r.json()["choices"][0]["message"].get("content") if r.status_code == 200 else r.text
    results.append(("chat", r.status_code == 200 and bool(text), str(text)[:80]))
    r = client.post("/v1/chat/completions", json=dict(chat, stream=True))
    pieces = [json.loads(line[6:]) for line in r.text.splitlines()
              if line.startswith("data: {")] if r.status_code == 200 else []
    text = "".join((c.get("delta") or {}).get("content") or "" for p in pieces for c in p.get("choices") or [])
    done = r.text.rstrip().endswith("data: [DONE]")
    results.append(("stream", bool(text) and done, text[:80] if text else r.text[:80]))
    if embedding_model:
        r = client.post("/v1/embeddings", json={"model": embedding_model, "input": ["ready"]})
        size = len(r.json()["data"][0]["embedding"]) if r.status_code == 200 else 0
        results.append(("embeddings", size > 0, f"{size} numbers" if size else r.text[:80]))
    return results


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--url", default="http://localhost:11434/v1")
    p.add_argument("--model", required=True)
    p.add_argument("--embedding-model", default="")
    a = p.parse_args()
    backend = Backend("ollama", a.url.rstrip("/"), a.model, type="ollama", timeout=600.0, external=False,
                      embeddings=bool(a.embedding_model),
                      models=[a.embedding_model] if a.embedding_model else [])
    cfg = Config(backends=[backend], health_probe_seconds=0)
    with TestClient(create(cfg), base_url="http://localhost") as client:
        results = check(client, a.model, a.embedding_model)
    for what, passed, found in results:
        print(f"{'OK   ' if passed else 'ERROR'} {what}: {found}")
    sys.exit(0 if all(passed for _, passed, _ in results) else 1)


if __name__ == "__main__":
    main()
