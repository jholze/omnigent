# experiments

Die Prototypen hier sind eigenständig und gehören nicht zum Produkt-Build.

| Pfad | Herkunft | Inhalt |
|------|----------|--------|
| `session_bot/` | `bots/` | Session-Bot-Prototyp (Datensatz, Tore, CLI), Spezifikation in `SPEC.md`, Test `test_session_bot.py` |

Vom Repository-Root aus zeigt `python3 -m experiments.session_bot --help` die
Befehle. `python3 -m unittest experiments.session_bot.test_session_bot` führt
die Tests aus.

Aus demselben Ordner stammen außerdem:

- `agents/lead/` enthält das Lead-Team und die Worker-Konfigurationen. Der Lead startet registrierte Worker mit `sys_session_create`. Die Worker pinnen ihre Modelle absichtlich, deshalb ist `agents/lead/` vom Lint `no-hardcoded-models` ausgenommen.
- `.grok/scripts/invoke-github.sh`: lokaler Qwen/Ollama-Aufruf für GitHub-Routinearbeit, von `agents/lead` referenziert.
- `docs/omnigent-agents.md`, `docs/omnigent-testing.md`.

Nicht übernommen: `.cursor/hooks.json` (automatisch erzeugter, sitzungsspezifischer Usage-Hook) und `.cursor/mcp.json`. Der Odoo-Teil des alten Ordners liegt im Repo `jholze/odoo-dev`.
