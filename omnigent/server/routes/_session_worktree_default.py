"""Server-side worktree defaults for sessions started in a git workspace.

Every start path (REST, ``omnigent session create``, the MCP ``create_session``
tool, scheduled tasks, sub-agent spawns) ends in the JSON ``POST /v1/sessions``
create. Only the web composer chose a worktree before, so a session a bot or
script started in a repository's main checkout ran there with ``git_branch``
unset. With :attr:`Feature.SESSION_WORKTREE_DEFAULT` on, this module fills the
create's ``git`` options when the caller sent none, reusing the existing
``SessionGitOptions`` create and bind modes:

- A top-level session in a repository's main checkout gets a fresh worktree on
  a generated branch, as the composer's "Random worktree" choice does. One that
  already starts inside a linked worktree is bound to that worktree's branch.
- A child session that would run in its parent's checkout is bound to the
  parent's worktree and branch, so parent and child share one worktree.

An explicit ``git`` (including JSON ``null``), a project whose saved
``use_worktree`` is ``false``, a managed host, a non-git workspace or an
unreachable host all leave the create unchanged.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from typing import Any

from omnigent.server.schemas import SessionGitOptions

_logger = logging.getLogger(__name__)

# Surfaces whose composer offers its own worktree choice (AC-5): their creates
# are left exactly as the user picked them.
_COMPOSER_SURFACES = frozenset({"web", "desktop", "ios", "android", "mobile"})


def generated_worktree_branch() -> str:
    """Return a fresh branch name in the web composer's format (AC-1).

    :returns: e.g. ``"worktree-1a2b3c4d"``.
    """
    return f"worktree-{uuid.uuid4().hex[:8]}"


def _norm(path: str) -> str:
    stripped = path.rstrip("/")
    return stripped or "/"


def _within(path: str, root: str) -> bool:
    root = _norm(root)
    path = _norm(path)
    return path == root or path.startswith(root.rstrip("/") + "/")


def containing_worktree(worktrees: list[dict[str, Any]], workspace: str) -> dict[str, Any] | None:
    """Return the listed worktree whose directory holds *workspace*.

    The deepest match wins, so a linked worktree nested inside the main
    checkout (``<repo>/.worktrees/x``) is found instead of the main one.

    :param worktrees: ``host.list_worktrees`` entries (``path``, ``branch``,
        ``is_main``, ``detached``).
    :param workspace: Canonical session workspace on the host.
    :returns: The matching entry, or ``None``.
    """
    best: dict[str, Any] | None = None
    for entry in worktrees:
        path = entry.get("path")
        if not isinstance(path, str) or not path or not _within(workspace, path):
            continue
        if best is None or len(_norm(path)) > len(_norm(str(best["path"]))):
            best = entry
    return best


async def _list_worktrees(
    request: Any, host_id: str, repo_path: str
) -> list[dict[str, Any]] | None:
    """List the worktrees of the repository holding *repo_path*, or ``None``.

    Any failure (no registry, host offline, not a git repository) is a
    ``None``: the default is best effort and never fails a create.
    """
    from omnigent.server.routes._host_worktree import (
        WorktreeHostUnavailableError,
        WorktreeProxyError,
        list_worktrees_on_host,
    )

    host_registry = getattr(request.app.state, "host_registry", None)
    if host_registry is None:
        return None
    host_conn = host_registry.get(host_id)
    if host_conn is None:
        return None
    try:
        worktrees = await list_worktrees_on_host(
            host_registry=host_registry, host_conn=host_conn, repo_path=repo_path
        )
    except (WorktreeHostUnavailableError, WorktreeProxyError) as exc:
        _logger.info("No default worktree for %s: %s", repo_path, exc)
        return None
    return [entry for entry in worktrees if isinstance(entry, dict)]


def feature_enabled(request: Any) -> bool:
    """Whether the deployment turned the server-side worktree default on (AC-6)."""
    from omnigent.server.feature_flags import Feature

    flags = getattr(request.app.state, "feature_flags", None)
    return flags is not None and flags.enabled(Feature.SESSION_WORKTREE_DEFAULT)


def from_composer(headers: Mapping[str, str]) -> bool:
    """Whether the create came from a UI composer with its own worktree choice (AC-5)."""
    from omnigent.telemetry.surface import resolve_client_surface

    return resolve_client_surface(headers) in _COMPOSER_SURFACES


async def top_level_default_git(
    request: Any,
    *,
    host_id: str,
    workspace: str,
    base_branch: str | None = None,
) -> SessionGitOptions | None:
    """The ``git`` options a top-level create without any should use.

    AC-1: a main checkout gets a worktree on a generated branch. AC-2: a
    workspace already inside a linked worktree is bound to its branch.

    :param request: The create request (for the host registry).
    :param host_id: Host the session starts on.
    :param workspace: Canonical (validated) workspace on that host.
    :param base_branch: The project's saved base branch, if any.
    :returns: Options for the existing create/bind path, or ``None`` to
        leave the create unchanged (not a git work tree, detached HEAD,
        host unreachable).
    """
    worktrees = await _list_worktrees(request, host_id, workspace)
    if not worktrees:
        return None
    entry = containing_worktree(worktrees, workspace)
    if entry is None or entry.get("detached"):
        return None
    if entry.get("is_main"):
        # AC-1
        return SessionGitOptions(
            branch_name=generated_worktree_branch(), base_branch=base_branch or None
        )
    branch = entry.get("branch")
    if not isinstance(branch, str) or not branch:
        return None
    # AC-2
    return SessionGitOptions(branch_name=branch, existing_worktree=True)


async def inherited_child_git(
    request: Any,
    *,
    parent: Any,
    host_id: str | None,
    workspace: str | None,
) -> tuple[str, SessionGitOptions] | None:
    """The workspace and ``git`` options a child create inherits from its parent.

    AC-3: a child that would run in its parent's checkout shares the parent's
    worktree and branch (bind mode, nothing is created). It inherits when its
    parent has a recorded ``git_branch`` and workspace on a host, the child runs
    on that same host, and the child names the parent's workspace or the parent
    repository's main checkout. A child that names any other workspace keeps it.

    :param request: The create request (for the host registry).
    :param parent: The parent conversation.
    :param host_id: The child's requested host.
    :param workspace: The child's requested workspace.
    :returns: ``(workspace, git)`` to apply, or ``None``.
    """
    parent_branch = getattr(parent, "git_branch", None)
    parent_workspace = getattr(parent, "workspace", None)
    parent_host = getattr(parent, "host_id", None)
    if not parent_branch or not parent_workspace or not parent_host:
        return None
    if host_id != parent_host:
        return None
    if workspace is not None and _norm(workspace) != _norm(parent_workspace):
        worktrees = await _list_worktrees(request, parent_host, parent_workspace)
        main = next((entry for entry in worktrees or [] if entry.get("is_main")), None)
        main_path = main.get("path") if main is not None else None
        if not isinstance(main_path, str) or _norm(workspace) != _norm(main_path):
            return None
    return parent_workspace, SessionGitOptions(branch_name=parent_branch, existing_worktree=True)
