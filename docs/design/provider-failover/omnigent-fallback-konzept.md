# Konzept: Quota-bewusster Cross-Provider-Fallback mit Komplexitäts-Routing

Stand: Omnigent 0.25.0.dev0 (Build 81b05764, 2026-12-08). Pfade relativ zu `omnigent/`.

## 1. Problem

Omnigent wählt ein Modell genau einmal (Picker, `model_override` oder Smart Routing bei der ersten Nachricht bzw. beim Subagent-Spawn) und bleibt dann darauf. Ist das Guthaben, das Abo-Kontingent oder das Rate-Limit dieses Modells erschöpft, passiert Folgendes:

- Der Fehler wird nur klassifiziert und angezeigt: `rate_limit_exceeded` ("You can retry this turn") bzw. `budget_exhausted` ("Contact an admin") in `runner/launch_failure.py:409-462` und `:784-796`.
- Retries laufen auf demselben Modell (`spec/types.py:44` `RetryPolicy`, `runtime/llm_retry.py`).
- Die Kosten-Policies (`policies/builtins/cost.py:416`, `:625`, `:809`, `:974`) blockieren mit DENY/ASK und fordern den Nutzer auf, per `/model` zu wechseln. Sie schalten nie selbst um.
- `llm.fallback_models` gilt nur für den Policy-/Judge-LLM-Client (`policies/types.py:482`), nicht für Agent-Turns, und teilt sich eine Connection (Cross-Provider nur ohne `connection`/`profile`).
- Smart Routing kennt keine Verfügbarkeit: der Judge wählt nach SIMPLE/MODERATE/COMPLEX die Position in der Kandidatenliste (`server/smart_routing.py:492-528`), ohne Quota, Guthaben oder Cooldown.

Folge: Läuft z. B. Opus ins Limit, steht die Session, bis ein Mensch das Modell wechselt. Bei unbeaufsichtigten Sub-Agents und Scheduled Tasks bleibt die Arbeit liegen.

## 2. Ziele / Nicht-Ziele

Ziele:
- Automatischer Wechsel auf das nächste Modell einer konfigurierten Kette, wenn ein Modell wegen 429, Quota, Guthaben oder Budget-Cap nicht nutzbar ist, auch über Provider und Harness-Familien hinweg.
- Komplexität bleibt führend: die Kette wird pro Komplexitätsstufe definiert, Smart Routing wählt die Stufe, die Verfügbarkeit filtert die Kandidaten.
- Cooldown/Circuit-Breaker pro (Provider, Modell), damit nicht jeder Turn erneut ins Limit läuft.
- Jede Umschaltung ist sichtbar (Routing-Chip, Log, Transcript-Item) und abschaltbar.
- Fail-open: fällt die Fallback-Logik aus, verhält sich Omnigent wie heute.

Nicht-Ziele:
- Kein Wechsel mitten in einem laufenden Turn (Harnesses binden das Modell vor dem Turn, siehe `runner/turn_routing.py` Block-and-replay).
- Keine Abrechnung oder exakte Guthabenführung; Provider-Guthaben-APIs sind optional und nur Hinweisgeber.
- Kein Ersatz der Kosten-Policies; sie bleiben als harte Grenze.
- Kein Mischen von Kontext über Harness-Grenzen im selben Turn; Cross-Harness nur beim Spawn oder Session-Start.

## 3. Architektur

### 3.1 Neues Modul `server/model_availability.py`

`AvailabilityRegistry` (prozessweit, auf `RuntimeCaps` wie `routing_settings`, vgl. `runtime/caps.py`):

- Schlüssel: `(provider_name, model_id)`; Zustand `closed | open | half_open`, `open_until`, `reason`, `failures`.
- `report_failure(provider, model, code, retry_after_s)`; `report_success(provider, model)`; `is_available(provider, model) -> bool`; `snapshot()` für UI/CLI.
- Persistenz optional in `session_state`-ähnlicher Tabelle, damit ein Server-Neustart offene Breaker nicht vergisst (Phase 2).

### 3.2 Signalquellen (Erkennung)

