# sentinel-ai-gateway

![Sentinel AI Gateway](assets/banner.gif)

English: [README.md](README.md)

AI brána pro [Sentinel](https://github.com/foxik0070/Sentinel-Commander): jedna adresa kompatibilní s OpenAI před několika backendy s jazykovými modely.

## Co dělá

```
Sentinel / další klienti ──► sentinel-ai-gateway ──► Ollama (CPU / GPU)
        (OpenAI API)                 │            ──► hailo-ollama (NPU)
                                     │            ──► externí API kompatibilní s OpenAI
                                     └── fronta · záložní cesta · metriky
```

- **API kompatibilní s OpenAI**: `/v1/chat/completions` (i se streamem) a `/v1/embeddings`. Klientovi se mění jen adresa modelu.
- **Výběr backendu a záložní cesta**: backendy se zkoušejí v nastaveném pořadí podle druhu požadavku (chat, dávky, embeddingy); když backend neodpovídá, pokračuje se dalším a opakovaně selhávající se na čas vyřadí.
- **Fronta a omezení souběhu** pro každý backend (karta NPU obvykle obslouží jeden požadavek); interaktivní chat předbíhá dávky.
- **Zvláštnosti backendů na jednom místě**: ignorovaný `response_format`, řídicí tokeny ve výstupu, bloky `<think>` modelů s uvažováním.
- **Limity generování**: `max_tokens_default` a `max_tokens_cap` na backend.
- **Stav a metriky**: `/health`, `/status` a Prometheus `/metrics`. Backendy se aktivně zkoušejí.

## Instalace

Balíček se instaluje do `/opt/sentinel-ai-gateway`, potřebuje Python 3.11 nebo novější (na RHEL 8/9 `python3.11` nebo `python3.12`), vytvoří virtuální prostředí (potřebuje přístup na PyPI) a podle vzoru založí `/etc/sentinel/ai-gateway.yaml`, pokud ještě není.

Podepsané balíčky (poslední tři verze) jsou v repozitáři <https://repo.foxik-iot.cz/sentinel>. Přidává se jednou, aktualizace pak chodí s běžnou aktualizací systému.

```bash
# RHEL a odvozené
curl -fsSLO https://repo.foxik-iot.cz/sentinel-release.asc
gpg --show-keys --fingerprint sentinel-release.asc       # musí souhlasit s otiskem níže
sudo install -m 644 sentinel-release.asc /etc/pki/rpm-gpg/RPM-GPG-KEY-sentinel-release
sudo curl -fsSo /etc/yum.repos.d/sentinel.repo https://repo.foxik-iot.cz/sentinel.repo
sudo dnf install sentinel-ai-gateway

# Debian a Ubuntu
curl -fsSLO https://repo.foxik-iot.cz/sentinel-release.asc
gpg --show-keys --fingerprint sentinel-release.asc       # musí souhlasit s otiskem níže
sudo install -D -m 644 sentinel-release.asc /etc/apt/keyrings/sentinel-release.asc
echo "deb [signed-by=/etc/apt/keyrings/sentinel-release.asc] https://repo.foxik-iot.cz/sentinel/deb stable main" \
  | sudo tee /etc/apt/sources.list.d/sentinel.list
sudo apt update && sudo apt install sentinel-ai-gateway
```

Otisk klíče vydání:

```
A221 EB81 4566 FCCE 99B1  9EBF 240E E2E1 1D07 03AC
```

Potom nastavit a spustit:

```bash
sudoedit /etc/sentinel/ai-gateway.yaml
sudo sentinel-ai-gateway --check-config        # konfigurace, práva klíčů, varování
sudo sentinel-ai-gateway --probe               # a jednou každý backend
sudo systemctl enable --now sentinel-ai-gateway
curl -s http://127.0.0.1:5057/health
```

`--probe` se každého backendu zeptá na `GET <url>/models` a vypíše řádek: zda je dostupný, přijímá klíč a má modely. Když některý selže, skončí kódem 1.

`--check-config --config ./nova.yaml` zkontroluje jiný soubor; relativní cesta se bere z adresáře, ve kterém jste.

## Připojení klienta

Adresa je `http://127.0.0.1:5057/v1` (nebo vaší reverzní proxy), klíč některý z `api_keys`.

Sentinel (`config.yaml`; chat, analýzy i embeddingy znalostní báze pak jdou přes bránu):

```yaml
ai_gateway:
  enabled: true
  url: http://127.0.0.1:5057
  api_key: "<klíč>"
```

curl:

```bash
curl -s http://127.0.0.1:5057/v1/chat/completions -H "Authorization: Bearer $KEY" \
  -d '{"messages": [{"role": "user", "content": "ahoj"}]}'
```

Python (`openai`):

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:5057/v1", api_key="<klíč>")
answer = client.chat.completions.create(model="sentinel-chat",   # libovolné jméno nebo alias backendu
                                        messages=[{"role": "user", "content": "ahoj"}])
```

## Priority a fronta

Každý backend zpracovává nejvýš `max_concurrency` požadavků, ostatní čekají v jeho frontě. **Interaktivní** je požadavek se streamem nebo s hlavičkou `X-Priority: interactive`, všechno ostatní je **dávka**. Interaktivní jdou dřív, v pořadí příchodu. Rozběhnutý požadavek se nepřerušuje.

U Sentinelu: chat se streamuje, je tedy interaktivní; analýzy se nestreamují, jsou to dávky. Příklad s CPU backendem a `max_concurrency: 1`: analýza běží dvě minuty, tři další čekají a pak někdo napíše do chatu. Chat čeká jen na běžící analýzu a tři čekající předběhne. Aby nečekal vůbec, dejte mu vlastní backend (`routes`) nebo zvyšte `max_concurrency`; aby šel raději jinam než čekat, nastavte `max_queue` nebo `queue_timeout`. `/status` ukazuje `running`, `queued` a průměrné čekání.

## Aktualizace a odebrání

```bash
sudo apt update && sudo apt install --only-upgrade sentinel-ai-gateway     # nebo: sudo dnf upgrade sentinel-ai-gateway
sudo sentinel-ai-gateway --check-config
systemctl status sentinel-ai-gateway
```

Aktualizace službu restartuje. Novější verze může odmítnout nastavení, které starší přehlížela, proto po každé aktualizaci konfiguraci zkontrolujte. Repozitář drží poslední tři verze (`apt list -a sentinel-ai-gateway`, `dnf list --showduplicates sentinel-ai-gateway`), dá se tedy vrátit; nastavení, která starší verze nezná, odstraňte.

Odebrání: `sudo apt remove sentinel-ai-gateway` (nebo `dnf remove`). `/etc/sentinel/ai-gateway.yaml` obsahuje klíče; když ho nepotřebujete, smažte ho sami.

## Běžící brána

```bash
sudo sentinel-ai-gateway --status              # backendy, fronty, chyby, přechody na zálohu
sudo sentinel-ai-gateway --drain cpu           # údržba: na backend nejde nic nového, rozběhnuté doběhnou
sudo sentinel-ai-gateway --undrain cpu
```

Příkazy se ptají běžící brány klíčem z konfigurace. `--drain` a `--undrain` potřebují klíč, který má v záznamu výslovně `admin: true` (`- {name: operator, key: "<key>", admin: true}`); bez něj nemůže vyřazovat nikdo, ani když žádné klíče nejsou. `--status` funguje s každým klíčem bez `admin: false`. Když v konfiguraci jsou jen otisky SHA-256, předejte klíč v souboru: `--key-file admin.key`. Po restartu se vyřazený backend zase používá.

Po aktualizaci Ollamy `python3 tools/ollama_check.py --model <model> --embedding-model <model>` (ze zdrojových kódů) pošle přes dočasnou bránu chat, streamovaný chat a embedding.

## Za reverzní proxy

Brána nemá TLS. Pro použití ze sítě ji nechte na `127.0.0.1` za proxy na stejném stroji: [service/nginx.example.conf](service/nginx.example.conf) má TLS, limity na adresu, velikost těla a časové limity odpovídající bráně a stream bez bufferování. I v tom případě nastavte `api_keys`.

## Řešení potíží

`journalctl -u sentinel-ai-gateway` ukazuje vyřazení a návrat backendu, neúspěšné volání předané dál, plnou frontu a odmítnuté požadavky (každé nejvýš jednou za minutu).

| Co vidíte | Co s tím |
|---|---|
| služba nenaběhne, kód 78 | chybná konfigurace: `--check-config` řekne kde |
| `no backend answered` (503) | `attempts` v odpovědi říká u každého backendu proč; zkuste `--probe` |
| `queue full` | backend je vytíženější, než dovolují `max_queue` / `queue_timeout` |
| `401` / `429` za špatné klíče | zkontrolujte klíč klienta |
| `429 too many concurrent requests` | `max_concurrent_per_key` |
| `413` / `408` | tělo je nad `max_body_bytes` (nebo `max_messages`, `max_text_chars`, `max_inputs`), případně nedorazilo do 60 s |
| `401` se správným klíčem | prošlo `expires`, nebo adresa není v `from` (journal řekne které) |
| `403 may not use this model` | model není v `models` klíče |
| `context_length_exceeded` | dotaz je delší než `max_prompt_chars` všech backendů trasy |
| `504 no answer within request_timeout` | fronty a backendy dohromady trvaly příliš dlouho |
| `model_not_in_route`, `model_not_found` | přidejte model do `models` některého backendu |

## Konfigurace

Viz [`config.example.yaml`](config.example.yaml). Hlavní klíče:

| Klíč | Význam |
|---|---|
| `host`, `port` | kde naslouchá (výchozí `127.0.0.1:5057`); jiná než místní adresa vyžaduje `api_keys` |
| `api_keys` | klíče klientů (`Authorization: Bearer <key>`). Řetězec nebo `{name: sentinel, key: ...}`; jméno se objeví v `/status` a `/metrics`. Na jiné než místní adrese musí mít klíč aspoň 16 znaků (`openssl rand -hex 24`) |
| práva klíče | u tvaru `{name, key}` také `allow_external: false`, `routes: [chat, batch, embeddings]`, `admin: false` (bez `/status`, `/metrics`), `admin: true` (smí i vyřazovat backendy; není výchozí) a `interactive: false`. Bez nich klíč smí vše kromě vyřazování. Místo `key` lze uložit `sha256`; `--new-key` vypíše nový klíč s takovým řádkem |
| limity klíče | `from: [192.0.2.0/24]` (klíč platí jen z těchto adres), `expires: 2027-03-31` (poslední den; 14 dní předem varuje journal a `--check-config`), `models: [...]` (jen tyto modely; bez jména modelu dostane backend, jehož výchozí model je v seznamu), `max_tokens: 1024` (nejvíc, co smí nechat generovat, vedle stropu backendu) |
| `max_body_bytes` | největší tělo požadavku (4 MiB, `0` = bez limitu); větší dostane `413` |
| `max_messages`, `max_text_chars`, `max_inputs` | limity jednoho požadavku (2000 zpráv, 1 000 000 znaků jednoho textu, 2048 vstupů embeddingů; `0` = bez limitu); nad nimi `413` |
| `max_response_bytes` | největší odpověď backendu a řádek jeho streamu (64 MiB); větší se počítá jako selhání backendu |
| `request_timeout` | sekundy na celý požadavek včetně front a všech backendů (`0` = bez limitu); u streamu do prvního kusu. Nechte ji nad `timeout` backendů: takto ukončený požadavek se backendu nepočítá |
| `limit_concurrency`, `keep_alive_seconds` | spojení a požadavky naráz (256, nad tím `503`; `0` = bez limitu) a doba držení nečinného spojení (5 s) |
| `shadow` | `{backend: new, percent: 5}`: kopie tohoto podílu nestreamovaných dávkových chatů jde i na tento backend, po jednom a jen když je volný; odpověď se zahodí. Backend jinak nic neobsluhuje. Porovnání je v `/status`. Externí backend tyto texty dostane |
| `health_probe_seconds` | jak často se zkouší `GET <url>/models` (30, `0` = nikdy). Chybějící nakonfigurovaný model se vypíše do logu a do `/status` |
| `max_concurrent_per_key` | požadavky jednoho klíče naráz přes všechny backendy (8, `0` = bez limitu) |
| `backends[]` | `name`, `type` (`openai` nebo `ollama`), `url`, `model`, `models`, `api_key`, `max_concurrency`, `timeout`, `total_timeout`, `allowed_params`, `allow_http`, `embeddings`, `extra_body`, `no_response_format`, `no_stream`, `strip_think`, `strip_control_tokens` |
| `routes` | volitelné pořadí backendů pro `chat`, `batch`, `embeddings` |
| `audit_log` | `true` píše řádek o každém volání backendu a o každém odmítnutí `403`: kdo, kam, jak to dopadlo. Nikdy text |
| `fail_threshold`, `cooldown_seconds` | po kolika selháních v řadě se backend přeskočí a na jak dlouho |

Překlep nebo neznámé nastavení a hodnota špatného typu zastaví start; `--check-config` je ohlásí s řádkem a nejbližším správným jménem.

Limity a volby jednoho backendu:

| Klíč | Význam |
|---|---|
| `max_tokens_default` | použije se, když klient `max_tokens` nepošle; `0` = žádný |
| `max_tokens_cap` | nejvyšší předaná hodnota; `0` = žádná |
| `external` | `true` = cizí poskytovatel, který nedostane požadavek na model, jenž mají jen jiné backendy. Výchozí podle adresy: veřejná IP nebo celé doménové jméno je externí |
| `total_timeout` | sekundy na celou odpověď (1800, `0` = bez limitu), bez čekání ve frontě |
| `allowed_params` | když není prázdné, předají se jen tyto parametry klienta (a základní pole požadavku) |
| `extra_body_force` | `true`: co nastaví `extra_body`, má přednost před klientem (u map jen uvedené klíče) |
| `aliases` | `{sentinel-chat: llama3.2}`: jména, o která smí klient žádat; model se mění tady, ne u klientů |
| `max_prompt_chars` | požadavek s delším textem tento backend přeskočí (`0` = bez limitu) |
| `max_queue`, `queue_timeout` | kolik požadavků smí na backend čekat a jak dlouho (`0` = bez limitu) |
| `allow_http` | externí backend musí mít `https` a `model`; `true` povolí `http` |
| `stream_usage` | žádat u streamu počet tokenů (výchozí zapnuto) |

### Který backend požadavek dostane

- Backendy trasy se zkoušejí v pořadí. Další přijde po neúspěšném spojení, vypršení času, HTTP 5xx a také 401, 403, 404, 408 a 429, které se týkají backendu. Ostatní 4xx dostane klient.
- Jméno modelu pořadí nemění; backend, který ho nemá, použije svůj `model`. Výjimka: když jméno některý backend má, externí backend bez něj se vynechá (`model_not_in_route`, když jiný na trase není).
- `/v1/embeddings` přijímá jen nakonfigurované jméno (`model` nebo `models` backendu s embeddingy). **Embedding model uveďte v `models`.**
- `Retry-After` u 429 nebo 503 backend na tu dobu vyřadí (nejvýš 10 minut).
- Po vyřazení ho nejdřív zkusí jeden požadavek, ostatní počkají ve frontě na výsledek.
- Text chyby backendu se klientovi předá bez adres a cest, ve tvaru `{"error": {"message", "type", "code"}}`.
- Požadavek může selhat i kvůli obsahu: po `fail_threshold` selháních jednoho klienta backend přeskočí jen on; pro všechny se vyřadí, když selžou dva klienti, nejde se připojit, selže sonda nebo backend odmítne klíč brány.
- Embeddingy bez jména modelu jdou jen na backendy se stejným `model`, vektory dvou modelů se nemíchají.
- Požadavek klienta, který zavěsil, se zruší i na backendu.
- Stream mění backend jen před prvním kusem odpovědi. Když se přeruší později, skončí `data: {"error": ...}` bez `[DONE]`.

## Adresy rozhraní

| Adresa | Klíč | |
|---|---|---|
| `POST /v1/chat/completions` | ano | chat API OpenAI, i `stream: true` |
| `POST /v1/embeddings` | ano | jen backendy s `embeddings: true` |
| `GET /v1/models` | ano | modely všech backendů |
| `GET /status` | správce | stav backendů, fronty, doby, tokeny, poslední chyba |
| `GET /metrics` | správce | metriky Prometheus |
| `GET /health` | ne | `200`, když je dostupný aspoň jeden backend, jinak `503`; `?route=chat`, `batch` nebo `embeddings` se dívá jen na backendy daného druhu; verzi dostane jen požadavek s klíčem |
| `POST /drain/<backend>`, `/undrain/<backend>` | klíč s výslovným `admin: true` | údržba backendu |

Hlavička odpovědi `X-Sentinel-Backend` říká, který backend odpověděl.

## Zabezpečení

- Balíček ji spouští pod jednorázovým uživatelem systemd (`DynamicUser`); konfigurace zůstává `root:root` 0600 a předává se jako credential.
- Bez jiného nastavení naslouchá na `127.0.0.1`. Na jiné adrese bez `api_keys` nenaběhne; TLS nemá, dejte před ni reverzní proxy.
- Bez `api_keys` se odmítne požadavek, jehož `Host` je doménové jméno s tečkou (ochrana před DNS rebinding).
- Špatný klíč dostane odpověď po sekundě, víc než 10 za minutu z jedné adresy `429`. Platného klíče se to netýká.
- Tělo požadavku má na doručení 60 sekund a limit na klíč ho počítá už od té chvíle.
- Externí backend dostane text požadavků. Uvádějte jen ty, kterým ho posílat chcete.

## Meze

- Požadavky předává, nekontroluje jejich obsah a nespouští nástroje.
- Fronta, počitadla a vyřazení pro údržbu jsou v paměti, restart je vynuluje.
- Dva backendy odpovídají různě; po přechodu na zálohu může odpověď přijít od slabšího modelu.

## Licence

[PolyForm Noncommercial 1.0.0](LICENSE). Software smíte používat, studovat a upravovat k libovolnému nekomerčnímu účelu. Komerční použití, včetně prodeje nebo nabízení jako placené služby, vyžaduje písemné svolení autora.

Příspěvky jsou vítány jako pull requesty; o začlenění rozhoduje autor.

Copyright © 2026 foxik0070.
