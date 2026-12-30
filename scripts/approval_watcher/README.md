# Approval watcher

A small local receiver for the [manager webhook](../../docs/manager-webhook.md).
It listens for `session.awaiting_decision`, checks the signature, and runs a
fail-closed allow-list on the card. It approves a card only when the command
is harmless and local. Every other card is reported to the owner and left
open for a human.

> **Do not point the live server at this receiver.** The server on
> `127.0.0.1:6767` (`~/.omnigent/config.yaml`) keeps `manager_webhook`
> disabled until Jens enables it. Enabling it there would start delivering
> live elicitations. Test against a throwaway Omnigent server that uses a
> temporary config and data dir (see [Try it](#try-it-on-a-throwaway-server)).

## What it does

1. Verifies `X-Omnigent-Signature` with
   `omnigent.server.manager_webhook_signing.verify`. It accepts
   `OMNIGENT_MANAGER_WEBHOOK_SECRET` and, during a rotation,
   `OMNIGENT_MANAGER_WEBHOOK_SECRET_PREVIOUS`. A bad or stale signature gets
   `401`, and nothing is resolved.
2. Replies `204` to every other event type without acting.
3. Dedupes on `event_id`, so a retried delivery is not acted on twice. A
   duplicate that arrives while the first is still handled gets `503`.
4. Runs `policy.evaluate_card` on `data`.
   - **approved**: POSTs `{"action":"accept","content":{...}}` to
     `data.resolve.path` on `OMNIGENT_APPROVAL_WATCHER_SERVER_URL`. The path
     must be this card's `/v1/sessions/<id>/elicitations/<id>/resolve`
     route. `data.resolve.url` is ignored.
   - **reported**: no resolve call. It writes one stdout line and one audit
     line. It never posts into a chat session.
5. Appends one JSONL line per decision: `event_id`, `time` (ISO UTC),
   `epoch`, `occurred_at`, `session_id`, `target_session_id`,
   `elicitation_id`, `policy_name`, `decision`, `command` (redacted),
   `reason` (redacted). `epoch - occurred_at` is the delivery-to-decision lag.
   Count `approved` and `reported` lines over a night to measure
   auto-approval coverage.
   - An extra `approving` line is written before each resolve call. If it
     cannot be written, nothing is approved and the reply is `500`, so the
     server retries. An `approving` line without a later line for the same
     `event_id` means the outcome could not be logged.

## Allow-list

All rules are in `policy.py`. Tests can call `evaluate_command` and
`evaluate_card` directly, without HTTP. This is an allow-list: a program
that is not named below is reported. The watcher approves only when the
card has a command it can read and every segment of it
(`&&`, `||`, `;`, `|`, `&`, newlines) passes.

Each program that passes, with wrappers and `uv run` removed, must also pass
the server's own approval policy (`omnigent/policies/approval_policy.py`,
packaged defaults, with the workspace roots and `/tmp` as roots). Only its "unknown command" and
"unknown git subcommand" verdicts, and its network and protected-port
verdicts for `curl`, are left to the rules below.

- **Readable command.** Today that is a Codex command-approval card
  (`Codex wants to run **<command>**`), or an explicit `command` field. A
  Claude-native `wants to call **Bash**` card does not include the command
  in the webhook payload, so it is reported. Forms with schema fields,
  plan approvals, and unknown cards are also reported.
- **Card cwd.** Both `data.cwd` and `data.request.cwd` are checked; a JSON
  `null` counts as absent.
  - Each present value must be an absolute, non-empty path under a
    workspace root or `/tmp`. Otherwise the card is reported, including
    `""`, `web`, and `.`.
  - Relative values are never resolved against the watcher's own
    directory.
  - If either cwd is outside the workspace roots (`/tmp` included), project
    tools are reported.
- **Shell wrapper.** `<shell> -<flags> '<script>'` (sh, bash, zsh, dash,
  ksh) is unwrapped when the flags contain `c` and use only `l c e x u`.
  The script is then checked with the same rules. Codex's real form,
  `/bin/zsh -lc 'ls /tmp'`, therefore approves, and
  `/bin/zsh -lc 'git push'` is reported. A shell run without `-c`, or
  with extra arguments after the script, is reported.
- **Program paths.** A program given by path must live in `/bin`,
  `/usr/bin`, `/usr/local/bin`, `/opt/homebrew/bin`, `/sbin`, or
  `/usr/sbin`, and is then judged by its name. `./tool`, `/tmp/zsh`, or a
  path with `..` is reported.
- **Allowed programs.**
  - Basic tools: `echo`, `pwd`, `test`, `[`, `true`, `false`, `basename`,
    `dirname`, `realpath`.
  - Read-only tools: `ls`, `cat`, `head`, `tail`, `wc`, `diff`, `grep`,
    `egrep`, `fgrep`, `rg`, and `find`. Each has a fixed list of options in
    `policy.py`; any other option is reported. Notably reported:
    - Recursive `grep` and `diff`, and `rg --hidden`/`-u`/`-L`, because they
      would read `.env` or follow links. Plain `rg` skips hidden files.
    - `rg -g` and `-t`, unless they name plain source files, such as
      `-g '*.py'` or `-t py`. YAML and TOML globs are reported.
    - `diff` with a directory, because it compares every file they share.
    - Pattern files (`-f`), and `find` actions such as `-exec` and `-delete`.
  - `cd` with exactly one local directory. A bare `cd`, `cd -`, or `cd +1`
    is reported, because it jumps to another directory and later relative
    paths would no longer be local. A target with `..` is reported too: the
    shell and `realpath` disagree on it when it crosses a symlink.
  - `curl`, only for `GET`/`HEAD` to loopback URLs, with these options:
    `-s -S -f -i -I -v -4 -6` and their long forms, `--fail-with-body`,
    `-m`/`--max-time`, `--connect-timeout`, `-X GET|HEAD`, `-w` (no `@file`
    or `%output`), and `-o` to `/dev/null` or `/tmp`. Redirects (`-L`),
    proxies, request data, and config files are reported. `wget` is always
    reported, because it writes files and follows redirects by default.
  - Project tools:
    - `pytest` and `uv run <allowed command>`.
    - `ruff check` and `ruff format --check`/`--diff`, without options that
      write files, such as `--fix` and `--output-file`. An `@argfile` is
      reported, because it can hide such options.
    - `just` with only `-l`, `--list`, or `--summary`. Every recipe is
      reported.
    - `npm`/`pnpm` with `test`, `ls`, `list`, `why`, or `run` followed by
      `test`, `lint`, `typecheck`, `type-check`, `check`, or `format:check`.
  - Project-directory options must stay inside a workspace root; `/tmp`
    does not count here.
    - The options are `npm --prefix`/`-C`, `pnpm -C`/`--dir`/`--prefix`,
      `uv --project`/`--directory`, and `git -C`/`--git-dir=`/
      `--work-tree=`, in both the `--opt value` and `--opt=value` forms.
    - Relative values are not assumed to be local.
      - They are joined to the current directory and resolved with
        `realpath`. The current directory is the card `cwd`, otherwise every
        workspace root. Each `cd` adds a candidate, and all must pass.
      - So a workspace symlink such as `evil -> /tmp/evil` counts as
        outside (`git -C evil`, `npm --prefix evil`).
      - With no workspace roots configured, a relative project directory is
        reported.
    - `uv --package` must be a plain package name.
    - `pnpm --filter`/`-F` must not be an absolute path or contain `..`.
    - npm and pnpm have separate option lists. npm ignores an option it does
      not know and runs the next word, so `npm --filter install test` would
      install packages. It is reported.
    - npm and pnpm read options on both sides of the subcommand, so
      `npm test --prefix /tmp/x` is checked too, up to a literal `--`.
      What follows `--` goes to the script. Only workspace paths are
      allowed there, because options such as `--fix` could write files.
      Words before `--` must be workspace paths or package names. Any
      other npm/pnpm option is reported, `--script-shell` included.
    - The inner command of `uv --directory` and the script of `npm --prefix`
      are checked from that directory as well.
    - `git -C` is reported together with a second directory option.
  - Project tools run project code or config from the current directory:
    `npm`, `pnpm`, `uv`, `just`, `pytest`, `ruff`, and `git` (a foreign
    repo's `.git/config` can run programs).
    - They are reported once the directory is outside the workspace roots,
      and here `/tmp` counts as outside.
    - That covers a card `cwd` such as `/tmp/x`, an earlier
      `cd /tmp/x && …`, a `cd` through a symlink that leaves the workspace,
      and a `cd` inside a nested `sh -c` script. A later `cd` back does not
      undo it, since it may sit behind `||` and never run.
    - `ls` or `cat` in `/tmp` stays approved.
  - pytest:
    - Test paths, `-c`/`--config-file`, `--rootdir`, and `--confcutdir`
      must be inside a workspace root.
    - `-p <plugin>` is reported, but `-p no:<plugin>` is allowed.
    - `-o`/`--override-ini` is reported for `pythonpath`, `testpaths`,
      `rootdir`, `confcutdir`, `addopts`, `required_plugins`, `cache_dir`,
      and `log_file`.
    - Any `@argfile` argument or option value is reported, including a
      workspace-relative one such as `@args.txt`. pytest expands it into
      more arguments, and the watcher cannot read the file.
    - Short flags may only be `q v x s l h`; value options such as `-k`,
      `-m`, `-r`, `-n`, and `-W` work in both the separate and attached
      forms. Any other short option is reported.
    - `--basetemp` is always reported, because pytest deletes that
      directory before the run (`--basetemp=.` would wipe the worktree).
    - `--junitxml`/`--junit-xml`/`--log-file` may write only to `/tmp` or
      `/dev/null`.
    - Long options must be known. Common flags such as `--lf`, `--ff`,
      `--sw`, `--co`, `--tb=`, `--maxfail=`, and `--no-header` are allowed.
      Others, such as `--cov-report` or `--debug`, are reported.
  - Git: read-only inspection only. Allowed: `status`, `diff`, `log`,
    `show`, `rev-parse`, `rev-list`, `ls-files`, `ls-tree`, `blame`, `grep`,
    `describe`, `shortlog`, and `merge-base`, each with a fixed list of
    options. Long options take a value only as `--name=value`.
    - Every git write is reported, for example `add`, `commit`, `checkout`,
      `switch`, `stash`, `tag`, `branch`, `worktree`, `apply`,
      `cherry-pick`, `revert`, `mv`, `init`, `push`, `merge`, `rebase`,
      `reset`, and `clean`.
    - Global options are limited to `--no-pager`, `-P`, and the
      workspace-only `-C`, `--git-dir=`, and `--work-tree=`.
    - `git diff` with an absolute path is reported. So is `git diff` of two
      paths when the directory is not inside a repository, or together with
      `--git-dir=` or `--work-tree=`. In these cases git may compare plain
      files, untracked ones included.
    - Pathspecs with a glob, a backslash, or `:(magic)` are reported, because
      git expands them itself and they could name a secret file.
- **Wrappers.** `env`, `nohup`, `timeout`, and `nice` are unwrapped, and
  the inner command is checked.
  - An unknown wrapper option is reported.
  - `env` with no command is reported, and so is an env assignment other
    than `CI`, `TERM`, `NO_COLOR`, `FORCE_COLOR`, `COLUMNS`, `LINES`,
    `LANG`, `LC_*`, or `TZ`. Before a program without `env`, the value must
    not contain a slash, because a quoted `"CI=x/run.sh"` is a program path.
- **Always reported.** These are examples, not a full list, since
  anything not named above is reported:
  - `xargs`, always: it adds arguments from stdin that cannot be checked.
  - `gh`, interpreters (`python`, `node`, `perl`, and the others,
    including any `-c`/`-e`/`-p` cluster such as `-Ic` or `-pe`), `awk`,
    `sed`, editors, `tar`, `cp`, `mv`, `rm`, `sudo`, `ssh`, `ping`,
    `openssl`, `printenv`, `docker`, and package installs.
  - `$(...)`, backticks, and `<(...)`.
  - Comments (`#`), here-documents, and line continuations.
  - Any `*`, `?`, `[`, brace, or parenthesis outside quotes, so subshells and
    globs such as `src/*.py` too. A glob could match a secret file, a link,
    or a file named like an option, and zsh can run code from a trailing
    `(...)`. The test program `[ … ]` is the exception. zsh number ranges
    such as `<1-9>` are reported as globs.
  - Any shell expansion, inside URLs and quotes too: `${VAR}`, `$NAME`,
    `$1`, `$?`, and `$'...'`. A `$` is allowed only before whitespace,
    `|`, `)`, or the end of the command, so `grep 'x$' f` is reported too.
  - `DROP`/`TRUNCATE TABLE`/`DELETE FROM`.
- **Arguments.** Every argument is checked.
  - Secret-looking words or paths are reported: `.ssh`, `id_rsa`, `.env` and
    names such as `.env-prod`, `credentials`, `.netrc`, `.pgpass`, `.aws`,
    `.codex`, `.config/gh`, `auth.json`, `.omnigent/`, `secret`/`token`/
    `password`, key files, and credential-shaped values. Other names pass.
  - Absolute paths must be under `OMNIGENT_APPROVAL_WATCHER_WORKSPACES` or
    `/tmp`. Relative paths must not escape with `..` or through a symlink,
    and paths containing `$VAR` are reported. A path with `..` must stay
    inside whether links are followed before or after `..` is removed.
  - URLs and `user@host:` targets must be loopback.
  - An input file (`< file`) is checked like an argument of `cat`. It is
    never taken for the program: `< /bin/echo whoami` runs `whoami`.
  - Output redirection (`>`, `>>`, `&>`) may target only `/dev/null`,
    `/dev/std*`, `/tmp`, or another fd. `echo x > README.md` is reported.

When the rules are unsure, they report. Unknown programs, unknown options,
and shell forms they cannot parse are all reported.

## Known limits

Settle these before enabling the watcher on a live server. The webhook payload
carries only the card message, not the full Codex request:

- **No `cwd`.** The server does not send the directory a command runs in. The
  cwd checks above apply only when a card has one. Without it, relative paths
  and project tools such as `npm test` are trusted as if the agent were inside
  a workspace root.
- **No extra grants.** Codex can attach `additionalPermissions`,
  `networkApprovalContext`, or `environmentId` to a command. The watcher cannot
  see them, so it may approve a harmless-looking command that also grants more.
- **Argument lists arrive joined.** A Codex command sent as a list is joined
  with spaces, so its original quoting is lost.

These hold even with a complete payload:

- **Project code runs as it is.** `pytest`, `npm test`, and similar run
  whatever the agent wrote in the workspace.
- **Broad reads can show secrets.** `git show`, `git diff`, `git log -p`, and
  `git grep` print tracked files, and `rg` reads every file that is neither
  hidden nor ignored. With `-g` or `-t` it also reads hidden and ignored
  source files. A secret stored in such a file can be printed although
  the command does not name it.
- **No second gate on the server.** Its approval policy does not check Codex
  command cards, so the watcher is the only guard for them.

## Environment

| Variable | Required | Meaning |
| --- | --- | --- |
| `OMNIGENT_MANAGER_WEBHOOK_SECRET` | yes | Same signing key the server exports. Never put it in YAML. |
| `OMNIGENT_MANAGER_WEBHOOK_SECRET_PREVIOUS` | no | Accepted during key rotation. |
| `OMNIGENT_APPROVAL_WATCHER_SERVER_URL` | yes | Origin of the Omnigent server that receives the resolve POST, e.g. `http://127.0.0.1:7878`. Must be loopback. |
| `OMNIGENT_APPROVAL_WATCHER_ALLOW_REMOTE_SERVER` | no | `1` allows a non-loopback server origin. Off by default. |
| `OMNIGENT_APPROVAL_WATCHER_TOKEN` | one of | Sent as `Authorization: Bearer <token>` on the resolve POST. |
| `OMNIGENT_APPROVAL_WATCHER_COOKIE` | one of | Sent as `Cookie:` when no token is set. |
| `OMNIGENT_APPROVAL_WATCHER_WORKSPACES` | no | Absolute workspace roots, `:`-separated. Relative entries are ignored. |
| `OMNIGENT_APPROVAL_WATCHER_AUDIT` | no | JSONL path. Default `~/.local/state/omnigent-approval-watcher/audit.jsonl`. A path under `/tmp` is refused, because approved commands may write there. |
| `OMNIGENT_APPROVAL_WATCHER_PORT` | no | Listen port on `127.0.0.1`. Default `8787`. |

If the resolve POST fails (401, transport error, or redirect), the card is
recorded as `reported` with the HTTP status in `reason`.

## Server config snippet

Use this for the throwaway server only. Do not apply it to the live `:6767`
server until Jens enables the feature.

```yaml
manager_webhook:
  enabled: true
  endpoint: http://127.0.0.1:8787/
  allow_insecure_localhost: true
  # Same origin the host already serves. The live config sets none today,
  # so the web link falls back to OMNIGENT_PUBLIC_BASE_URL, if set.
  public_base_url: http://127.0.0.1:7878
  events:
    - session.awaiting_decision
```

## Try it on a throwaway server

```bash
cd <repo or worktree>
export OMNIGENT_MANAGER_WEBHOOK_SECRET="$(openssl rand -hex 32)"
SANDBOX="$(mktemp -d)"
# Point a throwaway server at "$SANDBOX" (config + data dir, port 7878) and
# put the snippet above in its config. Export the same secret for it.

OMNIGENT_APPROVAL_WATCHER_SERVER_URL=http://127.0.0.1:7878 \
OMNIGENT_APPROVAL_WATCHER_TOKEN="<token for the throwaway server>" \
OMNIGENT_APPROVAL_WATCHER_WORKSPACES="$PWD" \
OMNIGENT_APPROVAL_WATCHER_AUDIT="$HOME/approval-watcher-test.jsonl" \
  python -m scripts.approval_watcher
```

Then run `omnigent manager-webhook test` against the throwaway server. It
should get `204`, because the test event is not `session.awaiting_decision`.
Next, start a Codex session there that asks to run `ls /tmp`; that card
should be approved. Then ask it to run `git push`; that card should be
reported and stay open in the web UI. Read the results with
`tail "$HOME/approval-watcher-test.jsonl"`.