| Signal | Einstiegspunkt | Aktion |
|---|---|---|
| Native Turn-Fehler `rate_limit_exceeded`, `budget_exhausted`, `model_endpoint_disabled` | `runner/launch_failure.py:409` `classify_native_turn_error` (Aufrufer in `harnesses/codex_native/forwarder.py:1587ff`, `harnesses/claude_native/bridge.py`) | `report_failure` über neue Server-Route |
| SDK-Pfad `openai.RateLimitError`, `anthropic.RateLimitError` | `runtime/harnesses/_executor_adapter.py:1595`, `:1652` | `report_failure` |
| In-Process-LLM-Pfad, 429 nach ausgeschöpften Retries | `runtime/llm_retry.py` `classify_llm_error` | `report_failure`, `Retry-After` übernehmen |
| Codex `usageLimited` / `usage_limit_exceeded` | `harnesses/codex_native/forwarder.py:229`, `:327` | `report_failure` mit langem Cooldown |
| Claude "Credit balance too low" | `harnesses/claude_native/bridge.py:12124` | `report_failure` (reason `credit`) |
| Budget-Cap erreicht | `policies/builtins/cost.py:201` `_over_budget_deny_reason` | statt reinem DENY: Fallback anstoßen (siehe 3.4) |
| Optionaler Guthaben-Probe | neu, `server/model_availability.py` | periodisch, nur wenn Provider eine API anbietet |

Cooldown-Regeln: `rate_limit` kurz (Retry-After, sonst exponentiell 60 s bis 15 min), `usage_limit`/`credit`/`budget` lang (bis Periodenende oder konfigurierter Wert), `model_endpoint_disabled` bis Neustart oder manuelles Reset. Nach Ablauf `half_open`: ein Probe-Turn, Erfolg schließt den Breaker.

### 3.3 Verfügbarkeit im Routing (präventiv)

- `server/smart_routing.py:2389` `route_turn` und `runner/subagent_routing.py` `resolve_subagent_route`: Kandidatenliste vor dem Router-Aufruf durch `AvailabilityRegistry.is_available` filtern. So bleibt der Judge (`LLMRoutingClient`, `:597`) unverändert und wählt nur unter verfügbaren Modellen.
- Ist die Kette der gewählten Stufe leer, nächste niedrigere Stufe; ist alles gesperrt, Verhalten wie heute (unrouted) plus Hinweis.
- `server/routing_backend.py:93` `select_router` bleibt; Achtung: der externe `routes:select`-Client wird nur bei `gateway_backed=True` gefragt (`:107`). Der Fallback darf deshalb nicht im externen Router leben, sondern in Omnigent selbst.

### 3.4 Umschalten nach Fehler (reaktiv)

Neue Funktion `server/model_fallback.py: next_model(session, failed_model, reason) -> FallbackDecision | None`:

1. Kette für die Session bestimmen (Stufe aus der letzten Routing-Entscheidung, Label `omnigent.routing.decision_id`; sonst Kette, die das aktuelle Modell enthält).
2. Nächsten verfügbaren Eintrag nehmen; Harness-Familie prüfen (`models/model_override.py`: Single-Vendor-Harnesses lehnen fremde Familien ab).
3. Gleiche Harness-Familie: `model_override` setzen (gleicher Weg wie `PATCH /v1/sessions/{id}`, `server/routes/sessions/routes_core.py:4687ff`) und den fehlgeschlagenen Turn per bestehendem Replay erneut einreihen (`runner/turn_routing.py` `schedule_replay`).
4. Andere Harness-Familie: Top-Level-Session nur mit `harness_override: auto` oder Label `omnigent.routing.auto_harness`; sonst ASK an den Nutzer. Subagent-Spawns dürfen frei wechseln (Spawn-Gate in `runner/tool_dispatch.py:7440ff`).
5. Entscheidung als `routing_decision`-Item mit `source: "fallback"` und Grund persistieren.

Schutz gegen Schleifen: höchstens `max_switches_per_turn` Umschaltungen, kein Rücksprung auf ein Modell, das in diesem Turn schon scheiterte.

### 3.5 Session-Schalter

Neues Feld `model_fallback_override` (`"on" | "off" | null`), analog zu `cost_control_mode_override`: Validator in `server/routes/_sessions/helpers.py:11117`, Schema in `server/schemas.py`, Spalte über Migration wie `db/migrations/versions/d7e8f9a0b1c2_...`, Liste in `stores/conversation_store/overrides.py:18`. Default aus Config (`fallback.enabled`).

## 4. Config-Schema (Vorschlag)

