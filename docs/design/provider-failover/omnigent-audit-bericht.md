# Omnigent Audit: Routing, Fallback, Budget

Stand: 2026-12-13. Strikt lesend durchgeführt, ohne Sub-Agents. Keine Secrets im Bericht.

## Kurzfassung

Omnigent 0.25.0.dev0 hat **keinen** Guthaben- oder Quota-bewussten Fallback auf ein anderes Modell oder einen anderen Harness. Eingebaut sind Komplexitäts-Routing (Smart Routing), Kosten-Gates, die blockieren statt umzuschalten, und Retries auf demselben Modell. In der aktuellen Config ist nichts davon aktiviert: es gibt weder `llm:` noch `routing:` noch `policies:`.

Zweiter wichtiger Befund: Der Default-Provider der OpenAI-Familie ist das lokale Ollama, nicht der OpenAI-Key. Codex- und openai-agents-Sessions ohne ausdrückliche Provider-Wahl laufen deshalb über `localhost:11434`.

## 1. Installation

| Punkt | Wert |
|---|---|
| Binary | `/Users/jholze/.local/bin/omni` → `/Users/jholze/.local/share/uv/tools/omnigent/bin/omni` (uv tool) |
| Paket | `/Users/jholze/.local/share/uv/tools/omnigent/lib/python3.12/site-packages/omnigent` |
| Version | `omnigent 0.25.0.dev0 (81b05764, built 2026-12-08T20:19:16Z)` |
| Quelle | Wheel aus `/Users/jholze/omnigent-backups/wheels-81b0576/` |
| Server | PID 1015, Port 6767, `--config /Users/jholze/.omnigent/config.yaml`, DB `~/.omnigent/chat.db` |
| Weitere Instanzen | Ports 6791, 6792, 6794 aus `~/dev/omnigent-src/.work/...` (eigene venvs, nicht geprüft) |

`pip` und `pipx` kennen das Paket nicht; es ist nur als uv tool installiert. Alle Dateipfade unten sind relativ zum Paketverzeichnis `omnigent/`.

## 2. CLI-Hilfe

- `omni --help`: Für dieses Thema relevant sind `config`, `server`, `usage`, `session`, `run`. Es gibt kein Kommando für Routing, Fallback oder Budget.
- `omni config --help`: Unterkommandos `list`, `set`, `unset`, `cloud`. Defaults sind `auto_open_conversation`, `default_agent`, `harness`, `model`, `server`. Projekt-Config (`.omnigent/config.yaml` im cwd) überschreibt die User-Config.
- `omni server --help`: `-c/--config PATH` lädt die YAML-Config; dazu `--host`, `--port`, `--database-uri`, `--execution-timeout` (Default 7200 s), `--agent`, `--background`. Keine Routing- oder Budget-Flags; alles läuft über die Config-Datei.
- `omni usage`: zeigt Kosten pro Tag und Session, nur Anzeige.

## 3. Eingebaut / fehlt

