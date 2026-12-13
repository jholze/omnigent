# Astra-Cross-Check

- Angefragtes Modell: `gpt-6.3-astra`
- Modell laut Response: `gpt-6.3-astra`
- Status: `completed`
- Reasoning-Effort: high
- Tokens: input 8830, output 1953 (davon reasoning 52), total 10783

---

## Kurzurteil

Der Audit ist plausibel, aber **„echter Fallback erfordert eine Code-Änderung“ ist noch nicht hinreichend belegt**. Das Konzept hat zudem mehrere kritische Lücken bei Replay, Provider-Wechsel, Budgetdurchsetzung und Review-Garantien.

Grundlage: Cross-Check der beiden Dokumente, keine unabhängige Prüfung des installierten Quellcodes.

## 1. Fehlende Prüfung der Omnigent-Bordmittel

| Prüfpunkt | Konkret nachprüfen |
|---|---|
| **Hooks** | Vollständige Hook-Liste je Harness: Turn-Fehler, Stop, Session-Ende, Tool-Fehler. Können Hooks blockieren, Overrides ändern oder neue Turns auslösen? |
| **Policy-Phasen** | Alle Phasen und zulässigen Entscheidungen untersuchen. Gibt es neben ASK/DENY auch Mutation, Redirect, Retry oder nachgelagerte Fehlerbehandlung? |
| **Custom Policy Modules** | `equent_session_guard` unbedingt lesen. Erweiterungsmöglichkeiten für Routing, Zustandsverwaltung und Review-Zwang prüfen. |
| **Automations** | Fehlerereignisse, Trigger, Bedingungen, verzögerte Wiederaufnahme und Session-Steuerung prüfen. |
| **Harness-Retry** | Native CLI-, SDK-, Executor- und Omnigent-Retries getrennt untersuchen. `runtime/llm_retry.py` allein reicht nicht. |
| **Scripted Sessions** | Prüfen, ob Modellwechsel, Fehlerverzweigung, Wiederaufnahme und alternative Sessions orchestrierbar sind. |
| **Workflows** | Step-Retry, Failure-Branches, alternative Agents, Checkpoints und Resume prüfen. Besonders relevant für unbeaufsichtigte Aufgaben. |
| **Session-API** | Provider-Wechsel, Fork/Clone, Resume, Retry-last-turn, Abbruch und Ereignisstream untersuchen. |
| **Agent-/Spec-Konfiguration** | Agent-spezifische Policies, Hooks, Retry-Defaults, Modellbindungen und Vererbung prüfen. |
| **Provider-/Gateway-Ebene** | OpenAI-kompatiblen Proxy als Alternative zum Core-Patch bewerten. `routes:select` ist nicht die einzige mögliche externe Integrationsstelle. |

**Wichtig:** Das sind offene Prüfaufträge, keine bestätigten Fähigkeiten dieses Builds.

## 2. Kritische Konzeptfehler (P0)

| Problem | Konkrete Korrektur |
|---|---|
| **Replay ist nicht automatisch sicher.** | `schedule_replay` für vor Ausführung blockierte Prompts ist kein Nachweis für sichere Wiederholung fehlgeschlagener Turns. Nach Tool-Aufrufen drohen doppelte Commits, Nachrichten oder Änderungen. Automatisches Replay zunächst nur vor Seiteneffekten; sonst Checkpoint oder ASK. |
| **Modellwechsel ≠ Provider-Wechsel.** | `model_override` allein genügt nicht. Provider, Connection, Auth, Endpunkt, Wire-Protokoll und Harness gemeinsam auflösen und tatsächlich neu binden. |
| **Budget-DENY wird unterlaufen.** | Harte Session-/Nutzerbudgets niemals durch Fallback umgehen. Nur ausdrücklich konfigurierte Downgrade-Gates dürfen Alternativen erlauben. Jede Alternative erneut durch alle Policies schicken. |
| **Review-Garantie widerspricht Fail-open.** | Review ausschließlich Opus, auch bei Router-Ausfall, Timeout, fehlendem Label, leerer Kette und Registry-Fehler. Kein Rückfall auf geerbtes Modell. |
| **Ollama-Ausschluss nicht garantiert.** | Fehlende Ketteneinträge reichen nicht: Default-, Fail-open-, Spawn- und Unrouted-Pfade können weiterhin Ollama wählen. Explizite Ausschlussregel erforderlich. |
| **Cross-Harness widersprüchlich.** | §2 erlaubt Wechsel nur bei Start/Spawn, §3.4 auch nach Turn-Fehlern. Bestehende Sessions zunächst ausschließen; später expliziten Handoff mit Kontextübernahme implementieren. |
| **Falscher Breaker-Scope.** | Nicht nur `(provider, model)`: zusätzlich Account, Connection, Projekt, gemeinsamer Quota-Pool und ggf. Tenant berücksichtigen. Nutzerbudget darf keinen globalen Modell-Breaker öffnen. |
| **Kettenzuordnung mehrdeutig.** | Terra, Opus und Qwen stehen in mehreren Ketten. Ketten-ID und Zweck ausdrücklich persistieren, niemals allein aus aktuellem Modell rekonstruieren. |