```yaml
llm:                                  # Judge für Komplexität (bestehend)
  model: openai/gpt-5.4-mini
  fallback_models: [openai/gpt-5.4-nano]

fallback:
  enabled: true
  max_switches_per_turn: 2
  cross_harness: subagents            # never | subagents | always
  cooldown:
    rate_limit: {base_s: 60, max_s: 900, honor_retry_after: true}
    usage_limit: {s: 18000}
    credit: {s: 86400}
    budget: {until: period_end}
  chains:
    review:                           # Reviews / Final Review: nur Claude Opus, nie qwen4-max
      - {provider: claude, model: claude-opus-5-5}
    complex:
      - {provider: claude, model: claude-opus-5-5}
      - {provider: openai, model: gpt-6.3-astra}
      - {provider: openai, model: gpt-6.1-terra}
      - {provider: qwen,   model: qwen4-max}        # nur Nicht-Reviews
    moderate:
      - {provider: openai, model: gpt-6.1-terra}
      - {provider: qwen,   model: qwen4-max}        # nur Nicht-Reviews
      - {provider: qwen,   model: qwen4-35b-a3b}
    simple:
      - {provider: openai, model: gpt-5.6-luna}
      - {provider: qwen,   model: qwen4-35b-a3b}
  budgets:                            # optional, weiche Caps pro Provider
    openai: {period: month, max_cost_usd: 150}
    qwen:   {period: month, max_cost_usd: 40}
```

Regeln zu den Ketten (Entscheidung Jens, 2026-12-13):

- **Kein lokales Ollama mehr.** `ollama` und `qwen3.5:9b` kommen in keiner Kette vor. Ketten enden bei Cloud-Qwen: `qwen4-35b-a3b`, bzw. `qwen4-max` nur für Nicht-Reviews.
- **Reviews bleiben auf Claude Opus.** Die Kette `review` hat genau einen Eintrag. Ist Opus gesperrt, wird nicht umgeschaltet, sondern gewartet (Cooldown) oder der Nutzer gefragt. `qwen4-max` ist für Reviews und Final Review nie zulässig; `next_model` muss das auch dann durchsetzen, wenn eine Session über ihr aktuelles Modell einer anderen Kette zugeordnet würde.
- **Zuordnung zur Review-Kette** über `args.purpose == "review"` beim Spawn bzw. ein Agent-/Session-Label, nicht über die Komplexitätsstufe des Judge.
- **Default-Provider umstellen.** In der aktuellen Config ist `ollama` Default der OpenAI-Familie (`providers.ollama.default: true`); Codex, openai-agents und pi landen dadurch lokal. Der Default sollte auf `openai` gesetzt oder der Provider pro Agent ausdrücklich gewählt werden. Ketteneinträge nennen den Provider deshalb immer ausdrücklich und verlassen sich nie auf den Familien-Default.

`provider` verweist auf einen Eintrag unter `providers:`; unbekannte Provider oder Modelle werden beim Start gewarnt und übersprungen (kein Boot-Abbruch, wie bei `parse_routing_tables`, `server/smart_routing.py:1133`).

## 5. Zusammenspiel mit Smart Routing

- Smart Routing liefert die Stufe (SIMPLE/MODERATE/COMPLEX) und ein Wunschmodell.
- Ist das Wunschmodell verfügbar, bleibt es dabei. Sonst erster verfügbarer Eintrag der Kette dieser Stufe.
- Ohne Smart Routing (`cost_control_mode_override != "on"`) greift nur der reaktive Teil: Kette, die das aktuelle Modell enthält.
- `subagent_routing_override: "on"` nutzt dieselbe Registry; Spawns landen nie auf einem gesperrten Modell.

## 6. Tests

- Unit `AvailabilityRegistry`: Zustandsübergänge, Retry-After, Half-open-Probe, Ablauf.
- Unit `next_model`: Kettenauswahl, Familien-Sperre, Schleifenschutz, leere Kette.
- Unit Klassifikation: Fehlertexte aus `launch_failure.py`-Tests wiederverwenden, erwartetes `report_failure`.
- Integration: Fake-Provider liefert 429 → Turn wird auf dem zweiten Kettenmodell wiederholt, `routing_decision` mit `source: fallback`.
- Integration: Budget-Policy über Cap → Umschaltung statt DENY, wenn Kette ein günstigeres Modell hat.
- Regression: `fallback.enabled: false` und Fehler in der Registry → Verhalten byte-gleich zu heute.
- E2E gegen lokalen Mock-Server (OpenAI-kompatibel) mit steuerbarem 429/402.

## 7. Umsetzung in Schritten

1. Registry + Signalquellen (nur beobachten, Anzeige in `omni usage`/UI).
2. Präventives Filtern in `route_turn` und `resolve_subagent_route`.
3. Reaktives Umschalten mit Replay in derselben Harness-Familie.
4. Cross-Harness für Subagents, danach optional für Auto-Harness-Sessions.
5. Provider-Budgets und optionale Guthaben-Probes.
