"""Keep Claude credentials out of a native terminal's command lines and token env."""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from collections.abc import MutableMapping
from dataclasses import dataclass, field
from pathlib import Path

from omnigent.inner import _claude_token_exec
from omnigent.inner.claude_model_access import _is_claude_credential_env_name
from omnigent.util.tmux_compat import CLAUDE_OAUTH_TOKEN_ENV

# A name given a non-empty value, also inside an ``env -S`` string.
_ASSIGNMENT = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=(?=.)", re.DOTALL)


@dataclass(frozen=True)
class ClaudeTokenLaunch:
    """A Claude command whose credentials travel in *payload*, not in argv."""

    command: str
    args: list[str]
    payload: dict[str, object] | None = field(repr=False)

    def wrap(self, inner_command: list[str], directory: Path) -> list[str]:
        """Prefix *inner_command* with the pane launcher that consumes the payload.

        :param inner_command: Final pane argv, sandbox launcher included.
        :param directory: Private directory the sandboxed pane cannot write.
        :returns: *inner_command* unchanged when there is nothing to hand over.
        """
        if self.payload is None:
            return inner_command
        # ``mkstemp`` creates the file with mode 0600.
        descriptor, path = tempfile.mkstemp(prefix="claude-login-", dir=directory)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(self.payload, stream)
        launcher = str(Path(_claude_token_exec.__file__))
        return [sys.executable, "-I", "-S", launcher, path, *inner_command]


def take_claude_token(
    command: str, args: list[str], env: MutableMapping[str, str]
) -> ClaudeTokenLaunch:
    """
    Remove the subscription token from *env* and plan its private delivery.

    An ``env`` wrapper keeps its meaning: one that drops the token still drops it,
    and one that assigns credentials has its assignments moved into the payload.
    Credentials other than the subscription token still reach Claude's environment.

    :param command: Terminal command, e.g. ``"claude"`` or ``"env"``.
    :param args: Its arguments, e.g. ``["-u", "ANTHROPIC_API_KEY", "claude"]``.
    :param env: Pane environment; the token is removed in place.
    :returns: The command to run and the payload for the pane launcher.
    :raises RuntimeError: If an unsupported ``env`` wrapper assigns a credential.
    """
    from omnigent.host.harness_startup import env_wrapper_launch

    wrapper = env_wrapper_launch(command, args, env)
    token = env.pop(CLAUDE_OAUTH_TOKEN_ENV, None)
    environment: dict[str, object] | None = None
    if wrapper is not None:
        changes = wrapper.environment
        if not changes.inherit or CLAUDE_OAUTH_TOKEN_ENV in changes.unset:
            token = None
        if any(_is_claude_credential_env_name(name) for name in changes.variables):
            variables = dict(changes.variables)
            token = variables.pop(CLAUDE_OAUTH_TOKEN_ENV, token)
            # PATH stays with a remaining ``env``: it picks which Claude runs, and
            # must not change how the sandbox launcher finds its own tools.
            search_path = variables.pop("PATH", None)
            environment = {
                "inherit": changes.inherit,
                "unset": [name for name in changes.unset if name != "PATH"],
                "variables": variables,
            }
            remaining = ["-C", wrapper.chdir] if wrapper.chdir is not None else []
            if search_path is not None:
                remaining += ["--", f"PATH={search_path}"]
            else:
                remaining += ["-u", "PATH", "--"] if "PATH" in changes.unset else ["--"]
            command, args = "env", [*remaining, wrapper.command, *wrapper.args]
    elif Path(command).name == "env":
        assigned = {name for arg in args for name in _ASSIGNMENT.findall(arg)}
        exposed = sorted(filter(_is_claude_credential_env_name, assigned))
        if exposed:
            raise RuntimeError(
                f"The Claude env wrapper sets {', '.join(exposed)} in a form that would expose "
                "it on the command line. Set it in the host environment instead."
            )
    payload: dict[str, object] = {}
    if token:
        payload["token"] = token
    if environment is not None:
        payload["environment"] = environment
    return ClaudeTokenLaunch(command, args, payload or None)