| Thema | Status | Beleg |
|---|---|---|
| Smart Routing nach Komplexität (SIMPLE/MODERATE/COMPLEX) | eingebaut | `server/smart_routing.py:492-528` (Judge-Prompt), `:597` (`LLMRoutingClient`) |
| Built-in Judge über `llm:`-Block | eingebaut, hier nicht konfiguriert | `cli.py:407-428` (`_build_local_llm_routing_client`); ohne `llm:` kein Judge |
| `routing: provider: external` (`routes:select`) | eingebaut | `cli.py:330-405`, `:462-469`; `server/smart_routing.py:50`, `:1741` |
| `routing: provider: none` | eingebaut (Routing ganz aus) | `cli.py:463-464` |
| Externer Router fällt auf Judge zurück | eingebaut (nur Router-Ausfall, nicht Modell-Ausfall) | `server/routing_backend.py:1-16`, `:93-112` |
| `cost_control_mode_override` | eingebaut | `server/routes/_sessions/helpers.py:11117-11132` |
| `subagent_routing_override` | eingebaut | `helpers.py:11135-11154`, `runner/subagent_routing.py:289-305` |
| Auto-Harness (`harness_override: "auto"`) | eingebaut | `runner/subagent_routing.py:252-287`, Label `omnigent.routing.auto_harness` (`:117`) |
| Routing-Policy „triviale Aufgabe nicht an teures Modell" | eingebaut, braucht `llm:` | `policies/builtins/routing.py:102` (`deny_trivial_to_expensive_model`) |
| Kosten-Budget pro Session | eingebaut, als Gate | `policies/builtins/cost.py:416` (`cost_budget`) |
| Kosten-Budget pro Nutzer/Tag und Nutzer/Periode | eingebaut, als Gate | `cost.py:625`, `:974` |
| Kosten-Budget pro Subagent | eingebaut, als Gate | `cost.py:809`; `runner/tool_dispatch.py:2538-2595`, `:3342-3349` |
| Erkennung 429 / Budget erschöpft | eingebaut, nur Anzeige | `runner/launch_failure.py:409-462`, `:784-796` |
| Retry mit Backoff | eingebaut, gleiches Modell | `spec/types.py:44` (`RetryPolicy`), `runtime/llm_retry.py` |
| `fallback_models` | eingebaut, nur für den Policy-/Judge-LLM | `spec/types.py:719-750`, `spec/parser.py:430-460`, `policies/types.py:482` |
| Automatischer Modellwechsel bei 429/Quota/Budget-Ende | **fehlt** | kein Treffer im Code |
| Provider-Guthaben-Check | **fehlt** | kein Treffer |
| Cooldown/Circuit-Breaker pro Modell | **fehlt** | nur ein „permanently_unavailable"-Latch für den externen Router (`server/smart_routing.py:2026-2036`) |
| Cross-Provider-Fallback-Ketten für Agent-Turns | **fehlt** | — |

## 4. Die beiden Session-Felder im Detail

### `cost_control_mode_override`

