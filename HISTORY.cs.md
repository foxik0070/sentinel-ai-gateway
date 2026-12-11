# Historie změn

## 2026.12.004

- Kód, komentáře, hlášky a testy anglicky. Klíče konfigurace, pole API a názvy metrik se nemění.

## 2026.12.003

- Licence změněna z MIT na PolyForm Noncommercial 1.0.0.

## 2026.12.002

- Backend bez streamu (`no_stream`): streamovaný požadavek dostane hotovou odpověď jako jeden kus, při výpadku se zkusí další backend.

## 2026.12.001

- První vydání: OpenAI kompatibilní /v1/chat/completions (vč. streamu) a /v1/embeddings, pořadí backendů podle druhu požadavku a záložní cesta, dočasné vyřazení padajícího backendu, fronta s prioritou a limitem souběžnosti, čištění <think> a řídicích tokenů, náhrada response_format pro backendy, které ho ignorují, /health, /status, /metrics.
