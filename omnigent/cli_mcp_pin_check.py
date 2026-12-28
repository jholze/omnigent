"""``omnigent mcp-check`` — scan MCP configs for unpinned package runners."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import click

from omnigent.mcp_pin_check import (
    PinResult,
    check_path,
    load_allowlist,
)


def register_mcp_pin_check_commands(cli: click.Group) -> None:
    """Attach ``mcp-check`` to the root CLI group."""

    @cli.command("mcp-check")
    @click.argument(
        "paths",
        nargs=-1,
        type=click.Path(exists=True, path_type=Path),
    )
    @click.option(
        "--allowlist",
        "allowlist_file",
        type=click.Path(exists=True, path_type=Path),
        default=None,
        help=(
            "Path to a plain-text file of server names to skip (one per line, "
            "# comments supported).  Matching servers are silently excluded."
        ),
    )
    @click.option(
        "--ignore",
        "ignore_names",
        multiple=True,
        metavar="NAME",
        help=(
            "Server name to suppress (repeatable).  Same effect as adding a name to --allowlist."
        ),
    )
    @click.option(
        "--include-home",
        is_flag=True,
        default=False,
        help="Also scan ~/.omnigent/agent-configs/ (read-only).",
    )
    @click.option(
        "--json",
        "json_output",
        is_flag=True,
        default=False,
        help="Emit machine-readable JSON instead of human-readable text.",
    )
    @click.option(
        "--warn-only",
        is_flag=True,
        default=False,
        help=(
            "Exit 0 even when findings are present.  "
            "Useful when adding the check to CI before all configs are pinned."
        ),
    )
    def mcp_check(
        paths: tuple[Path, ...],
        allowlist_file: Path | None,
        ignore_names: tuple[str, ...],
        include_home: bool,
        json_output: bool,
        warn_only: bool,
    ) -> None:
        """Check MCP server configs for unpinned package runners.

        Scans PATH(s) (files or directories) for MCP server configurations
        that use mutable package runners such as ``npx pkg@latest``,
        ``uvx pkg``, or ``docker run image:tag``.

        SAFE = exact pin; HIGH = mutable; MEDIUM = range; REVIEW = ambiguous.

        Exit code is non-zero when HIGH or MEDIUM findings are present
        (unless --warn-only is set).

        \b
        Examples:
          omnigent mcp-check .
          omnigent mcp-check agent-configs/ --json
          omnigent mcp-check .mcp.json --ignore my-pinned-server
          omnigent mcp-check . --allowlist .mcp-allowlist --warn-only
        """
        # Build allowlist from file + inline --ignore flags
        combined: set[str] = set(ignore_names)
        if allowlist_file is not None:
            combined |= load_allowlist(allowlist_file)
        allowlist = frozenset(combined)

        # Default scan: current directory
        scan_roots: tuple[Path, ...] = paths if paths else (Path("."),)

        from omnigent.mcp_pin_check import CheckResult

        merged = CheckResult()
        for root in scan_roots:
            partial = check_path(root, allowlist=allowlist, include_home_configs=include_home)
            merged.findings.extend(partial.findings)
            merged.scanned.extend(partial.scanned)

        if include_home:
            # Already handled inside check_path when roots are directories;
            # for file-only invocations we trigger it once here.
            if all(p.is_file() for p in scan_roots):
                from omnigent.mcp_pin_check import check_path as _check_path

                extra = _check_path(
                    Path("."),
                    allowlist=allowlist,
                    include_home_configs=True,
                )
                # Only keep the home-config findings (not the cwd rescan)
                for f in extra.findings:
                    if ".omnigent/agent-configs" in f.config_path:
                        merged.findings.append(f)

        if json_output:
            click.echo(json.dumps(merged.as_dict(), indent=2))
        else:
            if not merged.findings:
                click.echo("mcp-check: no unpinned servers found.")
                if merged.scanned:
                    click.echo(f"  scanned {len(merged.scanned)} file(s)")
            else:
                for f in merged.findings:
                    click.echo(
                        f"[{f.result.value:6s}] {f.config_path}  {f.server_name}"
                        f"  {f.selector!r}  — {f.reason}"
                    )
                click.echo(
                    f"\nmcp-check: {len(merged.findings)} finding(s) in"
                    f" {len(merged.scanned)} file(s) scanned."
                )

        has_actionable = any(
            f.result in (PinResult.HIGH, PinResult.MEDIUM) for f in merged.findings
        )
        if has_actionable and not warn_only:
            sys.exit(1)