## 3. Weitere blinde Flecken (P1)

- **Judge-Annahme:** Prüfen, ob die Komplexitätsstufe überhaupt separat zurückgegeben und persistiert wird. `decision_id` allein belegt das nicht.
- **Routing-Reihenfolge:** Vorfilterung verändert die kostenbasierte Judge-Auswahl. Besser: Zweck → Komplexität → zulässige Kette → Verfügbarkeit → Auswahl.
- **Wunschmodell:** Auch ein verfügbares Judge-Modell muss Mitglied der erlaubten Kette sein.
- **429 differenzieren:** RPM, TPM, Parallelitätslimit, Abo-Fenster und erschöpftes Guthaben benötigen unterschiedliche Reaktionen.
- **Retry-Multiplikation:** Native Retries × SDK-Retries × Omnigent-Retries × Fallback begrenzen. Gemeinsames Zeit- und Versuchslimit.
- **Parallelität:** Half-open-Probe atomar reservieren; gleichzeitige Subagents und doppelte Fehlerereignisse berücksichtigen.
- **Kosten:** Fehlversuche, Judge-Kosten, Kontext-Neuübertragung und parallele Budgetreservierungen erfassen.
- **Datenschutz:** Cross-Provider-Wechsel kann Quellcode und Gesprächskontext an einen anderen Anbieter übertragen. Provider-Allowlist je Projekt/Agent.
- **Modellfähigkeit:** Tool Calling, Kontextfenster, strukturierte Ausgabe, Reasoning und Wire-Kompatibilität vor Auswahl prüfen.
- **Fallback-Ende:** WAIT, ASK, STOP und zeitgesteuertes Resume ausdrücklich definieren. „Unrouted“ ist kein sicherer Endzustand.
- **Persistenz:** Versuchszähler, gesperrte Kandidaten und ausstehende Wiederaufnahmen müssen Neustarts überleben.

## 4. Aussagen im Audit korrigieren

- „Keine Policies aktiviert“ → **nicht belegt**, solange `policy_modules`, Agent-Specs und effektive Serverkonfiguration ungeprüft sind.
- „Codex läuft über Ollama“ → **Default-Auflösung ergibt Ollama**; tatsächlichen Launch und Netzwerkziel verifizieren.
- „Modelle freigeschaltet“ → `/v1/models` bestätigt Sichtbarkeit, nicht erfolgreiche Inferenz oder Harness-Kompatibilität.
- „`fallback_models` für Judge“ → konkreten Builder und Aufrufpfad prüfen, insbesondere explizite `model`-Argumente.
- „Kein automatischer Fallback“ → **im bislang untersuchten Ausführungspfad nicht gefunden**.
- `expensive_models: ["opus", "fable", "astra"]` → Matching gegen vollständige IDs, Aliase und versionierte Namen testen.
- `qwen4-35b-a3b` → im Konzept neu eingeführt, im Audit nicht als verfügbar nachgewiesen.
- **Port 8000 vs. 6767:** effektive CLI-, UI- und API-Serverzuordnung klären.

## 5. Empfohlene Umsetzungsreihenfolge

1. **Bordmittel-Audit vervollständigen**, insbesondere Hooks, Policies, Automations und Workflows.
2. Machbarkeit eines **externen Supervisors über bestehende APIs** ohne Core-Patch testen.
3. Provider-Bindung, Review-Zwang und Ollama-Ausschluss verbindlich absichern.
4. Registry zunächst ausschließlich beobachtend betreiben.
5. Präventives Routing und sicheren Fallback vor dem ersten Tool-Aufruf implementieren.
6. Erst danach zustandsbehaftetes Resume und Cross-Harness-Handoff.

## 6. Offene Entscheidungsfragen an Jens

1. Ist Opus für Reviews eine **unverletzliche Vorgabe**, auch bei stundenlangem Ausfall?
2. Darf ein ausgeschöpftes Claude-Abo automatisch kostenpflichtige OpenAI-API-Aufrufe auslösen?
3. Sind `qwen` und `qwen-plan` getrennte Kontingente, und welcher Zugang hat Vorrang?
4. Soll Fallback auch bei ausdrücklich manuell gepinnten Modellen gelten?
5. Wie lange dürfen unbeaufsichtigte Aufgaben warten, bevor sie endgültig fehlschlagen?
6. Dürfen bestehende Sessions ihren vollständigen Kontext an einen anderen Provider übertragen?
7. Ist ein Omnigent-Fork akzeptabel oder haben updatefeste Erweiterungen über Bordmittel zwingend Vorrang?

**Fazit:** Noch keinen Core-Patch beauftragen. Zuerst die Erweiterungspunkte vollständig inventarisieren und einen minimalen Fehlerfall mit bestehenden APIs durchspielen. Der wichtigste technische Risikofaktor ist nicht die Modellwahl, sondern die sichere Wiederaufnahme bereits teilweise ausgeführter Arbeit.
