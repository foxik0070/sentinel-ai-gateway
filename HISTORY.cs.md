# Historie změn

## 2027.01.003

### Novinky

- Klíč klienta může mít `from` (zdrojové adresy), `expires` (varování 14 dní předem), `models` a `max_tokens`.
- `--status`, `--drain` a `--undrain` pro běžící bránu; `/health?route=`.
- Backendy: `aliases`, `max_prompt_chars`, `extra_body_force`. Zkušební backend `shadow` dostává kopii části dávek.
- `/status` a `/metrics` počítají přechody na zálohu a požadavky zahozené plnou frontou nebo dlouhým čekáním.
- `--check-config` vypisuje práva klíčů a limity front a upozorní na klíče zapsané přímo.
- README česky, příklady připojení klienta, vysvětlené priority.

### Bezpečnost

- Limity jednoho požadavku (`max_messages`, `max_text_chars`, `max_inputs`), odpovědi backendu
  (`max_response_bytes`), spojení (`limit_concurrency`) a zdržovaných odmítnutí špatných klíčů.
- Chyba backendu dojde ke klientovi bez adres a cest, v jednom tvaru.
- `--drain` a `--undrain` potřebují klíč s výslovně uvedeným `admin: true`.
- S `audit_log` se zapíše každé `403`.
- Prázdná položka v `api_keys` zastaví start (byl z ní klíč „None“).

### Změny

- `request_timeout` může omezit celý požadavek se všemi frontami a backendy.
- Po vyřazení zkusí backend nejdřív jeden požadavek, ostatní počkají na odpověď.
- Sonda řekne, že nakonfigurovaný model zmizel; start upozorní na neuvedený embedding model.
- Překlep v nastavení se ohlásí s řádkem a nejbližším správným jménem.

### Opravy

- Stream ukončený `finish_reason` bez `[DONE]` dostane `[DONE]`.
- `sentinel-ai-gateway --config ./soubor.yaml` čte soubor z aktuálního adresáře.

## 2027.01.002

### Bezpečnost

- Požadavek s textem, který není platné UTF-8 (osamocený surrogát), nebo s příliš hlubokým vnořením se odmítne s 400. Dřív se počítal jako selhání každého modelu v pořadí a tři takové požadavky vyřadily na minutu všechny.

### Opravy

- Chybná adresa modelu `url` (bez `http://` nebo `https://`, bez jména, se špatným portem) zastaví start s hlášením. Stejně tak `api_key` mimo ASCII nebo hodnota v `extra_body`, kterou JSON nepřenese.
- Řídicí značka rozdělená mezi dva kusy proudu se odstraní také.
- Vadná odpověď modelu (velmi hluboký JSON, číslo mimo rozsah, osamocený surrogát) vede na další model místo chyby 500; uprostřed proudu ho ukončí `stream_interrupted`.
- Klient, který odejde během posílání požadavku, už nezapíše do logu traceback.

## 2027.01.001

### Bezpečnost

- Špatný klíč poslaný na `/health` se zdrží, počítá a omezuje stejně jako na ostatních cestách. Dřív tam šlo klíče hádat bez omezení, protože správný prozradila verze v odpovědi.

## 2026.12.025

### Dokumentace

- README: nastavení backendu type, models a strip_control_tokens.

## 2026.12.024

### Opravy

- Odpověď backendu nečekaného tvaru se počítá jako jeho selhání a zkusí se další backend, i u proudových odpovědí.
- Proudová odpověď, která skončí bez `finish_reason` a `[DONE]`, se uzavře chybou `stream_interrupted`.
- Úspěšný požadavek už neukončí čekání, o které backend požádal přes `Retry-After`.
- `/v1/models` vypíše externí backendy jen klíči, který je smí používat.

## 2026.12.023

### Zabezpečení

- Klientský klíč lze v konfiguraci uvést jen jako SHA-256 (`sha256`), soubor pak klíč neobsahuje.
- Bez klíčů je požadavek s cizím doménovým jménem v `Host` odmítnut (DNS rebinding).
- `/health` sděluje verzi jen požadavku s klíčem; hlavička `Server` se neposílá.
- Klíč s `interactive: false` nikdy nepředbíhá dávkové úlohy.

### Vylepšení

- `--check-config` vypíše backendy a trasy; nové `--new-key` a `--version`.
- `Retry-After` od backendu (429, 503) se respektuje, nejvýš 10 minut; `503` z brány říká, kdy to zkusit znovu.
- Chyby mají tvar OpenAI API (`message`, `type`, `code`), i pro neznámé adresy.
- `/status` ukazuje dobu běhu, odmítnuté a zrušené požadavky a které backendy jsou externí; `/metrics` má `build_info`,
  `running` a řádky `# HELP`.
- Backend, který právě odpověděl, se nesonduje, a ten, který odmítl `stream_options`, se s nimi znovu neptá.
- Požadavek se už při každém pokusu nekopíruje celý.

### Opravy

- Klient, který chce počty tokenů, je dostane i od backendu, který neumí stream.
- Uvozovka ve jméně backendu už nerozbije `/metrics`.
- Klíč bez jména už nedostane jméno přidělené jinému klíči.

## 2026.12.022

### Zabezpečení

- Špatné klíče se zpomalují, počítají a logují; víc než 10 za minutu z jedné adresy dostane `429`.
- Tělo požadavku musí dorazit do 60 sekund a limit na klíč platí ještě před jeho čtením.
- Externí backend potřebuje `https` (nebo `allow_http: true`) a `model`.
- Klíči lze zakázat externí backendy, omezit ho na některé druhy dotazů a odepřít mu `/status` a `/metrics`.
- `total_timeout` (výchozí 30 minut) ukončí odpověď, která kape bez konce.
- `allowed_params` pustí na backend jen vyjmenované parametry klienta.
- `/openapi.json` se už neposkytuje.

