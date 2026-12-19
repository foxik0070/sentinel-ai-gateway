# Historie změn

## 2026.12.012

- **Jednotka systemd (balíček):** `Nice=5`, `CPUWeight=50`, `IOWeight=50`, `MemoryHigh=25 %`, `MemoryMax=40 %`, `TasksMax=256`, `CPUQuota=100 %`.

## 2026.12.011

- **Běží pod dočasným uživatelem** (`DynamicUser`); config zůstává `root:root 0600` a předává se jako credential. `systemd-analyze security` 1.9 → 1.5. Vyžaduje systemd 247 nebo novější.

## 2026.12.010

- **Silnější systemd jednotka** (`systemd-analyze security` 7.3 → 1.9): žádné schopnosti, jen síťové a Unix sockety, žádné namespaces, sada syscallů `@system-service` bez `@privileged` a `@resources`, skrytý `/proc` cizích procesů, soukromé IPC.

## 2026.12.009

- **Limit těla požadavku platí i pro chunked tělo**: tělo se čte po částech a při `max_body_bytes` se odmítne s 413, místo aby se nejdřív přečetlo celé.
- **Krátké klíče se na síťové adrese odmítají**: API klíč kratší než 16 znaků je chyba konfigurace, pokud brána neposlouchá jen na loopbacku.

## 2026.12.008

- **Opraveno:** bearer token s ne-ASCII znakem (např. `Authorization: Bearer café`) skončil chybou 500, protože porovnání klíče vyhodilo `TypeError`; teď je to běžné 401. Klíče se porovnávají jako bajty, stále v konstantním čase.

## 2026.12.007

- **Limity generování:** `max_tokens_default` a `max_tokens_cap` u backendu (i `max_completion_tokens`, i pro stream). Bez nich klient, který neposlal limit, nechal CPU model generovat bez konce.
- **Streamované odpovědi se počítají:** brána si od backendu vyžádá spotřebu tokenů a nadbytečný kus skryje klientům, kteří o něj nežádali; backend, který `stream_options` odmítne, se zeptá znovu bez nich (`stream_usage: false` to vypne). `/status` a `/metrics` ukazují i dobu do prvního tokenu a čekání ve frontě.
- **Aktivní sonda:** každý backend dostane `GET <url>/models` každých `health_probe_seconds` (30): mrtvý backend vypadne z rotace dřív, než ho najde požadavek, a dobrá odpověď ukončí jeho cooldown hned.
- **Jména klientů:** položky `api_keys` smí být `{name, key}`; požadavky se počítají podle klienta ve `/status` i `/metrics`. Klíče jako holé řetězce fungují dál. Porovnání klíče se už nezastaví na první shodě.
- **Limit velikosti požadavku** (`max_body_bytes`, výchozí 4 MiB), odpověď `413` ještě před zpracováním těla.
- Úvaha useknutá limitem tokenů (otevřené `<think>` bez uzavření) se odstraní i z neproudových odpovědí, jako dosud z proudových.
- Testy 17 → 41.

## 2026.12.006

- Závislosti se instalují ze zámků s hashi podle verze Pythonu (`requirements-py39.lock` … `py313.lock`, `pip --require-hashes`): balíček podvržený na PyPI po vydání se odmítne. `SENTINEL_ALLOW_UNLOCKED=1` kontrolu vypne záměrně. Každé vydání nese SBOM a před zveřejněním se audituje.

## 2026.12.005

- Jednotka v balíčku je v sandboxu: NoNewPrivileges, ProtectSystem=strict, ProtectHome, PrivateTmp, ochrana jádra, cgroup a hodin. Brána jen čte svůj config, takže se chování nemění.

## 2026.12.004

- Kód, komentáře, hlášky a testy anglicky. Klíče konfigurace, pole API a názvy metrik se nemění.

## 2026.12.003

- Licence změněna z MIT na PolyForm Noncommercial 1.0.0.

## 2026.12.002

- Backend bez streamu (`no_stream`): streamovaný požadavek dostane hotovou odpověď jako jeden kus, při výpadku se zkusí další backend.

## 2026.12.001

- První vydání: OpenAI kompatibilní /v1/chat/completions (vč. streamu) a /v1/embeddings, pořadí backendů podle druhu požadavku a záložní cesta, dočasné vyřazení padajícího backendu, fronta s prioritou a limitem souběžnosti, čištění <think> a řídicích tokenů, náhrada response_format pro backendy, které ho ignorují, /health, /status, /metrics.
