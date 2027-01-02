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

# Gateways accept placeholders such as ``local``, which are also ordinary words.
# Provider keys and generated gateway tokens are longer than this.
_MIN_SECRET_LENGTH = 16
# What precedes a credential: ``NAME=``, a credential key or header, or ``Bearer``.
_CREDENTIAL_POSITION = (
    r"(?:(?<![\w-])[A-Za-z_]\w*=[\"'\\]*"
    r"|(?i:key|token|secret|password|passwd|credentials?|authorization)[\"'\\]*\s*[:=]\s*[\"'\\]*"
    r"|(?i:bearer|basic)\s+)"
)


def _carries_api_credential(argument: str, value: str) -> bool:
    """Whether *argument* exposes *value*; a short one counts only where a credential stands."""
    if len(value) >= _MIN_SECRET_LENGTH:
        return value in argument
    return argument == value or bool(
        re.search(_CREDENTIAL_POSITION + re.escape(value) + r"(?![\w-]|[./]\w)", argument)
    )


@dataclass(frozen=True)
class ClaudeTokenLaunch:
    """A Claude command whose credentials travel in *payload*, not in argv."""

    command: str
    args: list[str]
    payload: dict[str, object] | None = field(repr=False)

    def wrap(
        self, inner_command: list[str], directory: Path, *, sandboxed: bool = False
    ) -> list[str]:
        """Prefix *inner_command* with the pane launcher that consumes the payload.

        :param inner_command: Final pane argv, sandbox launcher included.
        :param directory: Private directory the sandboxed pane cannot write.
        :param sandboxed: Apply wrapper operations after sandbox activation.
        :returns: *inner_command* unchanged when there is nothing to hand over.
        """
        if self.payload is None:
            return inner_command
        # ``mkstemp`` creates the file with mode 0600.
        descriptor, path = tempfile.mkstemp(prefix="claude-login-", dir=directory)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(self.payload, stream)
        launcher = str(Path(_claude_token_exec.__file__))
        mode = ["--sandboxed"] if sandboxed else []
        return [sys.executable, "-I", "-S", launcher, *mode, path, *inner_command]


def take_claude_token(
    command: str,
    args: list[str],
    env: MutableMapping[str, str],
    *,
    defer_expansion: bool = False,
) -> ClaudeTokenLaunch:
    """
    Remove the subscription token from *env* and plan its private delivery.

    An ``env`` wrapper keeps its meaning: one that drops the token still drops it,
    and one that assigns credentials has its assignments moved into the payload.
    Credentials other than the subscription token still reach Claude's environment.

    :param command: Terminal command, e.g. ``"claude"`` or ``"env"``.
    :param args: Its arguments, e.g. ``["-u", "ANTHROPIC_API_KEY", "claude"]``.
    :param env: Pane environment; the token is removed in place.
    :param defer_expansion: Re-evaluate split strings against the activated sandbox.
    :returns: The command to run and the payload for the pane launcher.
    :raises RuntimeError: If login handling is ambiguous or could expose a credential.
    """
    from omnigent.host.harness_startup import env_wrapper_launch

    assignments: list[tuple[str, str]] = []
    wrapper = env_wrapper_launch(command, args, env, assignments=assignments)
    token = env.pop(CLAUDE_OAUTH_TOKEN_ENV, None)
    credentials = [
        (name, value) for name, value in assignments if _is_claude_credential_env_name(name)
    ]
    logins = {value for name, value in credentials if name == CLAUDE_OAUTH_TOKEN_ENV and value}
    if token:
        logins.add(token)
    # The pane policy may drop the original name while retaining an alias.
    inherited = os.environ.get(CLAUDE_OAUTH_TOKEN_ENV)
    if inherited:
        logins.add(inherited)
    original_args = args
    original_token = token
    payload: dict[str, object] = {}
    if wrapper is not None:
        changes = wrapper.environment
        if not changes.inherit or CLAUDE_OAUTH_TOKEN_ENV in changes.unset:
            token = None
        if credentials or logins:
            variables = dict(changes.variables)
            token = variables.pop(CLAUDE_OAUTH_TOKEN_ENV, token)
            remaining = ["-C", wrapper.chdir] if wrapper.chdir is not None else []
            # Keep even safe split-string expansions off tmux and relay argv.
            args = [*remaining, "--", wrapper.command, *wrapper.args]
            payload["args"] = args
            payload["environment"] = {
                "inherit": changes.inherit,
                "unset": changes.unset,
                "variables": variables,
            }
            visible = [*variables, *variables.values()]
            if any(login in text for login in logins for text in visible):
                raise RuntimeError(
                    "The Claude env wrapper would expose the login in the environment."
                )
    elif Path(command).name == "env":
        if logins:
            raise RuntimeError(
                "Cannot safely apply an unsupported Claude env wrapper with a login."
            )
        assigned = {name for arg in args for name in _ASSIGNMENT.findall(arg)}
        assigned.update(name for name, _ in credentials)
        exposed = sorted(filter(_is_claude_credential_env_name, assigned))
        if exposed:
            raise RuntimeError(
                f"The Claude env wrapper sets {', '.join(exposed)} in a form that would expose "
                "it on the command line. Set it in the host environment instead."
            )
    api_values = {value for _, value in credentials if value}
    api_values.update(
        value
        for name, value in env.items()
        if value and name.startswith("ANTHROPIC_") and _is_claude_credential_env_name(name)
    )
    # The configured executable is literal. Only operands can acquire API
    # values through wrapper expansion.
    expands = wrapper is not None and any("${" in arg for arg in original_args)
    if any(login in word for login in logins for word in (command, *args)) or any(
        _carries_api_credential(word, value) for value in api_values for word in args
    ):
        raise RuntimeError("The Claude command would expose a credential in its arguments.")
    if any(login in value for login in logins for value in (*env, *env.values())):
        raise RuntimeError("The Claude environment would expose the login under another name.")
    if token:
        payload["token"] = token
    if defer_expansion and "args" in payload and expands:
        return ClaudeTokenLaunch(
            command, [], {"wrapper_args": original_args, "token": original_token}
        )
    return ClaudeTokenLaunch(command, [] if "args" in payload else args, payload or None)
