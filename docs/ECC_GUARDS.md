# ECC-Inspired Guard Policies

Two opt-in safety policies that guard against agents bypassing git hooks or
weakening lint/formatter configuration. Both are implemented as new built-in
rule IDs in the approval policy classifier — no new mechanism is required.

> **ECC attribution.** The behaviour of these policies was inspired by
> [ECC](https://github.com/affaan-m/ECC) v2.2.3 (commit 4adeee67), MIT licence,
> Copyright (c) 2026 Affaan Mustafa. Specifically `scripts/hooks/block-no-verify.js`
> (hook bypass detection) and `scripts/hooks/config-protection.js` (config file
> protection). All code is a fresh Python re-implementation; nothing is copied
> from ECC.

---

## Policy 1 — Git hook bypass guard (`r3.git_hook_bypass`)

### What it does

Classifies the following shell commands as **R3 → deny** so they can never run
unattended:

| Pattern | Example |
|---|---|
| `--no-verify` on a hook-aware subcommand | `git commit --no-verify -m msg` |
| `-n` on `commit` only (`git push -n` is `--dry-run`, not affected) | `git commit -n -m msg` |
| `git -c core.hooksPath=…` global option | `git -c core.hooksPath=/dev/null commit` |
| `git config [--global/--local/--system] core.hooksPath` | `git config core.hooksPath /evil` |
| `git config --unset core.hooksPath` | (removes hooks protection) |
| `GIT_CONFIG_KEY_N=core.hooksPath` environment variable | `GIT_CONFIG_KEY_0=core.hooksPath … git commit` |

Covered subcommands for `--no-verify`: **commit**, **push**, **merge**,
**rebase**, **cherry-pick**, **am**.

**Compound commands** are handled: `git add . && git commit --no-verify -m msg`
takes the class of its riskiest segment (R3).

### Default outcome

**Deny** (R3 in the default policy). The gate is active from the moment the
server starts; no project override can loosen it because project overrides
cannot change R3.

This aligns with the repository's own CLAUDE.md rule: "Never pass
`--no-verify`. A hook failure is a finding to fix, not a gate to skip."

### Limitations

- Abbreviated `--no-verify` prefixes (`--no-veri`) that git accepts are **not**
  detected. The full flag `--no-verify` must appear in the command text.
- `GIT_CONFIG_*` overrides are only detected when at least one token in the
  segment matches `GIT_CONFIG_KEY_N=core.hooksPath`. An obfuscated form such
  as `eval "GIT_CONFIG_KEY_0=core.hooksPath git commit"` is not detected
  (the `eval` path is already R2 or R3 as an unresolved invocation).
- `git config --remove-section core` is **not** blocked; it removes the entire
  `[core]` section and is too coarse to attribute reliably to hook bypass.

---

## Policy 2 — Lint/formatter config protection (`r2.lint_config_write`)

### What it does

Classifies writes to lint, formatter, and type-checker configuration files as
**R2 → escalate** so they pause for human review before going through.

#### Protected file tool calls (Write, Edit, MultiEdit, NotebookEdit)

Any write to a path whose basename matches the [protected list](#protected-files)
produces `r2.lint_config_write`.

For **`pyproject.toml`**: only flagged when the edited text (`content`,
`old_string`, or `new_string`) contains a lint tool section header such as
`[tool.ruff]`, `[tool.black]`, `[tool.isort]`, `[tool.mypy]`, `[tool.flake8]`,
or `[tool.pylint.*]`.

#### Protected shell writes

| Shell operation | Detection |
|---|---|
| Redirect (`echo '{}' > .eslintrc.json`) | Redirect target is a protected filename |
| `sed -i` targeting a protected file | File arguments are matched |
| `cp` / `mv` to a protected file | Destination argument is matched |
| `tee` to a protected file | File arguments are matched |

### Default outcome

**Escalate** (R2 in the default policy): the tool call pauses for human review
rather than being automatically denied. This lets a human approve legitimate
config changes (adding a new rule, bootstrapping a config file, etc.) while
still giving oversight.

### How to opt into automatic denial

Add a `rules` block to your project's `.omnigent/approval-policy.yaml`:

```yaml
# .omnigent/approval-policy.yaml
version: 1
rules:
  - id: deny-lint-config-edits
    tool: [Edit, Write, MultiEdit, NotebookEdit]
    match:
      path: "**/.eslintrc*"
    action: deny
  - id: deny-lint-config-edits-prettier
    tool: [Edit, Write, MultiEdit, NotebookEdit]
    match:
      path: "**/.prettierrc*"
    action: deny
  # Add more rules for each config type you want to block outright.
  # The rule `match.path` is a glob matched against the resolved file path.
```

Or, to deny all R2 calls (broader — escalate nothing):

```yaml
version: 1
classes:
  R2: deny
```

### Protected files

Exact basenames (case-insensitive):

**ESLint:** `.eslintrc`, `.eslintrc.{js,cjs,mjs,json,yml,yaml}`,
`eslint.config.{js,mjs,cjs,ts,mts,cts}`, `.eslintignore`

**Prettier:** `.prettierrc`, `.prettierrc.{js,cjs,mjs,json,json5,yml,yaml,toml,ts,mts,cts}`,
`prettier.config.{js,cjs,mjs,ts,mts,cts}`, `.prettierignore`

**Biome:** `biome.json`, `biome.jsonc`, `.biome.json`, `.biome.jsonc`

**Ruff:** `ruff.toml`, `.ruff.toml`

**Other Python:** `.flake8`, `mypy.ini`, `.mypy.ini`, `setup.cfg`

**Editor:** `.editorconfig`

**Stylelint:** `.stylelintrc`, `.stylelintrc.{json,yml,yaml,js,cjs,mjs}`,
`stylelint.config.{js,cjs,mjs,ts,mts,cts}`, `.stylelintignore`

**Pre-commit:** `.pre-commit-config.yaml`, `.pre-commit-hooks.yaml`

Extended-name patterns also apply (e.g. `eslint.config.base.mjs`,
`.prettierrc.shared.yml` — common in monorepos).

**Not protected:** `vite.config.ts`, `jest.config.js`, `playwright.config.ts`,
`tsconfig.json`, `babel.config.js`, `rollup.config.js`, `package.json`,
`setup.py`. These are build / test tooling configs where edits are ordinary
work. `tsconfig.json` strictness settings are intentionally out of scope.

### Limitations for `pyproject.toml`

Content inspection only catches edits where the **edited text** (the
`old_string` or `new_string` for `Edit`/`MultiEdit`, or the full `content` for
`Write`) contains a lint section header (`[tool.ruff]`, etc.).

An edit that changes only a value *inside* a lint section — for example
`line-length = 88` → `line-length = 120` — without including the `[tool.black]`
header in the diff will **not** be flagged. This is a known limitation; the
alternative (blocking all `pyproject.toml` writes) would be too broad. Shell
writes to `pyproject.toml` (redirects, `sed -i`, etc.) are also not inspected.

---

## Approval gate scope

The Omnigent approval gate (`omnigent/server/approval_gate.py`, function
`is_permission_card`) only acts on tool calls that arrive as a **harness
permission card**: an elicitation with `phase: pre_tool_use` and a
`policy_name` ending in `_native_permission`. The gate calls `decide()` on
those cards before they are shown to the user.

**What this means for the ECC guard policies:**

- `r3.git_hook_bypass` and `r2.lint_config_write` only take effect for
  **claude-native sessions running in default or acceptEdits permission mode**,
  where Claude Code raises a permission card for every file/shell tool call and
  the gate intercepts it.
- In **Claude Code auto mode**, Claude's own built-in classifier decides each
  call directly. No harness permission card is raised, so `is_permission_card`
  returns `False` and the gate is never entered. No `approval_audit` row is
  written.

This was confirmed by live testing on 2026-12-14:

| Mode | `git commit --no-verify` | Edit `.pre-commit-config.yaml` |
|---|---|---|
| auto | Denied by Claude's classifier; no `approval_audit` row | Allowed; no `approval_audit` row |
| default | `r3.git_hook_bypass` deny; `approval_audit` row written | `r2.lint_config_write` escalated\_owner; row written |

**APPROVAL_POLICY.md** already documents this constraint: "It decides only cards
with `phase: pre_tool_use` and a `*_native_permission` policy name."

---

## Merge effects / server restart

Both policies are part of the built-in classifier that runs server-side.
They take effect when the updated server code is deployed — no restart-only
configuration change is needed beyond updating the binary.

No new feature flag is introduced; the classification rules are always
evaluated. **Existing claude-native sessions in default or acceptEdits
permission mode** will begin to see R3 decisions for `--no-verify` commands
and R2 decisions for lint config writes after the deploy. Sessions running in
auto mode are not affected — Claude's own classifier continues to decide those
calls without involving the gate (see [Approval gate scope](#approval-gate-scope)).

The former rule ID `r2.git_skip_hooks` no longer fires; it is fully superseded
by `r3.git_hook_bypass`. Any project-policy rule or log query that referenced
`r2.git_skip_hooks` should be updated to `r3.git_hook_bypass`.