### Změny

- Konfigurace se kontroluje na neznámé klíče a špatné typy a brána s nimi nenastartuje. Před upgradem ji ověřte přes
  `--check-config`.
- Neúspěšná sonda se počítá v `probe_failures_total`, už ne jako chybný dotaz.
- Chybná konfigurace ukončí program s kódem 78.

### Vylepšení

- `--probe` jednorázově ověří každý backend: dostupnost, přijetí klíče, přítomnost modelů.
- Žurnál ukazuje vyřazení a návrat backendu, selhané volání s předáním dál, plnou frontu a odmítnuté dotazy (každé
  nejvýš jednou za minutu).
- Volitelný `audit_log`: jeden řádek za každé volání backendu, bez jakéhokoli textu.
- Volitelné `max_queue` a `queue_timeout` na backend; po překročení se zkusí další backend, jinak `503` s `Retry-After`.
- Streamovaný dotaz odmítnutý backendem (4xx) nově říká proč.
- Nečitelná konfigurace končí hláškou místo tracebacku.
- README: aktualizace, odinstalace, řešení potíží a příklad nginx s TLS a limity.
- Lock závislostí pro Python 3.14.

### Opravy

- Model zadaný v jiném zápisu (`llama3.2:latest`, jiná velikost písmen) se už nevymění za výchozí model backendu.
- Odstraňuje se jen blok uvažování na začátku odpovědi: `<think>` citovaný dál v textu už odpověď neusekne.
- `/v1/models` vypisuje i výchozí model backendu, který má také `models`.
- Embeddings bez jména modelu se při výpadku nepošlou backendu s jiným modelem.
- Chyba poslaná uprostřed streamu se počítá jako selhání backendu; řádek, který není objekt, se přeskočí.

## 2026.12.021

### Bezpečnost

- Chybující dotazy jednoho klienta už neberou model ostatním a neposílají jejich dotazy na jiný backend.
- `/v1/embeddings` přijímá jen nastavené modely.
- Dotaz, který klient opustil, se zruší a uvolní místo ve frontě.

### Změny

- Model pro embeddings musí být uveden v `models` (nebo `model`) backendu s embeddings, jinak je dotaz odmítnut.

### Opravy

- Na velmi hluboce vnořené tělo dotazu brána odpoví, že je dotaz chybný.

## 2026.12.020

### Zabezpečení

- Požadavek na model některého z vlastních backendů se už nepošle externímu, ani jako záloze. Externí backend se pozná
  podle adresy; vlastní server s úplným doménovým jménem potřebuje `external: false`.
- Neznámé jméno v `routes` (například `Chat` nebo `embedding`) se při startu odmítne, dříve se tiše ignorovalo. Před
  upgradem ověřte konfiguraci přes `--check-config`.

### Změny

- Streamovaný požadavek s `X-Priority: batch` jde trasou `batch`.

### Opravy

- HTTP 401, 403, 404, 408 a 429 od backendu (špatný klíč brány, chybějící model, vyčerpaná kvóta) vede na další backend.
- Backend, který odpovídá na sondu, ale ne na požadavky, se vyřadí a čekající požadavky přejdou na další. Mrtvý stroj se
  pozná do 10 sekund.
- Prázdný stream nebo chybová stránka místo streamu vede na další backend. Odpověď přerušená uprostřed končí událostí
  s chybou, takže už nevypadá jako celá.
- Klient, který odejde před první částí streamu, už nedrží místo u backendu.

## 2026.12.019

### Opravy

- Požadavek s číslem mimo rozsah (například `max_tokens: 1e999`) je odmítnut s HTTP 400 místo pádu na HTTP 500.
- Streamovaná odpověď končící textem, který vypadá jako začátek značky (`<`, `<th`), se už neusekne.

## 2026.12.018

- Odpověď s `"content": null` (volání nástrojů, některé uvažující modely) už nekončí HTTP 500; u backendu bez streamování
  streamovaná odpověď volání nástrojů zachová.

## 2026.12.017

- **Vyžaduje Python 3.11 nebo novější** (3.9 a 3.10 končí). Na RHEL 8/9 balíček `python3.11` nebo `python3.12`;
  Ubuntu 22.04 už není podporované. Upgrade znovu postaví prostředí vytvořené starším Pythonem.

## 2026.12.016

- Jednotka služby v balíčku je čitelná (0644): systemd kvůli ní přestane při každém načtení varovat.

## 2026.12.015

- **Bezpečnost:** při nastaveném stropu tokenů už neprojde druhé pole limitu (`max_completion_tokens` vedle
  `max_tokens`) ani `n` > 1; bez klientských klíčů se odmítne POST s hlavičkou `Origin` z prohlížeče; klient, který
  přeruší stream, uvolní svůj slot i na novějších ASGI serverech.
- `/status` říká, s jakými právy brána běží (`root`, `limited`, `none`), změřeno; zobrazí to Sentinel 163.

## 2026.12.014

- **Bezpečnost:** streamovaný požadavek, který v bráně skončil chybou, mohl držet slot backendu až do restartu.
  Slot se teď uvolní vždy a `stream_options`, které není objekt, se odmítne s 400. Aktualizace doporučena.

## 2026.12.013

- **Nový limit souběžnosti na API klíč.** Dosavadní limit omezoval souběžnost na BACKEND, ne na klíč; jediný
  platný (nebo uniklý) klíč mohl zaplnit sdílenou frontu a vyhladovět ostatní klienty brány, jediné veřejně
  vystavené součásti. Nové `max_concurrent_per_key` (výchozí 8, 0 vypíná); nad limitem 429 s `Retry-After`.
  Kontroluje se až po ověření klíče.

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
