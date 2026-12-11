# Change history

## 2026.12.004

- Code, comments, messages and tests in English. Configuration keys, API fields and metric names are unchanged.

## 2026.12.003

- License changed from MIT to PolyForm Noncommercial 1.0.0.

## 2026.12.002

- Backend without streaming (`no_stream`): a streamed request gets the finished answer as one chunk; on an outage the next backend is tried.

## 2026.12.001

- First release: OpenAI-compatible /v1/chat/completions (including streaming) and /v1/embeddings, backend order per kind of request with fallback, temporary removal of a failing backend, priority queue with a concurrency limit, stripping of <think> and control tokens, a replacement of response_format for backends that ignore it, /health, /status, /metrics.