- **Erlaubte Werte:** `"on"`, `"off"`, `null`. Alles andere gibt HTTP 400 (`helpers.py:11117-11132`).
- **Bedeutung:** `"on"` schaltet Smart Routing für die Session ein (im Web-UI die Option „Cost Optimized"), `"off"` schaltet es aus, `null` heißt Spec-Default (`server/schemas.py:1770-1776`, `:2486-2492`).
- **Default:** `null`.
- **Setzen:** Beim Anlegen der Session oder per `PATCH /v1/sessions/{id}`. Im PATCH löscht ein ausdrückliches `null` den Wert; Weglassen lässt ihn unverändert (`schemas.py:2809-2815`).
- **Wirkung:** `routing_enabled()` prüft den eigenen Wert und den der Eltern-Session; Kinder einer gerouteten Session werden mitgeroutet (`runner/subagent_routing.py:174-210`). Wirkt nur, wenn ein Routing-Backend existiert (`routing_available`, gleiche Stelle).
- **Config-Key:** Es gibt keinen eigenen Config-Key für das Feld. Voraussetzung ist ein Backend aus `llm:` (Judge) oder `routing:` (extern).
- **Zeitpunkt:** Geroutet wird einmal, bei der ersten echten Nachricht (Hook `UserPromptSubmit`, Block-and-replay), nicht pro Turn (`runner/turn_routing.py:1-45`). Das Ergebnis wird als `model_override` festgeschrieben.

### `subagent_routing_override`

- **Erlaubte Werte:** `"on"`, `"off"`, `null` (`helpers.py:11135-11154`).
- **Bedeutung:** Nur `"on"` routet Subagent-Spawns. `"off"`, `null` und alte Werte wie `"inherit"` bedeuten alle „Default" (ungeroutet); es wird nichts geerbt (`runner/subagent_routing.py:289-305`).
- **Default:** `null`. Startet die Session auf Smart Routing, stempelt die Create-Route `"on"`; ein ausdrücklicher Wert gewinnt immer (`schemas.py:1777-1783`).
- **Setzen:** Beim Anlegen oder per `PATCH`; wirkt ab dem nächsten Spawn, also jederzeit umschaltbar (`schemas.py:2816-2823`).
- **Wirkung:** Ein `PreToolUse`-Hook des Harness (Claude `Task`, Codex `spawn_agent`) fragt vor dem Spawn, auf welchem Modell er laufen soll (`runner/subagent_routing.py:1-22`). Geprüft wird in `runner/tool_dispatch.py:7466` und `server/routes/sessions/routes_hooks.py:1893`.
- **Fail-open:** Jeder Fehler, Timeout oder unlesbare Bescheid lässt den Spawn unverändert auf dem geerbten Modell laufen.

### Auto im Picker und Routing-Klassen

`routing_class_from_snapshot` (`runner/subagent_routing.py:252-287`) kennt drei Klassen:

- **Plain:** kein Routing; die Session verhält sich wie eine normale Harness-Session.
- **Pinned:** Smart Routing als Modell gewählt, Harness fest; Routing nur innerhalb der eigenen Harness-Familie.
- **Auto-Harness:** `harness_override: "auto"` bzw. Label `omnigent.routing.auto_harness`; der Router darf zusätzlich die Harness-Familie wählen und Spawns über Familien hinweg verschieben.

### Judge und externer Router

- **Judge (`llm:`):** Bekommt die Kandidaten pro Harness, nach Kosten sortiert, und wählt das erste, mittlere oder letzte Modell je nach Stufe. Unbekannte Modellnamen werden auf das günstigste geklemmt (`server/smart_routing.py:674-686`). Zeitlimit 9 s (`:71`).
- **Externer Router (`routing: provider: external`):** POST auf `<base_url>/routes:select` mit `route_options`, `task.prompt` (max. 4000 Zeichen) und `route_selector` (`server/smart_routing.py:1932-1962`). Pflicht sind `base_url` und `router_name`; optional `api_key`, `profile`, `model_prefix`, `selection_model`, `menus`, `servable_aliases`, `current_generation_models`, `effort_caps` (`cli.py:233-235`, `:359-362`; `smart_routing.py:1133-1187`).
- **Einschränkung:** Der externe Router wird nur gefragt, wenn der Harness als „gateway-backed" (Databricks AI Gateway) gilt (`server/routing_backend.py:107`). Sonst antwortet der Judge. Wie das für dieses Setup ausfällt, habe ich nicht geprüft.

## 5. Guthaben, Budget, Quota

- **Kosten-Policies:** Beim Erreichen von `max_cost_usd` kommt DENY mit der Aufforderung, per `/model` auf ein günstigeres Modell zu wechseln. `ask_thresholds_usd` parkt den Turn und fragt nach. Mit `expensive_models` wird aus dem harten Stopp ein „Downgrade-Gate": nur die genannten Modellstufen werden blockiert. Der Wechsel bleibt in jedem Fall manuell (`policies/builtins/cost.py:1-66`, `:416-455`).
- **Unbepreiste Modelle:** Fehlt die Preisangabe, verweigert das Gate (fail-closed), damit Ausgaben nicht am Cap vorbeilaufen (`cost.py:35-41`). Lokale Modelle mit Preis 0.0 sind davon nicht betroffen.
- **429 und Rate-Limit:** Als `rate_limit_exceeded` klassifiziert, Anzeige „You can retry this turn". Keine Umschaltung (`runner/launch_failure.py:452-453`, `:784`).
- **Budget- oder Kontingent-Ende beim Provider:** Als `budget_exhausted` klassifiziert, Anzeige „Contact an admin to raise it, or use a different budget". Keine Umschaltung (`launch_failure.py:432-435`, `:792-795`).
- **Codex-Nutzungslimit:** „Codex stopped the goal: usage limit reached." (`harnesses/codex_native/forwarder.py:229`).
- **Provider-Guthaben:** Es gibt keinen eingebauten Abruf von Guthaben oder Restkontingent.
- **`fallback_models` genau:** Greift bei jedem Fehler eines Calls des Policy-/Judge-Clients und probiert die Liste seriell durch (`policies/types.py:482-515`). Alle Einträge teilen sich eine Connection; Cross-Provider geht nur, wenn weder `connection` noch `profile` gesetzt ist (`runtime/policies/builder.py:1054-1073`). Ein Aufrufer mit ausdrücklichem `model` umgeht die Kette. Für Agent-Turns gilt die Liste nicht.
- **Versteckte Fallbacks:** Auf Session-, Agent-, Harness- oder Provider-Ebene habe ich keine weitere Fallback-Option gefunden.

## 6. `~/.omnigent/config.yaml` (redacted)

Datei: 3499 Bytes, Rechte 0600. Alle Schlüssel liegen als `keychain:<name>`-Referenz vor, kein Klartext-Key in den Provider-Einträgen.

| Block | Vorhanden | Inhalt |
|---|---|---|
| `llm:` | nein | kein Judge, keine `fallback_models` |
| `routing:` | nein | kein externer Router |
| `policies:` | nein | keine Kosten- oder Routing-Policy |
| `budgets:` | nein | — |
| `models:` | nein (nur je Provider `models.default`) | — |
| `providers:` | ja | sieben Einträge, siehe unten |
| `harness:` | ja | eigene Kommandos für `cursor-native` und `grok` |
| `policy_modules:` | ja | `equent_session_guard` (liegt in den site-packages des Tools) |
| `server:` | ja | `http://localhost:8000` |
| `host:`, `tui:` | ja | Hostname, Theme |

Provider:

| Name | Art | Familien | Endpunkt | Default-Modell | Key-Referenz |
|---|---|---|---|---|---|
| `openai` | key | openai, pi | `https://api.openai.com/v1`, `wire_api: responses` | `gpt-5.6-terra` | `keychain:openai` |
| `claude` | subscription, `default: true` | anthropic | Claude-CLI | — | Abo-Login der CLI |
| `deepseek` | key | openai, pi | `https://api.deepseek.com`, chat | `deepseek-v4-pro` | `keychain:deepseek` |
| `ollama` | local, `default: true` | openai, pi | `http://localhost:11434/v1`, chat | `qwen3.5:9b` | Platzhalter-Key (lokal) |
| `ollama-cloud` | key | openai, pi | `https://ollama.com/v1`, chat | `kimi-k3` | `keychain:ollama-cloud` |
| `qwen` | key | anthropic, openai, pi | Qwen Cloud Frankfurt (anthropic- und openai-Wire) | `qwen4-max` | `keychain:qwen` |
| `qwen-plan` | key | anthropic, openai, pi | Qwen Token Plan (anthropic- und openai-Wire) | `qwen4-max` | `keychain:qwen-plan` |

Folge für das Routing: Ohne `llm:` und ohne `routing:` gibt es laut Code kein Routing-Backend (`cli.py:462-469`); `cost_control_mode_override: "on"` hätte dann keine Wirkung. Am laufenden Server habe ich das nicht gegengeprüft.

## 7. Welche Provider-Verbindung nutzt welcher Harness

Ermittelt mit Omnigents eigener Auflösung (`onboarding/provider_config.py`, `get_default_provider` und `default_provider_for_harness`) gegen die aktuelle Config:

| Harness | Familie | Default-Provider |
|---|---|---|
| `codex`, `codex-native` | openai | **`ollama`** (lokal, `localhost:11434`) |
| `openai-agents` | openai | **`ollama`** (lokal) |
| `qwen`, `qwen-native` | openai | **`ollama`** (lokal) |
| `claude-native`, `claude-sdk` | anthropic | `claude` (Abo über die Claude-CLI) |
| `pi` | mehrere | `ollama`, Default-Modell `qwen3.5:9b` |

- **Codex läuft standardmäßig über lokales Ollama.** `ollama` trägt `default: true` und bedient die OpenAI-Familie; der Provider `openai` ist nur konfiguriert, nicht Default. Deshalb kommen die `model_options` in Codex-Sessions von Ollama.
- **Der OpenAI-Key greift nur**, wenn eine Session oder ein Agent den Provider `openai` ausdrücklich wählt oder der Default umgestellt wird.
- **Claude** nutzt das Abo der CLI, keinen API-Key. Qwen bedient zusätzlich die Anthropic-Familie, ist dort aber nicht Default.
- **Ollama war bei der Prüfung nicht erreichbar:** `http://localhost:11434` nahm keine Verbindung an. Die lokale Modellliste konnte ich deshalb nicht bestätigen.
- **Nicht belastbar:** Für `cursor-native`, `hermes-native` und `grok` lieferte die Auflösung ebenfalls `ollama`. Diese Harnesses bringen laut Config eigene Kommandos bzw. eigene Logins mit; ob sie den Wert überhaupt verwenden, habe ich nicht geprüft.

## 8. Modell-IDs

**Kein statischer Katalog.** `model_override` wird nur gegen das Muster `^[A-Za-z0-9][A-Za-z0-9._:/\[\]-]*$` und eine Längengrenze geprüft (`models/model_override.py`, `validate_model_override`), dazu eine Familien-Sperre pro Harness (Claude-Harnesses nur Claude-Modelle, Codex nur Codex-kompatible). Die Picker-Listen kommen aus Live-Probes der Harnesses (`models/model_fallbacks.py:1-8`).

| Name | Nutzbare ID | Quelle |
|---|---|---|
| Fable | `claude-fable-5-2` | Anthropic-ID laut Auftrag; **nicht im Omnigent-Code**. Im Code stehen nur `claude-fable-5` und `claude-fable-5-1` (`models/model_fallbacks.py:27`, `:41-42`). Die ID passt durch die Validierung. Alias `fable` (`models/claude_model_vocabulary.py:42`). Ob das Abo sie bedient, ist ungetestet. |
| Opus | `claude-opus-5-5` | `models/model_fallbacks.py:27`, `:40`; Alias `opus` |
| Astra | `gpt-6.3-astra`, `gpt-6.2-astra`, `gpt-6-astra` | OpenAI `/v1/models` |
| Terra | `gpt-6.1-terra`, `gpt-5.6-terra` | OpenAI `/v1/models`; `gpt-5.6-terra` ist Default in `providers.openai` |
| Sol | `gpt-6.2-sol`, `gpt-6.1-sol`, `gpt-6-sol`, `gpt-5.6-sol` | OpenAI `/v1/models` |
| Luna | `gpt-6-luna`, `gpt-5.6-luna` | OpenAI `/v1/models` |
| Qwen (Cloud) | `qwen4-max` | Config, Provider `qwen` und `qwen-plan` |
| Qwen (lokal) | `qwen3.5:9b` | Config, Provider `ollama`; nicht live bestätigt |

Schreibweise: Codex und OpenAI schreiben die Version mit Punkt (`gpt-5.6-luna`), Gateway-Kataloge mit Bindestrich und Präfix (`system.ai.gpt-5-6-luna`); Omnigent gleicht das beim Routing an (`server/smart_routing.py:1247-1258`, `models/codex_model_vocabulary.py:1-12`). Für den direkten OpenAI-Key gilt die Punkt-Schreibweise.

### OpenAI `/v1/models`

- **Key konfiguriert:** ja, `providers.openai.openai.api_key_ref = keychain:openai`. Der Wert wurde nur innerhalb des Prozesses verwendet und nie ausgegeben.
- **Ergebnis:** HTTP 200, 94 Modelle.
- **Alle angefragten IDs sind freigeschaltet:** `gpt-6.3-astra`, `gpt-6.2-astra`, `gpt-6.1-terra`, `gpt-5.6-terra`, `gpt-6-sol`.
- **Vollständige Liste Astra/Terra/Sol/Luna:**
  - `gpt-5.6-luna`, `gpt-5.6-sol`, `gpt-5.6-terra`
  - `gpt-6-astra`, `gpt-6-luna`, `gpt-6-sol`
  - `gpt-6.1-sol`, `gpt-6.1-terra`
  - `gpt-6.2-astra`, `gpt-6.2-sol`
  - `gpt-6.3-astra`
  - Healthcare-Varianten: `gpt-6-astra-healthcare`, `gpt-6-luna-healthcare`, `gpt-6.1-sol-healthcare`, `gpt-6.1-terra-healthcare`, `gpt-6.2-astra-healthcare`, `gpt-6.2-sol-healthcare`, `gpt-6.3-astra-healthcare`
- **Weitere gpt-5-IDs:** `gpt-5.1`, `gpt-5.2`, `gpt-5.2-pro`, `gpt-5.3-codex`, `gpt-5.4`, `gpt-5.4-mini`, `gpt-5.4-nano`, `gpt-5.4-pro`, `gpt-5.5`, `gpt-5.5-pro` (jeweils teils mit datierten Varianten), `gpt-5-search-api`.

## 9. Empfehlung

**Bordmittel jetzt, echter Fallback als Code-Änderung. Einen lokalen `routes:select`-Router empfehle ich nicht.**

Bordmittel, in dieser Reihenfolge:

1. **Provider-Default klären.** Solange `ollama` Default der OpenAI-Familie ist, landen Codex und openai-agents lokal. Sollen sie über den OpenAI-Key laufen, muss `openai` Default werden oder pro Agent gewählt sein.
2. **`llm:`-Block ergänzen** (z. B. `openai/gpt-5.4-mini`, `fallback_models: [openai/gpt-5.4-nano]`). Das aktiviert den Judge und damit Komplexitäts-Routing über `cost_control_mode_override: "on"`.
3. **`cost_budget`-Policy mit `expensive_models`** (z. B. `["opus", "fable", "astra"]`) als Downgrade-Gate; optional `user_period_cost_budget` pro Monat.

Beides in Punkt 2 und 3 erfordert eine Config-Änderung und einen Server-Neustart. Ich habe nichts davon vorgenommen. Auch danach wechselt Omnigent bei 429 oder Kontingent-Ende nicht selbst.

Warum kein lokaler `routes:select`-Router:

- Der externe Client wird nur für „gateway-backed" Harnesses gefragt (`server/routing_backend.py:107`). Bei Claude-Abo, OpenAI-Key und Ollama ist das vermutlich nicht der Fall; dann würde der Router nie aufgerufen. Das ist nicht verifiziert.
- Er sieht nur die erste Nachricht und die Subagent-Spawns, nie einen 429 im laufenden Betrieb. Er könnte Quota also höchstens vorab berücksichtigen, nicht reagieren.
- Der Wire-Vertrag ist auf den Databricks-Router `task_v1` zugeschnitten (Pflicht-Menüs, Präfix-Behandlung), was einen Eigenbau fehleranfällig macht.

Der fehlende Teil (Verfügbarkeits-Registry, Cooldown, Fallback-Ketten wie Opus → Astra → Terra/Qwen, Umschalten mit Replay) ist als Architekturkonzept in `/tmp/omnigent-fallback-konzept.md` beschrieben.

## 10. Was nicht geprüft wurde

- Ob Smart Routing am laufenden Server tatsächlich aus ist (nur aus Code und Config geschlossen).
- Ob `claude-fable-5-2` über das Claude-Abo tatsächlich läuft.
- Wie `gateway_backed` für die hiesigen Harnesses berechnet wird.
- Die lokale Ollama-Modellliste (Ollama nicht erreichbar).
- Die Server-Instanzen auf den Ports 6791, 6792 und 6794.
- Inhalt und Wirkung von `equent_session_guard`.

## 11. Geschriebene Dateien

- `/tmp/omnigent-audit-bericht.md` (dieser Bericht)
- `/tmp/omnigent-fallback-konzept.md` (Architekturkonzept)
- `/tmp/omni-audit/` (leeres Arbeitsverzeichnis)

Sonst wurde nichts verändert: keine Config, kein Neustart, nichts unter `/Users/jholze/dev/equent`.
