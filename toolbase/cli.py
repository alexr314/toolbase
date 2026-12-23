"""
Toolbase CLI - Command-line interface for managing AI agent toolkits.

This module provides the main CLI commands for creating, validating, publishing,
installing, and managing toolkits.
"""

import click
from rich.console import Console
import os
import sys
import subprocess
import json
from pathlib import Path
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
import yaml
import tarfile
import tempfile
import shutil

from . import __version__
from .config import _api_url

console = Console()


# The runtime every per-toolkit venv needs so ``toolbase._toolkit_host`` can
# start inside it: orchestral supplies ``@define_tool`` and the tool plumbing,
# mcp is the wire the host speaks to the orchestrator.
#
# Both bounds are load-bearing, not cosmetic, and they have to move as a pair.
# ``orchestral-ai`` declares no mcp constraint of its own, so pip is free to
# pick a combination neither side supports:
#
#   * orchestral <1.10 is written against MCP SDK 1.x. With mcp 2.x resolved,
#     the host dies at startup with `'Server' object has no attribute
#     'list_tools'` (2.0 dropped the decorator API), which the orchestrator can
#     only report as the opaque `mcp connect failed: unhandled errors in a
#     TaskGroup`.
#   * orchestral >=1.10 is a clean port to 2.x with no 1.x compatibility path.
#     Paired with mcp 1.x its ``_check_mcp_installed`` refuses to start.
#
# Either way the venv is born broken and the failure has nothing to do with
# what the user was doing. Pinning both ends is what keeps that from happening.
#
# Keep in sync with the ``orchestral-ai`` and ``mcp`` pins in pyproject.toml.
HOST_RUNTIME_REQUIREMENTS = ["orchestral-ai>=1.10", "mcp>=2"]


# ── Agent-friendliness: --yes / --no / --no-input across all commands ──────
#
# Per STATUS.md §"Named principles" (flag-equivalence) and the Tier-1 polish
# pass: every interactive prompt must have a flag-driven equivalent so the
# CLI is usable from coding agents and CI without a TTY.
#
# Conventions:
# - ``--yes`` / ``-y``: answer Yes to all confirms.
# - ``--no``: answer No to all confirms.
# - ``--no-input``: skip prompts entirely. Use the prompt's stated default
#   for confirms; for required text prompts, fail with a clear error
#   pointing at the flag that bypasses it.
# - Non-TTY stdin implicitly sets ``--no-input`` (per manager Q3 answer).
#
# Mutually exclusive: at most one of --yes / --no / --no-input may be set.


def _interactive_options(f):
    """Decorator: add --yes/-y, --no, --no-input to a Click command.

    Apply via ``@_interactive_options`` above other decorators. The flags are
    surfaced as kwargs ``yes``, ``no``, ``no_input`` on the command function.
    Pass them into ``_resolve_prompt_mode()`` to get a single resolved mode.
    """
    f = click.option(
        "--no-input", "no_input", is_flag=True, default=False,
        help="Don't prompt; use defaults or fail. Implied when stdin is not a TTY.",
    )(f)
    f = click.option(
        "--no", "no_", is_flag=True, default=False,
        help="Answer No to all confirmation prompts.",
    )(f)
    f = click.option(
        "-y", "--yes", "yes", is_flag=True, default=False,
        help="Answer Yes to all confirmation prompts.",
    )(f)
    return f


def _resolve_prompt_mode(yes: bool, no_: bool, no_input: bool) -> str:
    """Reduce the three flags + TTY status to a single mode.

    Returns one of:
        "yes"   — accept any confirm
        "no"    — decline any confirm
        "skip"  — non-interactive: confirms use their default; required text
                  prompts fail with a flag-pointing error
        "ask"   — interactive prompt (default in a TTY)
    """
    flags_set = sum(int(b) for b in (yes, no_, no_input))
    if flags_set > 1:
        raise click.UsageError(
            "--yes, --no, and --no-input are mutually exclusive."
        )
    if yes:
        return "yes"
    if no_:
        return "no"
    if no_input:
        return "skip"
    if not sys.stdin.isatty():
        return "skip"
    return "ask"


def _confirm(
    message: str,
    *,
    default: bool,
    mode: str,
    consequential: bool = False,
) -> bool:
    """Confirmation prompt that honors the resolved interactive mode.

    ``consequential=True`` flips the ``skip`` mode's behavior: instead of
    using the prompt's stated default, we treat skip as "no" (refuse to do
    a destructive thing implicitly). Use for deletes, replacements, and
    other irreversible actions.
    """
    if mode == "yes":
        return True
    if mode == "no":
        return False
    if mode == "skip":
        # Consequential prompts never auto-yes in skip mode, even if their
        # interactive default is True. Benign prompts use their default.
        if consequential:
            return False
        return default
    return click.confirm(message, default=default)


def _format_bytes(n: int) -> str:
    """Render a byte count in the largest unit that keeps it >= 1.

    Avoids "0.0 MB" for kilobyte-scale tarballs and "1234567.8 kB" for
    multi-MB ones. Uses 1024-based units throughout (B, kB, MB, GB).
    """
    n = int(n)
    if n < 1024:
        return f"{n} B"
    if n < 1024 ** 2:
        return f"{n / 1024:.1f} kB"
    if n < 1024 ** 3:
        return f"{n / (1024 ** 2):.2f} MB"
    return f"{n / (1024 ** 3):.2f} GB"


# ── scope vocabulary ────────────────────────────────────────────────
#
# Every command that writes state picks one of three destinations. The
# underlying storage is two axes — user vs project, and committed vs
# gitignored — but the second only exists at project scope (nothing in
# ~/.toolbase/ is in git to begin with), so three values cover it.
#
#   --user / -u      ~/.toolbase/            you, every project
#   --project / -p   <repo>/.toolbase/       committed, shared
#   --private        <repo>/.toolbase/*.local.yaml   gitignored machine state
#
# Commands differ only in which of the three they accept and which is
# their default; the words never change meaning between commands.
SCOPE_USER = "user"
SCOPE_PROJECT = "project"
SCOPE_PRIVATE = "private"


def _private_option(f):
    """Add ``--private`` to a command that writes a layerable file.

    Only pins and per-toolkit config have a gitignored sibling; loadouts
    and harness configs don't, so they don't take this.
    """
    return click.option(
        '--private', 'private_scope', is_flag=True, default=False,
        help=(
            "Write this project's gitignored layer (*.local.yaml) — "
            "machine truth like absolute paths or a local checkout, kept "
            "out of git. Wins over the committed project layer."
        ),
    )(f)


def _resolve_scope(
    user_scope: bool,
    project_scope: bool,
    private_scope: bool = False,
    *,
    default: str,
) -> str:
    """Reduce the scope flags to one of SCOPE_USER/PROJECT/PRIVATE.

    ``default`` is the command's own default, which still differs by
    command family (install/use default to user; loadout and config
    commands to project). Passing more than one flag is a usage error
    rather than a silent precedence rule — with three destinations, a
    precedence order nobody can see is how pins end up in the wrong file.
    """
    chosen = [
        scope for scope, flag in (
            (SCOPE_USER, user_scope),
            (SCOPE_PROJECT, project_scope),
            (SCOPE_PRIVATE, private_scope),
        ) if flag
    ]
    if len(chosen) > 1:
        raise click.UsageError(
            "--user / --project / --private are mutually exclusive."
        )
    return chosen[0] if chosen else default


def _display_path(path: Path) -> str:
    """Render a path relative to cwd when it's below it, else absolute.

    Keeps in-project paths short without ever printing a misleading
    ``./..`` for one that lives elsewhere (the default-project, another
    checkout, or another drive on Windows).
    """
    try:
        rel = path.relative_to(Path.cwd())
    except ValueError:
        # Not below cwd. Shorten a home path to ~ rather than printing a
        # line that soft-wraps across three rows and buries the message.
        try:
            return f"~/{path.relative_to(Path.home())}"
        except ValueError:
            return str(path)
    # relative_to() gives "." for cwd itself, which is true and useless —
    # name the directory so the reader knows *which* one.
    return f"./{rel}" if str(rel) != "." else f"{path.name}/"


def _require_input(
    label: str,
    *,
    mode: str,
    bypass_flag: str,
    hide_input: bool = False,
) -> str:
    """Required text prompt. In skip mode, error with a flag pointer.

    Use for inputs that have no sensible default (toolkit name, auth
    token). The error names the flag that supplies the value
    non-interactively.
    """
    if mode == "skip":
        raise click.UsageError(
            f"{label} is required. Pass {bypass_flag} when running "
            "non-interactively."
        )
    return click.prompt(label, hide_input=hide_input)


def _publish_auto_register(
    *,
    toolkit_name: str,
    version: str,
    config: dict,
    mode: str,
) -> bool:
    """Register a toolkit on the registry mid-publish (closes issue #5).

    Called from ``publish`` when the pre-flight GET returned 404, i.e.
    the toolkit name isn't yet registered. Prompts the user (using
    metadata from toolkit.yaml), then POSTs to ``/api/toolkits`` so the
    subsequent upload doesn't fail with an opaque 404.

    Returns True if the toolkit was just registered (so the caller can
    surface a "registered but empty" hint if the upload then fails),
    or exits the process on user decline or registration failure.
    Never returns False: success is the only non-exit code path.
    """
    import requests
    from . import auth as _auth

    category = (config.get("category") or "").strip()
    description = (config.get("description") or "").strip()

    if not category:
        console.print(
            f"[red]✗ Cannot auto-register '{toolkit_name}': "
            "toolkit.yaml is missing a 'category' field.[/red]"
        )
        console.print(
            "Add e.g. [cyan]category: other[/cyan] to toolkit.yaml "
            "(allowed: astro, hep, quantum, bio, chem, materials, "
            "utils, other), or run [cyan]toolbase create[/cyan] "
            "explicitly."
        )
        sys.exit(1)
    if not description:
        console.print(
            f"[red]✗ Cannot auto-register '{toolkit_name}': "
            "toolkit.yaml is missing a 'description' field.[/red]"
        )
        sys.exit(1)

    console.print(
        f"[yellow]✗ Toolkit '{toolkit_name}' is not yet registered on "
        "this registry.[/yellow]\n"
    )
    console.print(
        f"Register and publish v{version} under your account?"
    )
    console.print(f"  Name:        [cyan]{toolkit_name}[/cyan]")
    console.print(f"  Category:    [cyan]{category}[/cyan]")
    console.print(f"  Description: [cyan]{description}[/cyan]")
    console.print()

    approved = _confirm(
        f"Register '{toolkit_name}' on the registry?",
        default=True,
        mode=mode,
        consequential=False,
    )
    if not approved:
        console.print(
            "[yellow]Registration declined; nothing published.[/yellow]"
        )
        console.print(
            "Use [cyan]toolbase create[/cyan] to register the name "
            "without uploading, or re-run [cyan]toolbase publish[/cyan] "
            "and accept the prompt."
        )
        sys.exit(1)

    # Auth required for registration. Reuse the publish stale-token
    # pre-flight here so the user gets a clear message before any
    # HTTP hits the backend.
    _abort_if_stored_token_is_retired()

    token = _auth.load_user_token()
    if not token:
        console.print(
            "[red]✗ Not logged in.[/red] Run [cyan]toolbase login[/cyan] "
            "first, then re-run [cyan]toolbase publish[/cyan]."
        )
        sys.exit(1)

    api_url = _api_url()
    create_url = f"{api_url}/api/toolkits"
    body = {
        "name": toolkit_name,
        "category": category,
        "description": description,
        "version": version,
    }
    headers = {"Authorization": f"Bearer {token}"}

    console.print(
        f"Registering [cyan]{toolkit_name}[/cyan] on the registry..."
    )
    try:
        r = requests.post(create_url, json=body, headers=headers, timeout=15)
    except requests.exceptions.RequestException as e:
        console.print(
            f"[red]✗ Could not reach registry to register: {e}[/red]"
        )
        sys.exit(1)

    if r.status_code == 401:
        console.print(
            "[red]✗ Token rejected by registry.[/red] Run "
            "[cyan]toolbase login[/cyan] to refresh, then re-run "
            "[cyan]toolbase publish[/cyan]."
        )
        sys.exit(1)
    if r.status_code == 409:
        console.print(
            f"[red]✗ Toolkit name '{toolkit_name}' is already taken by "
            "another account.[/red]"
        )
        console.print(
            "Choose a different name in [cyan]toolkit.yaml[/cyan]."
        )
        sys.exit(1)
    if r.status_code == 422:
        try:
            details = r.json().get("detail", "")
        except Exception:
            details = r.text
        console.print(
            f"[red]✗ Registry rejected the registration:[/red]\n  {details}"
        )
        sys.exit(1)
    if not (200 <= r.status_code < 300):
        console.print(
            f"[red]✗ Registration failed (HTTP {r.status_code}): "
            f"{r.text[:200]}[/red]"
        )
        sys.exit(1)

    console.print(
        f"[bold green]✓[/bold green] Registered toolkit "
        f"[cyan]{toolkit_name}[/cyan].\n"
    )
    return True


def _abort_if_stored_token_is_retired() -> None:
    """Pre-flight check: short-circuit if ``~/.toolbase/token`` is stale.

    The 2026-05-15 backend rollover invalidated all ``tb_user_``
    tokens. Any command that authenticates against the registry calls
    this BEFORE making an HTTP request so the user gets a clear
    actionable message ("run toolbase logout && toolbase login")
    instead of an opaque 401 from the backend. Works offline.

    Exits non-zero on hit. No-op when no token is stored or when the
    stored token is fresh (``tb_user_...``).
    """
    from . import auth
    if auth.stored_token_is_retired():
        console.print(
            f"[bold red]✗[/bold red] {auth.STALE_TOKEN_MESSAGE}",
            style="red",
        )
        sys.exit(1)


class _SectionedGroup(click.Group):
    """Click group whose ``--help`` renders commands in named sections.

    Each command's name is checked against ``COMMAND_SECTIONS``; matched
    commands appear under their section header, anything unmatched falls
    through to a generic "Other commands" tail. This keeps the help text
    scannable as the CLI grows past the eight-or-nine-command mark where
    a flat alphabetical list stops being useful.
    """

    COMMAND_SECTIONS = [
        (
            "Authoring & publishing",
            ["create", "init", "ingest", "validate", "login", "logout", "whoami", "publish"],
        ),
        (
            "Installing & serving",
            ["search", "install", "uninstall", "use", "status", "list",
             "activate",
             "deactivate", "serve", "connect", "disconnect", "logs", "trace",
             "call", "exec", "shell"],
        ),
        (
            "Configuration",
            ["config", "loadout", "setup", "project"],
        ),
        (
            "Maintenance",
            ["reset"],
        ),
    ]

    def format_commands(self, ctx, formatter):
        commands = {name: self.get_command(ctx, name) for name in self.list_commands(ctx)}
        commands = {n: c for n, c in commands.items() if c is not None and not c.hidden}

        seen: set[str] = set()
        for header, names in self.COMMAND_SECTIONS:
            rows = []
            for name in names:
                cmd = commands.get(name)
                if cmd is None:
                    continue
                seen.add(name)
                rows.append((name, cmd.get_short_help_str(limit=120)))
            if rows:
                with formatter.section(header):
                    formatter.write_dl(rows)

        # Anything not pre-classified ends up here so a future-added command
        # is still discoverable even before this list is updated.
        rows = [
            (name, cmd.get_short_help_str(limit=120))
            for name, cmd in commands.items()
            if name not in seen
        ]
        if rows:
            with formatter.section("Other commands"):
                formatter.write_dl(rows)


@click.group(cls=_SectionedGroup)
@click.version_option(version=__version__, prog_name="toolbase")
@click.option(
    "--project-dir",
    "project_dir_override",
    type=click.Path(file_okay=False, resolve_path=False),
    default=None,
    hidden=True,
    expose_value=False,
    is_eager=True,
    callback=lambda ctx, param, value: _stash_project_dir_override(ctx, value),
    help=(
        "Override project discovery and treat <path> as the active project "
        "root. Power-user / CI / scripting flag — see `tb` documentation."
    ),
)
def main():
    """
    Toolbase - AI agent toolkits made easy

    The community registry and CLI for AI agent toolkits: create, publish,
    install, and serve tools to AI agents over MCP, across any domain.
    """
    # Phase 6 cutover messaging: surface a one-time-per-invocation heads-up
    # on stderr when the 0.4.x install layout is detected on disk. Stderr
    # (not stdout) keeps machine-readable outputs (``tb list --json``,
    # MCP wire) clean while still surfacing the message to humans and to
    # any caller piping stderr.
    _warn_legacy_layout_if_present()


def _warn_legacy_layout_if_present() -> None:
    """If ``~/.toolbase/toolkits/`` exists with content, print a heads-up.

    The 0.5.0 environments cutover moved installs from
    ``~/.toolbase/toolkits/`` to ``~/.toolbase/cache/<name>/<version>/``.
    Existing 0.4.x installs aren't auto-migrated (Alex authorized a clean
    break). When we see the old dir, we tell the user once per
    invocation and point at ``tb reset``.

    Best-effort: silent on any error. Goes to stderr so JSON / MCP
    consumers aren't affected. The heads-up is suppressed when
    ``TOOLBASE_SUPPRESS_LEGACY_WARNING`` is set in the environment
    (used by tests and by ``tb reset`` itself so the message doesn't
    appear during the very command that cleans it up).
    """
    if os.environ.get("TOOLBASE_SUPPRESS_LEGACY_WARNING"):
        return
    try:
        from .envs import legacy_toolkits_dir
        legacy_dir = legacy_toolkits_dir()
        if not legacy_dir.exists():
            return
        # "Non-empty" means at least one entry. We don't care what's
        # inside — even an aborted install leaves directory bones we
        # should clean up.
        try:
            has_content = any(True for _ in legacy_dir.iterdir())
        except OSError:
            return
        if not has_content:
            return
        # Greppable log line, mirroring the brief's telemetry list.
        try:
            from .logging.logger import get_logger
            get_logger().log_event(
                event="legacy_layout_detected",
                path=str(legacy_dir),
            )
        except Exception:
            pass
        click.echo(
            "Heads up: 0.5.0 adds multi-version installs and per-project pinning,\n"
            f"and moved the install dir from {legacy_dir} to ~/.toolbase/cache/.\n"
            f"The old layout at {legacy_dir} is no longer used.\n"
            "Run `tb reset` to remove it, then `tb install <name>` to repopulate the\n"
            "new layout. See `tb reset --help` for options.",
            err=True,
        )
    except Exception:
        # Never fail a command because the heads-up couldn't be emitted.
        pass


def _stash_project_dir_override(ctx, value):
    """Top-level ``--project-dir`` callback — stash on ctx.obj for later.

    The flag is hidden / eager so it gets parsed before any subcommand
    needs to resolve the active project root. Subcommands (or helpers
    they call) read the override via ``_resolve_active_project_root``.
    """
    if ctx.obj is None:
        ctx.obj = {}
    if value is not None:
        ctx.obj["project_dir_override"] = Path(value)
    return value


def _resolve_active_project_root(*, cwd: Optional[Path] = None):
    """Return the active project root (Path) for the current command.

    Read-side resolution, in priority order:
      1. ``--project-dir`` global override (stashed on the Click context).
      2. Discovery walk upward from ``cwd`` for a ``.toolbase/manifest.yaml``.
      3. Fall back to ``~/.toolbase/default-project/``.

    Returns a ``(project_root, source)`` tuple where source is one of
    ``"override" | "walk" | "fallback"``. A greppable log line
    ``[toolbase.envs] project_discovered ...`` is emitted on every call.

    This is the read path (serve, list, uninstall, ...): it never creates a
    project. Commands that *write* project state and want a real local
    project -- activate, config -- use ``_cwd_project_root()`` instead.
    """
    from .envs import (
        find_project_root as _find_project_root,
        default_project_root as _default_project_root,
    )

    # 1. Override stashed by the eager top-level callback.
    ctx = click.get_current_context(silent=True)
    override: Optional[Path] = None
    if ctx is not None and ctx.obj and isinstance(ctx.obj, dict):
        override = ctx.obj.get("project_dir_override")

    if override is not None:
        # Resolve but don't require existence — the override may be a
        # path that doesn't have a .toolbase/ yet (legit for CI seeding).
        resolved = override.resolve()
        _log_project_discovered(resolved, "override")
        return resolved, "override"

    # 2. Walk upward from cwd.
    if cwd is None:
        cwd = Path.cwd()
    found = _find_project_root(cwd=cwd)
    if found is not None:
        _log_project_discovered(found, "walk")
        return found, "walk"

    # 3. Default-project fallback.
    default = _default_project_root()
    _log_project_discovered(default, "fallback")
    return default, "fallback"


def _materialize_project_dir(project_root: Path) -> Path:
    """Create ``<project_root>/.toolbase/``. Idempotent.

    The directory is the marker, so nothing else needs writing. It used
    to also drop an empty ``manifest.yaml`` because discovery keyed on
    that file — which meant a command with no opinion about versions
    created a versioning file, and after versions moved into loadouts
    that file was legacy the moment it appeared.

    Returns the ``.toolbase/`` path.
    """
    from .envs import project_manifest_path as _project_manifest_path

    tb_dir = _project_manifest_path(project_root).parent
    tb_dir.mkdir(parents=True, exist_ok=True)
    return tb_dir


def _cwd_project_root() -> Path:
    """The project root to write project-scoped state into by default.

    The nearest ``.toolbase/`` above the cwd, or the cwd itself with
    ``.toolbase/`` created there if there's none. This is the project-first
    default for ``activate`` / ``config`` (and mirrors ``tb install -l``):
    state lands in a real, visible project dir you can see, never the hidden
    global ``default-project``.
    """
    # Honor an explicit --project-dir override (stashed on ctx) first.
    ctx = click.get_current_context(silent=True)
    if ctx is not None and ctx.obj and isinstance(ctx.obj, dict):
        override = ctx.obj.get("project_dir_override")
        if override is not None:
            return override.resolve()
    from .envs import find_project_root as _find_project_root
    cwd = Path.cwd()
    root = _find_project_root(cwd=cwd)
    if root is None:
        root = cwd.resolve()
        _materialize_project_dir(root)
    return root


def _log_project_discovered(path: Path, source: str) -> None:
    """Emit a greppable ``[toolbase.envs]`` log line for debug visibility.

    Uses the existing ToolLogger if available (so the line lands in
    serve.log when running under ``tb serve``); otherwise falls back
    to writing nothing — the line is for grep, not for normal output.
    """
    try:
        from .logging.logger import get_logger
        logger = get_logger()
        logger.log_event(
            event="project_discovered",
            path=str(path),
            source=source,
        )
    except Exception:
        # Logging is best-effort. Never fail a command because the
        # debug line couldn't be written.
        pass


@main.command()
@click.argument("name")
@click.option(
    "--category", "-c", required=True,
    help=(
        "Toolkit category (e.g. astro, hep, quantum). Validated against "
        "the registry's category list."
    ),
)
@click.option(
    "--description", "-d", required=True,
    help="One-line description of what the toolkit does.",
)
@click.option(
    "--organization",
    default=None,
    help=(
        "Organization name (optional; reserved for future org support). "
        "Currently ignored by the registry."
    ),
)
@click.option(
    "--version",
    default="0.1.0",
    help="Initial version string (default: 0.1.0).",
)
@_interactive_options
def create(name, category, description, organization, version, yes, no_, no_input):
    """
    Create a new toolkit row in the registry.

    Registers a toolkit name, category, and description against
    the Toolbase registry under the authenticated user. Use this before
    `toolbase init <name>` (to scaffold a fresh local toolkit dir)
    or `toolbase ingest .` (to onboard an existing codebase).

    Requires a per-user CLI token (run `toolbase login` first).

    Example:
        toolbase create heptapod --category hep --description "HEP toolkit"
        toolbase create my-toolkit -c astro -d "Astro tools"
    """
    import requests
    from .auth import load_user_token
    from .validation import get_allowed_categories

    mode = _resolve_prompt_mode(yes, no_, no_input)

    # 0. Stale-token pre-flight (post-2026-05-15 rollover). Short-
    # circuits with a clear migration message before any HTTP request
    # if the stored token uses the retired tb_user_ prefix.
    _abort_if_stored_token_is_retired()

    # 1. Auth check.
    token = load_user_token()
    if not token:
        console.print(
            "[bold red]✗[/bold red] Not logged in. "
            "Run [cyan]toolbase login[/cyan] first to authenticate.",
            style="red",
        )
        sys.exit(1)

    # 2. Local validation. Backend re-validates, but loud-failure here
    # avoids a network round-trip for obvious mistakes.
    name_l = name.strip().lower()
    if not name_l.replace("-", "").replace("_", "").isalnum():
        console.print(
            f"[bold red]✗[/bold red] Invalid toolkit name: {name!r}. "
            "Use lowercase alphanumeric + hyphens/underscores only.",
            style="red",
        )
        sys.exit(1)
    if len(name_l) < 3:
        console.print(
            f"[bold red]✗[/bold red] Toolkit name must be at least 3 characters: {name!r}",
            style="red",
        )
        sys.exit(1)

    try:
        allowed_categories = get_allowed_categories()
    except Exception:
        # get_allowed_categories already falls back silently; this is
        # belt-and-suspenders.
        allowed_categories = None
    if allowed_categories and category not in allowed_categories:
        console.print(
            f"[bold red]✗[/bold red] Invalid category: {category!r}. "
            f"Allowed: {', '.join(sorted(allowed_categories))}",
            style="red",
        )
        sys.exit(1)

    if len(description) > 200:
        console.print(
            f"[bold red]✗[/bold red] Description too long "
            f"({len(description)} chars; limit 200).",
            style="red",
        )
        sys.exit(1)

    # 3. Hit the registry.
    api_url = _api_url()
    create_url = f"{api_url}/api/toolkits"
    body = {
        "name": name_l,
        "category": category,
        "description": description,
        "version": version,
    }
    if organization:
        # The endpoint doesn't currently honor this; pass it anyway so
        # backend can pick it up if/when it adds support without a CLI
        # bump.
        body["organization"] = organization

    headers = {"Authorization": f"Bearer {token}"}

    console.print(
        f"Creating toolkit [cyan]{name_l}[/cyan] in [cyan]{category}[/cyan]..."
    )
    try:
        response = requests.post(create_url, json=body, headers=headers, timeout=15)
    except requests.exceptions.RequestException as e:
        console.print(
            f"[bold red]✗[/bold red] Could not reach registry: {e}",
            style="red",
        )
        sys.exit(1)

    if response.status_code == 401:
        console.print(
            "[bold red]✗[/bold red] Token rejected by registry. "
            "Run [cyan]toolbase login[/cyan] to refresh.",
            style="red",
        )
        sys.exit(1)
    if response.status_code == 409:
        console.print(
            f"[bold red]✗[/bold red] Toolkit name {name_l!r} is already taken.",
            style="red",
        )
        sys.exit(1)
    if response.status_code == 422:
        # FastAPI's validation envelope.
        try:
            details = response.json().get("detail", "")
        except Exception:
            details = response.text
        console.print(
            f"[bold red]✗[/bold red] Registry rejected the request:\n  {details}",
            style="red",
        )
        sys.exit(1)
    if not (200 <= response.status_code < 300):
        console.print(
            f"[bold red]✗[/bold red] Registry returned "
            f"HTTP {response.status_code}: {response.text[:200]}",
            style="red",
        )
        sys.exit(1)

    # The endpoint returns {id, name, token}. The token is a legacy
    # per-toolkit publish token; we deliberately don't save it. The
    # user's per-user CLI token already covers publish via
    # auth.load_token_for_publish, and surfacing or persisting the
    # legacy token would just create another credential to manage.
    try:
        payload = response.json()
    except Exception:
        payload = {}
    created_name = payload.get("name", name_l)

    console.print(
        f"\n[bold green]✓[/bold green] Toolkit "
        f"[cyan]{created_name}[/cyan] created."
    )
    console.print("\n[bold]Next steps:[/bold]")
    console.print(
        f"  - [cyan]toolbase init {created_name}[/cyan] "
        "(scaffold a fresh local toolkit directory), or"
    )
    console.print(
        f"  - [cyan]cd[/cyan] into your existing codebase and "
        f"run [cyan]toolbase ingest .[/cyan] (emit a "
        "toolkit.yaml from existing tools)."
    )
    console.print(
        f"  - Then [cyan]toolbase validate[/cyan] and "
        f"[cyan]toolbase publish[/cyan]."
    )


@main.command()
@click.argument('name', required=False)
@click.option(
    # No -p short: -p is --project everywhere else, and one short flag
    # meaning two things is what this vocabulary exists to avoid.
    '--path', default=None,
    help='Parent directory to create the toolkit in (default: current dir).',
)
@click.option('--with-docker', is_flag=True, help='Include Dockerfile template')
@click.option(
    '--with-setup', is_flag=True,
    help=(
        'Include Tier-2 setup.py template (and flip setup_script: true '
        'in toolkit.yaml). Use when your toolkit needs interactive setup '
        'beyond the declarative config: block — downloads, hardware '
        'detection, multi-step flows.'
    ),
)
@_interactive_options
def init(name, path, with_docker, with_setup, yes, no_, no_input):
    """
    Initialize a new toolkit from template.

    If the toolkit exists in the registry, pre-fills metadata.
    Otherwise, creates a fresh template.

    Creates a new toolkit directory with the standard structure:
    - toolkit.yaml (metadata; commented-out config: block to uncomment)
    - tools/ (tool definitions)
    - skills/ (skill guides)
    - requirements.txt (dependencies)
    - README.md (documentation)
    - Dockerfile (optional, if --with-docker is used)
    - setup.py (optional, if --with-setup is used)

    Example:
        toolbase init my-awesome-toolkit
        toolbase init my-toolkit --with-docker
        toolbase init my-toolkit --with-setup     # for Tier-2 setup
    """
    from .toolkit import create_toolkit_from_template
    from rich.panel import Panel
    import requests

    mode = _resolve_prompt_mode(yes, no_, no_input)

    # Interactive mode if no name provided
    if not name:
        if mode != "skip":
            console.print(Panel.fit(
                "[bold cyan]Toolbase Initialization[/bold cyan]\n"
                "Let's create your new toolkit!",
                border_style="cyan"
            ))
        name = _require_input("Toolkit name", mode=mode, bypass_flag="NAME (positional argument)")

    # Check if a toolkit by this name is already registered. This is
    # only a name-collision warning: `init` always scaffolds local files
    # regardless. If the name *is* registered (and we have access),
    # we pre-fill toolkit.yaml from the registry's metadata so the user
    # doesn't have to re-type fields they've already set.
    api_url = _api_url()
    registry_metadata = None

    try:
        console.print(f"Checking if '{name}' is already registered...")
        response = requests.get(f"{api_url}/api/toolkits/{name}", timeout=5)

        if response.status_code == 200:
            registry_metadata = response.json()
            latest_version = registry_metadata.get('latest_version', 'unknown')
            console.print(f"[green]✓ Found {name} in registry (v{latest_version})[/green]")
            console.print("Pre-filling metadata from registry...")
        elif response.status_code == 404:
            console.print(
                f"[dim]'{name}' is not yet on the registry — "
                "scaffolding a new local toolkit.[/dim]"
            )
        else:
            console.print(f"[yellow]Could not check registry (status {response.status_code})[/yellow]")
    except requests.exceptions.RequestException as e:
        console.print(f"[yellow]Could not connect to registry: {e}[/yellow]")
        console.print("Scaffolding a new local toolkit...")

    # ``--path`` is the *parent directory* in which to create the new
    # toolkit dir; the toolkit's own name is always appended. Matches
    # how `npm create`, `cargo new`, `cookiecutter`, etc. behave —
    # `tb init my-tk --path /tmp` produces /tmp/my-tk/, not overwrites /tmp.
    parent_dir = Path(path) if path else Path.cwd()
    target_path = parent_dir / name

    try:
        create_toolkit_from_template(
            name=name,
            path=target_path,
            with_docker=with_docker,
            with_setup=with_setup,
            registry_metadata=registry_metadata
        )

        # Render the path the user typed (not the macOS-resolved /private/...
        # variant). Substitute $HOME with ~ for compactness.
        display_path = str(target_path)
        home = str(Path.home())
        if display_path.startswith(home):
            display_path = "~" + display_path[len(home):]
        console.print(
            f"\n[bold green]✓[/bold green] Local toolkit scaffold created "
            f"at: [cyan]{display_path}[/cyan]"
        )

        if registry_metadata:
            console.print("\n[bold]Next steps:[/bold]")
            console.print(f"  1. cd {display_path}")
            console.print("  2. Add your tools in the tools/ directory")
            console.print("  3. Run [cyan]toolbase validate[/cyan]")
            console.print("  4. Run [cyan]toolbase login[/cyan] (browser flow)")
            console.print("  5. Run [cyan]toolbase publish[/cyan]")
        else:
            console.print("\n[bold]Next steps:[/bold]")
            console.print(f"  1. cd {display_path}")
            console.print("  2. Edit toolkit.yaml (name, description, author, category)")
            console.print("  3. Add your tools in the tools/ directory")
            console.print("  4. Run [cyan]toolbase validate[/cyan]")
            console.print("  5. Run [cyan]toolbase login[/cyan] (browser flow, one-time)")
            console.print(
                "  6. Run [cyan]toolbase publish[/cyan] "
                "(auto-registers '{0}' on the registry on first run)"
                .format(name)
            )

    except Exception as e:
        console.print(f"[bold red]✗[/bold red] Error creating toolkit: {e}", style="red")
        sys.exit(1)


def _print_dropped_warning(dropped, root: Path) -> None:
    """Loud stderr warning about files whose module path didn't resolve."""
    if not dropped:
        return
    err_console = Console(stderr=True)
    n = len(dropped)
    err_console.print(
        f"\n[bold yellow]WARNING:[/bold yellow] {n} file(s) contained "
        "tool definitions but were skipped because their module "
        "path could not be resolved:"
    )
    for d in dropped:
        try:
            rel_str = str(d.source_path.relative_to(root))
        except ValueError:
            rel_str = str(d.source_path)
        err_console.print(
            f"  [yellow]{rel_str}[/yellow]  ([dim]{d.reason}[/dim])"
        )
    err_console.print(
        "[dim]Add the missing __init__.py file(s) and re-run "
        "toolbase ingest to include these tools.[/dim]"
    )


def _print_merge_summary(result) -> None:
    """Render the merge-mode summary (add + report, never auto-remove)."""
    m = result.merge
    root = result.target.parent

    if not result.wrote and not m.added and not m.stale:
        console.print(
            "\n[green]No changes[/green] — toolkit.yaml already matches "
            "source."
        )
        _print_dropped_warning(result.dropped, root)
        return

    console.print("\n[bold green]Merge complete[/bold green]"
                  + (" (toolkit.yaml updated)." if result.wrote else "."))

    if m.added:
        names = ", ".join(f"{t.name} ({t.module})" for t in m.added)
        console.print(
            f"  [green]+[/green] {len(m.added)} new tool"
            f"{'s' if len(m.added) != 1 else ''} added (ungrouped): {names}"
        )
    console.print(
        f"  {m.preserved_count} existing entr"
        f"{'ies' if m.preserved_count != 1 else 'y'} preserved."
    )
    if m.pruned:
        names = ", ".join(f"{name} ({mod})" for mod, name in m.pruned)
        console.print(
            f"  [yellow]-[/yellow] {len(m.pruned)} stale entr"
            f"{'ies' if len(m.pruned) != 1 else 'y'} pruned: {names}"
        )
    elif m.stale:
        for mod, name in m.stale:
            console.print(
                f"  [yellow]![/yellow] yaml entry's source no longer "
                f"found: {name} ({mod})"
            )
        console.print(
            "    [dim](use --prune to remove, or if it was renamed, "
            "re-add the group:/description: by hand)[/dim]"
        )

    _print_dropped_warning(result.dropped, root)

    if m.added or m.stale:
        console.print("\n[bold]Next steps:[/bold]")
        if m.added:
            console.print(
                "  - Assign [cyan]bundle:[/cyan] to the new tools if you "
                "want bundles gating."
            )
        console.print("  - Run [cyan]toolbase validate[/cyan].")


@main.command()
@click.argument(
    "path",
    required=False,
    default=".",
    type=click.Path(exists=True, file_okay=False, dir_okay=True, path_type=Path),
)
@click.option(
    "--output", "-o",
    type=click.Path(path_type=Path),
    default=None,
    help="Where to write toolkit.yaml. Default: <PATH>/toolkit.yaml.",
)
@click.option(
    "--force", is_flag=True,
    help=(
        "Overwrite an existing toolkit.yaml from scratch, ignoring its "
        "current contents. Without --force, re-running over an existing "
        "toolkit.yaml merges (see below)."
    ),
)
@click.option(
    "--prune", is_flag=True,
    help=(
        "In merge mode, remove tools: entries whose source is no longer "
        "found (after confirmation). Default is to warn but keep them."
    ),
)
@click.option(
    "--dry-run", is_flag=True,
    help="Print discovered tools and the target path; don't write.",
)
@_interactive_options
def ingest(path, output, force, prune, dry_run, yes, no_, no_input):
    """
    Generate or re-sync a toolkit.yaml from an existing codebase.

    Walks the given directory (default: cwd), discovers tools via
    @define_tool decorators and BaseTool subclass detection. Pure
    static analysis — never imports the modules being scanned.

    \b
    Two modes, auto-detected by whether a toolkit.yaml already exists:
      - No toolkit.yaml  -> scaffold a fresh one from the discovered tools.
      - Existing yaml    -> MERGE: append newly-discovered tools to the
                            tools: list (unbundled), leave existing entries
                            byte-for-byte untouched (custom description:,
                            bundle:, ordering, comments all preserved), and
                            report any entries whose source vanished. Only
                            the tools: list is touched — metadata, config:,
                            and bundles: are never modified.
      - --force          -> overwrite the yaml from scratch (escape hatch).

    Use --prune to actually remove stale entries in merge mode (default
    is to warn). The merge is a no-op (file untouched) when source and
    yaml already agree.

    \b
    Example (the local dev loop):
        toolbase install -e .     # editable install
        # ... add a new @define_tool ...
        toolbase ingest           # merge it into toolkit.yaml
        toolbase serve            # use it

    The author's code stays where it is. The emitted yaml lists each
    tool by import path.
    """
    from .ingest import ingest as run_ingest

    root = Path(path).resolve()
    target = (output if output else root / "toolkit.yaml")
    if not isinstance(target, Path):
        target = Path(target)
    target = target.resolve()

    mode = _resolve_prompt_mode(yes, no_, no_input)

    existing_at_target = target.is_file()

    # --force is the only path that overwrites from scratch. Without it,
    # an existing toolkit.yaml triggers MERGE mode (non-destructive),
    # not the old overwrite prompt — re-running ingest to pick up new
    # tools is the common case and shouldn't threaten the user's work.
    overwrite = bool(force)

    # --prune confirmation. Removing yaml entries is destructive (a
    # temporarily-commented-out tool could be pruned), so confirm unless
    # the user passed --yes / a non-interactive default.
    effective_prune = prune
    if prune and existing_at_target and not force and not dry_run:
        approved = _confirm(
            "Remove tools: entries whose source is no longer found?",
            mode=mode,
            default=False,
            consequential=True,
        )
        effective_prune = approved

    try:
        result = run_ingest(
            root=root,
            output=output if output else None,
            overwrite=overwrite,
            dry_run=dry_run,
            prune=effective_prune,
        )
    except Exception as e:
        console.print(f"[bold red]✗[/bold red] Ingest failed: {e}", style="red")
        sys.exit(1)

    # Summary output.
    fn_descriptors = [t for t in result.tools if t.kind == "function"]
    cls_descriptors = [t for t in result.tools if t.kind == "class"]

    console.print(f"[bold cyan]Scanning[/bold cyan] {root}...")
    console.print(
        f"Found [bold]{len(result.tools)}[/bold] tools "
        f"across [bold]{len({t.module for t in result.tools})}[/bold] modules."
    )
    if fn_descriptors:
        console.print(
            f"\n[cyan]Decorated functions ({len(fn_descriptors)}):[/cyan]"
        )
        for t in fn_descriptors:
            console.print(f"  {t.module}.{t.name}")
    if cls_descriptors:
        console.print(
            f"\n[cyan]BaseTool subclasses ({len(cls_descriptors)}):[/cyan]"
        )
        for t in cls_descriptors:
            console.print(f"  {t.module}.{t.name}")

    if dry_run:
        console.print(
            f"\n[dim](--dry-run; would write to {result.target})[/dim]"
        )
        return

    # Merge-mode summary. Distinct from scaffold/overwrite: report what
    # was added, preserved, and what's stale, without rewriting on a
    # no-op.
    if result.merged and result.merge is not None:
        _print_merge_summary(result)
        return

    if result.wrote:
        console.print(f"\n[bold green]✓[/bold green] Wrote {result.target}.")

    # Loud-warn about files dropped because their dotted module path
    # couldn't be resolved. Silent-drop here used to mean the author
    # shipped a confidently-wrong toolkit.yaml; see issue #1. Goes to
    # stderr so machine-readable consumers can pipe through.
    _print_dropped_warning(result.dropped, root)

    if not result.requirements_present:
        console.print(
            "[yellow]WARNING:[/yellow] requirements.txt not found. "
            "Create one before toolbase publish."
        )
    console.print("\n[bold]Next steps:[/bold]")
    console.print(
        "  - Edit toolkit.yaml metadata "
        "(name, version, category, description, author)."
    )
    if not result.requirements_present:
        console.print(
            "  - Create requirements.txt listing your toolkit's "
            "Python dependencies."
        )
    console.print("  - Run [cyan]toolbase validate[/cyan].")
    console.print("  - Run [cyan]toolbase login[/cyan] (one-time).")
    console.print("  - Run [cyan]toolbase publish[/cyan].")
    # Registration is no longer a required separate step: publish
    # auto-registers an unregistered toolkit on first upload (with a
    # prompt) as of 0.5.5. `toolbase create` and the web UI remain
    # available for pre-registering a name without uploading. See
    # issue #4 / issue #5.
    console.print(
        "    [dim](If the toolkit isn't registered yet, publish will offer "
        "to register it. To reserve the name first, use "
        "[/dim][cyan]toolbase create[/cyan][dim] or "
        "[/dim][cyan]https://toolbase-ai.com[/cyan][dim].)[/dim]"
    )


@main.command()
@click.argument('path', required=False, default='.')
def validate(path):
    """
    Validate a toolkit's structure and configuration.

    Checks:
    - toolbase.yaml exists and is valid
    - Required files are present
    - Tool definitions are valid
    - Dependencies can be parsed

    Example:
        toolbase validate
        toolbase validate ./my-toolkit
    """
    from .validation import validate_toolkit
    from rich.panel import Panel
    from rich.table import Table

    toolkit_path = Path(path).resolve()

    console.print(Panel.fit(
        f"[bold cyan]Validating toolkit at:[/bold cyan]\n{toolkit_path}",
        border_style="cyan"
    ))

    try:
        result = validate_toolkit(toolkit_path)

        if result.is_valid:
            console.print("\n[bold green]✓ Toolkit is valid![/bold green]")

            # Show summary
            table = Table(title="Toolkit Summary", show_header=False)
            table.add_column("Field", style="cyan")
            table.add_column("Value", style="white")

            table.add_row("Name", result.metadata.name)
            table.add_row("Version", result.metadata.version)
            table.add_row("Author", result.metadata.author)
            table.add_row("Tools", str(len(result.metadata.tools)))

            console.print(table)

            # Warnings are hints, not failures -- but a valid toolkit is
            # exactly when the author can still act on them, so print them
            # here too rather than only on the failure path.
            if result.warnings:
                console.print()
                for warning in result.warnings:
                    console.print(f"  [yellow]hint:[/yellow] {warning}")
        else:
            console.print("\n[bold red]✗ Validation failed[/bold red]")
            for error in result.errors:
                console.print(f"  [red]•[/red] {error}")

            # Show warnings (helpful hints)
            if result.warnings:
                console.print()
                for warning in result.warnings:
                    console.print(f"  [yellow]hint:[/yellow] {warning}")

            sys.exit(1)

    except Exception as e:
        console.print(f"\n[bold red]✗[/bold red] Error during validation: {e}", style="red")
        sys.exit(1)


@main.command()
@click.argument('toolkit_name', required=False)
@click.option(
    '--token', 'token_flag', default=None,
    help=(
        'Provide the token non-interactively. With no toolkit argument, '
        'expects a per-user token (tb_user_...). With a toolkit argument, '
        'expects a legacy per-toolkit token (stk_... or toolkit_...).'
    ),
)
@_interactive_options
def login(toolkit_name, token_flag, yes, no_, no_input):
    """
    Authenticate to the Toolbase registry.

    \b
    Modes:
        toolbase login                          # browser-flow (recommended)
        toolbase login --token tb_user_...     # paste a per-user token
        toolbase login <toolkit>                # legacy per-toolkit (deprecated)
        toolbase login <toolkit> --token stk_... # legacy paste mode

    The browser-flow opens https://toolbase-ai.com/cli-auth, asks you to
    approve, and writes the resulting per-user token to ~/.toolbase/token.
    Once logged in, tb publish works for any toolkit you have
    permission on — no per-toolkit login required.

    Per-toolkit tokens are still accepted but deprecated; use the
    browser-flow form for new setups.
    """
    from . import auth

    mode = _resolve_prompt_mode(yes, no_, no_input)

    # ── Branch 1: legacy per-toolkit form (`toolbase login <name>`) ─
    if toolkit_name:
        _login_legacy_toolkit(toolkit_name, token_flag, mode)
        return

    # ── Branch 2: per-user paste mode (`toolbase login --token ...`) ─
    if token_flag is not None:
        _login_paste_user_token(token_flag, mode)
        return

    # ── Branch 3: no toolkit + no token → browser-flow with migration ─
    legacy_files = auth.find_legacy_token_files()
    if legacy_files:
        _login_run_migration_prompt(legacy_files, mode)

    _login_browser_flow(mode)


def _login_legacy_toolkit(toolkit_name: str, token_flag: Optional[str], mode: str) -> None:
    """Old `toolbase login <toolkit>` flow. Writes ~/.toolbase/<name>/token.

    Per the per-user-token migration, this path is deprecated and prints
    a one-line warning. Kept working through Phase B (~30 days) so CI
    pipelines and existing workflows don't break.
    """
    from . import auth

    if token_flag is not None:
        token = token_flag
    else:
        if mode != "skip":
            console.print(
                f"\n[bold blue]Authenticating for toolkit: {toolkit_name}[/bold blue]\n"
            )
            console.print(
                "Per-toolkit tokens are deprecated. The recommended flow "
                "is [cyan]toolbase login[/cyan] (no toolkit argument)."
            )
            console.print(
                "Get a per-toolkit token from "
                "[link]https://toolbase-ai.com[/link] (the toolkit's "
                "management page) if you still need one.\n"
            )
        token = _require_input(
            "Enter the publish token",
            mode=mode,
            bypass_flag="--token",
            hide_input=True,
        )

    token = token.strip()
    if not auth.is_legacy_toolkit_token(token):
        console.print(
            "[yellow]Warning: legacy per-toolkit tokens normally start with "
            "[bold]stk_[/bold] or [bold]toolkit_[/bold]. The token you provided "
            "doesn't match either prefix.[/yellow]"
        )
        if auth.is_user_token(token):
            console.print(
                "It looks like you pasted a per-user token "
                "([bold]tb_user_...[/bold]) into the legacy form. Use "
                "[cyan]toolbase login --token <token>[/cyan] (no toolkit "
                "argument) instead."
            )
            sys.exit(1)
        if auth.is_retired_user_token(token):
            console.print(
                f"[red]✗ {auth.STALE_TOKEN_MESSAGE}[/red]"
            )
            sys.exit(1)
        if not _confirm("Continue anyway?", default=False, mode=mode, consequential=True):
            sys.exit(0)

    path = auth.save_legacy_toolkit_token(toolkit_name, token)

    console.print(f"\n[green]✓ Token stored at: {path}[/green]")
    console.print(
        "\n[yellow]Note:[/yellow] per-toolkit tokens are being phased out. "
        "Run [cyan]toolbase login[/cyan] (no toolkit argument) to "
        "consolidate to a single per-user token."
    )


def _login_paste_user_token(token: str, mode: str) -> None:
    """Non-interactive per-user paste mode."""
    from . import auth

    token = token.strip()
    # Reject retired-prefix tokens before they hit disk. Backend
    # rotated tb_user_ → tb_user_ on 2026-05-15; CLI tokens issued
    # before then no longer work. Catching this here gives a clear
    # actionable message and avoids saving a stale credential that
    # would just fail at the next HTTP call.
    if auth.is_retired_user_token(token):
        console.print(
            "[red]✗ That token uses the retired tb_user_ prefix. "
            "CLI tokens issued before 2026-05-15 no longer work.[/red]"
        )
        console.print(
            "Run [cyan]toolbase login[/cyan] (no --token flag) to "
            "start the browser flow and get a fresh tb_user_ token."
        )
        sys.exit(1)
    if auth.is_legacy_toolkit_token(token):
        console.print(
            "[red]✗ This looks like a legacy per-toolkit token "
            "(stk_... / toolkit_...).[/red]"
        )
        console.print(
            "Use [cyan]toolbase login <toolkit-name> --token <token>[/cyan] "
            "for the legacy form, or generate a per-user token at "
            "[link]https://toolbase-ai.com/loadout/cli-tokens[/link]."
        )
        sys.exit(1)
    if not auth.is_user_token(token):
        console.print(
            "[yellow]Warning: per-user tokens normally start with "
            "[bold]tb_user_[/bold]. The token you provided doesn't match."
            "[/yellow]"
        )
        if not _confirm("Continue anyway?", default=False, mode=mode, consequential=True):
            sys.exit(1)

    path = auth.save_user_token(token)
    console.print(f"[green]✓ Token stored at: {path}[/green]")


def _login_run_migration_prompt(
    legacy_files: List[Tuple[str, Path]], mode: str,
) -> None:
    """Surface the legacy-tokens migration prompt before the browser-flow.

    The prompt is informational, not blocking — even if the user
    declines, we still proceed to the browser-flow. The point is to
    explain why they're about to log in and let them know the legacy
    files will keep working but become inert (per-user tokens take
    precedence at publish time).
    """
    names = ", ".join(name for name, _ in legacy_files)
    console.print(
        f"\n[yellow]Detected legacy per-toolkit tokens for:[/yellow] {names}"
    )
    console.print(
        "Generating a per-user token will consolidate authentication. "
        "The legacy files will remain on disk but the per-user token "
        "takes precedence at publish time. To remove the legacy files "
        "later, run [cyan]toolbase logout --clean-legacy[/cyan]."
    )

    proceed = _confirm(
        "Generate a per-user token now?",
        default=True,
        mode=mode,
    )
    if not proceed:
        console.print(
            "[dim]Skipped. Re-run [cyan]toolbase login[/cyan] anytime to "
            "do this later.[/dim]"
        )
        sys.exit(0)


def _login_browser_flow(mode: str) -> None:
    """Run the browser-flow login dance. Stores the resulting per-user token."""
    from . import auth

    if mode == "skip":
        # The browser-flow is interactive by definition; in non-TTY
        # / no-input mode there's no human to approve. Surface the
        # workaround flag.
        raise click.UsageError(
            "Cannot run the browser-flow login non-interactively. "
            "Generate a per-user token at "
            "https://toolbase-ai.com/loadout/cli-tokens and pass it via "
            "--token <token>."
        )

    web_base = os.environ.get("TOOLBASE_WEB_URL") or "https://toolbase-ai.com"
    flow = auth.BrowserFlow(web_base=web_base)

    # We don't know the bound port until run() picks one. Print the URL
    # template now so a headless user knows what's about to happen.
    console.print(
        "\n[bold blue]Opening browser for Toolbase login...[/bold blue]"
    )
    console.print(
        "[dim]If your browser doesn't open automatically, the CLI will "
        "print the URL below.[/dim]"
    )
    console.print(
        "[dim]Waiting for approval (timeout: "
        f"{int(auth.BROWSER_FLOW_TIMEOUT_S)}s). Press Ctrl-C to cancel.[/dim]\n"
    )

    try:
        result = flow.run()
    except KeyboardInterrupt:
        console.print("\n[yellow]Login cancelled.[/yellow]")
        sys.exit(130)

    if result.timed_out:
        console.print(
            "[red]✗ Login timed out. No token was saved.[/red]"
        )
        console.print(
            "Try again, or generate a token manually at "
            "[link]https://toolbase-ai.com/loadout/cli-tokens[/link] and pass "
            "it via [cyan]--token <token>[/cyan]."
        )
        sys.exit(1)

    if result.denied:
        console.print(
            "[yellow]Login denied. No token was saved.[/yellow]"
        )
        sys.exit(1)

    if result.error:
        console.print(f"[red]✗ Login failed: {result.error}[/red]")
        sys.exit(1)

    if not result.token:
        console.print(
            "[red]✗ Login completed but no token was returned. "
            "Please try again.[/red]"
        )
        sys.exit(1)

    if not auth.is_user_token(result.token):
        # Defense in depth — the website should never send anything else,
        # but if it does we want a clear error rather than silently
        # storing a malformed token.
        console.print(
            "[red]✗ The website returned an unexpected token format.[/red]"
        )
        console.print("[dim]Expected tb_user_... prefix.[/dim]")
        sys.exit(1)

    path = auth.save_user_token(result.token)
    console.print(f"\n[green]✓ Logged in. Token stored at: {path}[/green]")
    console.print(
        "Run [cyan]tb whoami[/cyan] to verify, or [cyan]tb publish[/cyan] "
        "from any toolkit you own or collaborate on."
    )


# ────────────────────────────────────────────────────────────────────────
# `toolbase project` — manage project-local state.
#
# A project is any directory with a ``.toolbase/``. Walk-upward discovery
# makes any subdirectory of a project a project member too. ``tb use`` in
# a project records its toolkit version in the project's loadout, so
# different projects can choose different versions of the same toolkit
# without conflict. ``tb install`` records nothing — it only places bits
# in the shared cache.
#
# Most users will never run ``tb project init`` explicitly — ``tb
# install`` in a non-project dir prompts (TTY) "create .toolbase/
# here?" and does it for them. This subcommand is the explicit
# alternative for scripts / CI that want to seed the dir up-front.
# ────────────────────────────────────────────────────────────────────────


@main.group()
def project():
    """Manage project-local Toolbase manifests."""
    pass


@project.command(name="init")
@click.option(
    "--path", "target_path",
    type=click.Path(file_okay=False, resolve_path=False),
    default=None,
    help="Directory to initialize (default: cwd).",
)
@_interactive_options
def project_init(target_path, yes, no_, no_input):
    """Create ``.toolbase/`` in this directory, marking it a project.

    Idempotent — if a project already exists at the target, prints
    where it is and exits cleanly. The directory starts empty; state
    lands in it as you activate toolkits and choose versions.
    """
    mode = _resolve_prompt_mode(yes, no_, no_input)

    target = Path(target_path) if target_path else Path.cwd()
    target = target.resolve()
    if not target.exists():
        console.print(
            f"[red]✗ Target directory does not exist: {target}[/red]"
        )
        sys.exit(1)
    if not target.is_dir():
        console.print(f"[red]✗ Not a directory: {target}[/red]")
        sys.exit(1)

    from .envs import project_manifest_path as _project_manifest_path

    tb_dir = _project_manifest_path(target).parent
    if tb_dir.is_dir():
        console.print(
            f"[yellow]Project already initialized.[/yellow] "
            f"Directory at: {tb_dir}"
        )
        return

    _materialize_project_dir(target)
    console.print(
        f"[green]✓[/green] Initialized toolbase project at "
        f"[cyan]{target}[/cyan]"
    )
    console.print(f"  Directory: [dim]{tb_dir}[/dim]")
    console.print(
        "\nActivate toolkits with [cyan]tb activate <name>[/cyan] and "
        "choose versions with [cyan]tb use <name>@<version>[/cyan] from "
        "inside this directory."
    )



@main.command()
@click.option(
    '--clean-legacy', is_flag=True, default=False,
    help='Also remove ~/.toolbase/<toolkit>/token files (legacy per-toolkit tokens).',
)
@_interactive_options
def logout(clean_legacy, yes, no_, no_input):
    """
    Sign out and remove the local CLI token.

    Deletes ~/.toolbase/token (per-user). Best-effort revokes the
    token on the backend (the local file is removed regardless of
    network success). Pass --clean-legacy to also remove any leftover
    ~/.toolbase/<toolkit>/token files from the pre-per-user-token era.
    """
    from . import auth

    mode = _resolve_prompt_mode(yes, no_, no_input)
    user_token = auth.load_user_token()

    if user_token is None and not clean_legacy:
        legacy = auth.find_legacy_token_files()
        if legacy:
            console.print(
                "[yellow]No per-user token found, but legacy per-toolkit "
                "tokens exist:[/yellow] " + ", ".join(n for n, _ in legacy)
            )
            console.print(
                "Run [cyan]toolbase logout --clean-legacy[/cyan] to remove them."
            )
        else:
            console.print("[dim]Already logged out.[/dim]")
        return

    if user_token is not None:
        # Best-effort backend revocation. If the user has many tokens and
        # we don't know which one this is, we can't supply a token_id —
        # the backend resolves the bearer token to its own row. Some
        # backend designs accept "DELETE /cli-tokens/me" or similar; the
        # current shipped contract is "DELETE /cli-tokens/<id>" only,
        # so without a stored id we skip the API call. The local file
        # delete still happens and the user can revoke from the website.
        # If telemetry shows people want better revocation here, we can
        # add a "DELETE /cli-tokens/current" or store the id on save.
        if auth.delete_user_token():
            console.print(
                f"[green]✓ Removed per-user token: {auth.USER_TOKEN_PATH}[/green]"
            )
            console.print(
                "[dim]To revoke this token on the server side too, visit "
                "[link]https://toolbase-ai.com/loadout/cli-tokens[/link].[/dim]"
            )

    if clean_legacy:
        legacy = auth.find_legacy_token_files()
        if not legacy:
            console.print("[dim]No legacy per-toolkit tokens to remove.[/dim]")
        else:
            names = ", ".join(n for n, _ in legacy)
            if not _confirm(
                f"Remove legacy tokens for: {names}?",
                default=True,
                mode=mode,
                consequential=True,
            ):
                console.print("[dim]Skipped legacy cleanup.[/dim]")
                return
            removed = auth.delete_legacy_token_files()
            console.print(
                f"[green]✓ Removed {len(removed)} legacy token "
                f"file{'s' if len(removed) != 1 else ''}: "
                f"{', '.join(removed)}[/green]"
            )


@main.command()
def whoami():
    """
    Show which account the current CLI token belongs to.

    Hits the registry's whoami endpoint with whatever token is stored
    locally. Useful sanity check ("am I about to publish as the right
    account?").
    """
    from . import auth

    # Stale-token pre-flight (post-2026-05-15 rollover). Catches the
    # case where a user still has an tb_user_ token in
    # ~/.toolbase/token and would otherwise see an opaque 401 from
    # the backend.
    _abort_if_stored_token_is_retired()

    token = auth.load_user_token()
    if token is None:
        # Fall back to looking at legacy per-toolkit tokens — at least
        # tell the user something useful about what's authenticated.
        legacy = auth.find_legacy_token_files()
        if legacy:
            names = ", ".join(n for n, _ in legacy)
            console.print(
                "[yellow]Not logged in with a per-user token.[/yellow]"
            )
            console.print(
                f"You have legacy per-toolkit tokens for: {names}."
            )
            console.print(
                "Run [cyan]toolbase login[/cyan] to consolidate to a "
                "per-user token."
            )
        else:
            console.print("[yellow]Not logged in.[/yellow]")
            console.print(
                "Run [cyan]toolbase login[/cyan] to authenticate."
            )
        sys.exit(1)

    info = auth.whoami(token)
    if info is None:
        console.print(
            "[red]✗ Could not reach the registry, or the stored token "
            "is invalid.[/red]"
        )
        console.print(
            "Run [cyan]toolbase login[/cyan] to refresh your token, "
            "or check your network connection."
        )
        sys.exit(1)

    email = info.get("email") or "(unknown)"
    name = info.get("name") or info.get("display_name") or ""
    auth_method = info.get("auth_method") or "(unknown)"
    uid = info.get("uid") or info.get("user_id") or ""

    console.print(f"\n[bold]Logged in as:[/bold] {email}")
    if name:
        console.print(f"  Display name: {name}")
    if uid:
        console.print(f"  User ID:      [dim]{uid}[/dim]")
    console.print(f"  Auth method:  {auth_method}")
    console.print(
        f"  Token file:   [dim]{auth.USER_TOKEN_PATH}[/dim]\n"
    )


# ────────────────────────────────────────────────────────────────────────
# `toolbase config` group — Phase 3C-1 file-canonical config management
# ────────────────────────────────────────────────────────────────────────

@main.group()
def config():
    """Manage per-toolkit configuration files.

    Configuration for each installed toolkit lives at
    ~/.toolbase/config/<toolkit>.yaml. These commands view and
    mutate that file. Hand-editing the file directly is also fully
    supported — the file is canonical.
    """
    pass


def _resolve_toolkit_for_config(toolkit_name: str):
    """Common helper: load toolkit.yaml + parsed schema (or None).

    Returns ``(toolkit_yaml_path, schema_or_None)`` for a given
    installed toolkit. ``schema`` is None if the toolkit has no
    ``config:`` block. Errors out (sys.exit 1) if the toolkit isn't
    installed.
    """
    from .setup import parse_config_block
    from .setup.runner import _resolve_toolkit_dir

    try:
        toolkit_dir = _resolve_toolkit_dir(toolkit_name, None)
    except RuntimeError:
        console.print(
            f"[red]✗ Toolkit '{toolkit_name}' is not installed.[/red]"
        )
        console.print(
            f"Run [cyan]toolbase install {toolkit_name}[/cyan] first."
        )
        sys.exit(1)

    yaml_path = toolkit_dir / "toolkit.yaml"
    if not yaml_path.exists():
        console.print(
            f"[red]✗ {yaml_path} is missing — broken install.[/red]"
        )
        sys.exit(1)

    try:
        with open(yaml_path, "r") as f:
            data = yaml.safe_load(f) or {}
    except Exception as e:
        console.print(f"[red]✗ Could not read {yaml_path}: {e}[/red]")
        sys.exit(1)

    raw_block = data.get("config")
    if not raw_block:
        return yaml_path, None

    try:
        schema = parse_config_block(raw_block)
    except Exception as e:
        console.print(
            f"[yellow]Warning: {toolkit_name}'s config: block is "
            f"malformed: {e}[/yellow]"
        )
        return yaml_path, None
    return yaml_path, schema


def _layer_option(f):
    """Decorator: add ``--layer``/``--user``/``--project`` to a config command.

    Resolves to a single ``layer_flag: Optional[str]`` kwarg with value
    ``"user"``, ``"project"``, or ``None`` (delegate to context-based
    default). Mutually exclusive — passing more than one is a usage error.
    """
    f = click.option(
        "--project", "-p", "layer_project", is_flag=True, default=False,
        help="Target this project's committed layer (the default).",
    )(f)
    f = click.option(
        "--user", "-u", "layer_user", is_flag=True, default=False,
        help="Target the user layer.",
    )(f)
    f = click.option(
        "--private", "layer_private", is_flag=True, default=False,
        help=(
            "Target this project's gitignored layer: "
            "config/<toolkit>.local.yaml — machine truth like absolute "
            "tool paths. Wins over the committed project layer."
        ),
    )(f)
    f = click.option(
        "--layer", "layer_explicit",
        type=click.Choice([SCOPE_USER, SCOPE_PROJECT, SCOPE_PRIVATE]),
        default=None,
        help=(
            "Target a specific layer (alternative to "
            "--user/--project/--private)."
        ),
    )(f)
    return f


def _resolve_config_layer(
    *,
    layer_explicit: Optional[str],
    layer_user: bool,
    layer_project: bool,
    layer_private: bool = False,
    default_context: str = "auto",
) -> Tuple[str, Optional[Path]]:
    """Resolve the per-command effective layer.

    Returns ``(layer, project_root)`` where ``project_root`` is non-None
    iff the resolved layer is ``"project"``.

    Priority:
        1. Explicit ``--layer user|project`` flag.
        2. Explicit ``--user`` / ``--project`` flag.
        3. Default: the cwd's project -- the nearest ``.toolbase/`` above the
           cwd, or the cwd itself with ``.toolbase/`` created there. Config
           is project-first; pass ``--user`` for the user-wide layer.
    """
    # Conflicts: at most one explicit choice.
    explicit = []
    if layer_explicit is not None:
        explicit.append(layer_explicit)
    if layer_user:
        explicit.append("user")
    if layer_project:
        explicit.append("project")
    if layer_private:
        explicit.append(SCOPE_PRIVATE)
    if len(explicit) > 1:
        raise click.UsageError(
            "--layer / --user / --project / --private are mutually exclusive."
        )

    if explicit:
        layer = explicit[0]
    else:
        # Default: the cwd's project (create .toolbase/ if there's none
        # above, mirroring `tb activate` / `tb install -p`). --user targets
        # the user layer.
        return SCOPE_PROJECT, _cwd_project_root()

    # Explicit layer specified. "private" is project-scoped too — same
    # root discovery, different (gitignored) file.
    if layer in (SCOPE_PROJECT, SCOPE_PRIVATE):
        return layer, _cwd_project_root()
    return SCOPE_USER, None


@config.command(name="path")
@click.argument("toolkit_name")
@_layer_option
def config_path_cmd(toolkit_name, layer_explicit, layer_user, layer_project, layer_private):
    """Print the absolute path to a toolkit's config file.

    Defaults to the active layer for the current context (project layer
    in a project, user layer in default-project). Override with
    ``--user``, ``--project``, or ``--layer user|project``.
    """
    from .setup import config_path as _cfg_path
    _resolve_toolkit_for_config(toolkit_name)  # exits if not installed
    layer, project_root = _resolve_config_layer(
        layer_explicit=layer_explicit,
        layer_user=layer_user, layer_project=layer_project,
        layer_private=layer_private,
    )
    print(_cfg_path(toolkit_name, layer=layer, project_root=project_root))


@config.command(name="show")
@click.argument("toolkit_name")
@_layer_option
def config_show(toolkit_name, layer_explicit, layer_user, layer_project, layer_private):
    """Show a toolkit's effective configuration.

    Default (no flags): merged view of user + project layers, with each
    key annotated by which layer it came from. Project overrides user
    key-by-key; both override the config a container toolkit's image
    provides.

    With ``--layer user|project`` (or ``--user``/``--project``): just
    that layer's stored values, no merging.

    Secrets are masked. The ``<NEEDS VALUE>`` sentinel surfaces as-is.
    """
    from .setup import (
        config_path as _cfg_path,
        load_config,
        NEEDS_VALUE_SENTINEL,
    )

    _yaml_path, schema = _resolve_toolkit_for_config(toolkit_name)
    from .envs.container import image_config_for_slot
    image_body = image_config_for_slot(_yaml_path.parent)
    secret_fields = set()
    if schema:
        secret_fields = {
            f.name for f in schema.fields if f.type == "secret"
        }

    # Detect whether the user asked for a single layer or the merged view.
    explicit_layer: Optional[str] = None
    if layer_explicit is not None:
        explicit_layer = layer_explicit
    elif layer_user:
        explicit_layer = "user"
    elif layer_project:
        explicit_layer = "project"

    def _fmt_value(key: str, value: Any) -> str:
        if key in secret_fields and value and value != NEEDS_VALUE_SENTINEL:
            return "[dim]<set>[/dim]"
        if value == NEEDS_VALUE_SENTINEL:
            return f"[yellow]{value}[/yellow]"
        if isinstance(value, str):
            return value
        return repr(value)

    if explicit_layer is not None:
        # Single-layer view — same shape as 3C-1, no annotation.
        if explicit_layer == "project":
            project_root, _source = _resolve_active_project_root()
            cfg_file = _cfg_path(
                toolkit_name, layer="project", project_root=project_root,
            )
            data = load_config(
                toolkit_name, layer="project", project_root=project_root,
            )
        else:
            cfg_file = _cfg_path(toolkit_name, layer="user")
            data = load_config(toolkit_name, layer="user")

        if not cfg_file.exists():
            console.print(
                f"[yellow]No {explicit_layer}-layer config file yet for "
                f"{toolkit_name}.[/yellow] ({cfg_file})"
            )
            return

        console.print(
            f"\n[bold]{toolkit_name}[/bold] [dim]({explicit_layer} layer: "
            f"{cfg_file})[/dim]\n"
        )
        # Skip the schema_version envelope from the displayed body —
        # it's stamped on save but isn't a config value.
        body = {k: v for k, v in data.items() if k != "schema_version"}
        if not body:
            console.print("  [dim](empty)[/dim]")
            return
        for key, value in body.items():
            console.print(
                f"  [cyan]{key}[/cyan]: {_fmt_value(key, value)}"
            )
        return

    # Default: merged view with per-key layer annotations.
    project_root, source = _resolve_active_project_root()
    user_file = _cfg_path(toolkit_name, layer="user")
    project_file = _cfg_path(
        toolkit_name, layer="project", project_root=project_root,
    )

    user_data = load_config(toolkit_name, layer="user")
    project_data = load_config(
        toolkit_name, layer="project", project_root=project_root,
    )

    # Strip schema_version envelopes before merging.
    user_body = {k: v for k, v in user_data.items() if k != "schema_version"}
    project_body = {
        k: v for k, v in project_data.items() if k != "schema_version"
    }

    if not user_body and not project_body and not image_body:
        console.print(
            f"[yellow]No config file yet for {toolkit_name}.[/yellow]"
        )
        console.print(f"  User layer:    {user_file}")
        console.print(f"  Project layer: {project_file}")
        if schema and schema.fields:
            console.print(
                "\nRun [cyan]toolbase config edit "
                f"{toolkit_name}[/cyan] to create one, or set fields "
                "individually with [cyan]config set[/cyan]."
            )
        return

    # Merge for display order: union of keys, project values winning.
    # Order: user keys first (in file order), then project-only keys,
    # then any schema-declared fields that aren't stored anywhere
    # (they fall through to the schema default at serve time).
    all_keys: List[str] = list(user_body.keys())
    for k in project_body:
        if k not in all_keys:
            all_keys.append(k)
    for k in image_body:
        if k not in all_keys:
            all_keys.append(k)
    schema_fields_by_name = (
        {f.name: f for f in schema.fields} if schema else {}
    )
    for k in schema_fields_by_name:
        if k not in all_keys and schema_fields_by_name[k].default is not None:
            all_keys.append(k)

    project_label = "default-project" if source == "fallback" else "project"
    console.print(f"\n[bold]{toolkit_name}[/bold]")
    console.print(f"  user layer:    [dim]{user_file}[/dim]")
    console.print(
        f"  {project_label} layer: [dim]{project_file}[/dim]"
    )
    console.print()

    from .setup.schema import value_has_template
    from .setup.declarative import _expand_default_template

    for key in all_keys:
        if key in project_body:
            value = project_body[key]
            layer_tag = "project"
        elif key in user_body:
            value = user_body[key]
            layer_tag = "user"
        elif key in image_body:
            value = image_body[key]
            layer_tag = "image"
        else:
            # Falls through to schema default. Show the default itself
            # plus the resolved value if it's a template — so the user
            # can see what serve will inject.
            value = schema_fields_by_name[key].default
            layer_tag = "schema default"
        # If the value is a template, append its current expansion so
        # users see what serve will see. (Stored templates in user /
        # project layers also get this treatment.)
        rendered = _fmt_value(key, value)
        if isinstance(value, str) and value_has_template(value):
            try:
                expanded = _expand_default_template(
                    value, project_root=project_root,
                )
                rendered = f"{value}  [dim]→ {expanded}[/dim]"
            except Exception:
                pass  # keep the raw template if expansion errors
        console.print(
            f"  [cyan]{key}[/cyan]: {rendered}  "
            f"[dim]# from {layer_tag}[/dim]"
        )


@config.command(name="edit")
@click.argument("toolkit_name")
@_layer_option
def config_edit(toolkit_name, layer_explicit, layer_user, layer_project, layer_private):
    """Open the toolkit's config file in $EDITOR.

    Defaults to the project layer in a project context, the user layer
    in default-project context. Override with ``--user``, ``--project``,
    or ``--layer user|project``.

    If the file doesn't exist yet, a template is dropped first so the
    user lands in a populated buffer. Falls back to nano then vi if
    $EDITOR isn't set.
    """
    from .setup import (
        config_path as _cfg_path,
        load_config,
        save_config,
        parse_config_block,
        NEEDS_VALUE_SENTINEL,
    )

    _resolve_toolkit_for_config(toolkit_name)  # validates install
    layer, project_root = _resolve_config_layer(
        layer_explicit=layer_explicit,
        layer_user=layer_user, layer_project=layer_project,
        layer_private=layer_private,
    )
    cfg_file = _cfg_path(
        toolkit_name, layer=layer, project_root=project_root,
    )

    # Drop a template if the file doesn't exist yet. Templates are only
    # populated against the toolkit's declared schema for the user layer
    # — the project layer is meant for sparse overrides, so we leave it
    # empty (a comment hint is enough).
    if not cfg_file.exists():
        if layer == "user":
            _yaml_path, schema = _resolve_toolkit_for_config(toolkit_name)
            if schema:
                existing = load_config(toolkit_name, layer=layer)
                for f in schema.fields:
                    if f.name in existing:
                        continue
                    if f.default is not None:
                        existing[f.name] = f.default
                    elif f.required:
                        existing[f.name] = NEEDS_VALUE_SENTINEL
                save_config(
                    toolkit_name, existing,
                    layer=layer, project_root=project_root,
                )
            else:
                cfg_file.parent.mkdir(parents=True, exist_ok=True)
                cfg_file.touch()
                try:
                    os.chmod(cfg_file, 0o600)
                except (OSError, NotImplementedError):
                    pass
        else:
            # Project layer: drop an empty schema-versioned file with a
            # header comment hint. Users add only the keys they want to
            # override.
            save_config(
                toolkit_name, {},
                layer="project", project_root=project_root,
                header_comment=(
                    f"Project-layer config for {toolkit_name}.\n"
                    "Only fields set here override the user layer; "
                    "other fields fall through to ~/.toolbase/config/."
                ),
            )

    editor = os.environ.get("EDITOR") or shutil.which("nano") or shutil.which("vi")
    if not editor:
        console.print(
            "[red]✗ No editor available.[/red] Set [cyan]$EDITOR[/cyan] "
            "or install nano/vi."
        )
        console.print(f"You can edit the file directly at: {cfg_file}")
        sys.exit(1)

    try:
        subprocess.call([editor, str(cfg_file)])
    except Exception as e:
        console.print(f"[red]✗ Editor failed: {e}[/red]")
        sys.exit(1)


@config.command(name="set")
@click.argument("toolkit_name")
@click.argument("key")
@click.argument("value")
@_layer_option
def config_set(
    toolkit_name, key, value,
    layer_explicit, layer_user, layer_project, layer_private,
):
    """Set one config field on a toolkit (preserves other fields/comments).

    Default target layer:
        - In a project context (``.toolbase/`` discovered upward, or
          ``--project-dir`` override): the *project* layer. Smaller
          diffs in git, clearer intent — the project layer file is
          created with just this one key if it didn't exist.
        - In default-project context (no project anywhere upward): the
          *user* layer.

    Override with ``--user``, ``--project``, or ``--layer user|project``.
    """
    from .setup import (
        config_path as _cfg_path,
        coerce_value,
        set_config_value,
        ConfigError,
    )

    _yaml_path, schema = _resolve_toolkit_for_config(toolkit_name)

    parsed: object = value
    if schema is not None:
        field = schema.field_by_name(key)
        if field is None:
            console.print(
                f"[yellow]Warning: {key!r} is not declared in "
                f"{toolkit_name}'s config: schema. Storing as a raw "
                "string anyway.[/yellow]"
            )
        else:
            try:
                parsed = coerce_value(field, value)
            except ConfigError as e:
                console.print(f"[red]✗ {e}[/red]")
                sys.exit(1)

    layer, project_root = _resolve_config_layer(
        layer_explicit=layer_explicit,
        layer_user=layer_user, layer_project=layer_project,
        layer_private=layer_private,
    )
    cfg_written = set_config_value(
        toolkit_name, key, parsed,
        layer=layer, project_root=project_root,
    )
    if layer == SCOPE_PRIVATE:
        # config/ sits one level below .toolbase/ — keep the private
        # layer out of git the same way editable pins are.
        _ensure_toolbase_gitignore(cfg_written.parent.parent)
    cfg_file = _cfg_path(
        toolkit_name, layer=layer, project_root=project_root,
    )
    console.print(
        f"[green]✓[/green] {toolkit_name}.{key} set in {layer} layer "
        f"[dim]({cfg_file})[/dim]"
    )


@config.command(name="unset")
@click.argument("toolkit_name")
@click.argument("key")
@_layer_option
def config_unset(
    toolkit_name, key,
    layer_explicit, layer_user, layer_project, layer_private,
):
    """Remove one config field from a toolkit's config file.

    Same default-layer rules as ``config set``.
    """
    from .setup import unset_config_value

    _resolve_toolkit_for_config(toolkit_name)
    layer, project_root = _resolve_config_layer(
        layer_explicit=layer_explicit,
        layer_user=layer_user, layer_project=layer_project,
        layer_private=layer_private,
    )
    removed = unset_config_value(
        toolkit_name, key, layer=layer, project_root=project_root,
    )
    if removed:
        console.print(
            f"[green]✓[/green] removed {toolkit_name}.{key} from "
            f"{layer} layer"
        )
    else:
        console.print(
            f"[yellow]No such field {key!r} in {toolkit_name}'s "
            f"{layer}-layer config.[/yellow]"
        )


def _render_config_scaffold(toolkit_name: str, schema, source_path: Path) -> str:
    """Build a commented YAML scaffold for a toolkit's `config:` block.

    Required-no-default fields land as ``<NEEDS VALUE>`` (the same
    sentinel ``run_install_setup`` writes for skipped-required); fields
    with defaults get the default; optional-no-default fields are
    commented out so the user sees the schema without committing to a
    value. Each field gets its declared description as a comment above.
    """
    NEEDS_VALUE = "<NEEDS VALUE>"

    def _yaml_repr(v):
        # Inline YAML scalar suitable for `key: <value>`. Booleans must
        # come before ints in the isinstance chain (True is also an int).
        # For everything else we round-trip through a single-entry
        # mapping and return only the value side: ``yaml.safe_dump`` on
        # a bare scalar appends a ``\n...`` document-end marker that the
        # previous ``.strip()`` only partially removed (the trailing
        # newline, not the marker itself), corrupting the scaffolded
        # file into a multi-document stream that ``yaml.safe_load``
        # later refuses with "expected a single document in the stream"
        # — and at serve time the orchestrator drops the toolkit with a
        # "config incomplete" message, the user sees Claude Code report
        # "Failed to reconnect: -32000", and nothing actually works.
        # Round-tripping ``{"k": v}`` yields ``"k: <value>\n"`` with no
        # end marker.
        if v is None:
            return "null"
        if isinstance(v, bool):
            return "true" if v else "false"
        import yaml as _y
        dumped = _y.safe_dump({"k": v}, default_flow_style=False).rstrip()
        # ``"k: <value>"`` — split off the key and return only the value.
        return dumped.split(":", 1)[1].strip()

    lines: List[str] = []
    lines.append(f"# Toolkit config for `{toolkit_name}`.")
    lines.append(f"# Schema source: {source_path}")
    lines.append(
        "# Edit this file directly, or use `tb config set <toolkit> "
        "<field> <value>`."
    )
    lines.append("schema_version: 1")
    lines.append("")

    for field in schema.fields:
        if field.description:
            for ln in field.description.splitlines():
                lines.append(f"# {ln}" if ln.strip() else "#")
        if field.required and field.default is None:
            lines.append("# REQUIRED — set before running `tb serve`.")
            lines.append(f"{field.name}: {NEEDS_VALUE}")
        elif field.required:
            lines.append(f"# REQUIRED (default: {field.default!r}).")
            lines.append(f"{field.name}: {_yaml_repr(field.default)}")
        elif field.default is not None:
            lines.append(f"# Optional (default: {field.default!r}).")
            lines.append(f"{field.name}: {_yaml_repr(field.default)}")
        else:
            lines.append("# Optional. Uncomment and set a value to override.")
            lines.append(f"# {field.name}:")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


@config.command(name="init")
@click.argument("toolkit_name")
@_layer_option
@click.option(
    "--force", "-f", is_flag=True, default=False,
    help="Overwrite an existing config file.",
)
def config_init(
    toolkit_name, layer_explicit, layer_user, layer_project, layer_private, force,
):
    """Scaffold a commented YAML config file from the toolkit's ``config:`` schema.

    Same default-layer rules as ``tb config set`` — writes to the project
    layer when one exists, otherwise the user layer. Pass ``--user`` or
    ``--project`` to target a specific layer. Refuses to overwrite an
    existing file unless ``--force`` is set.

    Generated fields:
        - required + no default  →  ``<NEEDS VALUE>`` placeholder
        - required + default     →  the default value
        - optional + default     →  the default value
        - optional + no default  →  commented-out key (uncomment to override)

    Each field gets its declared description as a comment above.
    """
    from .setup import config_path as _cfg_path

    yaml_path, schema = _resolve_toolkit_for_config(toolkit_name)
    if schema is None or not schema.fields:
        console.print(
            f"[dim]{toolkit_name} has no config: schema. Nothing to "
            "scaffold.[/dim]"
        )
        return

    layer, project_root = _resolve_config_layer(
        layer_explicit=layer_explicit,
        layer_user=layer_user, layer_project=layer_project,
        layer_private=layer_private,
    )
    out_path = _cfg_path(
        toolkit_name, layer=layer, project_root=project_root,
    )
    if out_path.exists() and not force:
        console.print(
            f"[red]✗ {out_path} already exists.[/red] Pass [cyan]--force[/cyan] "
            "to overwrite, or edit it with [cyan]tb config edit "
            f"{toolkit_name}[/cyan]."
        )
        sys.exit(1)

    text = _render_config_scaffold(toolkit_name, schema, yaml_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(out_path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, out_path)
    try:
        os.chmod(out_path, 0o600)
    except (OSError, NotImplementedError):
        pass

    console.print(
        f"[green]✓[/green] Scaffolded {layer}-layer config for "
        f"{toolkit_name} at [dim]{out_path}[/dim]"
    )
    if any(f.required and f.default is None for f in schema.fields):
        required = [
            f.name for f in schema.fields
            if f.required and f.default is None
        ]
        console.print(
            f"  [yellow]Fill in required fields before `tb serve`:[/yellow] "
            + ", ".join(required)
        )


@config.command(name="validate")
@click.argument("toolkit_name")
def config_validate(toolkit_name):
    """Check that all required fields are filled in and types are correct."""
    from .setup import load_state_config

    _yaml_path, schema = _resolve_toolkit_for_config(toolkit_name)
    if schema is None or not schema.fields:
        console.print(
            f"[dim]{toolkit_name} has no config: schema. Nothing to "
            "validate.[/dim]"
        )
        return

    # Validate the merged user+project view — same view the orchestrator
    # uses at serve startup.
    from .envs.container import image_config_for_slot
    project_root, _source = _resolve_active_project_root()
    resolution = load_state_config(
        toolkit_name, schema, project_root=project_root,
        base_layer=image_config_for_slot(_yaml_path.parent),
    )
    if resolution.ok:
        n = len(resolution.state_config)
        console.print(
            f"[green]✓[/green] {toolkit_name} config is valid "
            f"({n} field{'s' if n != 1 else ''})"
        )
        return

    console.print(f"[red]✗ {toolkit_name} config is incomplete:[/red]")
    if resolution.missing_required:
        console.print(
            "  Missing required: "
            + ", ".join(resolution.missing_required)
        )
    for name, err in resolution.invalid:
        console.print(f"  Invalid {name}: {err}")
    sys.exit(1)


@main.command()
@click.argument("toolkit_name")
@click.option(
    "--reset", is_flag=True, default=False,
    help=(
        "Delete the toolkit's config file before re-running setup. "
        "Useful when credentials change or you want a fresh start."
    ),
)
@click.option(
    "--check", is_flag=True, default=False,
    help=(
        "Run validate(ctx) only; don't run setup(ctx). Useful to "
        "diagnose why a toolkit refuses to serve."
    ),
)
@_interactive_options
def setup(toolkit_name, reset, check, yes, no_, no_input):
    """
    Run a toolkit's setup.py script.

    Tier-2 toolkits (those with a setup.py at root) use this command to
    run their interactive setup flow. Use it to:

    \b
    - Re-run setup after install (e.g., new credentials needed)
    - Run setup that was skipped during install (--no-prompt mode)
    - Trigger setup-script logic like data downloads

    \b
    Examples:
        toolbase setup aster              # run setup.py::setup(ctx)
        toolbase setup aster --reset      # clear config, re-run setup
        toolbase setup aster --check      # run validate(ctx) only
    """
    from .setup import (
        run_setup_script, validate_setup_script,
        run_install_setup, parse_config_block,
        delete_config, config_path,
    )
    from .setup.runner import SetupResult, _resolve_toolkit_dir

    if reset and check:
        raise click.UsageError("--reset and --check are mutually exclusive.")

    mode = _resolve_prompt_mode(yes, no_, no_input)

    try:
        toolkit_dir = _resolve_toolkit_dir(toolkit_name, None)
    except RuntimeError:
        console.print(
            f"[red]✗ Toolkit '{toolkit_name}' is not installed.[/red]"
        )
        console.print(
            f"Run [cyan]toolbase install {toolkit_name}[/cyan] first."
        )
        sys.exit(1)

    setup_py_file = toolkit_dir / "setup.py"

    # ── --check mode ──────────────────────────────────────────────
    if check:
        if not setup_py_file.exists():
            console.print(
                f"[dim]{toolkit_name} has no setup.py; nothing to "
                "validate (Tier-1 toolkit).[/dim]"
            )
            return
        result = validate_setup_script(toolkit_name)
        if result.ok:
            console.print(
                f"[green]✓[/green] {toolkit_name}: validate(ctx) passed"
            )
            return
        console.print(
            f"[red]✗[/red] {toolkit_name}: validate(ctx) failed"
        )
        if result.message:
            console.print(f"  {result.message}")
        if result.log_path:
            console.print(f"  Full log: [cyan]{result.log_path}[/cyan]")
        sys.exit(1)

    # ── --reset mode ──────────────────────────────────────────────
    if reset:
        cfg = config_path(toolkit_name)
        if cfg.exists():
            confirm_msg = (
                f"Reset will delete {cfg} and re-run setup. Continue?"
            )
            if not _confirm(
                confirm_msg, default=False, mode=mode, consequential=True,
            ):
                console.print("[dim]Aborted.[/dim]")
                return
            delete_config(toolkit_name)
            console.print(f"[dim]Deleted {cfg}[/dim]")

    # ── run Tier 1 first if a config: block is declared ────────────
    yaml_path = toolkit_dir / "toolkit.yaml"
    if yaml_path.exists():
        try:
            with open(yaml_path) as f:
                toolkit_meta = yaml.safe_load(f) or {}
        except Exception:
            toolkit_meta = {}
        config_block = toolkit_meta.get("config")
        if config_block:
            try:
                schema = parse_config_block(config_block)
                run_install_setup(toolkit_name, schema, mode=mode)
            except Exception as e:
                console.print(
                    f"[yellow]Tier-1 declarative setup raised: {e}. "
                    "Continuing to setup.py.[/yellow]"
                )

    # ── run Tier 2 (setup.py) if present ───────────────────────────
    if not setup_py_file.exists():
        console.print(
            f"[dim]{toolkit_name} has no setup.py; Tier-1 setup "
            "complete (or no-op if no config: block).[/dim]"
        )
        return

    console.print(f"Running [cyan]{toolkit_name}[/cyan] setup script...")
    result = run_setup_script(toolkit_name, prompt_mode=mode)

    if result.ok:
        console.print(
            f"[green]✓[/green] {toolkit_name} setup complete."
        )
        return

    # Failure
    console.print(f"[red]✗[/red] {toolkit_name} setup failed.")
    if result.message:
        console.print(f"  {result.message}")
    if result.traceback:
        # Show a short summary; full traceback goes to log file.
        first_lines = result.traceback.strip().splitlines()
        if first_lines:
            console.print(f"  {first_lines[-1]}")
    if result.log_path:
        console.print(f"  Full log: [cyan]{result.log_path}[/cyan]")
    sys.exit(1)


@main.command()
@click.option(
    '--dry-run', is_flag=True,
    help='Validate and package, but skip auth and upload.',
)
@click.option(
    '--allow-version-decrease', 'allow_decrease', is_flag=True, default=False,
    help=(
        'Allow publishing a version lower than the latest already on the '
        'registry. Use only when you know what you are doing — most users '
        'should bump the version forward.'
    ),
)
@_interactive_options
def publish(dry_run, allow_decrease, yes, no_, no_input):
    """
    Publish toolkit to the Toolbase registry.

    Packages the current directory as a tarball and uploads it. Requires
    authentication via `toolbase login`. If the toolkit name has not
    yet been registered on the registry, prompts to register it on the
    spot (using metadata from toolkit.yaml), then uploads — so a brand-
    new toolkit can be shipped with just `toolbase login` + `toolbase
    publish`. Use `toolbase create` explicitly if you want to reserve
    a name without uploading code yet.

    \b
    Lifecycle:
        tb validate                 # check structure
        tb login                    # one-time, stores user token
        tb publish --dry-run        # local sanity check
        tb publish                  # ship it (auto-registers on first run)

    \b
    Examples:
        tb publish
        tb publish --dry-run
        tb publish -y               # auto-accept the registration prompt
        tb publish --allow-version-decrease   # rare; emergency rollbacks
    """
    import requests
    from rich.progress import Progress, SpinnerColumn, TextColumn

    mode = _resolve_prompt_mode(yes, no_, no_input)
    console.print("\n[bold blue]Publishing toolkit to Toolbase registry...[/bold blue]\n")

    # Step 1: Find and read toolkit.yaml
    yaml_path = Path.cwd() / 'toolkit.yaml'
    if not yaml_path.exists():
        console.print("[red]✗ Error: toolkit.yaml not found in current directory[/red]")
        console.print("Make sure you're in the toolkit root directory.")
        sys.exit(1)

    try:
        with open(yaml_path, 'r') as f:
            config = yaml.safe_load(f)
    except Exception as e:
        console.print(f"[red]✗ Error reading toolkit.yaml: {e}[/red]")
        sys.exit(1)

    toolkit_name = config.get('name')
    version = config.get('version')

    if not toolkit_name or not version:
        console.print("[red]✗ Error: toolkit.yaml must contain 'name' and 'version' fields[/red]")
        sys.exit(1)

    console.print(f"Toolkit: [bold]{toolkit_name}[/bold]")
    console.print(f"Version: [bold]{version}[/bold]\n")

    # Step 2: Validate toolkit structure
    console.print("Validating toolkit structure...")

    from .validation import validate_toolkit

    result = validate_toolkit(Path.cwd())
    if not result.is_valid:
        console.print("[red]✗ Validation failed:[/red]")
        for error in result.errors:
            console.print(f"  [red]•[/red] {error}")
        console.print("\nRun 'toolbase validate' for details.")
        sys.exit(1)

    console.print("[green]✓ Toolkit structure is valid[/green]\n")

    # Step 2b: Pre-flight version check against the registry. Catches the
    # two common ways to get bounced at upload: re-publishing an existing
    # version, and accidentally regressing the version number. Skip for
    # --dry-run (offline) and when the user explicitly asked for a
    # decrease via --allow-version-decrease.
    #
    # Side benefit: this GET also tells us whether the toolkit is
    # registered at all. A 404 here means "name not yet on the
    # registry"; we record that and chain a `POST /api/toolkits`
    # later, after building the tarball (Step 2c2).
    needs_registration = False
    if not dry_run:
        from .versioning import is_strictly_greater, max_version, suggest_next_version
        api_url_check = _api_url()
        try:
            r = requests.get(
                f"{api_url_check}/api/toolkits/{toolkit_name}", timeout=5,
            )
        except requests.exceptions.RequestException:
            r = None
        if r is not None and r.status_code == 404:
            needs_registration = True
        if r is not None and r.status_code == 200:
            try:
                tk_meta = r.json()
                versions = [
                    v.get("version") for v in tk_meta.get("versions") or []
                    if isinstance(v, dict) and v.get("version")
                ]
            except Exception:
                versions = []
            if version in versions:
                suggested = suggest_next_version(version) or "<bumped version>"
                console.print(
                    f"[red]✗ Version {version} already exists on the "
                    f"registry for {toolkit_name}.[/red]"
                )
                console.print(
                    f"Bump the version in [cyan]toolkit.yaml[/cyan] "
                    f"(e.g. [bold]version: {suggested}[/bold]) and re-run."
                )
                sys.exit(1)
            latest = max_version(versions)
            if latest:
                gt = is_strictly_greater(version, latest)
                if gt is False and not allow_decrease:
                    console.print(
                        f"[red]✗ Version {version} is not greater than "
                        f"the latest published version ({latest}).[/red]"
                    )
                    console.print(
                        "Pass [cyan]--allow-version-decrease[/cyan] if you "
                        "really need to publish an older version, or bump "
                        "the version in [cyan]toolkit.yaml[/cyan]."
                    )
                    sys.exit(1)
                if gt is False and allow_decrease:
                    # Telemetry: how often does this escape hatch fire?
                    # If never, deprecate the flag. If often, the rule
                    # was wrong.
                    from .logging.logger import get_logger
                    get_logger().log_event(
                        event="version_decrease_allowed",
                        toolkit=toolkit_name,
                        message=f"publishing {version} over latest {latest}",
                        level="warn",
                        from_version=latest,
                        to_version=version,
                    )
                    console.print(
                        f"[yellow]Warning: publishing {version} which is "
                        f"older than the registry's latest ({latest}). "
                        "Logged for telemetry.[/yellow]"
                    )
                if gt is None:
                    # Unparseable; not our place to block, registry will
                    # decide. Just warn.
                    console.print(
                        f"[yellow]Could not compare version {version} "
                        f"with registry's {latest} — proceeding anyway.[/yellow]"
                    )
        # If the request failed or returned non-200, fall through silently.
        # The registry itself is the final authority — it will reject on
        # upload if there's a real conflict.

    # Step 2c: Auto-register on first publish (closes issue #5).
    #
    # When the version pre-flight GET returned 404, the toolkit name
    # isn't yet registered. Prompt the user, then POST /api/toolkits
    # with metadata from toolkit.yaml so we don't bail out at upload
    # time with an opaque 404. Done before the tarball build so a
    # decline ("n") or registration collision (409) doesn't waste work.
    was_just_registered = False
    if needs_registration:
        was_just_registered = _publish_auto_register(
            toolkit_name=toolkit_name,
            version=version,
            config=config,
            mode=mode,
        )

    # Step 3: Create tarball. We do this before reading the token so that
    # `--dry-run` (whose whole purpose is "test the package without
    # uploading") doesn't require the user to have authenticated yet.
    console.print("Creating tarball...")

    tarball_name = f"{toolkit_name}-{version}.tar.gz"
    tarball_path = Path(tempfile.gettempdir()) / tarball_name

    try:
        create_tarball(Path.cwd(), tarball_path, toolkit_name)
        console.print(
            f"[green]✓ Created {tarball_name} "
            f"({_format_bytes(tarball_path.stat().st_size)})[/green]\n"
        )
    except Exception as e:
        console.print(f"[red]✗ Error creating tarball: {e}[/red]")
        sys.exit(1)

    if dry_run:
        console.print("[yellow]Dry run mode — skipping auth and upload[/yellow]")
        console.print(f"Tarball created at: {tarball_path}")
        console.print("\nTo publish for real, run: [cyan]toolbase publish[/cyan]")
        return

    # Step 4: Read authentication token (real publishes only).
    #
    # Resolution order (per docs/PER_USER_TOKEN_DESIGN.md):
    #   1. ~/.toolbase/token              — per-user CLI token (preferred)
    #   2. ~/.toolbase/<toolkit>/token    — legacy per-toolkit fallback
    #
    # The backend accepts both during the migration window; the CLI just
    # picks the per-user one when available.
    from . import auth as _auth

    # Stale-token pre-flight (post-2026-05-15 rollover). Catches an
    # tb_user_ token in ~/.toolbase/token before the upload hits
    # the backend's 401. (The legacy per-toolkit fallback isn't
    # affected — that's a separate deprecation track.)
    _abort_if_stored_token_is_retired()

    token, source = _auth.load_token_for_publish(toolkit_name)
    if token is None:
        console.print(
            f"[red]✗ Error: No authentication token found for '{toolkit_name}'[/red]"
        )
        console.print(
            "\nRun [cyan]toolbase login[/cyan] to authenticate "
            "(per-user, recommended)."
        )
        console.print(
            f"Or [cyan]toolbase login {toolkit_name} --token <stk_...>[/cyan] "
            "for a legacy per-toolkit token."
        )
        sys.exit(1)

    if source == "user":
        console.print(
            f"Using per-user token from: [dim]{_auth.USER_TOKEN_PATH}[/dim]\n"
        )
    else:
        console.print(
            "Using legacy per-toolkit token from: "
            f"[dim]{_auth.legacy_token_path(toolkit_name)}[/dim]"
        )
        console.print(
            "[dim]Per-toolkit tokens are being phased out. Run "
            "[cyan]toolbase login[/cyan] to consolidate.[/dim]\n"
        )

    # Step 5: Upload to backend
    console.print("Uploading to registry...")

    api_url = _api_url()
    upload_url = f"{api_url}/api/toolkits/{toolkit_name}/publish"

    try:
        with open(tarball_path, 'rb') as f:
            files = {'file': (tarball_name, f, 'application/gzip')}
            headers = {'Authorization': f'Bearer {token}'}

            # Show progress
            with Progress(
                SpinnerColumn(),
                TextColumn("[progress.description]{task.description}"),
                console=console
            ) as progress:
                task = progress.add_task("[cyan]Uploading...", total=None)

                response = requests.post(
                    upload_url,
                    files=files,
                    headers=headers,
                    timeout=300  # 5 minutes
                )

        # Clean up temp file
        tarball_path.unlink()

        if response.status_code == 201:
            data = response.json()
            console.print("\n[bold green]✓ Successfully published![/bold green]\n")
            console.print(f"Toolkit:   {data['toolkit_name']}")
            console.print(f"Version:   {data['version']}")
            console.print(f"Size:      {data['file_size'] / (1024*1024):.2f} MB")
            console.print(f"Published: {data['published_at']}")
            console.print(f"\nView at: [link]https://toolbase-ai.com/toolkit/{toolkit_name}[/link]")

        elif response.status_code == 409:
            from .versioning import suggest_next_version
            console.print(
                f"\n[red]✗ Version {version} already exists for {toolkit_name}.[/red]"
            )
            suggested = suggest_next_version(version)
            if suggested:
                console.print(
                    f"Bump the version in [cyan]toolkit.yaml[/cyan] "
                    f"(e.g. [bold]version: {suggested}[/bold]) and re-run "
                    "[cyan]toolbase publish[/cyan]."
                )
            else:
                console.print(
                    "Bump the version in [cyan]toolkit.yaml[/cyan] and "
                    "re-run [cyan]toolbase publish[/cyan]."
                )
            console.print(
                "[dim]Tip: run `toolbase validate` before publishing — "
                "it catches version-already-exists locally.[/dim]"
            )
            sys.exit(1)

        elif response.status_code == 401:
            console.print("\n[red]✗ Authentication failed. Invalid token.[/red]")
            if source == "user":
                console.print(
                    "Run [cyan]toolbase login[/cyan] to re-authenticate. "
                    "Use [cyan]toolbase whoami[/cyan] to check who the "
                    "current token belongs to."
                )
            else:
                console.print(
                    f"Run [cyan]toolbase login[/cyan] to switch to a "
                    f"per-user token, or [cyan]toolbase login "
                    f"{toolkit_name} --token <new>[/cyan] to update the "
                    "legacy per-toolkit token."
                )
            sys.exit(1)
        elif response.status_code == 403:
            console.print(
                "\n[red]✗ You don't have permission to publish "
                f"{toolkit_name}.[/red]"
            )
            console.print(
                "Ask the toolkit's owner to add you as a collaborator, "
                "or check [cyan]toolbase whoami[/cyan] to confirm which "
                "account this token authenticates as."
            )
            sys.exit(1)

        else:
            try:
                error = response.json()
                error_msg = error.get('detail', 'Unknown error')
            except Exception:
                error_msg = response.text or 'Unknown error'

            console.print(f"\n[red]✗ Upload failed: {error_msg}[/red]")
            console.print(f"Status code: {response.status_code}")
            if was_just_registered:
                console.print(
                    f"[yellow]The toolkit '{toolkit_name}' was just "
                    "registered.[/yellow] Fix the issue and re-run "
                    "[cyan]toolbase publish[/cyan] (no need to register "
                    "again)."
                )
            sys.exit(1)

    except requests.exceptions.RequestException as e:
        console.print(f"\n[red]✗ Network error: {e}[/red]")
        console.print("Please check your internet connection and try again.")
        if was_just_registered:
            console.print(
                f"[yellow]The toolkit '{toolkit_name}' was just "
                "registered.[/yellow] Re-run [cyan]toolbase publish[/cyan] "
                "once the network is back (no need to register again)."
            )
        sys.exit(1)
    except Exception as e:
        console.print(f"\n[red]✗ Unexpected error: {e}[/red]")
        import traceback
        console.print(f"[dim]{traceback.format_exc()}[/dim]")
        sys.exit(1)


@main.command()
@click.argument('query', required=False)
@click.option('--category', '-c', help='Filter by category (astro, hep, quantum, etc.)')
def search(query, category):
    """
    Search for toolkits in the registry.

    Example:
        toolbase search exoplanet
        toolbase search --category astro
        toolbase search transit --category astro
    """
    console.print("[yellow]Search is not available yet.[/yellow]")
    sys.exit(1)


def get_current_python() -> str:
    """
    Get current Python version in 'X.Y' format.

    Returns:
        str: Python version (e.g., '3.11')
    """
    return f"{sys.version_info.major}.{sys.version_info.minor}"


def has_conda() -> bool:
    """
    Check if conda or mamba is available.

    Returns:
        bool: True if conda/mamba is available
    """
    return shutil.which('conda') is not None or shutil.which('mamba') is not None


def load_toolkit_yaml(toolkit_path: Path) -> dict:
    """
    Load and parse toolkit.yaml.

    Args:
        toolkit_path: Path to toolkit directory

    Returns:
        dict: Parsed toolkit configuration

    Raises:
        FileNotFoundError: If toolkit.yaml doesn't exist
        yaml.YAMLError: If YAML parsing fails
    """
    yaml_path = toolkit_path / 'toolkit.yaml'
    if not yaml_path.exists():
        raise FileNotFoundError(f"Missing toolkit.yaml in {toolkit_path}")

    with open(yaml_path) as f:
        return yaml.safe_load(f)


def detect_environment_type(
    toolkit_path: Path, config: dict, *, container: bool = False,
) -> tuple:
    """
    Detect the appropriate environment type for a toolkit.

    Implements auto-detection logic:
    - environment.type: container, or ``container`` requested for a
      toolkit whose manifest offers an image → container
    - Explicit docker_required: true → docker
    - Has Dockerfile → docker
    - Different Python version + conda available → conda
    - Different Python version + no conda → docker (with warning)
    - Same Python version → venv

    Args:
        toolkit_path: Path to toolkit directory
        config: Parsed toolkit.yaml configuration

    Returns:
        tuple: (env_type, python_version)
            env_type: 'venv', 'conda', 'container', or 'docker'
            python_version: Required Python version (e.g., '3.11'); '?'
                for a container until the image is probed
    """
    env_config = config.get('environment', {})

    # 0. Container environment: the manifest makes its image the
    #    environment (``type: container``), or offers one and the caller
    #    asked for it (``tb install --container``). Only these explicit
    #    forms select it; the implicit Dockerfile / docker_required rules
    #    below keep their refusal so an existing toolkit never changes
    #    behaviour. The Python version comes from probing the image.
    from .envs.container import offers_container, requires_container
    if requires_container(env_config):
        return ('container', '?')
    if container:
        # Inside an image (TOOLBASE_CONTAINER_RUNTIME=inside) that image is
        # the environment on offer, whichever toolkit declared it.
        from .envs.container import INSIDE_RUNTIME, RUNTIME_ENV_VAR
        inside = os.environ.get(RUNTIME_ENV_VAR) == INSIDE_RUNTIME
        if not offers_container(env_config) and not inside:
            raise click.UsageError(
                f"{config.get('name', 'this toolkit')} does not offer a "
                "container image (no environment.container in toolkit.yaml)."
            )
        return ('container', '?')

    # 1. Explicit docker requirement
    if env_config.get('docker_required'):
        python_version = env_config.get('python', get_current_python())
        return ('docker', python_version)

    # 2. Has Dockerfile
    if (toolkit_path / 'Dockerfile').exists():
        python_version = env_config.get('python', get_current_python())
        return ('docker', python_version)

    # 3. Check Python version requirement
    required_py = env_config.get('python', get_current_python())
    current_py = get_current_python()

    if required_py != current_py:
        # Different Python version needed
        if has_conda():
            return ('conda', required_py)
        else:
            # No conda available, will need Docker
            return ('docker', required_py)

    # 4. Default: venv (same Python version, pure Python deps)
    return ('venv', current_py)


def setup_container_environment(
    slot: Path,
    config: dict,
    console: Console,
    *,
    runtime: Optional[str] = None,
    image: Optional[str] = None,
) -> Tuple[str, dict]:
    """Pull and probe a container toolkit's image.

    ``image`` replaces the manifest's ``environment.image`` -- a locally
    built variant of the declared image, say. Returns ``(python_version,
    container_meta)``; ``container_meta`` is recorded in both metadata files
    and is what serve reads to build the runtime command, including the
    config the image provides. Nothing is installed into the image.
    """
    from dataclasses import replace as _replace
    from .envs import container as ct

    try:
        rt = ct.select_runtime(runtime)
        env_block = config.get('environment')
        if ct.is_inside(rt) and not ct.offers_container(env_block):
            # A toolkit that declares no image, installed inside one: the
            # image toolbase is running in is its environment.
            spec = ct.ContainerSpec(
                image=(os.environ.get(ct.IMAGE_ENV_VAR) or "").strip()
                or "(the image toolbase runs in)")
        else:
            spec = ct.parse_spec(env_block)
    except ct.ContainerError as e:
        raise click.ClickException(str(e))
    declared_image = spec.image
    if image:
        spec = _replace(spec, image=image)
    if ct.is_inside(rt):
        console.print(
            "[bold blue]Using the image toolbase is running in "
            f"(declared: {spec.image})...[/bold blue]"
        )
    else:
        console.print(
            f"[bold blue]Pulling {spec.image} with {rt}...[/bold blue]"
        )
    try:
        meta = ct.pull(rt, spec, slot)
        console.print(f"[green]✓ Image: {meta['image_ref']}[/green]")
        probed = ct.probe(rt, meta['image_ref'], spec.python)
    except ct.ContainerError as e:
        raise click.ClickException(str(e))
    console.print(
        f"[green]✓ Image provides Python {probed.python_version} with "
        "orchestral-ai and mcp[/green]"
    )
    if spec.image != declared_image:
        meta['declared_image'] = declared_image
    meta['image_config'] = probed.config
    if probed.config:
        console.print(
            f"[green]✓ Image configures: "
            f"{', '.join(sorted(probed.config))}[/green]"
        )
    return probed.python_version, meta


def _run_pip_with_progress(
    cmd: list,
    console: Console,
    label: str,
) -> None:
    """Run a pip subprocess, streaming live status messages from its output.

    Pip emits ``Collecting <pkg>`` and ``Installing collected packages: ...``
    lines on stdout. We stream those into a Rich ``Status`` spinner so the
    user can see what's happening during long installs (otherwise the step
    looks frozen for 30+ seconds while building wheels).

    Pip has no machine-readable progress; this is best-effort cosmetic. Full
    output is buffered and replayed on failure so the diagnostic is still
    available.
    """
    import re

    collecting_re = re.compile(r"^Collecting\s+([A-Za-z0-9._\-]+)")
    installing_re = re.compile(r"^Installing collected packages:\s*(.+)$")
    building_re = re.compile(r"^Building wheel for\s+([A-Za-z0-9._\-]+)")

    captured: list[str] = []
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )

    with console.status(f"[bold blue]{label}...") as status:
        assert proc.stdout is not None
        for line in proc.stdout:
            captured.append(line)
            line = line.rstrip()
            if not line:
                continue
            m = collecting_re.match(line)
            if m:
                status.update(f"[bold blue]{label}: collecting {m.group(1)}...")
                continue
            m = building_re.match(line)
            if m:
                status.update(f"[bold blue]{label}: building wheel for {m.group(1)}...")
                continue
            m = installing_re.match(line)
            if m:
                pkgs = m.group(1).strip()
                # Truncate long lists so the status line doesn't wrap.
                if len(pkgs) > 60:
                    pkgs = pkgs[:57] + "..."
                status.update(f"[bold blue]{label}: installing {pkgs}...")
                continue

    rc = proc.wait()
    if rc != 0:
        # Replay the captured output so the user sees pip's actual error.
        console.print("".join(captured))
        raise subprocess.CalledProcessError(rc, cmd, output="".join(captured))


def setup_venv_environment(
    toolkit_path: Path,
    console: Console,
    *,
    extra_pip_specs: Optional[List[str]] = None,
) -> Path:
    """
    Create virtual environment and install dependencies.

    Args:
        toolkit_path: Path to toolkit directory
        console: Rich console for output
        extra_pip_specs: Optional pip-spec strings installed AFTER
            ``requirements.txt``. Used for per-bundle deps when the
            user installs a subset like ``tb install foo[a,b]``.

    Returns:
        Path: Path to Python executable in venv

    Raises:
        subprocess.CalledProcessError: If venv creation or pip install fails
    """
    venv_path = toolkit_path / '.venv'
    requirements_path = toolkit_path / 'requirements.txt'

    # Create venv
    with console.status("[bold blue]Creating virtual environment..."):
        subprocess.run(
            [sys.executable, '-m', 'venv', str(venv_path)],
            check=True,
            capture_output=True
        )
    console.print("[green]✓ Virtual environment created[/green]")

    if sys.platform == 'win32':
        python_path = venv_path / 'Scripts' / 'python.exe'
    else:
        python_path = venv_path / 'bin' / 'python'
    # `python -m pip`, not the bin/pip script: the script can be absent or unexecutable (shebang).
    pip_cmd = [str(python_path), '-m', 'pip']

    # Some Pythons build venvs without pip; bootstrap it.
    if subprocess.run(pip_cmd + ['--version'], capture_output=True).returncode != 0:
        with console.status("[bold blue]Bootstrapping pip..."):
            try:
                subprocess.run(
                    [str(python_path), '-m', 'ensurepip', '--upgrade', '--default-pip'],
                    check=True,
                    capture_output=True
                )
            except subprocess.CalledProcessError as e:
                raise RuntimeError(
                    f"{sys.executable} creates virtual environments without pip and "
                    "cannot add it (ensurepip is missing or failed). Install toolbase "
                    "under a Python that includes ensurepip, e.g. from conda or python.org."
                ) from e

    # Upgrade pip first
    with console.status("[bold blue]Upgrading pip..."):
        subprocess.run(
            pip_cmd + ['install', '--upgrade', 'pip', '--quiet'],
            check=True,
            capture_output=True
        )

    # Install dependencies from requirements.txt
    if requirements_path.exists():
        _run_pip_with_progress(
            [*pip_cmd, 'install', '-r', str(requirements_path)],
            console,
            "Installing dependencies",
        )
        console.print("[green]✓ Dependencies installed[/green]")
    else:
        console.print("[dim]No requirements.txt — toolkit has no dependencies[/dim]")

    # Per-bundle deps (sit on top of the always-installed base).
    if extra_pip_specs:
        _run_pip_with_progress(
            [*pip_cmd, 'install', *extra_pip_specs],
            console,
            f"Installing bundle dependencies ({len(extra_pip_specs)})",
        )
        console.print("[green]✓ Bundle dependencies installed[/green]")

    # Install the host runtime (orchestral + a compatible mcp) into the venv.
    # See HOST_RUNTIME_REQUIREMENTS for why the mcp bound matters.
    _run_pip_with_progress(
        [*pip_cmd, 'install', *HOST_RUNTIME_REQUIREMENTS],
        console,
        "Installing orchestral-ai and mcp",
    )
    console.print("[green]✓ Orchestral + MCP SDK installed[/green]")

    return python_path


def verify_conda_available():
    """
    Check if conda or mamba is available.

    Raises:
        click.ClickException: If conda/mamba not found
    """
    if not has_conda():
        raise click.ClickException(
            "Conda/Mamba not found!\n\n"
            "This toolkit requires a different Python version.\n"
            "Please install conda or mamba:\n"
            "  - Miniconda: https://docs.conda.io/en/latest/miniconda.html\n"
            "  - Mamba: https://mamba.readthedocs.io/\n\n"
            "Alternatively, Docker mode (not yet available) will support this toolkit."
        )


def cleanup_conda_environment(env_name: str):
    """
    Remove conda environment if it exists.

    Args:
        env_name: Name of conda environment to remove
    """
    conda_cmd = 'mamba' if shutil.which('mamba') else 'conda'
    try:
        subprocess.run(
            [conda_cmd, 'env', 'remove', '-n', env_name, '-y', '--quiet'],
            capture_output=True
        )
    except Exception:
        pass  # Best effort cleanup


def setup_conda_environment(
    toolkit_path: Path,
    toolkit_name: str,
    python_version: str,
    console: Console,
    *,
    extra_pip_specs: Optional[List[str]] = None,
) -> str:
    """
    Create conda environment and install dependencies.

    Args:
        toolkit_path: Path to toolkit directory
        toolkit_name: Name of toolkit
        python_version: Required Python version (e.g., '3.9')
        console: Rich console for output
        extra_pip_specs: Optional pip-spec strings installed AFTER
            ``requirements.txt``. Used for per-bundle deps when the
            user installs a subset like ``tb install foo[a,b]``.

    Returns:
        str: Conda environment name

    Raises:
        subprocess.CalledProcessError: If conda commands fail
    """
    env_name = f"toolbase-{toolkit_name}"
    requirements_path = toolkit_path / 'requirements.txt'

    # Prefer mamba (faster) if available, fallback to conda
    conda_cmd = 'mamba' if shutil.which('mamba') else 'conda'

    with console.status(f"[bold blue]Creating conda environment '{env_name}'..."):
        # Create conda environment with specific Python version
        try:
            subprocess.run(
                [conda_cmd, 'create', '-n', env_name, f'python={python_version}', '-y', '--quiet'],
                check=True,
                capture_output=True,
                text=True
            )
        except subprocess.CalledProcessError as e:
            console.print(f"[red]✗ Failed to create conda environment[/red]")
            if e.stderr:
                console.print(f"[red]Error: {e.stderr[:500]}[/red]")
            raise

    console.print(f"[green]✓ Conda environment '{env_name}' created (Python {python_version})[/green]")

    # Install dependencies from requirements.txt
    if requirements_path.exists():
        try:
            _run_pip_with_progress(
                [conda_cmd, 'run', '-n', env_name, 'pip', 'install',
                 '-r', str(requirements_path)],
                console,
                f"Installing dependencies in '{env_name}'",
            )
            console.print("[green]✓ Dependencies installed[/green]")
        except subprocess.CalledProcessError:
            console.print(f"[yellow]Some dependencies failed to install[/yellow]")
            # Don't raise - might be non-critical
    else:
        console.print("[dim]No requirements.txt found[/dim]")

    # Per-bundle deps (sit on top of the always-installed base).
    if extra_pip_specs:
        try:
            _run_pip_with_progress(
                [conda_cmd, 'run', '-n', env_name, 'pip', 'install',
                 *extra_pip_specs],
                console,
                f"Installing bundle dependencies in '{env_name}' ({len(extra_pip_specs)})",
            )
            console.print("[green]✓ Bundle dependencies installed[/green]")
        except subprocess.CalledProcessError:
            console.print(f"[yellow]Some bundle dependencies failed to install[/yellow]")

    # Install orchestral-ai + mcp SDK (see venv setup for rationale).
    try:
        _run_pip_with_progress(
            [conda_cmd, 'run', '-n', env_name, 'pip', 'install',
             *HOST_RUNTIME_REQUIREMENTS],
            console,
            f"Installing orchestral + mcp in '{env_name}'",
        )
    except subprocess.CalledProcessError:
        console.print(f"[red]✗ Failed to install orchestral/mcp[/red]")
        raise

    console.print("[green]✓ Orchestral + MCP SDK installed[/green]")

    return env_name


# Source-dir entries symlinked into an editable cache slot. ``tools`` is
# a directory symlink so new ``.py`` files added under it appear live on
# the next serve; the rest are the files serve / the host read directly
# off the slot. ``.venv`` is intentionally NOT in this list — it's built
# as a real subdir of the slot so it never lands in the user's source.
_EDITABLE_SYMLINK_ENTRIES = (
    "toolkit.yaml",
    "tools",
    "skills",
    "setup.py",
    "requirements.txt",
    "environment.yml",
    "README.md",
)

# Threshold at which ``tb list -v`` collapses install-gated tools into a
# single summary line rather than rendering one row per skipped tool.
# Cache-slot version sentinel for editable installs. Unparseable by
# ``parse_version`` (so it sorts last in ``tb list``) and disjoint from
# any real semver, so it can never collide with a registry version slot.
EDITABLE_VERSION = "editable"
# A labelled editable slot is ``editable-<label>`` (``tb install -e <path>
# --as <label>``); these tell every editable slot from a released one.
from .envs.resolve import (  # noqa: E402
    editable_slot as _editable_slot,
    is_editable as _is_editable,
)


def _parse_bundle_extras(arg: str) -> Tuple[str, Optional[List[str]]]:
    """Strip a pip-style ``[bundle1,bundle2]`` suffix from an install arg.

    Returns ``(bare_arg, bundles)`` where ``bundles`` is:
      - ``None`` if the arg has no ``[...]`` suffix (= "install everything")
      - a list of bundle names (possibly empty for ``foo[]``, treated as
        "base only, no optional bundles")

    Raises ``click.UsageError`` for malformed brackets so authoring
    typos fail loudly. The bracket suffix must appear once at the end
    and contain a comma-separated list of names matching the bundle
    name shape (alphanumeric + ``_``/``-``).
    """
    import re
    m = re.match(r"^(.*?)\[([^\[\]]*)\]\s*$", arg)
    if m is None:
        return arg, None
    base, raw = m.group(1), m.group(2)
    if not base:
        raise click.UsageError(
            f"Empty toolkit name before extras: {arg!r}. "
            "Use the form NAME[bundle1,bundle2]."
        )
    parts = [p.strip() for p in raw.split(",")] if raw.strip() else []
    parts = [p for p in parts if p]  # drop empty entries (trailing comma)
    for p in parts:
        if not p.replace("_", "").replace("-", "").isalnum():
            raise click.UsageError(
                f"Bundle name {p!r} in extras must be alphanumeric "
                "(underscores and hyphens allowed)."
            )
    return base, parts


def _resolve_install_source_path(arg: str) -> Optional[Path]:
    """Return a resolved Path if ``arg`` is a local path, else None.

    pip-style disambiguation: an argument is a path when it is ``.`` /
    ``..``, contains a path separator, or resolves to an existing
    directory. Otherwise it's a registry name. The returned path is
    resolved but not validated for toolkit.yaml here — callers do that
    with a target-specific error message.
    """
    if arg in (".", ".."):
        return Path(arg).resolve()
    if "/" in arg or os.sep in arg or (os.altsep and os.altsep in arg):
        return Path(arg).resolve()
    candidate = Path(arg)
    if candidate.exists() and candidate.is_dir():
        return candidate.resolve()
    return None


def _warn_pin_scope_not_active(
    manifest_root: Path, name: str, version: Optional[str] = None,
) -> None:
    """Warn when a pin was written somewhere that doesn't govern cwd.

    ``-g`` (the default for install/use) writes the default-project,
    but a cwd inside a project resolves pins from *that* project's
    manifest — the global pin contributes nothing there. Without this
    note the command reports success while the version the user asked
    for is not the one that will serve where they're standing.
    """
    try:
        from .serve.loadout_scaffold import default_loadout_path
        active, _source = _resolve_active_project_root()
        if active.resolve() == manifest_root.resolve():
            return
        active_manifest = _display_path(
            default_loadout_path("project", active)
        )
        console.print(
            f"[yellow]⚠ Does not apply here — this project uses "
            f"{active_manifest}[/yellow]"
        )
        target = f"{name}@{version}" if version else f"{name}@<version>"
        console.print(f"  [dim]Use `tb use {target}` instead.[/dim]")
    except Exception:
        pass  # a heads-up must never break the command


def _note_if_not_the_serving_version(name: str, version: str) -> None:
    """Say so when the version just installed isn't the one that serves.

    Install never pins, so ``tb install foo@1.2.0`` alongside a newer
    slot puts 1.2.0 in the cache and leaves 1.4.0 serving. Same for
    ``-e``: linking a checkout doesn't make it serve, deliberately, since
    the cache is user-wide and it would otherwise change every directory
    at once. That is the intended split — install places bits, ``tb use``
    chooses — but unannounced it reads as the install having failed.
    """
    try:
        from .envs import (
            list_versions as _list_versions, resolve_version, active_pins,
        )
        resolution = resolve_version(
            _list_versions(name), pin=active_pins().get(name),
        )
        if not resolution.ok or resolution.version == version:
            return
        what = "your checkout" if _is_editable(version) else version
        console.print(
            f"[yellow]Note: {resolution.version} still serves here, "
            f"not {what}.[/yellow]"
        )
        console.print(
            f"  [dim]Switch with [/dim][cyan]tb use {name}@{version}[/cyan]"
        )
    except Exception:
        pass  # a heads-up must never break an otherwise-good install


def _ensure_toolbase_gitignore(tb_dir: Path) -> None:
    """Drop the canonical .toolbase/.gitignore if none exists.

    Covers both machine-local layers (pins and config). Created only
    when absent — an existing file is the user's to manage.
    """
    gitignore = tb_dir / ".gitignore"
    if not gitignore.exists():
        gitignore.write_text("manifest.local.yaml\nconfig/*.local.yaml\n")


def _install_from_path(
    source_path: Path,
    *,
    editable: bool,
    no_skills: bool,
    mode: str,
    requested_bundles: Optional[List[str]] = None,
    rebuild: bool = False,
    container: bool = False,
    image: Optional[str] = None,
    label: Optional[str] = None,
    env_from: Optional[str] = None,
) -> Optional[str]:
    """Install a toolkit from a local source directory.

    Covers two cases:
      - ``-e`` (editable): symlink the source's content into a cache slot
        keyed ``editable`` (``editable-<label>`` with ``label``), build
        the venv from the source's requirements, and do NOT pin into the
        committed manifest (the path is machine-specific). Live: edits to
        source ``.py`` files appear on the next serve. With ``env_from``
        no environment is built: the slot runs in the environment of
        another installed slot of the same toolkit.
      - ``-g``/``-l`` from a path (non-editable): copy the source into a
        normal versioned cache slot (version read from toolkit.yaml) and
        pin per scope, same as a registry install.

    ``requested_bundles`` (when not None) restricts dep installation to
    the toolkit's base ``requirements.txt`` plus the selected bundles'
    ``deps:`` lists. ``None`` means "install every declared bundle"
    (the historical behaviour). ``rebuild`` forces a destructive
    reinstall when the cache slot already exists; without it, a
    re-install with new bundles is additive (just pip-installs the new
    bundles' deps on top of the existing venv).
    """
    yaml_path = source_path / "toolkit.yaml"
    if not yaml_path.exists():
        console.print(
            f"[red]✗ No toolkit.yaml found at {source_path}. "
            "Is this a toolkit directory?[/red]"
        )
        sys.exit(1)

    try:
        with open(yaml_path) as f:
            config = yaml.safe_load(f) or {}
    except Exception as e:
        console.print(f"[red]✗ Could not read toolkit.yaml: {e}[/red]")
        sys.exit(1)

    name = (config.get("name") or "").strip()
    if not name:
        console.print(
            "[red]✗ toolkit.yaml is missing a 'name' field.[/red]"
        )
        sys.exit(1)

    from .envs import cache_dir as _envs_cache_dir

    if editable:
        version = _editable_slot(label)
        console.print(
            f"\n[bold blue]Installing {name} ({version}) from "
            f"{source_path}[/bold blue]\n"
        )
    else:
        version = (config.get("version") or "").strip()
        if not version:
            console.print(
                "[red]✗ toolkit.yaml is missing a 'version' field.[/red]"
            )
            sys.exit(1)
        console.print(
            f"\n[bold blue]Installing {name} v{version} from "
            f"{source_path}[/bold blue]\n"
        )

    slot = _envs_cache_dir(name, version)

    # Bundle selection: validate against the toolkit's declared bundles,
    # compute the union of pip-specs to install on top of requirements.txt.
    from .envs.bundle_deps import deps_for_bundles, declared_bundle_names
    declared = declared_bundle_names(config)
    if requested_bundles is not None:
        if not declared:
            console.print(
                f"[red]✗ Toolkit {name!r} declares no bundles, but "
                "you requested {0}.[/red]".format(", ".join(requested_bundles))
            )
            sys.exit(1)
        unknown = sorted(set(requested_bundles) - set(declared))
        if unknown:
            console.print(
                f"[red]✗ Unknown bundle(s): {', '.join(unknown)}. "
                f"Declared: {', '.join(sorted(declared))}.[/red]"
            )
            sys.exit(1)

    # Detect env type up front (refuse docker before doing work).
    try:
        env_type, python_version = detect_environment_type(
            source_path, config, container=container or bool(image),
        )
    except click.UsageError:
        raise
    except Exception as e:
        console.print(f"[red]✗ Environment detection error: {e}[/red]")
        sys.exit(1)
    if env_type == "docker":
        console.print(
            "[red]✗ This toolkit requires Docker mode, which is not yet "
            "supported.[/red]"
        )
        sys.exit(1)

    # Decide additive vs destructive vs fresh.
    from .envs.cache import (
        INSTALL_META_FILE as _INSTALL_META_FILE,
        installed_bundles as _installed_bundles,
        update_install_meta_bundles as _update_meta_bundles,
    )

    # ``--env-from``: run this checkout in the environment another slot of
    # the same toolkit already has, and build none. Resolved before the
    # slot is touched, so a bad donor costs nothing.
    borrowed = None
    if env_from is not None:
        borrowed = _borrowed_environment(name, env_from, version)
        env_type = borrowed["env_type"]
        python_version = borrowed["python_version"] or python_version
    additive_only = False  # set true when we want to extend an existing slot
    new_bundles_to_install: List[str] = []
    if (slot.exists() or slot.is_symlink()) and not rebuild:
        if editable:
            # For editable re-install, mirror the historical "rebuild"
            # behavior (it's the normal "I changed deps" path).
            _remove_slot(slot)
        elif not (slot / _INSTALL_META_FILE).exists():
            # Corrupted / half-built slot from a prior interrupted install.
            # Without this clean-up the next two branches see
            # ``current_installed is None`` (the legacy "full install"
            # sentinel) and silently no-op the user's subset request.
            # Commit A prevents new partial slots from forming; this guards
            # against any left over from before that fix.
            console.print(
                f"[yellow]Cache slot at {slot} is missing "
                f"{_INSTALL_META_FILE} (likely an interrupted prior "
                "install). Removing and reinstalling fresh.[/yellow]"
            )
            _remove_slot(slot)
        else:
            current_installed = _installed_bundles(slot)
            if requested_bundles is None:
                # "Install everything." If we already have a complete
                # install (current_installed is None), this is a noop.
                # If we have a subset, add the missing bundles additively.
                if current_installed is None:
                    console.print(
                        f"[yellow]{name} v{version} is already installed.[/yellow]"
                    )
                    if not _confirm("Reinstall?", default=True, mode=mode):
                        sys.exit(0)
                    _remove_slot(slot)
                else:
                    missing = sorted(set(declared) - set(current_installed))
                    if not missing:
                        console.print(
                            f"[yellow]{name} v{version} is already fully "
                            "installed.[/yellow]"
                        )
                        if not _confirm("Reinstall?", default=True, mode=mode):
                            sys.exit(0)
                        _remove_slot(slot)
                    else:
                        additive_only = True
                        new_bundles_to_install = missing
                        console.print(
                            f"[dim]Adding bundle(s) {', '.join(missing)} "
                            f"to existing install.[/dim]"
                        )
            else:
                # User asked for specific bundles. Additive if those
                # aren't already all in.
                if current_installed is None:
                    # Slot has the full set already; subset request is
                    # a noop.
                    console.print(
                        f"[yellow]{name} v{version} is already installed "
                        "with all bundles. Use --rebuild to scope back "
                        "down to the requested subset.[/yellow]"
                    )
                    sys.exit(0)
                missing = sorted(
                    set(requested_bundles) - set(current_installed)
                )
                if not missing:
                    console.print(
                        f"[yellow]{name} v{version} already has bundle"
                        f"{'s' if len(requested_bundles) != 1 else ''} "
                        f"{', '.join(sorted(requested_bundles))} "
                        "installed.[/yellow]"
                    )
                    sys.exit(0)
                additive_only = True
                new_bundles_to_install = missing
                console.print(
                    f"[dim]Adding bundle(s) {', '.join(missing)} "
                    f"to existing install.[/dim]"
                )
    elif slot.exists() or slot.is_symlink():
        # --rebuild path: blow away unconditionally.
        _remove_slot(slot)

    if not additive_only:
        slot.mkdir(parents=True, exist_ok=True)
    else:
        # Additive path: existing venv stays put; just pip-install the
        # new bundles' deps and update the metadata's `bundles` field.
        new_specs = deps_for_bundles(config, new_bundles_to_install)
        if new_specs:
            from .envs.cache import read_install_meta as _read_meta
            meta = _read_meta(slot) or {}
            existing_python = meta.get("python_path")
            existing_env_name = meta.get("env_name")
            if existing_python and Path(existing_python).exists():
                pip_cmd = [
                    existing_python, "-m", "pip",
                    "install", *new_specs,
                ]
            elif existing_env_name:
                conda_bin = "mamba" if shutil.which("mamba") else "conda"
                pip_cmd = [
                    conda_bin, "run", "-n", existing_env_name,
                    "pip", "install", *new_specs,
                ]
            else:
                console.print(
                    "[red]✗ Cannot locate the existing environment's "
                    "pip (corrupted .install_meta.yaml?). Use "
                    "--rebuild to reinstall from scratch.[/red]"
                )
                sys.exit(1)
            console.print()
            _run_pip_with_progress(
                pip_cmd,
                console,
                f"Installing bundle dependencies ({len(new_specs)})",
            )
            console.print("[green]✓ Bundle dependencies installed[/green]")
        # Compute the new union and update metadata.
        prior = _installed_bundles(slot) or []
        union = sorted(set(prior) | set(new_bundles_to_install))
        _update_meta_bundles(slot, union)
        console.print(
            f"\n[bold green]✓ Added bundle(s) "
            f"{', '.join(new_bundles_to_install)} to {name} "
            f"{'(editable)' if editable else 'v' + version}[/bold green]\n"
        )
        console.print(f"Installed bundles: {', '.join(union)}")
        console.print(f"\n[bold]Ready to use! Try:[/bold]")
        console.print(f"  [cyan]tb activate {name}[/cyan]   # expose it to the agent")
        console.print(f"  [cyan]tb list[/cyan]")
        console.print()
        return name

    # Fresh-install commit boundary. Any exception (including
    # KeyboardInterrupt during a long pip install of heavy deps like
    # pythia8mc) between this point and the meta-write below leaves a
    # half-built slot whose missing .install_meta.yaml makes future
    # `tb install` invocations mis-detect it as "already installed with
    # all bundles" and silently no-op. Guard with try/finally so the
    # slot is removed unless ``install_succeeded`` is flipped at the end.
    install_succeeded = False
    try:
        # Materialize the source into the slot.
        if editable:
            _symlink_source_into_slot(source_path, slot)
            env_source_dir = slot  # symlinks resolve to live source
        else:
            # Non-editable path install: copy the toolkit so the slot is a
            # frozen snapshot, exactly like a registry tarball extract.
            left_out = _copy_source_into_slot(source_path, slot)
            if left_out:
                console.print(
                    f"[dim]Left out {left_out} path(s) that git ignores "
                    f"(build output, caches); `tb install -e` uses the folder as it is.[/dim]"
                )
            env_source_dir = slot

        # Compute the bundles + extra pip-specs for this fresh install.
        # ``requested_bundles is None`` → install every declared bundle
        # (the historical "install everything" behavior). ``[]`` → base only.
        bundles_to_install = (
            requested_bundles if requested_bundles is not None
            else list(declared)
        )
        extra_pip_specs = deps_for_bundles(config, bundles_to_install)

        # Build the environment in the slot (venv lands at <slot>/.venv).
        console.print()
        python_path = None
        env_name = None
        container_meta = None
        try:
            if borrowed is not None:
                python_path = borrowed["python_path"]
                env_name = borrowed["env_name"]
                console.print(
                    f"[bold blue]Using the environment of {name} "
                    f"{env_from}[/bold blue] [dim](none built; a dependency "
                    f"this checkout adds has to be installed there)[/dim]"
                )
            elif env_type == "container":
                python_version, container_meta = setup_container_environment(
                    slot, config, console, image=image,
                )
            elif env_type == "venv":
                console.print("[bold blue]Setting up environment...[/bold blue]\n")
                python_path = setup_venv_environment(
                    env_source_dir, console,
                    extra_pip_specs=extra_pip_specs or None,
                )
            elif env_type == "conda":
                verify_conda_available()
                console.print("[bold blue]Setting up environment...[/bold blue]\n")
                env_name = setup_conda_environment(
                    env_source_dir, name, python_version, console,
                    extra_pip_specs=extra_pip_specs or None,
                )
        except click.ClickException as e:
            console.print(f"\n[red]✗ Environment setup failed: {e.message}[/red]")
            raise click.ClickException("Installation failed")
        except Exception as e:
            console.print(f"\n[red]✗ Environment setup failed: {e}[/red]")
            raise click.ClickException("Installation failed")

        # Write metadata. For editable, record editable: true + source_path
        # so tb list can render the live-link indicator and serve can read
        # the venv interpreter. Record the installed bundle set only when
        # the user picked a subset (``requested_bundles is not None``);
        # for a full install we leave ``bundles`` absent so the legacy
        # "all bundles" semantic flows through.
        _write_path_install_meta(
            slot,
            name=name,
            version=version,
            env_type=env_type,
            python_version=python_version,
            python_path=python_path,
            env_name=env_name,
            config=config,
            editable=editable,
            source_path=source_path if editable else None,
            bundles=(
                sorted(set(bundles_to_install))
                if requested_bundles is not None else None
            ),
            container_meta=container_meta,
            env_from=env_from,
        )
        # Meta is committed; the slot is now a valid install.
        install_succeeded = True
    finally:
        if not install_succeeded and (slot.exists() or slot.is_symlink()):
            console.print(
                "[yellow]Cleaning up partial install slot at "
                f"{slot}[/yellow]"
            )
            _remove_slot(slot)

    console.print(
        f"\n[bold green]✓ Successfully installed {name} "
        f"{'(' + version + ')' if editable else 'v' + version}[/bold green]\n"
    )
    _warn_install_name_collisions(name)
    # Editable included: a linked checkout that loses to a numbered slot
    # is exactly the "my edits do nothing" case, and this is the earliest
    # possible place to say so.
    _note_if_not_the_serving_version(name, version)
    if editable:
        console.print(f"Source: [cyan]{source_path}[/cyan] (live link)")
        console.print(
            "[dim]Edits to tool source appear on the next `toolbase "
            "serve`. If you change dependencies, re-run "
            "`toolbase install -e .` to rebuild the env.[/dim]"
        )
    if borrowed is not None:
        console.print(f"Environment: that of {name} {env_from} (shared)")
    elif env_type == "venv":
        console.print(f"Environment: venv (Python {python_version})")
    elif env_type == "conda":
        console.print(
            f"Environment: conda env '{env_name}' (Python {python_version})"
        )
    elif env_type == "container":
        console.print(
            f"Environment: container {container_meta['image_ref']} via "
            f"{container_meta['runtime']} (Python {python_version})"
        )

    # Skills: report only. Surfacing is a per-harness `tb connect` concern.
    # Reads from the slot, which for editable resolves through the symlink
    # to live source.
    _note_skills_available(name, slot, no_skills)

    console.print(f"\n[bold]Ready to use! Try:[/bold]")
    console.print(f"  [cyan]tb activate {name}[/cyan]   # expose it to the agent")
    console.print(f"  [cyan]tb list[/cyan]")
    console.print()
    return name


def _remove_slot(slot: Path) -> None:
    """Remove a cache slot, whether it's a real dir or a symlink."""
    if slot.is_symlink():
        slot.unlink()
    elif slot.exists():
        shutil.rmtree(slot)


# Never part of a toolkit: environments, version control and bytecode.
_PATH_INSTALL_NEVER = frozenset({".venv", ".git", "__pycache__"})
# Also left out where there is no git to say what belongs: the caches of
# test and build tools.
_PATH_INSTALL_SKIP = _PATH_INSTALL_NEVER | {
    "node_modules", ".pytest_cache", ".ruff_cache", ".mypy_cache", ".tox",
}
_PATH_INSTALL_IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", ".git")


def _git_source_files(source_path: Path) -> Optional[Tuple[List[str], int]]:
    """The files of ``source_path`` that belong to its git checkout: tracked
    ones, and untracked ones git does not ignore. With them, how many paths
    git ignores there. ``None`` when the folder is not in a checkout, git is
    not installed, or the list does not hold the toolkit's own
    ``toolkit.yaml`` (a toolkit folder that an enclosing repository ignores):
    the caller then copies the tree."""
    def run(*args: str) -> Optional[List[str]]:
        try:
            done = subprocess.run(
                ["git", "-C", str(source_path), *args],
                capture_output=True, timeout=60,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if done.returncode != 0:
            return None
        return [p for p in done.stdout.decode("utf-8", "surrogateescape").split("\0") if p]

    tracked = run("ls-files", "-z", "--cached")
    untracked = run("ls-files", "-z", "--others", "--exclude-standard")
    if tracked is None or untracked is None:
        return None
    # An untracked path that ends in "/" is another repository inside this
    # one (a worktree or a clone someone made there): not this toolkit's.
    files = tracked + [p for p in untracked if not p.endswith("/")]
    if "toolkit.yaml" not in files:
        return None
    ignored = run("ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory") or []
    return files, len(ignored)


def _copy_source_into_slot(source_path: Path, slot: Path) -> int:
    """Copy a toolkit folder into its install slot for a non-editable path
    install. Returns how many paths git ignores were left out (0 when the
    folder is not a git checkout).

    From a git checkout only the files that belong to it are copied: what a
    release tarball would hold, plus work not yet committed. Build output,
    caches and other tools' working folders that sit in a development
    checkout are ignored by git and stay out of the install (they have been
    seen to add gigabytes to each one). Elsewhere the whole folder is copied,
    less the names in ``_PATH_INSTALL_SKIP`` at any depth."""
    listed = _git_source_files(source_path)
    if listed is None:
        skip = shutil.ignore_patterns(*_PATH_INSTALL_SKIP, "*.pyc")
        for item in source_path.iterdir():
            if item.name in _PATH_INSTALL_SKIP:
                continue
            dest = slot / item.name
            if item.is_dir():
                shutil.copytree(item, dest, ignore=skip)
            else:
                shutil.copy2(item, dest)
        return 0
    files, ignored = listed
    for rel in files:
        parts = Path(rel).parts
        if (not parts or ".." in parts or rel.endswith(".pyc")
                or any(part in _PATH_INSTALL_NEVER for part in parts)):
            continue
        src = source_path / rel
        dest = slot / rel
        if src.is_dir():
            # A submodule, or a tracked link to a folder: git lists it as one path.
            if not dest.exists():
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(src, dest, ignore=_PATH_INSTALL_IGNORE)
        elif src.is_file():                      # not one deleted in the working tree
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
    return ignored


def _symlink_source_into_slot(source_path: Path, slot: Path) -> None:
    """Symlink the toolkit's source entries into an editable cache slot.

    ``tools/`` is linked as a directory symlink so newly-added tool
    modules appear live. Only entries that exist in the source are
    linked. ``.venv`` is never linked — it's built as a real subdir of
    the slot so the user's source tree stays clean.
    """
    for entry in _EDITABLE_SYMLINK_ENTRIES:
        src = source_path / entry
        if not src.exists():
            continue
        link = slot / entry
        try:
            link.symlink_to(src.resolve(), target_is_directory=src.is_dir())
        except OSError as e:
            # Windows without symlink privilege, or an exotic FS. Fall
            # back to a copy with a clear staleness note.
            console.print(
                f"[yellow]Could not symlink {entry} ({e}); copying "
                "instead. Source edits will NOT be live for this "
                "entry until you re-run install -e.[/yellow]"
            )
            if src.is_dir():
                shutil.copytree(src, link)
            else:
                shutil.copy2(src, link)


def _borrowed_environment(name: str, donor: str, version: str) -> dict:
    """The environment of ``name``'s slot ``donor``, for a slot that runs in
    it and builds none (``tb install -e <path> --env-from <slot>``).

    Returns ``{"env_type", "python_version", "python_path", "env_name"}``.
    Refuses a donor that is not installed, that is the slot being
    installed, that itself borrows, or whose environment is a container
    or cannot be found.
    """
    from .envs import cache_dir as _cache_dir, list_versions as _list_versions
    from .envs.cache import read_install_meta as _read_meta

    if donor == version:
        raise click.UsageError(
            f"--env-from {donor}: a slot cannot take its environment from itself."
        )
    installed = _list_versions(name)
    if donor not in installed:
        have = ", ".join(installed) if installed else "none"
        raise click.UsageError(
            f"--env-from {donor}: {name} {donor} is not installed "
            f"(installed: {have})."
        )
    meta = _read_meta(_cache_dir(name, donor)) or {}
    if meta.get("env_from"):
        raise click.UsageError(
            f"--env-from {donor}: that slot itself runs in the environment "
            f"of {meta['env_from']}. Name {meta['env_from']} instead."
        )
    method = meta.get("install_method") or meta.get("environment")
    python_path = meta.get("python_path")
    env_name = meta.get("env_name")
    if method == "venv" and python_path and Path(python_path).exists():
        return {"env_type": "venv", "python_version": meta.get("python_version"),
                "python_path": python_path, "env_name": None}
    if method == "conda" and env_name:
        return {"env_type": "conda", "python_version": meta.get("python_version"),
                "python_path": None, "env_name": env_name}
    raise click.UsageError(
        f"--env-from {donor}: no venv or conda environment found for "
        f"{name} {donor} (its environment is {method or 'unknown'})."
    )


def _write_path_install_meta(
    slot: Path,
    *,
    name: str,
    version: str,
    env_type: str,
    python_version: str,
    python_path,
    env_name,
    config: dict,
    editable: bool,
    source_path: Optional[Path],
    bundles: Optional[List[str]] = None,
    container_meta: Optional[dict] = None,
    env_from: Optional[str] = None,
) -> None:
    """Write .tb_meta.json + .install_meta.yaml for a path/editable install.

    ``env_from`` names the slot whose environment this one runs in; it is
    recorded so that removing this slot leaves that environment alone.

    ``bundles`` (when not None) records the installed subset of the
    toolkit's declared bundles; ``None`` means "the whole toolkit was
    installed" (the historical default) and is omitted from metadata.
    Serve uses this to skip tools whose bundles are entirely outside
    the installed set.
    """
    from .envs import (
        write_legacy_meta as _write_legacy_meta,
        write_install_meta as _write_install_meta,
        compute_and_write_disk_size as _compute_and_write_disk_size,
    )

    from .skills import discover_skills as _discover_skills

    skill_files = _discover_skills(slot)
    tools_count = len(config.get("tools", []) or [])
    has_setup_script = (slot / "setup.py").exists()

    meta = {
        "name": name,
        "version": version,
        "environment": env_type,
        "python_version": python_version,
        "tools_count": tools_count,
        "has_skills": len(skill_files) > 0,
        "skills_count": len(skill_files),
        "has_setup_script": has_setup_script,
        "needs_setup": has_setup_script,
        "installed_at": datetime.now().isoformat(),
    }
    if editable:
        meta["editable"] = True
        meta["source_path"] = str(source_path)
    if env_from:
        meta["env_from"] = env_from
    if env_type == "venv":
        meta["python_path"] = str(python_path)
    elif env_type == "conda":
        meta["env_name"] = env_name
    elif env_type == "container" and container_meta:
        meta.update(container_meta)
    _write_legacy_meta(slot, meta)

    extras: dict = {}
    if env_type == "venv":
        extras["python_path"] = str(python_path)
    elif env_type == "conda":
        extras["env_name"] = env_name
    elif env_type == "container" and container_meta:
        extras.update(container_meta)
    extras["tools_count"] = tools_count
    extras["has_skills"] = len(skill_files) > 0
    extras["skills_count"] = len(skill_files)
    extras["has_setup_script"] = has_setup_script
    if editable:
        extras["editable"] = True
        extras["source_path"] = str(source_path)
    if env_from:
        extras["env_from"] = env_from
    if bundles is not None:
        extras["bundles"] = sorted(set(bundles))
    _write_install_meta(
        slot,
        name=name,
        version=version,
        install_method=env_type or "venv",
        python_version=python_version or "?",
        extras=extras,
    )

    try:
        _compute_and_write_disk_size(slot)
    except Exception:
        pass


def _available_bundles_for_surface(name: str, toolkit_dir: Path):
    """Bundles a skill can be scoped to and still reach an agent.

    Returns ``None`` when the toolkit declares no ``bundles:`` block (no
    gating — surface every skill). Otherwise returns the set of available
    bundle names, evaluated against the resolved two-layer config, so a
    skill scoped to an unconfigured bundle isn't surfaced — the same
    availability the orchestrator uses to drop the bundle's tools.

    Narrowed further by the slot's install scope: a subset install
    (``tb install heptapod[pdg]``) never pip-installed the other bundles'
    deps, so their tools can't be served whatever the config says, and a
    guide to them would promise what the agent cannot do. Same gate the
    orchestrator and the ``tb list -v`` tool rows apply.
    """
    try:
        import yaml as _yaml
        data = _yaml.safe_load(
            (toolkit_dir / "toolkit.yaml").read_text(encoding="utf-8")
        ) or {}
    except Exception:
        return None
    bundles_block = data.get("bundles")
    if not isinstance(bundles_block, dict) or not bundles_block:
        return None
    try:
        from .serve.bundles import evaluate_bundles
        from .envs.config import resolve_toolkit_config
        from .envs.container import image_config_for_slot
        project_root, _src = _resolve_active_project_root()
        resolved = resolve_toolkit_config(
            name, project_root,
            base_layer=image_config_for_slot(toolkit_dir),
        )
    except Exception:
        resolved = {}
    available = set(evaluate_bundles(bundles_block, resolved).available_bundles)
    try:
        from .envs.cache import installed_bundles as _installed_bundles
        installed = _installed_bundles(toolkit_dir)
    except Exception:
        installed = None
    if installed is not None:
        available &= set(installed)
    return available


def _note_skills_available(name: str, slot: Path, no_skills: bool = False) -> None:
    """Report that a toolkit ships skills and point at ``tb connect``.

    Surfacing is a per-harness ``connect``-time concern (each harness has
    its own skill/prompt location and format), so install only *reports*
    that skills exist. ``tb connect <harness>`` does the surfacing. Each
    guide is printed by its toggle name (``<toolkit>__<slug>``) so the user
    can `tb deactivate` an individual one."""
    from .skills import discover_skills
    skill_files = discover_skills(slot)
    if not skill_files:
        return
    n = len(skill_files)
    console.print(f"Skills: {n} guide{'s' if n != 1 else ''} available")
    for s in skill_files:
        console.print(f"  [dim]•[/dim] {name}__{s.slug}")
    if not no_skills:
        console.print(
            "[dim]Surface them with [/dim][cyan]tb connect <harness>[/cyan]"
            "[dim] (claude-code, codex, opencode, antigravity); toggle one with [/dim]"
            "[cyan]tb deactivate <toolkit>__<skill>[/cyan][dim].[/dim]"
        )


def _post_install_activate(
    name: str,
) -> None:
    """Activate a just-installed toolkit in the default loadout (``-a``).

    Uses ``tb activate``'s own default — this project — because install
    has no scope of its own to follow. The binary lives in the
    user-level cache, but *activation* is per-project: you install a
    toolkit once, then activate it where you want it. Pass ``-u`` to
    ``tb activate`` afterwards for the user-level loadout. Best-effort;
    a failure here doesn't fail the install (the toolkit is in the cache
    regardless).
    """
    from .serve.loadout_scaffold import activate as _activate
    try:
        scope, project_root = _resolve_loadout_scope(False, False)
        result = _activate(name, scope=scope, project_root=project_root)
    except Exception as e:
        console.print(f"[yellow]Installed, but could not activate: {e}[/yellow]")
        console.print(f"Run [cyan]toolbase activate {name}[/cyan] manually.")
        return
    if result.changed:
        console.print(f"[green]✓[/green] {result.message}")
    else:
        console.print(f"[dim]{result.message}[/dim]")


@main.command()
@click.argument('path', default='.',
                type=click.Path(exists=True, file_okay=False))
@click.option('--output', '-o', 'output_dir', default='.',
              type=click.Path(file_okay=False),
              help='Directory to write the tarball into (default: cwd).')
def export(path, output_dir):
    """
    Package a toolkit directory as an installable tarball.

    \b
    The registry-free distribution path: export on one machine,
    move the file however you like (scp, artifact store), install
    elsewhere with `tb install <name>-<version>.tar.gz`. Useful for
    private toolkits that aren't published to the registry.

    Uses the same packaging as `tb publish`: VCS/build cruft and
    consumer-side state (.toolbase/, .mcp.json, .claude/, ...) are
    excluded, so local machine paths never leak into the package.
    """
    import yaml as _yaml

    source = Path(path).resolve()
    tk_yaml = source / "toolkit.yaml"
    if not tk_yaml.is_file():
        raise click.UsageError(f"{source}: no toolkit.yaml — not a toolkit directory.")
    try:
        meta = _yaml.safe_load(tk_yaml.read_text()) or {}
    except Exception as e:
        raise click.UsageError(f"{tk_yaml}: unreadable ({e})")
    name = meta.get("name")
    version = meta.get("version")
    if not name or not version:
        raise click.UsageError(
            f"{tk_yaml}: needs `name:` and `version:` to name the package."
        )

    out_dir = Path(output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{name}-{version}.tar.gz"
    create_tarball(source, out, name)
    size = out.stat().st_size
    click.echo(f"✓ exported {name} {version} → {out} ({_format_bytes(size)})")
    click.echo(f"  install elsewhere with: tb install {out.name}")


# ── import files (`tb install <file>.yaml`) ─────────────────────────────

# Recognized keys, kept strict: an unknown key in a committed import
# file is a typo'd intention, and silently ignoring it would install
# something other than what the author wrote down.
_IMPORT_ENTRY_KEYS = {"name", "source", "version", "editable", "bundles"}


def _parse_import_file(path: Path) -> list:
    """Parse a toolkit import file into normalized install entries.

    Shape::

        toolkits:
          - name: calculator              # registry install
            version: 0.2.0                # optional
            bundles: [scientific]         # optional
          - source: ../heptapod           # path install
            editable: true                # live symlink (-e)

    Each entry needs ``name`` (registry) or ``source`` (path); relative
    sources resolve against the import file's directory so the file
    travels with a repo, and ``${VAR}`` in sources expands from the
    environment.
    """
    import yaml as _yaml

    try:
        data = _yaml.safe_load(path.read_text()) or {}
    except Exception as e:
        raise click.UsageError(f"{path}: unreadable YAML ({e})")
    if not isinstance(data, dict) or not isinstance(data.get("toolkits"), list):
        raise click.UsageError(
            f"{path}: an import file is a mapping with a `toolkits:` list."
        )

    entries = []
    for i, raw in enumerate(data["toolkits"]):
        where = f"{path} toolkits[{i}]"
        if not isinstance(raw, dict):
            raise click.UsageError(f"{where}: entry must be a mapping, got {raw!r}")
        unknown = set(raw) - _IMPORT_ENTRY_KEYS
        if unknown:
            raise click.UsageError(
                f"{where}: unknown key(s) {sorted(unknown)}; "
                f"expected {sorted(_IMPORT_ENTRY_KEYS)}"
            )
        name = raw.get("name")
        source = raw.get("source")
        editable = bool(raw.get("editable", False))
        if not name and not source:
            raise click.UsageError(f"{where}: needs `name:` (registry) or `source:` (path)")
        if editable and not source:
            raise click.UsageError(f"{where}: `editable: true` requires `source:`")
        if source:
            expanded = os.path.expandvars(os.path.expanduser(str(source)))
            src = Path(expanded)
            if not src.is_absolute():
                src = (path.parent / src).resolve()
            target = str(src)
        else:
            target = str(name)
        bundles = raw.get("bundles")
        if bundles is not None and not (
            isinstance(bundles, list) and all(isinstance(b, str) for b in bundles)
        ):
            raise click.UsageError(f"{where}: `bundles:` must be a list of strings")
        entries.append({
            "target": target,
            "label": str(name or source),
            "version": raw.get("version"),
            "editable": editable,
            "bundles": tuple(bundles) if bundles else (),
        })
    if not entries:
        raise click.UsageError(f"{path}: `toolkits:` list is empty.")
    return entries


def _install_from_import_file(ctx, path: Path, *,
                              no_skills, activate_after, rebuild,
                              yes, no_, no_input, invoke=None) -> None:
    """Install every toolkit an import file lists, via the normal
    per-toolkit install path (``ctx.invoke``), with the file-level
    prompt flags applied to each entry.

    Per-entry failures do not abort the run — the remaining entries
    still install — but the command exits nonzero with a summary, so a
    broken entry cannot pass silently in provisioning scripts.

    ``invoke`` is a test seam; production uses ``ctx.invoke(install, ...)``.
    """
    entries = _parse_import_file(path)
    if invoke is None:
        def invoke(**kw):
            return ctx.invoke(install, **kw)

    failures = []
    for e in entries:
        click.echo("→ installing " + e["label"]
                   + (" @" + e["version"] if e["version"] else "")
                   + (" (editable)" if e["editable"] else ""))
        try:
            invoke(
                name=e["target"], version=e["version"],
                editable=e["editable"], no_skills=no_skills,
                activate_after=activate_after, bundle_flags=e["bundles"],
                rebuild=rebuild, yes=yes, no_=no_, no_input=no_input,
            )
        except click.ClickException as exc:
            failures.append((e["label"], exc.format_message()))
        except Exception as exc:
            failures.append((e["label"], type(exc).__name__ + ": " + str(exc)))

    if failures:
        for label, msg in failures:
            click.echo("✗ " + label + ": " + msg, err=True)
        raise click.ClickException(
            f"{len(failures)}/{len(entries)} import entries failed."
        )
    click.echo(f"✓ {len(entries)} toolkit(s) installed from {path.name}")


def _install_from_tarball(ctx, path: Path, *, version,
                          no_skills, activate_after,
                          bundle_flags, rebuild, yes, no_, no_input,
                          invoke=None) -> None:
    """Install an exported toolkit tarball (``tb export``'s output).

    Extracts to a temp dir, validates a root toolkit.yaml, and
    re-dispatches through the normal path-install flow — the tarball is
    just a portable wrapper around a source directory. ``invoke`` is a
    test seam; production uses ``ctx.invoke(install, ...)``.
    """
    import tarfile
    import tempfile

    if invoke is None:
        def invoke(**kw):
            return ctx.invoke(install, **kw)

    with tempfile.TemporaryDirectory(prefix="tb-install-") as tmp:
        try:
            with tarfile.open(path, "r:gz") as tar:
                tar.extractall(path=tmp, filter="data")
        except Exception as e:
            raise click.UsageError(f"{path}: not a readable .tar.gz ({e})")
        root = Path(tmp)
        if not (root / "toolkit.yaml").is_file():
            # Tolerate a single top-level directory wrapping the toolkit.
            subdirs = [d for d in root.iterdir() if d.is_dir()]
            if len(subdirs) == 1 and (subdirs[0] / "toolkit.yaml").is_file():
                root = subdirs[0]
            else:
                raise click.UsageError(
                    f"{path}: no toolkit.yaml at the archive root — is this "
                    "a `tb export` package?"
                )
        invoke(
            name=str(root), version=version,
            editable=False, no_skills=no_skills,
            activate_after=activate_after, bundle_flags=bundle_flags,
            rebuild=rebuild, yes=yes, no_=no_, no_input=no_input,
        )


@main.command()
@click.argument('name')
@click.option('--version', '-v', help='Specific version to install (default: latest)')
@click.option(
    '--editable', '-e', 'editable', is_flag=True, default=False,
    help=(
        'Editable install: symlink a local toolkit source dir into the '
        'cache so serve loads tools live. Path only (no registry name).'
    ),
)
@click.option(
    '--as', 'label', default=None, metavar='LABEL',
    help=(
        "With -e: link the checkout into its own slot, editable-LABEL, "
        "beside any other linked checkout of the same toolkit. Serve it "
        "where you want it with `tb use <toolkit>@editable-LABEL`."
    ),
)
@click.option(
    '--env-from', 'env_from', default=None, metavar='SLOT',
    help=(
        "With -e: build no environment; run the checkout in the one an "
        "installed slot of the same toolkit already has (a version such "
        "as 1.4.0, or editable). A dependency the checkout adds has to "
        "be installed there."
    ),
)
@click.option(
    '--no-skills', 'no_skills', is_flag=True, default=False,
    help=(
        "Skip the note about skills this toolkit ships. Install never "
        "surfaces them itself; `tb connect --no-skills` is what suppresses "
        "surfacing."
    ),
)
@click.option(
    '--activate', '-a', 'activate_after', is_flag=True, default=False,
    help=(
        "Also activate the toolkit in the default loadout after installing "
        "(adds it to what `tb serve` exposes). Activates the cwd's project "
        "(creating .toolbase/ there), like `tb activate`; run "
        "`tb activate -u <toolkit>` afterwards for the user-level loadout "
        "instead. Without -a, install "
        "only places the toolkit in the cache; nothing is served until you "
        "activate it."
    ),
)
@click.option(
    '--bundle', 'bundle_flags', multiple=True,
    help=(
        "Install only the specified bundle(s) instead of the whole "
        "toolkit. Repeatable; alternative to the pip-extras syntax "
        "(`tb install foo[a,b]`). Mutually exclusive with the extras "
        "form. Adds the bundle's `deps:` on top of `requirements.txt`."
    ),
)
@click.option(
    '--rebuild', is_flag=True, default=False,
    help=(
        "Destructive reinstall: blow away the cache slot and rebuild "
        "from scratch with the requested bundle set. Without this, "
        "re-installing an existing slot with new bundles is additive "
        "(pip-installs only the new bundles' deps on top of the "
        "existing venv)."
    ),
)
@click.option(
    '--container', 'container', is_flag=True, default=False,
    help=(
        "Install into the container image the toolkit offers "
        "(environment.container in its toolkit.yaml) instead of a venv."
    ),
)
@click.option(
    '--image', 'image', default=None, metavar='REF',
    help=(
        "Install into this image instead of the one the toolkit offers "
        "(e.g. a locally built variant of it); implies --container. It is "
        "pulled, checked and pinned the same way."
    ),
)
@_interactive_options
@click.pass_context
def install(ctx, name, version, editable, label, env_from, no_skills, activate_after, bundle_flags, rebuild, container, image, yes, no_, no_input):
    """
    Install a toolkit — from the registry or a local source directory.

    \b
    Install puts a toolkit in the cache and nothing else. It writes no
    manifest and takes no scope, so there is never a question of which
    file an install touched. Which version *serves* is decided
    separately, by `tb use` — and until you say otherwise, the newest
    installed version wins (an editable checkout ahead of all of them).

    \b
    So installing an older version does not switch to it:
        tb install calculator@1.2.0   # 1.4.0 already installed -> 1.4.0 serves
        tb use calculator@1.2.0       # now 1.2.0 serves, here

    \b
    The toolkit binary (venv/conda env + tools) lives in the user-level
    cache at ~/.toolbase/cache/<name>/<version>/. `-e` points that cache
    slot at your live source folder instead of a downloaded copy.

    \b
    The argument is a registry name OR a local path. It's treated as a
    path when it is ``.``/``..``, contains a path separator, or resolves
    to an existing directory; otherwise as a registry name. A path
    target must contain a toolkit.yaml. (-e requires a path.)

    \b
    This will:
      1. Acquire the toolkit (download from registry, or read a local path)
      2. Create an isolated environment (venv or conda, auto-detected)
      3. Install dependencies, then orchestral-ai + mcp
      4. Report any skills the toolkit ships (`tb connect` surfaces them)

    \b
    Examples:
        toolbase install aster                   # latest
        toolbase install aster@1.2.0             # a specific version
        toolbase install aster --version 1.2.0   # same, flag form
        toolbase install .                        # install from cwd
        toolbase install -e .                     # editable: live link to cwd
        toolbase install -e . --as fix1           # a second checkout, its own slot
        toolbase install -e . --as fix1 --env-from 1.4.0   # and no new environment
        toolbase install aster -a                 # install and activate here
        toolbase install aster --no-skills        # skip the skills note
        toolbase install calculator[basic,symbolic]  # only those bundles
        toolbase install calculator --bundle basic   # flag form, same effect
        toolbase install calculator[symbolic]        # re-install adds bundles
                                                     # additively (pip-like)
    """
    import requests

    mode = _resolve_prompt_mode(yes, no_, no_input)
    # Import-file mode: ``tb install <file>.yaml`` installs every
    # toolkit the file lists — the shareable counterpart to
    # per-toolkit installs, so a project can commit e.g. toolkits.yaml
    # and a fresh machine is one command. Detected before name/path
    # disambiguation: directories (toolkit sources) keep their
    # meaning; only an existing YAML *file* triggers import.
    if name and name.lower().endswith((".yaml", ".yml")) and Path(name).is_file():
        if editable or version or bundle_flags:
            raise click.UsageError(
                "-e/--version/--bundle apply per toolkit — set them on "
                "the entries inside the import file instead."
            )
        return _install_from_import_file(
            ctx, Path(name),
            no_skills=no_skills, activate_after=activate_after,
            rebuild=rebuild, yes=yes, no_=no_, no_input=no_input,
        )

    # Tarball mode: ``tb install <toolkit>.tar.gz`` installs an exported
    # package (see ``tb export``) — distribution without the registry,
    # e.g. moving a private toolkit to a server by scp.
    if name and name.lower().endswith((".tar.gz", ".tgz")) and Path(name).is_file():
        if editable:
            raise click.UsageError(
                "-e is meaningless for a tarball (nothing to live-link). "
                "Install the source directory editable instead."
            )
        return _install_from_tarball(
            ctx, Path(name), version=version,
            no_skills=no_skills, activate_after=activate_after,
            bundle_flags=bundle_flags, rebuild=rebuild,
            yes=yes, no_=no_, no_input=no_input,
        )

    # Strip any pip-extras suffix from the name (e.g. ``foo[a,b]``)
    # before path/registry resolution. Combine with the --bundle flag
    # form; both are valid but mutually exclusive.
    name, extras_bundles = _parse_bundle_extras(name)
    bundle_flags_list = list(bundle_flags) if bundle_flags else None
    if extras_bundles is not None and bundle_flags_list:
        raise click.UsageError(
            "Use either the extras-form (NAME[a,b]) or --bundle flags, "
            "not both."
        )
    requested_bundles: Optional[List[str]] = (
        extras_bundles if extras_bundles is not None else bundle_flags_list
    )

    # Resolve the argument to either a registry name or a local path,
    # following pip-style disambiguation. ``-e`` forces path semantics
    # and rejects a bare name.
    source_path = _resolve_install_source_path(name)
    if editable and source_path is None:
        raise click.UsageError(
            "Editable installs require a path to a local toolkit "
            "directory.\n  Usage: tb install -e <path-to-toolkit>"
        )
    if editable and version:
        raise click.UsageError(
            "--version is meaningless with -e (editable has no registry "
            "version). Drop --version."
        )
    if (label is not None or env_from is not None) and not editable:
        raise click.UsageError(
            "--as and --env-from apply to an editable install: "
            "tb install -e <path-to-toolkit> --as <label>"
        )
    if label is not None:
        try:
            _editable_slot(label)
        except ValueError as e:
            raise click.UsageError(f"--as: {e}")
    if env_from is not None and (container or image):
        raise click.UsageError(
            "--env-from builds no environment, so it cannot be combined "
            "with --container or --image."
        )

    # Path-source branch (covers -e always, and a plain path install).
    # Builds the cache slot from the local directory.
    if source_path is not None:
        installed_name = _install_from_path(
            source_path,
            editable=editable,
            no_skills=no_skills,
            mode=mode,
            requested_bundles=requested_bundles,
            rebuild=rebuild,
            container=container,
            image=image,
            label=label,
            env_from=env_from,
        )
        if activate_after and installed_name:
            _post_install_activate(
                installed_name
            )
        return

    # Registry-name branch below (the common case).
    # Parse name@version syntax. Both `aster@1.2.0` and `aster --version 1.2.0`
    # work; conflict (both forms specifying versions) raises.
    if "@" in name:
        bare_name, _, suffix_version = name.partition("@")
        if not bare_name or not suffix_version:
            raise click.UsageError(
                f"Bad name@version syntax: {name!r} (need both sides of @)."
            )
        if version and version != suffix_version:
            raise click.UsageError(
                f"Conflicting versions: '@{suffix_version}' vs --version {version}."
            )
        name = bare_name
        if not version:
            version = suffix_version

    console.print(f"\n[bold blue]Installing toolkit: {name}[/bold blue]\n")

    # Step 1: Fetch toolkit metadata from registry
    console.print("Fetching toolkit metadata...")

    api_url = _api_url()

    try:
        response = requests.get(f"{api_url}/api/toolkits/{name}", timeout=10)

        if response.status_code == 404:
            console.print(f"[red]✗ Toolkit '{name}' not found in registry[/red]")
            console.print("\nSearch for toolkits: [cyan]toolbase search {query}[/cyan]")
            sys.exit(1)

        if response.status_code != 200:
            console.print(f"[red]✗ Error fetching metadata (status {response.status_code})[/red]")
            sys.exit(1)

        toolkit_meta = response.json()

        # Determine version to install
        if not version:
            version = toolkit_meta.get('latest_version')
            if not version:
                console.print(f"[red]✗ Toolkit has no published versions[/red]")
                sys.exit(1)
            console.print(f"[green]✓ Found {name} v{version} (latest)[/green]")
        else:
            # Verify version exists.
            available_versions = toolkit_meta.get('versions', [])
            version_numbers = [
                v.get('version') for v in available_versions
                if isinstance(v, dict) and v.get('version')
            ]
            if version not in version_numbers:
                console.print(f"[red]✗ Version {version} not found for {name}.[/red]")
                if version_numbers:
                    # Show newest first; users almost always want recent.
                    from .versioning import parse_version
                    sorted_versions = sorted(
                        version_numbers,
                        key=lambda v: parse_version(v) or (0, 0, 0),
                        reverse=True,
                    )
                    shown = sorted_versions[:5]
                    extra = (
                        f" (and {len(sorted_versions) - 5} older)"
                        if len(sorted_versions) > 5 else ""
                    )
                    console.print(
                        f"Available versions: {', '.join(shown)}{extra}"
                    )
                    console.print(
                        f"\nInstall the latest with: "
                        f"[cyan]toolbase install {name}[/cyan]"
                    )
                else:
                    console.print(f"This toolkit has no published versions yet.")
                sys.exit(1)
            console.print(f"[green]✓ Found {name} v{version}[/green]")

    except requests.exceptions.RequestException as e:
        console.print(f"[red]✗ Network error: {e}[/red]")
        sys.exit(1)

    # Step 2: Check if this specific (name, version) is already installed.
    #
    # Phase 2 cache layout: each (name, version) lives in its own slot at
    # ``~/.toolbase/cache/<name>/<version>/``. Different versions of the
    # same toolkit coexist side-by-side. We only collide with this version's
    # own slot here; other versions are left alone.
    from .envs import cache_dir as _envs_cache_dir
    toolkit_dir = _envs_cache_dir(name, version)

    if toolkit_dir.exists():
        # Reinstall of an existing slot is benign — same version, re-fetched.
        # ``--rebuild`` auto-confirms (the user explicitly opted into
        # destructive reinstall).
        if rebuild:
            console.print(
                f"[dim]{name} v{version} is installed; --rebuild "
                "requested.[/dim]"
            )
        else:
            console.print(f"[yellow]{name} v{version} is already installed.[/yellow]")
            if not _confirm("Reinstall?", default=True, mode=mode):
                sys.exit(0)
        # Remove the existing slot so the extract path is clean.
        shutil.rmtree(toolkit_dir)

    # Step 3: Download tarball. The progress bar self-announces ("Downloading
    # <name>...") and is transient — once it completes, the "✓ Downloaded"
    # line below takes its place. So no separate "Downloading toolkit..."
    # heading is needed.

    # Get tarball URL from version info
    tarball_url = None
    for v in toolkit_meta.get('versions', []):
        if isinstance(v, dict) and v.get('version') == version:
            tarball_url = v.get('tarball_url')
            break

    if not tarball_url:
        # Fallback: construct URL
        tarball_url = f"{api_url}/api/toolkits/{name}/download/{version}"

    try:
        import tempfile
        from rich.progress import Progress, DownloadColumn, BarColumn, TransferSpeedColumn, TextColumn

        tarball_response = requests.get(tarball_url, stream=True, timeout=60)

        if tarball_response.status_code != 200:
            console.print(f"[red]✗ Download failed (status {tarball_response.status_code})[/red]")
            sys.exit(1)

        # Get file size
        total_size = int(tarball_response.headers.get('content-length', 0))

        # Download with progress bar
        tarball_path = Path(tempfile.gettempdir()) / f"{name}-{version}.tar.gz"

        with Progress(
            TextColumn("[bold blue]{task.description}"),
            BarColumn(),
            DownloadColumn(),
            TransferSpeedColumn(),
            console=console,
            # Erase the progress bar on completion so the persistent
            # "✓ Downloaded ..." line just below it isn't redundant with
            # a stale bar in the scrollback.
            transient=True,
        ) as progress:
            task = progress.add_task(f"Downloading {name}-{version}.tar.gz", total=total_size)

            with open(tarball_path, 'wb') as f:
                for chunk in tarball_response.iter_content(chunk_size=8192):
                    f.write(chunk)
                    progress.update(task, advance=len(chunk))

        console.print(
            f"[green]✓ Downloaded {name}-{version}.tar.gz "
            f"({_format_bytes(tarball_path.stat().st_size)})[/green]"
        )

    except requests.exceptions.RequestException as e:
        console.print(f"[red]✗ Download error: {e}[/red]")
        sys.exit(1)

    # Step 4: Extract tarball
    console.print(f"Extracting to {toolkit_dir}...")

    toolkit_dir.mkdir(parents=True, exist_ok=True)

    try:
        import tarfile
        with tarfile.open(tarball_path, 'r:gz') as tar:
            tar.extractall(path=toolkit_dir)

        file_count = sum(1 for _ in toolkit_dir.rglob('*'))
        console.print(f"[green]✓ Extracted {file_count} files[/green]\n")

        # Clean up tarball
        tarball_path.unlink()

    except Exception as e:
        console.print(f"[red]✗ Extraction error: {e}[/red]")
        sys.exit(1)

    # Step 5: Detect environment type
    console.print("Detecting environment requirements...")

    try:
        toolkit_config = load_toolkit_yaml(toolkit_dir)
        env_type, python_version = detect_environment_type(
            toolkit_dir, toolkit_config, container=container or bool(image),
        )

        console.print(f"[green]✓ Environment: {env_type} (Python {python_version})[/green]")

        # Validate requested bundles + compute extra pip-specs for them.
        # ``requested_bundles is None`` means "install everything" — keep
        # the legacy behavior (install every bundle's deps, record no
        # ``bundles`` field in metadata).
        from .envs.bundle_deps import (
            deps_for_bundles as _deps_for_bundles,
            declared_bundle_names as _declared_bundle_names,
        )
        _declared = _declared_bundle_names(toolkit_config)
        if requested_bundles is not None:
            if not _declared:
                console.print(
                    f"[red]✗ Toolkit {name!r} declares no bundles, but "
                    f"you requested {', '.join(requested_bundles)}.[/red]"
                )
                shutil.rmtree(toolkit_dir)
                sys.exit(1)
            _unknown = sorted(set(requested_bundles) - set(_declared))
            if _unknown:
                console.print(
                    f"[red]✗ Unknown bundle(s): {', '.join(_unknown)}. "
                    f"Declared: {', '.join(sorted(_declared))}.[/red]"
                )
                shutil.rmtree(toolkit_dir)
                sys.exit(1)
        _bundles_to_install: Optional[List[str]] = (
            sorted(set(requested_bundles))
            if requested_bundles is not None else None
        )
        _bundle_extra_specs = _deps_for_bundles(
            toolkit_config,
            _bundles_to_install if _bundles_to_install is not None else _declared,
        )

        # Special messages for conda/docker
        if env_type == 'conda' and not has_conda():
            console.print("[yellow]Warning: conda not detected. Install conda/mamba or use Docker mode.[/yellow]\n")
        elif env_type == 'docker':
            if (toolkit_dir / 'Dockerfile').exists():
                console.print("[blue]Docker mode: toolkit has custom Dockerfile[/blue]")
            else:
                current_py = get_current_python()
                if python_version != current_py:
                    console.print(f"[blue]Docker mode: requires Python {python_version} (current: {current_py})[/blue]")
            console.print("[yellow]Docker mode is not yet available[/yellow]\n")

    except FileNotFoundError as e:
        console.print(f"[red]✗ Error: {e}[/red]")
        sys.exit(1)
    except yaml.YAMLError as e:
        console.print(f"[red]✗ Invalid toolkit.yaml: {e}[/red]")
        sys.exit(1)
    except Exception as e:
        console.print(f"[red]✗ Environment detection error: {e}[/red]")
        sys.exit(1)

    # Step 6: Refuse Docker mode (Phase 3B) before doing any work
    if env_type == 'docker':
        console.print(
            "[red]✗ This toolkit requires Docker mode, which is not yet supported.[/red]\n"
            "[yellow]  Docker mode is planned but not yet available.[/yellow]"
        )
        # Roll back the extracted toolkit so we don't leave a broken install behind
        shutil.rmtree(toolkit_dir, ignore_errors=True)
        sys.exit(1)

    # Tier-2 toolkit detection. setup.py at root + setup_script: true
    # in toolkit.yaml means the Tier-2 setup runner will be invoked
    # after env setup. Toolkits with only one of the two are surfaced
    # at ``toolbase validate`` time but installed cleanly.
    has_setup_script = (toolkit_dir / 'setup.py').exists()

    # Step 7: Setup environment
    console.print()
    python_path = None
    env_name = None
    container_meta = None

    try:
        if env_type == 'container':
            python_version, container_meta = setup_container_environment(
                toolkit_dir, toolkit_config, console, image=image,
            )
        elif env_type == 'venv':
            console.print("[bold blue]Setting up environment...[/bold blue]\n")
            python_path = setup_venv_environment(
                toolkit_dir, console,
                extra_pip_specs=_bundle_extra_specs or None,
            )

        elif env_type == 'conda':
            verify_conda_available()
            console.print("[bold blue]Setting up environment...[/bold blue]\n")
            env_name = setup_conda_environment(
                toolkit_dir, name, python_version, console,
                extra_pip_specs=_bundle_extra_specs or None,
            )

    except Exception as e:
        _msg = e.message if isinstance(e, click.ClickException) else e
        console.print(f"\n[red]✗ Environment setup failed: {_msg}[/red]")

        # Show error details if it's a subprocess error
        if isinstance(e, subprocess.CalledProcessError):
            if e.stderr:
                error_output = e.stderr.decode() if isinstance(e.stderr, bytes) else str(e.stderr)
                console.print(f"[red]Error output: {error_output[:500]}[/red]")  # Limit to 500 chars

        # Clean up partial installation
        console.print(f"[yellow]Cleaning up {toolkit_dir}...[/yellow]")
        if env_type == 'conda' and env_name:
            cleanup_conda_environment(env_name)
        shutil.rmtree(toolkit_dir)
        raise click.ClickException("Installation failed")

    # Step 8: Save metadata with everything serve will need
    from .skills import discover_skills as _discover_skills

    skill_files = _discover_skills(toolkit_dir)
    tools_count = len(toolkit_config.get('tools', []) or [])

    meta = {
        'name': name,
        'version': version,
        'environment': env_type,
        'python_version': python_version,
        'tools_count': tools_count,
        'has_skills': len(skill_files) > 0,
        'skills_count': len(skill_files),
        'has_setup_script': has_setup_script,
        # ``needs_setup`` was the 3C-1 placeholder used to skip Tier-2
        # toolkits at serve startup; 3C-2 lifts that gate by running
        # ``validate(ctx)`` instead. Keep the field on disk for backward
        # compat with anything that might inspect old metadata, but
        # serve no longer consults it.
        'needs_setup': has_setup_script,
        'installed_at': datetime.now().isoformat(),
    }

    # Environment-specific fields (consumed by serve to launch the per-toolkit subprocess)
    if env_type == 'venv':
        meta['python_path'] = str(python_path)
    elif env_type == 'conda':
        meta['env_name'] = env_name
    elif env_type == 'container' and container_meta:
        meta.update(container_meta)

    # Write the legacy ``.tb_meta.json`` (consumed by serve / setup runner)
    # AND the new ``.install_meta.yaml`` (canonical, schema-versioned).
    # The legacy file stays until later phases migrate serve / runner.
    from .envs import (
        write_legacy_meta as _write_legacy_meta,
        write_install_meta as _write_install_meta,
        compute_and_write_disk_size as _compute_and_write_disk_size,
    )
    _write_legacy_meta(toolkit_dir, meta)

    install_extras: dict = {}
    if env_type == 'venv':
        install_extras["python_path"] = str(python_path)
    elif env_type == 'conda':
        install_extras["env_name"] = env_name
    elif env_type == 'container' and container_meta:
        install_extras.update(container_meta)
    install_extras["tools_count"] = tools_count
    install_extras["has_skills"] = len(skill_files) > 0
    install_extras["skills_count"] = len(skill_files)
    install_extras["has_setup_script"] = has_setup_script
    if _bundles_to_install is not None:
        install_extras["bundles"] = _bundles_to_install
    _write_install_meta(
        toolkit_dir,
        name=name,
        version=version,
        install_method=env_type or "venv",
        python_version=python_version or "?",
        extras=install_extras,
    )

    # Best-effort: walk the slot, write ``.disk_size`` for fast ``tb list``.
    # If the walk blows the budget, ``compute_and_write_disk_size`` returns
    # None and the file is skipped — ``tb list`` shows "—" instead of
    # slowing down on demand.
    try:
        _compute_and_write_disk_size(toolkit_dir)
    except Exception:
        pass

    # Step 9: Success message
    console.print(f"\n[bold green]✓ Successfully installed {name} v{version}[/bold green]\n")
    _warn_install_name_collisions(name)
    _note_if_not_the_serving_version(name, version)

    if activate_after:
        _post_install_activate(
            name
        )

    if env_type == 'venv':
        console.print(f"Environment: venv (Python {python_version})")
    elif env_type == 'conda':
        console.print(f"Environment: conda env '{env_name}' (Python {python_version})")
    elif env_type == 'container' and container_meta:
        console.print(
            f"Environment: container {container_meta['image_ref']} via "
            f"{container_meta['runtime']} (Python {python_version})"
        )

    if tools_count > 0:
        console.print(f"Tools: {tools_count} available")

    # Skills: report only. Surfacing happens per-harness at `tb connect`.
    _note_skills_available(name, toolkit_dir, no_skills)

    # Phase 3C-1: Tier-1 declarative setup. If toolkit.yaml has a
    # ``config:`` block, walk it and prompt the user (TTY) or fill
    # defaults (--no-input). Always succeeds: required fields the user
    # can't supply land as ``<NEEDS VALUE>`` and ``serve`` will refuse
    # the toolkit until they're filled.
    config_block = toolkit_config.get('config') or []
    if config_block:
        try:
            from .setup import parse_config_block, run_install_setup
            config_schema = parse_config_block(config_block)
            run_install_setup(
                name, config_schema, mode=mode,
                provided=(container_meta or {}).get('image_config'),
            )
        except Exception as e:
            # The block was already validated by `validate_toolkit`
            # before download (we wouldn't have reached this point if
            # it were malformed), so a failure here is unusual. Don't
            # fail the install — config can be filled in later.
            console.print(
                f"[yellow]Warning: configuration setup hit an error: {e}[/yellow]"
            )
            console.print(
                "[yellow]The toolkit is installed, but you'll need to "
                "fill in its configuration manually before running "
                "`toolbase serve`.[/yellow]"
            )

    # Phase 3C-2: Tier-2 setup.py. If the toolkit ships a setup.py at
    # root AND declares setup_script: true, invoke its setup(ctx) now.
    # The runner spawns the toolkit's venv-Python and routes ctx.* RPCs
    # back to this process. Like Tier-1, install never fails because of
    # a setup.py error — the user can re-run via ``toolbase setup``.
    declares_setup_script = bool(toolkit_config.get('setup_script'))
    if has_setup_script and declares_setup_script:
        try:
            from .setup import run_setup_script as _run_setup
            console.print(
                f"\n[bold blue]Running {name} setup script...[/bold blue]"
            )
            sresult = _run_setup(name, prompt_mode=mode)
            if sresult.ok:
                console.print(
                    f"[green]✓[/green] {name} setup script complete."
                )
            else:
                # Render a one-line summary; full traceback in log file.
                console.print(
                    f"[yellow]Setup script reported failure.[/yellow]"
                )
                if sresult.message:
                    console.print(f"[yellow]  {sresult.message}[/yellow]")
                if sresult.log_path:
                    console.print(
                        f"[yellow]  Full log: {sresult.log_path}[/yellow]"
                    )
                console.print(
                    "[yellow]The toolkit is installed but `serve` will "
                    "skip it until validate(ctx) passes. Fix the issue "
                    f"and run [cyan]toolbase setup {name}[/cyan].[/yellow]"
                )
        except Exception as e:
            console.print(
                f"[yellow]Warning: setup script invocation failed: "
                f"{e}[/yellow]"
            )
            console.print(
                f"[yellow]Run [cyan]toolbase setup {name}[/cyan] to "
                "retry.[/yellow]"
            )
    elif has_setup_script and not declares_setup_script:
        # The toolkit ships setup.py but didn't opt in via setup_script:
        # true. Could be intentional (author hasn't migrated) or an
        # oversight. Surface as a hint, don't run.
        console.print(
            f"[dim]Note: {name} ships a setup.py but doesn't declare "
            "setup_script: true in toolkit.yaml. Skipping setup. If you "
            "want to run it, ask the author to enable setup_script.[/dim]"
        )

    # Expected toolkits — companion installs the author flagged. No runtime
    # coupling; we just prompt (TTY) or message (skip mode) and install
    # accepted ones recursively. Already-installed ones are silently skipped.
    expected = toolkit_config.get('expected_toolkits') or []
    expected = [e for e in expected if isinstance(e, str)]
    if expected:
        # Companion installs: "installed" now means "has any version in
        # the cache" — the multi-version model means a companion at any
        # pin still counts.
        from .envs import list_versions as _list_versions
        not_installed = [
            e for e in expected if not _list_versions(e)
        ]
        if not_installed:
            console.print(
                f"\n[bold]{name} is designed to work with:[/bold] "
                f"{', '.join(expected)}"
            )
            if mode == "skip":
                console.print(
                    f"[dim]Not installed: {', '.join(not_installed)}.[/dim]"
                )
                console.print(
                    f"[dim]Install with: [cyan]toolbase install "
                    f"{' '.join(not_installed)}[/cyan][/dim]"
                )
            else:
                console.print(
                    f"[dim]The following are not yet installed: "
                    f"{', '.join(not_installed)}[/dim]"
                )
                if _confirm(
                    "Install them now?", default=True, mode=mode,
                ):
                    runner_ctx = click.get_current_context()
                    for companion in not_installed:
                        console.print(
                            f"\n[dim]── Installing companion toolkit: "
                            f"{companion} ──[/dim]"
                        )
                        # Re-invoke install with the same skip/yes mode.
                        # We forward --no-input rather than --yes so the
                        # companion's own consequential prompts (replace,
                        # etc.) still abort safely.
                        try:
                            runner_ctx.invoke(
                                install,
                                name=companion,
                                version=None,
                                no_skills=no_skills,
                                yes=False,
                                no_=False,
                                no_input=True,
                            )
                        except SystemExit as e:
                            if e.code not in (0, None):
                                console.print(
                                    f"[yellow]Companion toolkit "
                                    f"'{companion}' did not install "
                                    f"cleanly (exit {e.code}); skipping.[/yellow]"
                                )

    console.print(f"\n[bold]Ready to use! Try:[/bold]")
    console.print(f"  [cyan]tb activate {name}[/cyan]   # expose it to the agent")
    console.print(f"  [cyan]tb list[/cyan]")
    console.print()


@main.command(name="status")
def status_cmd():
    """Show what applies here: project, loadout, and what would serve.

    \b
    The three questions you otherwise have to ask three commands:
    which context am I in, what would run, and what is broken. Sections
    appear only when they have content, so a healthy setup is short.

    Read-only. Never creates a project or writes a file.
    """
    from .envs import (
        walk_cache as _walk_cache,
        active_pins as _active_pins,
        resolve_version as _resolve_version,
        list_versions as _list_versions,
    )

    project_root, source = _resolve_active_project_root()
    resolved, active = _list_resolve_active()

    # ── Context ──────────────────────────────────────────────────────
    where = {
        "override": "--project-dir",
        "walk": ".toolbase/ above cwd",
        "fallback": "no .toolbase/ above cwd — user default",
    }.get(source, source)
    # The default-project is printed absolute: rendered relative to a cwd
    # that happens to be your home directory it reads like a local one.
    root_display = (
        str(project_root) if _is_default_project_root(project_root)
        else _display_path(project_root)
    )
    console.print(
        f"[bold]On project[/bold]  {root_display}   [dim]({where})[/dim]"
    )
    if resolved is None:
        console.print(
            "[bold]Loadout[/bold]     [yellow]none resolved[/yellow]"
            "   [dim](nothing is served)[/dim]"
        )
    else:
        console.print(
            f"[bold]Loadout[/bold]     {resolved.name}"
            f"   [dim]({resolved.source})[/dim]"
        )

    entries = _walk_cache()
    by_name: dict = {}
    for e in entries:
        by_name.setdefault(e.name, []).append(e)
    pins = _active_pins(project_root)
    resolutions = {
        name: _resolve_version([c.version for c in cands], pin=pins.get(name))
        for name, cands in by_name.items()
    }

    def _row(name: str) -> str:
        r = resolutions[name]
        version = r.version or "—"
        reason = {
            "pinned": "pinned", "only": "only", "highest": "latest",
        }.get(r.reason, r.reason)
        extra = ""
        slot = next(
            (c for c in by_name[name] if c.version == r.version), None)
        src = (slot.install_meta or {}).get("source_path") if slot else None
        if src:
            extra = f"   [dim]→ {src}[/dim]"
        others = [c.version for c in by_name[name] if c.version != r.version]
        if r.reason == "highest" and others:
            extra += f"   [dim]({', '.join(_sorted_versions(others))} also installed)[/dim]"
        return f"  {name:<22} {version:<10} [dim]{reason}[/dim]{extra}"

    # ── Active / installed ───────────────────────────────────────────
    servable = [n for n in sorted(by_name) if resolutions[n].ok]
    active_rows = [n for n in servable if n in active]
    idle_rows = [n for n in servable if n not in active]

    console.print()
    console.print("[bold]Active[/bold] [dim]— served to agents[/dim]")
    if active_rows:
        for name in active_rows:
            console.print(_row(name))
    else:
        console.print("  [dim](none)[/dim]")
        console.print(
            '    [dim](use "tb activate <toolkit>" to expose one)[/dim]'
        )

    if idle_rows:
        console.print()
        console.print("[bold]Installed, not active[/bold]")
        for name in idle_rows:
            console.print(_row(name))

    # ── Harnesses ────────────────────────────────────────────────────
    # Serving is only half the picture: tools reach an agent through a
    # harness, and "the agent sees no tools" is as often an unwired
    # harness as an empty loadout.
    # Always shown, empty or not. "Nothing is wired" is the answer to
    # "why does the agent see no tools" as often as an empty loadout is,
    # and a section that vanishes when it matters most is no help.
    wired = _wired_harnesses()
    console.print()
    console.print("[bold]Wired harnesses[/bold]")
    if wired:
        for entry in wired:
            console.print(
                f"  {entry.harness:<22} {entry.scope:<10} "
                f"[dim]{_display_path(entry.path)}[/dim]"
            )
    else:
        console.print("  [dim](none)[/dim]")
        console.print(
            '    [dim](use "tb connect <harness>" to wire one)[/dim]'
        )

    # ── Skills ───────────────────────────────────────────────────────
    # Skills reach an agent by a different route than tools: they are
    # copied into the harness's own skill directory by `tb connect`,
    # not served over MCP. So an active toolkit's skills are not
    # necessarily in front of the agent -- they are there if a harness
    # was wired after they were activated. Shown only for active
    # toolkits, since an inactive one surfaces nothing.
    skill_rows = []
    for name in active_rows:
        slot = next(
            (c for c in by_name[name] if c.version == resolutions[name].version),
            None)
        if slot is None:
            continue
        for slug, state, detail in _toolkit_skill_status(name, slot.path):
            skill_rows.append((f"{name}__{slug}", state, detail, name, slug))

    if skill_rows:
        console.print()
        console.print("[bold]Skills[/bold] [dim]— surfaced to harnesses[/dim]")
        for qualified, state, detail, tk, slug in skill_rows:
            # Same ✓/✗ the tool rows carry in `tb list -v`: a bare name
            # beside hinted ones reads as "no information yet", when it
            # is in fact the one row that needs none.
            if state == "on":
                console.print(f"  [green]✓[/green] {qualified}")
            else:
                hint = _skill_state_hint(state, tk, slug, detail)
                console.print(
                    f"  [red]✗[/red] {qualified:<40} [dim]{hint}[/dim]")
        # Only worth saying when something would actually be surfaced;
        # with every skill off or gated, an unwired harness is not what
        # is standing between the agent and these.
        if not wired and any(state == "on" for _q, state, *_r in skill_rows):
            console.print(
                "    [dim](no harness wired here, so none are in front of "
                "an agent yet)[/dim]"
            )

    # ── Issues ───────────────────────────────────────────────────────
    from .envs import interpreter_problem as _interp_problem
    issues: list = []
    broken_interpreters: list = []
    # Counted separately from the list: the two problems have different
    # fixes, and a stale-pin hint under a broken interpreter sends you
    # to reinstall something whose files are perfectly fine.
    pin_issue_count = 0
    for name in sorted(by_name):
        r = resolutions[name]
        if not r.ok:
            issues.append(
                f"  {name:<22} {str(r.pin):<10} [dim]{r.describe()}[/dim]"
            )
            pin_issue_count += 1
            continue
        # The slot resolves, but its interpreter may be gone -- an
        # install whose parent environment was deleted. Everything else
        # here reads healthy, which is exactly why it needs saying.
        slot = next(
            (c for c in by_name[name] if c.version == r.version), None)
        if slot is None:
            continue
        meta = dict(slot.install_meta or {})
        meta.update(slot.legacy_meta or {})
        problem = _interp_problem(meta)
        if problem:
            issues.append(
                f"  {name:<22} {r.version:<10} [dim]{problem}[/dim]"
            )
            broken_interpreters.append(name)
        elif meta.get("environment") == "container":
            # Reported, never cleaned: a runtime missing from PATH is
            # often just an unloaded module on a cluster login node.
            from .envs.container import readiness_problem
            problem = readiness_problem(meta)
            if problem:
                issues.append(
                    f"  {name:<22} {r.version:<10} [dim]{problem}[/dim]"
                )
    for name, version in sorted(pins.items()):
        if name not in by_name:
            issues.append(
                f"  {name:<22} {version:<10} [dim]pinned, not installed[/dim]"
            )
            pin_issue_count += 1
    pin_issues = pin_issue_count > 0
    if active_rows and not wired:
        issues.append(
            "  no harness wired here     [dim]`tb connect <harness>`[/dim]"
        )

    if issues:
        console.print()
        console.print("[bold yellow]Issues[/bold yellow]")
        for line in issues:
            console.print(line)
        if pin_issues:
            console.print(
                '    [dim]`tb use <toolkit>` clears a pin; '
                '`tb install <toolkit>@<version>` restores it[/dim]'
            )
        if broken_interpreters:
            console.print(
                '    [dim]`tb clean` removes installs that can no longer '
                'run, then reinstall them[/dim]'
            )


def _wired_harnesses():
    """Registrations that apply here, across every harness adapter.

    Resolves the project the way ``connect`` *writes* — the nearest
    ``.toolbase/`` above cwd, or cwd itself — not the read-side
    default-project fallback. A harness config lives beside the code you
    launch the agent from, so a ``.mcp.json`` in a directory with no
    ``.toolbase/`` yet is exactly the case worth reporting, and looking
    for it under ``~/.toolbase/default-project/`` finds nothing. Same
    reasoning as ``tb connect --list``, which had the same trap.

    Best-effort: a harness whose config is unreadable is skipped rather
    than breaking a read-only status view.
    """
    from .connect import all_adapters
    _scope, project_root = _resolve_connect_scope(
        user_scope=False, project_scope=False
    )
    found = []
    for adapter in all_adapters():
        try:
            found.extend(e for e in adapter.status(project_root) if e.present)
        except Exception:
            continue
    return found


def _sorted_versions(versions):
    from .envs import sort_versions
    return sort_versions(versions)


@main.command(name='list')
@click.option(
    "--json", "as_json", is_flag=True, default=False,
    help=(
        "Emit a flat JSON array of {name, version, last_used_iso, "
        "size_bytes, pinned_in_project, active} for agent / scripting "
        "consumption. Suppresses the tree output and the legacy heads-up."
    ),
)
@click.option(
    "-v", "--verbose", "verbose", is_flag=True, default=False,
    help=(
        "Show each toolkit's tools grouped by bundle, with served/hidden "
        "status relative to the active loadout. Bundles that can't serve "
        "carry the reason on the group header."
    ),
)
@click.option(
    "--loadout", "loadout_name", default=None, metavar="NAME",
    help=(
        "Report against NAME instead of the active loadout — the same "
        "one-shot override `tb serve --loadout` takes. Nothing is written."
    ),
)
def list_cmd(as_json, verbose, loadout_name):
    """
    List all installed toolkits.

    Walks ``~/.toolbase/cache/<name>/<version>/`` and renders one
    entry per (name, version) slot, grouped by name:

    \b
        $ tb list
        ✗ arxiv-search (inactive)
            0.2   (used 2 hours ago, 180 MB)
        ✗ heptapod (inactive)
          ➤ 0.3   (used yesterday, 8.4 GB)
            0.1   (used 3 days ago, 8.2 GB)
            serving 0.3 (pinned to 0.3)

        versions from ./.toolbase/loadouts/default.yaml

    \b
    Per-entry fields:
      - ``last_used``: human-friendly delta from the per-slot
        ``.last_used`` file (touched on every ``tb serve`` spawn).
        ``"never"`` if missing.
      - ``disk_size``: bytes from the per-slot ``.disk_size`` file
        (computed once at install time). ``"—"`` if missing.
      - ``➤``: marks the version that would actually serve, shown only
        when more than one is installed (with one slot there's nothing
        to disambiguate). The line below the version rows gives the
        reason — a recorded choice, or the highest-wins fallback — and
        the footer names the file that choice came from. A version
        naming a slot that isn't installed is called out there too:
        serve skips such a toolkit entirely.

    With ``--json``, output is a flat array of objects:

    \b
        [
          {"name": "heptapod", "version": "0.1.0",
           "last_used_iso": "2026-05-09T14:23:00", "size_bytes": 8200000000,
           "pinned_in_project": false, "serving": false,
           "serving_reason": "highest"},
          ...
        ]

    Examples:
        toolbase list
        tb list --json
    """
    from .envs import walk_cache

    entries = walk_cache()

    # Resolve the active project so we can mark pinned versions. Reads
    # never fall back to interactive prompts; the helper silently uses
    # default-project when no .toolbase/ is found.
    pin_map, manifest_path = _list_resolve_pin_map(entries)

    # Which slot of each toolkit would actually serve, and why. Same call
    # serve makes, so the markers can't disagree with what runs. Computed
    # once here and shared by the JSON records and the tree.
    from .envs import resolve_version
    _versions_by_name: dict[str, list] = {}
    for e in entries:
        _versions_by_name.setdefault(e.name, []).append(e.version)
    resolutions = {
        n: resolve_version(vs, pin=pin_map.get(n))
        for n, vs in _versions_by_name.items()
    }

    # Resolve the active loadout to mark which toolkits are active (served).
    # Best-effort: no active loadout => everything inactive, no error.
    resolved_loadout, active_set = _list_resolve_active(loadout_name)
    # Tool names shared by >1 active toolkit — annotated per row under -v so
    # overlap (harmless while namespaced, a clash if ever served bare) is
    # visible. Only meaningful with an active multi-toolkit loadout.
    _name_collisions = _active_name_collisions(active_set) if verbose else {}
    active_loadout = resolved_loadout.name if resolved_loadout is not None else None

    if as_json:
        payload = [
            {
                "name": e.name,
                "version": e.version,
                "last_used_iso": e.last_used_iso,
                "size_bytes": e.disk_size_bytes,
                "pinned_in_project": pin_map.get(e.name) == e.version,
                # ``serving``: this is the slot serve would spawn. At most
                # one entry per name is true; all false means a pin points
                # at a version that isn't installed. Distinct from
                # ``active``, which is about the loadout, not the version.
                "serving": resolutions[e.name].version == e.version,
                "serving_reason": resolutions[e.name].reason,
                "active": e.name in active_set,
                # ``installed_bundles``: ``null`` for a full install
                # (every declared bundle), or a list (possibly empty) for
                # a subset install. Matches the raw ``bundles`` field in
                # ``.install_meta.yaml``.
                "installed_bundles": (e.install_meta or {}).get("bundles"),
                # ``skills``: what this slot ships and each one's own
                # setting -- "on", "off" (deactivated), "not-enabled"
                # (the loadout declares skills.enabled and this is not in
                # it), or "gated" (its bundle's config requirements are
                # unmet). Empty list for a toolkit that ships none.
                #
                # This is the skill's setting, not the net outcome: an
                # inactive toolkit surfaces nothing whatever its skills
                # say, so a consumer wanting "is this in front of an
                # agent" reads ``state == "on" and active``. Kept
                # separate because collapsing them would lose the
                # difference between a skill you turned off and a
                # toolkit you never activated.
                #
                # ``doc`` is the markdown to read; ``root`` is what the
                # author named the skill -- the directory for a dir-form
                # skill, the file itself for a file-form one, with
                # ``is_dir`` saying which. A consumer materialising
                # skills somewhere toolbase has no adapter for -- a
                # benchmark sandbox, a CI job -- copies ``root``: take
                # only ``doc`` and a guide whose substance is in
                # ``references/`` arrives as an index of dangling links.
                "skills": _json_skill_rows(e.name, e.path, loadout_name),
            }
            for e in _list_sorted_entries(entries)
        ]
        click.echo(json.dumps(payload, indent=2))
        return

    if not entries:
        console.print("[dim]No toolkits installed.[/dim]")
        console.print(
            "\nTry: [cyan]tb install arxiv-search[/cyan]"
        )
        return

    if active_loadout is not None:
        console.print(f"[dim]Active loadout: {active_loadout}[/dim]\n")
    else:
        console.print(
            "[dim]No active loadout — nothing is served. "
            "Run `tb activate <toolkit>` to expose tools.[/dim]\n"
        )

    # Group entries by toolkit name; within a name, sort by version desc.
    from .envs import version_sort_key
    grouped: dict[str, list] = {}
    for e in entries:
        grouped.setdefault(e.name, []).append(e)
    for k in grouped:
        # Same ordering resolution uses, so the row order and the
        # serving marker can't tell different stories.
        grouped[k].sort(key=lambda e: version_sort_key(e.version), reverse=True)

    any_pin_applied = False
    any_ambiguous = False
    for name in sorted(grouped):
        is_active = name in active_set
        mark = "[green]✓[/green]" if is_active else "[red]✗[/red]"
        status = "active" if is_active else "inactive"
        console.print(f"{mark} [cyan]{name}[/cyan] [dim]({status})[/dim]")
        resolution = resolutions[name]
        multi_version = len(grouped[name]) > 1
        for entry in grouped[name]:
            if pin_map.get(name) == entry.version:
                any_pin_applied = True
            # A leading bullet on the slot that serves, so the column
            # scans down a long list. Only when there's a choice to be
            # made — on a single-version toolkit it would be noise. The
            # reason line below says *why* it won, so no pin marker is
            # needed on the row as well.
            serving = multi_version and entry.version == resolution.version
            bullet = "[green]➤[/green]" if serving else " "
            last_used = _format_last_used(entry.last_used_iso)
            size = _format_disk_size(entry.disk_size_bytes)
            # Editable slots show a "-> <source>" indicator so it's
            # obvious the slot is a live link, not a frozen install.
            meta = entry.install_meta or {}
            editable_src = meta.get("source_path") if meta.get("editable") else None
            # Subset install indicator. ``bundles`` is absent on a full
            # install (legacy/everything-installed semantic) and a list —
            # possibly empty — on a subset install. Without this hint the
            # user has no way to tell from `tb list` that their slot only
            # has some bundles' deps; the rest are silently skipped at
            # serve time.
            installed_bundles = meta.get("bundles")
            if installed_bundles is not None:
                if installed_bundles:
                    subset_tag = (
                        f"  [dim]\\[subset: "
                        f"{', '.join(installed_bundles)}][/dim]"
                    )
                else:
                    subset_tag = "  [dim]\\[subset: (base only)][/dim]"
            else:
                subset_tag = ""
            # Version column padded a little so the parenthetical
            # aligns across rows that have / don't have the pin marker.
            ver_cell = f"{entry.version}"
            if editable_src:
                console.print(
                    f"  {bullet} {ver_cell}   "
                    f"[dim](→ {editable_src}, used {last_used}, {size})[/dim]"
                    f"{subset_tag}"
                )
            else:
                console.print(
                    f"  {bullet} {ver_cell}   "
                    f"[dim](used {last_used}, {size})[/dim]"
                    f"{subset_tag}"
                )
        # State the resolution outright. A dangling pin means serve skips
        # the toolkit entirely, which no marker on a version row conveys;
        # an unpinned multi-version toolkit is being resolved by a rule
        # (highest wins) the user never asked for.
        if not resolution.ok:
            console.print(
                f"    [yellow]⚠ not served: {resolution.describe()}[/yellow]"
            )
        elif multi_version:
            any_ambiguous = any_ambiguous or resolution.is_ambiguous
            console.print(
                f"    [dim]serving {resolution.version} "
                f"({resolution.describe()})[/dim]"
            )
        # An editable checkout that isn't serving: same condition as
        # discovery's shadow_note, so the two views agree. This is the
        # "my edits do nothing" symptom, and the fix is one command.
        editable_slots = sorted(
            (e.version for e in grouped[name] if _is_editable(e.version)),
            key=lambda v: (v != EDITABLE_VERSION, v),
        )
        if (editable_slots and resolution.ok
                and not _is_editable(resolution.version)):
            console.print(
                f"    [yellow]⚠ checkout not served — "
                f"`tb use {name}@{editable_slots[0]}`[/yellow]"
            )
        if verbose:
            _list_print_tools_verbose(
                name, resolved_loadout, _name_collisions,
                resolution=resolution,
                multi_version=multi_version,
                cli_loadout=loadout_name,
            )

    if any_pin_applied and manifest_path is not None:
        # Where the versions came from. One line, no marker legend —
        # the per-toolkit "serving X (pinned to X)" already says which.
        console.print()
        console.print(f"[dim]versions from {_display_path(manifest_path)}[/dim]")

    if any_ambiguous:
        # Printed once rather than per toolkit: with several unpinned
        # multi-version toolkits the same advice on every one is noise.
        console.print()
        console.print(
            "[dim]➤ = serving. Choose with `tb use <toolkit>@<version>`.[/dim]"
        )


def _list_resolve_active(cli_loadout: Optional[str] = None):
    """Best-effort active-loadout resolution for ``tb list``.

    Returns ``(resolved_loadout_or_None, active_toolkit_names)``. A toolkit
    is "active" when the active loadout names it and serve.yaml doesn't
    blocklist it. No active loadout (or a malformed one) yields
    ``(None, set())`` — list never errors over serve config.

    ``cli_loadout`` resolves a NAMED loadout instead of the active one, the
    same one-shot override ``tb serve --loadout`` takes. Reporting commands
    need it because the configuration a caller asks about is often not the
    one currently set as default -- a benchmark arm, say.
    """
    from .serve.loadouts import resolve_loadout
    from .serve.config import ServeConfigError
    try:
        project_root, _src = _resolve_active_project_root()
        resolved = resolve_loadout(project_root, cli_loadout=cli_loadout)
    except (ServeConfigError, Exception):
        return None, set()
    disabled = set(resolved.disabled_toolkits)
    active = {tk for tk in resolved.toolkits if tk not in disabled}
    return resolved, active


def _toolkit_declared_tool_names(name: str) -> set:
    """Bare tool names a toolkit declares in its ``toolkit.yaml`` (empty for
    implicit-form toolkits that don't enumerate tools there)."""
    from .serve.orchestrator import (
        discover_toolkits, _resolve_bundle_availability,
    )
    disc = next(
        (d for d in discover_toolkits()
         if d.name == name and d.skip_reason is None),
        None,
    )
    if disc is None:
        return set()
    _availability, name_to_bundles = _resolve_bundle_availability(disc)
    return set(name_to_bundles or {})


def _active_name_collisions(active_toolkit_names) -> dict:
    """``{bare_name: [toolkits]}`` for tool names declared by more than one of
    the given (active) toolkits — the ``tb list -v`` / ``tb install`` view of
    :func:`toolbase.naming.find_name_collisions`."""
    from .naming import find_name_collisions
    return find_name_collisions(
        {tk: _toolkit_declared_tool_names(tk) for tk in active_toolkit_names}
    )


def _warn_install_name_collisions(new_toolkit: str) -> None:
    """After an install, warn if the toolkit shares any bare tool name with an
    already-active toolkit (a clash only if ever served un-namespaced; harmless
    under the default ``<toolkit>__<tool>`` form). Best-effort — never raises,
    never blocks the install."""
    try:
        _resolved, active = _list_resolve_active()
        others = {tk for tk in active if tk != new_toolkit}
        new_tools = _toolkit_declared_tool_names(new_toolkit)
        if not others or not new_tools:
            return
        overlaps = {}
        for tk in others:
            shared = sorted(new_tools & _toolkit_declared_tool_names(tk))
            if shared:
                overlaps[tk] = shared
        if not overlaps:
            return
        console.print(
            f"\n[yellow]⚠ {new_toolkit} shares tool name(s) with active "
            "toolkit(s):[/yellow]"
        )
        for tk, shared in sorted(overlaps.items()):
            console.print(f"    [dim]{', '.join(shared)} — also in {tk}[/dim]")
        console.print(
            "  [dim]Served distinctly as <toolkit>__<tool>, so this is only a "
            "clash if tools are served un-namespaced. To pre-empt it: set a "
            "toolkit.yaml display_name:, tb deactivate one, or keep the "
            "namespaced default.[/dim]"
        )
    except Exception:
        pass  # a heads-up must never break install


def _list_print_tools_verbose(
    name, resolved_loadout, collisions=None, *,
    resolution=None, multi_version=False, cli_loadout=None,
) -> None:
    """Print a toolkit's declared tools with served/hidden status.

    Tool list comes from the toolkit.yaml declaration (explicit form);
    implicit-form toolkits don't enumerate tools there, so we say so.

    ``resolution`` is the caller's already-computed version resolution;
    when it failed the caller has printed the reason, so we don't repeat
    it. ``multi_version`` captions the tool block with the version it
    describes — with several slots installed, an uncaptioned list looks
    like it belongs to the last version row printed above it.
    """
    from .serve.orchestrator import discover_toolkits, _resolve_bundle_availability
    from .serve.loadouts import tool_is_served
    from .envs.cache import installed_bundles as _installed_bundles

    disc = next((d for d in discover_toolkits() if d.name == name), None)
    if disc is None:
        return
    if disc.skip_reason:
        # The toolkit is installed but serve would refuse to spawn it.
        # Silence here reads as "this toolkit has no tools" — say why
        # instead, unless the caller already reported the same problem.
        if resolution is None or resolution.ok:
            console.print(
                f"    [yellow]⚠ not served: {disc.skip_reason}[/yellow]"
            )
        return
    # A toolkit absent from the active loadout serves nothing, and
    # surfaces no skills either. Resolved before the early return below
    # so both exits agree on it.
    toolkit_active = bool(
        resolved_loadout is not None and name in resolved_loadout.toolkits
    )

    availability, name_to_bundles = _resolve_bundle_availability(disc)
    if not name_to_bundles:
        console.print(
            "    [dim](tools not enumerated in toolkit.yaml; served list "
            "is available at serve time)[/dim]"
        )
        # Skills are discovered from the filesystem, not the tool
        # declaration, so they are knowable even here.
        _list_print_skills(name, disc.path, toolkit_active,
                           cli_loadout=cli_loadout)
        return
    if multi_version:
        console.print(f"    [dim]tools in {disc.path.name}:[/dim]")

    # Subset-install scope. ``None`` (legacy / full install) means
    # nothing is gated by install scope here; a set means tools whose
    # bundles don't intersect it can't be served because their pip
    # deps aren't in the cache venv. Matches the orchestrator path
    # (orchestrator.py:1032) so the two views never disagree.
    installed_list = _installed_bundles(disc.path)
    installed_set = (
        set(installed_list) if installed_list is not None else None
    )

    sel = None
    global_disabled: set = set()
    if resolved_loadout is not None:
        sel = resolved_loadout.toolkits.get(name)
        prefix = f"{name}__"
        global_disabled = {
            q.split("__", 1)[1]
            for q in resolved_loadout.disabled_tools
            if q.startswith(prefix)
        }

    # Tools are grouped under the bundle they belong to. A 60-tool
    # toolkit across 12 bundles is unreadable as one alphabetical list,
    # and the gating annotations repeat identically on every row of a
    # gated bundle; as a group header each is stated once, next to the
    # command that clears it.
    by_bundle: Dict[Optional[str], List[str]] = {}
    for tool in sorted(name_to_bundles):
        # A tool in several bundles is listed under each of them (rare,
        # and less confusing than picking one arbitrarily); a tool with
        # no bundle goes in the trailing ``None`` group.
        for bundle in name_to_bundles[tool] or [None]:
            by_bundle.setdefault(bundle, []).append(tool)

    # Skills group the same way. A skill's ``bundle:`` frontmatter ties it
    # to that bundle's availability exactly as a tool's does -- the same
    # gate drops both -- so listing them apart made the tie invisible and
    # left the header's "needs config" note looking like it applied only
    # to tools. A skill scoped to a bundle the toolkit doesn't declare
    # falls through to the trailing block rather than inventing a header.
    skills_by_bundle: Dict[str, List[tuple]] = {}
    loose_skills: List[tuple] = []
    for row in _toolkit_skill_status(name, disc.path, cli_loadout):
        if row[2] is not None and row[2] in by_bundle:
            skills_by_bundle.setdefault(row[2], []).append(row)
        else:
            loose_skills.append(row)

    def _gated(bundle: Optional[str]) -> bool:
        if bundle is None:
            return False
        return (
            (installed_set is not None and bundle not in installed_set)
            or bundle in availability.dropped_bundles
        )

    # Usable bundles first, then gated ones, ungrouped tools last.
    ordered = sorted(
        by_bundle,
        key=lambda b: (b is None, _gated(b), b or ""),
    )

    for bundle in ordered:
        tools = by_bundle[bundle]
        if bundle is None:
            # A toolkit that declares no bundles at all has nothing to
            # group by; the header would be the only one printed.
            if len(ordered) > 1:
                console.print("    [dim](no bundle)[/dim]")
        else:
            not_installed = (
                installed_set is not None and bundle not in installed_set
            )
            missing_cfg = availability.dropped_bundles.get(bundle)
            if not_installed:
                # Deps for this bundle were never pip-installed, so none
                # of its tools can be served whatever the loadout says.
                # Escaped: Rich would read the bracketed bundle name in
                # the install command as a style tag and swallow it.
                header_note = (
                    f"  [yellow]✗ not installed[/yellow] "
                    f"[dim]— add with `tb install {name}\\[{bundle}]`[/dim]"
                )
            elif missing_cfg:
                header_note = (
                    f"  [yellow]⚠ needs config: "
                    f"{', '.join(missing_cfg)}[/yellow]"
                )
            else:
                header_note = ""
            console.print(f"    [cyan]\\[{bundle}][/cyan]{header_note}")
            if not_installed:
                # Names only. Per-tool status would be a column of ✗ all
                # explained by the header, but dropping the names makes
                # the tools undiscoverable until the bundle is installed.
                names = tools + [
                    f"{r[0]} (skill)"
                    for r in skills_by_bundle.get(bundle) or []
                ]
                console.print(f"      [dim]{', '.join(names)}[/dim]")
                continue

        for tool in tools:
            bundles = name_to_bundles[tool]
            served = toolkit_active and tool_is_served(
                tool, bundles, sel, availability, global_disabled,
                installed_bundles=installed_set,
            )
            mk = "[green]✓[/green]" if served else "[red]✗[/red]"
            # Only the *other* bundles are worth naming — this one is the
            # header the tool is printed under.
            others_b = [b for b in bundles if b != bundle]
            btag = (
                f" [dim](also in: {', '.join(others_b)})[/dim]"
                if others_b else ""
            )
            clash = ""
            others = [tk for tk in (collisions or {}).get(tool, []) if tk != name]
            if others:
                clash = (
                    f" [yellow](name also in: {', '.join(others)})[/yellow]"
                )
            console.print(f"      {mk} {tool}{btag}{clash}")

        # This bundle's skills, right under its tools. The header already
        # gave the reason a gated bundle's rows are ✗, so they don't
        # repeat it the way the trailing block has to.
        for slug, state, _b in skills_by_bundle.get(bundle) or []:
            served = toolkit_active and state == "on"
            mk = "[green]✓[/green]" if served else "[red]✗[/red]"
            # The header explains a gated bundle's rows, and the toolkit
            # header explains an inactive toolkit's, so neither repeats
            # it. "off" and "not-enabled" are the user's own doing and no
            # header accounts for them.
            note = ""
            if state in ("off", "not-enabled"):
                note = f": {_skill_state_hint(state, name, slug, None)}"
            console.print(f"      {mk} {slug} [dim](skill{note})[/dim]")

    # Skills that belong to no bundle, under their own header. A toolkit's
    # skills are as much of what it offers as its tools -- they reach the
    # agent by the same act of activating it -- and nothing else in a read
    # command showed they existed.
    _list_print_skills(name, disc.path, toolkit_active,
                       rows=loose_skills, cli_loadout=cli_loadout)


def _json_skill_rows(name: str, toolkit_dir: Path,
                     cli_loadout: Optional[str] = None) -> "list[dict]":
    """A slot's skills for ``tb list --json``, with their paths.

    The paths are what makes this answerable by a consumer that has to put
    the skills somewhere itself: ``tb connect`` is the only thing that
    materialises them, so anything with its own layout would otherwise
    re-derive bundle gating, the loadout lists and slug normalisation, and
    re-derivation drifts.

    ``root`` is the unit to copy and ``is_dir`` says how -- a dir-form
    skill's ``references/`` and ``scripts/`` live beside its ``SKILL.md``
    and have to come along, while a file-form skill IS its markdown
    (``root == doc``).
    """
    from .skills import discover_skills

    by_slug = {src.slug: src for src in discover_skills(toolkit_dir)}
    rows = []
    for slug, state, bundle in _toolkit_skill_status(
            name, toolkit_dir, cli_loadout):
        src = by_slug.get(slug)
        rows.append({
            "slug": slug,
            "state": state,
            "bundle": bundle,
            "doc": str(src.doc) if src else None,
            "root": str(src.root) if src else None,
            "is_dir": src.is_dir if src else None,
        })
    return rows


def _skill_state_hint(state: str, name: str, slug: str,
                      bundle: Optional[str]) -> str:
    """How to fix a skill that isn't surfaced, for a read command's dim note.

    One phrasing for every surface. The reasons are fixed differently, and
    the previous split -- each caller writing its own text, with a trailing
    ``else`` that assumed "gated" -- told a user whose skill was left out of
    ``skills.enabled`` to go set a config value, and printed "needs the None
    bundle" for a skill that declares no bundle at all.

    Each hint opens with the state itself, the same word ``tb skills`` and
    ``tb list --json`` use, so one vocabulary describes a skill wherever you
    meet it.
    """
    if state == "off":
        return f"off — `tb activate {name}__{slug}`"
    if state == "not-enabled":
        return (f"not-enabled — not in this loadout's skills.enabled; "
                f"`tb activate {name}__{slug}`")
    if state == "gated" and bundle is not None:
        return f"gated — needs the {bundle} bundle"
    return state


def _list_print_skills(
    name: str, toolkit_dir: Path, toolkit_active: bool, *, rows=None,
    cli_loadout=None,
) -> None:
    """Print a toolkit's skills with the same served/hidden marks tools use.

    ``toolkit_active`` gates the tick the same way it gates a tool's: an
    inactive toolkit surfaces nothing, so a ✓ beside its skill would say
    the opposite of what is true.

    ``rows`` narrows the block to a caller-chosen subset — the verbose
    listing prints each bundle's skills under that bundle and passes only
    the bundle-less remainder here. ``None`` prints them all, for the
    caller that has no bundles to group under.
    """
    if rows is None:
        rows = _toolkit_skill_status(name, toolkit_dir, cli_loadout)
    if not rows:
        return
    console.print("    [cyan]\\[skills][/cyan]")
    for slug, state, detail in rows:
        if state == "on":
            mk = "[green]✓[/green]" if toolkit_active else "[red]✗[/red]"
            console.print(f"      {mk} {slug}")
        else:
            hint = _skill_state_hint(state, name, slug, detail)
            console.print(
                f"      [red]✗[/red] {slug} [dim]({hint})[/dim]"
            )


def _list_sorted_entries(entries):
    """Return entries deterministically sorted by (name asc, version desc).

    Two stable passes rather than one composite key: the version key is a
    nested tuple (rank, parts) that can't be negated to invert it.
    """
    from .envs import version_sort_key
    by_version = sorted(
        entries, key=lambda e: version_sort_key(e.version), reverse=True,
    )
    return sorted(by_version, key=lambda e: e.name)


def _list_resolve_pin_map(entries):
    """Return ``(pin_map, source_path)`` for the active context.

    ``pin_map`` is ``{toolkit_name: pinned_version}``. It comes from
    ``active_pins`` — the same call serve and setup make — so the ``*``
    markers can never disagree with what actually runs. That means the
    active loadout's ``version:`` entries, with any legacy manifest pins
    underneath. ``source_path`` is the file to name in the legend.

    Read-only; never creates a project dir. Unreadable state degrades to
    "no pins" rather than breaking the listing.
    """
    if not entries:
        return {}, None
    try:
        from .envs import active_pins as _active_pins
        project_root, _source = _resolve_active_project_root()
        pins = _active_pins(project_root)
        if not pins:
            return {}, None
        return pins, _pin_source_path(project_root)
    except Exception:
        return {}, None


def _pin_source_path(project_root):
    """The file the pin legend should name: the active loadout if there
    is one, else the legacy manifest it fell back to."""
    from .envs import project_manifest_path as _project_manifest_path
    try:
        from .serve.loadouts import resolve_loadout
        resolved = resolve_loadout(project_root)
        if resolved.versions:
            from .serve.loadout_scaffold import default_loadout_path
            scope = "user" if _is_default_project_root(project_root) else "project"
            return default_loadout_path(scope, project_root)
    except Exception:
        pass
    return _project_manifest_path(project_root)


def _is_default_project_root(project_root) -> bool:
    from .envs import default_project_root as _default_project_root
    try:
        return Path(project_root).resolve() == _default_project_root().resolve()
    except Exception:
        return False


def _format_last_used(
    iso_stamp: Optional[str],
    *,
    now: Optional[datetime] = None,
) -> str:
    """Render an ISO-8601 timestamp as a human-friendly 'X ago'.

    Phase-5 forms (spec'd in the Environments brief):
      - missing stamp → ``"never"``
      - <5s →            ``"just now"``
      - <60s →           ``"N seconds ago"`` / ``"1 second ago"``
      - <60m →           ``"N minutes ago"`` / ``"1 minute ago"``
      - <24h →           ``"N hours ago"`` / ``"1 hour ago"``
      - <2d →            ``"yesterday"``
      - <14d →           ``"N days ago"``
      - <8w →            ``"N weeks ago"`` / ``"1 week ago"``
      - >=8w →           ``"N months ago"`` (rough; 30-day months)

    ``now`` is injectable for deterministic tests. Never raises —
    formatting issues fall back to the raw stamp.
    """
    if not iso_stamp:
        return "never"
    try:
        ts = datetime.fromisoformat(iso_stamp)
    except (TypeError, ValueError):
        return iso_stamp
    reference = now if now is not None else datetime.now()
    delta = reference - ts
    secs = int(delta.total_seconds())
    if secs < 0:
        return "just now"  # clock skew
    if secs < 5:
        return "just now"
    if secs < 60:
        return f"{secs} seconds ago" if secs != 1 else "1 second ago"
    if secs < 3600:
        m = secs // 60
        return f"{m} minutes ago" if m != 1 else "1 minute ago"
    if secs < 86400:
        h = secs // 3600
        return f"{h} hours ago" if h != 1 else "1 hour ago"
    days = secs // 86400
    if days < 2:
        return "yesterday"
    if days < 14:
        return f"{days} days ago"
    weeks = days // 7
    if weeks < 8:
        return f"{weeks} weeks ago" if weeks != 1 else "1 week ago"
    months = days // 30
    return f"{months} months ago" if months != 1 else "1 month ago"


def _format_disk_size(size_bytes: Optional[int]) -> str:
    """Render a byte count as a human-friendly string. ``None`` → '—'."""
    if size_bytes is None:
        return "—"
    n = float(size_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            if unit == "B":
                return f"{int(n)} {unit}"
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


@main.command(name="use")
@click.argument("target")
@click.option(
    '--user', '-u', 'user_scope', is_flag=True, default=False,
    help=(
        'Choose for you everywhere, rather than for this project.'
    ),
)
@click.option(
    '--project', '-p', 'project_scope', is_flag=True, default=False,
    help=(
        "Choose for THIS project (the default), creating .toolbase/ here "
        "if there is none above."
    ),
)
@_private_option
def use_cmd(target, user_scope, project_scope, private_scope):
    """Choose which installed version of a toolkit serves.

    \b
    Writes the pin and nothing else — no download, no environment
    rebuild. Both versions stay in the cache; this only decides which
    one `tb serve` spawns.

    \b
        tb use calculator@1.4.0     serve 1.4.0
        tb use calculator@editable  serve your local checkout
        tb use calculator           clear the pin (highest installed wins)

    \b
    Scope matches every other state-changing command: this project by
    default, -u for you everywhere, --private for this project's
    gitignored layer. An `editable` choice is routed to the private
    layer, since it names a checkout no other machine has.

    The change takes effect the next time `tb serve` starts, so restart
    your agent session to pick it up.
    """
    from .envs import (
        list_versions as _list_versions,
        resolve_version as _resolve_version,
        sort_versions as _sort_versions,
        active_pins as _active_pins,
    )
    from .serve.loadout_scaffold import set_version as _set_loadout_version

    scope = _resolve_scope(
        user_scope, project_scope, private_scope, default=SCOPE_PROJECT,
    )

    name, _, version = target.partition("@")
    version = version or None
    if not name:
        raise click.UsageError(
            f"Bad target {target!r} — expected <toolkit> or "
            "<toolkit>@<version>."
        )

    versions = _list_versions(name)
    if not versions:
        console.print(f"[red]✗ Toolkit '{name}' is not installed.[/red]")
        console.print(f"\nInstall it: [cyan]toolbase install {name}[/cyan]")
        sys.exit(1)

    if version is not None and version not in versions:
        console.print(f"[red]✗ {name} v{version} is not installed.[/red]")
        console.print(
            f"Installed versions: {', '.join(_sort_versions(versions))}"
        )
        console.print(
            f"\nInstall it first: "
            f"[cyan]toolbase install {name}@{version}[/cyan]"
        )
        sys.exit(1)

    # An editable slot points at this machine's checkout, so committing
    # that choice would leave a teammate with a pin to a directory they
    # don't have. Route it to the private layer unless the user picked
    # user scope, which is never committed either.
    if _is_editable(version) and scope == SCOPE_PROJECT:
        scope = SCOPE_PRIVATE
        console.print(
            "[dim]Editable pins are machine-only — writing the "
            "gitignored layer.[/dim]"
        )

    loadout_root = None if scope == SCOPE_USER else _cwd_project_root()
    result = _set_loadout_version(
        name, version, scope=scope, project_root=loadout_root,
    )
    if scope == SCOPE_PRIVATE:
        _ensure_toolbase_gitignore(result.path.parent.parent)
    if result.changed:
        console.print(f"[green]✓[/green] {result.message}")
    else:
        console.print(f"[dim]{result.message}[/dim]")

    console.print(f"[dim]Loadout: {_display_path(result.path)}[/dim]")
    from .envs import default_project_root as _default_project_root
    scope_root = (
        loadout_root if loadout_root is not None else _default_project_root()
    )

    # The resolution reported is the one for the scope we wrote. That is
    # only the whole story when that scope governs cwd — otherwise say so
    # outright, because "now serves X" read from inside a project that
    # resolves differently is worse than saying nothing.
    if scope == SCOPE_USER:
        _warn_pin_scope_not_active(scope_root, name, version)
    resolution = _resolve_version(
        _list_versions(name), pin=_active_pins(scope_root).get(name),
    )
    if not resolution.ok:
        console.print(f"[yellow]⚠ {resolution.describe()}[/yellow]")
    elif version is None:
        console.print(
            f"[dim]{name} now resolves to {resolution.version} "
            f"({resolution.describe()}).[/dim]"
        )
    console.print("[dim]Restart your agent session to pick this up.[/dim]")


def _drop_stale_version_records(name: str) -> None:
    """Forget recorded versions of ``name`` whose slots are gone.

    Called after anything that deletes slots — ``uninstall`` and
    ``clean``. A pin or loadout entry naming a version that no longer
    exists doesn't fall back: serve skips the toolkit outright, so it
    stays broken even after a good reinstall of a different version.

    The active project AND the default-project are both cleaned. The
    binaries are gone globally, so a record naming them dangles wherever
    it lives, and pre-0.12 installs pinned the default-project even when
    run from inside a project — cleaning only the active one orphaned
    that pin and made serve skip the toolkit everywhere the
    default-project applies.

    Never creates a project: absent manifests have no pin to remove,
    which ``remove_pin`` treats as a no-op.
    """
    try:
        from .envs import (
            local_manifest_path as _local_manifest_path,
            load_manifest as _load_manifest_for_pins,
            default_project_root as _default_project_root,
            project_manifest_path as _project_manifest_path,
            list_versions as _list_versions,
            remove_pin as _remove_pin,
        )
        project_root, _source = _resolve_active_project_root()
        roots = [project_root]
        default_root = _default_project_root()
        if default_root.resolve() != project_root.resolve():
            roots.append(default_root)
        layers = []
        for root in roots:
            committed = _project_manifest_path(root)
            layers += [committed, _local_manifest_path(committed)]

        remaining = _list_versions(name)
        for layer in layers:
            if not remaining:
                _remove_pin(layer, name)
                continue
            # Some versions remain. A pin still naming a removed version
            # dangles — serving would SKIP the toolkit entirely even
            # though usable slots exist. Remove it loudly; unpinned
            # resolution falls back to the highest remaining slot.
            pins = {e.name: e.version
                    for e in _load_manifest_for_pins(layer).toolkits}
            pinned = pins.get(name)
            if pinned is not None and pinned not in remaining:
                _remove_pin(layer, name)
                console.print(
                    f"[yellow]⚠ Removed stale pin {name}@{pinned} from "
                    f"{_display_path(layer)} — {', '.join(remaining)} "
                    f"remain[/yellow]"
                )

        # And the loadouts, which is where versions actually live now.
        # Same rule, newer file.
        _clear_stale_loadout_versions(name, roots, remaining)
    except Exception as e:
        # Loud, not dim. This catch exists for unreadable or absent
        # manifests, but it will swallow anything -- during this
        # refactor it turned a NameError into a note nobody would read,
        # while pins quietly survived the uninstall that should have
        # cleared them. If it fires, stale records are still on disk and
        # serve will skip the toolkit.
        console.print(
            f"[yellow]⚠ Could not clear version records for {name}: {e}[/yellow]"
        )
        console.print(
            "    [dim]A pin naming a removed version makes serve skip the "
            "toolkit; check `tb status`.[/dim]"
        )


@main.command(name="migrate")
@click.option("--dry-run", is_flag=True, default=False,
              help="Show what would move and stop.")
@_interactive_options
def migrate_cmd(dry_run, yes, no_, no_input):
    """Move pre-0.12 state onto the current layout.

    \b
    Reading both shapes forever is not the same as being migrated:
    `profiles/` and `loadouts/` sitting side by side is a state nothing
    intends and everything has to keep accounting for. This translates
    once, so there is one place a loadout lives.

    \b
    Moves each scope's `profiles/*.yaml` into `loadouts/`, and rewrites
    serve.yaml's `default.profile` key to `default.loadout`. A name
    already present in `loadouts/` is left alone and reported, never
    overwritten.

    \b
    Nothing here changes what resolves — discovery already reads both —
    so this is safe to run at any time, and a no-op once done.
    """
    from .envs.paths import (
        user_loadouts_dir, project_loadouts_dir,
        legacy_user_profiles_dir, legacy_project_profiles_dir,
    )
    project_root, _src = _resolve_active_project_root()
    scopes = [
        ("user", legacy_user_profiles_dir(), user_loadouts_dir()),
        ("project", legacy_project_profiles_dir(project_root),
         project_loadouts_dir(project_root)),
    ]

    moves, clashes = [], []
    for scope, legacy, current in scopes:
        if not legacy.is_dir():
            continue
        for src in sorted(legacy.glob("*.yaml")):
            dest = current / src.name
            (clashes if dest.exists() else moves).append((scope, src, dest))

    serve_yaml = _serve_yaml_needing_key_rename()

    if not moves and not clashes and serve_yaml is None:
        console.print("Nothing to migrate — already on the current layout.")
        return

    for scope, src, dest in moves:
        console.print(
            f"  {scope:<8} {src.name}  [dim]{_display_path(src.parent)} → "
            f"{_display_path(dest.parent)}[/dim]"
        )
    for scope, src, dest in clashes:
        console.print(
            f"  [yellow]![/yellow] {scope:<6} {src.name} "
            f"[dim]already exists in loadouts/ — left in place[/dim]"
        )
    if serve_yaml is not None:
        console.print(
            f"  serve.yaml  [dim]default.profile → default.loadout "
            f"({_display_path(serve_yaml)})[/dim]"
        )

    if dry_run:
        console.print("\n[dim]--dry-run: nothing moved.[/dim]")
        return
    mode = _resolve_prompt_mode(yes, no_, no_input)
    if not _confirm("Migrate?", default=True, mode=mode):
        console.print("[dim]Nothing moved.[/dim]")
        return

    moved = 0
    for _scope, src, dest in moves:
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dest))
            moved += 1
        except OSError as exc:
            console.print(f"[red]✗[/red] {src.name}: {exc}")
    for _scope, legacy, _current in scopes:
        # An emptied profiles/ is just a place for the next one to
        # reappear; leave it if the user still has files there.
        if legacy.is_dir() and not any(legacy.iterdir()):
            try:
                legacy.rmdir()
            except OSError:
                pass
    if serve_yaml is not None:
        _rename_serve_default_profile_key(serve_yaml)

    console.print(
        f"\n[green]✓[/green] migrated {moved} loadout"
        f"{'s' if moved != 1 else ''}"
        + ("; serve.yaml key updated" if serve_yaml is not None else "")
    )
    if clashes:
        console.print(
            "[dim]The names left in place already exist in loadouts/; "
            "compare and delete the old file by hand.[/dim]"
        )


def _serve_yaml_needing_key_rename():
    """The serve.yaml still spelling the active loadout ``default.profile``."""
    path = toolbase_config_dir() / "serve.yaml"
    if not path.is_file():
        return None
    try:
        import yaml as _yaml
        data = _yaml.safe_load(path.read_text()) or {}
    except Exception:
        return None
    default = data.get("default")
    if not isinstance(default, dict):
        return None
    return path if "profile" in default and "loadout" not in default else None


def _rename_serve_default_profile_key(path: Path) -> None:
    """Rewrite ``default.profile`` to ``default.loadout`` in place.

    Line-oriented so comments and ordering survive -- a serve.yaml is a
    file people edit, and rewriting it through a YAML round-trip to
    change one key would reflow the rest.
    """
    try:
        lines = path.read_text().splitlines(keepends=True)
        for i, line in enumerate(lines):
            stripped = line.lstrip()
            if stripped.startswith("profile:"):
                indent = line[: len(line) - len(stripped)]
                lines[i] = f"{indent}loadout:{stripped[len('profile:'):]}"
                break
        path.write_text("".join(lines))
    except Exception as exc:
        console.print(f"[yellow]Could not update serve.yaml: {exc}[/yellow]")


@main.command(name="clean")
@click.option("--dry-run", is_flag=True, default=False,
              help="List what would be removed and stop.")
@_interactive_options
def clean_cmd(dry_run, yes, no_, no_input):
    """Remove installs that can no longer run.

    \b
    For a toolkit whose Python is gone — usually because it was
    installed from an environment (a conda env, say) that was later
    deleted. A venv only symlinks the interpreter that built it, so
    removing that environment strands the toolkit.

    \b
    Prints the command to put each one back. Reinstalling builds
    against whatever Python is running toolbase now.

    \b
    Clears each toolkit's pins and loadout entries too, so nothing is
    left naming a version that no longer exists — a dangling entry makes
    serve skip the toolkit even after a good reinstall.

    \b
    Editable installs are reported but not removed: the slot is a
    symlink to your working copy, and taking it away is a bigger call
    than this command should make on its own. The exact `tb install -e`
    to rebuild it is printed.
    """
    from .envs import walk_cache, interpreter_problem

    broken, editable = [], []
    for e in walk_cache():
        meta = dict(e.install_meta or {})
        meta.update(e.legacy_meta or {})
        if not interpreter_problem(meta):
            continue
        if meta.get("editable") or meta.get("source_path"):
            editable.append((e, meta))
        else:
            broken.append((e, meta))

    if not broken and not editable:
        console.print("Nothing to clean — every install has a working Python.")
        return

    for entry, meta in editable:
        console.print(
            f"[yellow]![/yellow] {entry.name}@{entry.version} "
            f"[dim]editable, left alone — "
            f"reinstall with `tb install -e "
            f"{meta.get('source_path', '<path>')}`[/dim]"
        )

    if not broken:
        return

    console.print("These cannot run and would be removed:")
    for entry, _ in broken:
        console.print(f"  {entry.name}@{entry.version}   [dim]{entry.path}[/dim]")
    if dry_run:
        console.print("\n[dim]--dry-run: nothing removed.[/dim]")
        return

    mode = _resolve_prompt_mode(yes, no_, no_input)
    if not _confirm(
        f"Remove {len(broken)} unusable install(s)?",
        default=False, mode=mode, consequential=True,
    ):
        console.print("[dim]Nothing removed.[/dim]")
        return

    removed, restore = 0, []
    for entry, _ in broken:
        try:
            shutil.rmtree(entry.path)
            # cache/<name>/<version>/ — drop <name>/ once its last
            # version goes, so the walker stops reporting a toolkit
            # with nothing in it.
            parent = entry.path.parent
            if parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
        except OSError as exc:
            console.print(f"[red]✗[/red] {entry.name}@{entry.version}: {exc}")
            continue
        # Same cleanup uninstall does: a pin or loadout entry naming a
        # slot that is gone makes serve skip the toolkit outright.
        _drop_stale_version_records(entry.name)
        _uninstall_cleanup_loadouts(entry.name)
        console.print(f"[green]✓[/green] removed {entry.name}@{entry.version}")
        restore.append(f"tb install {entry.name}@{entry.version}")
        removed += 1

    if removed:
        # Removing costs a reinstall, so hand back the exact commands
        # rather than leaving the version to be remembered -- the pin
        # naming it was just cleared, which is what made it safe to
        # remove and also what erased the record of what was here.
        running = f"{sys.version_info.major}.{sys.version_info.minor}"
        console.print(f"\nPut them back with:")
        for cmd in restore:
            console.print(f"  {cmd}")
        console.print(
            f"[dim]They will build against Python {running} — whatever "
            f"toolbase is running now.[/dim]"
        )


@main.command()
@click.argument('name')
@_interactive_options
def uninstall(name, yes, no_, no_input):
    """
    Uninstall a toolkit.

    \b
    Two forms:
      tb uninstall aster              — removes ALL installed versions
      tb uninstall aster@1.2.0        — removes one version slot only

    Also removes the corresponding pin from every manifest that named
    the removed slot — the active project's and the global
    default-project's, committed and machine-local layers alike.

    Conda environments are torn down before the cache slot is removed
    (so a failure here doesn't leave orphan conda envs behind).

    \b
    Examples:
        toolbase uninstall aster
        toolbase uninstall aster@1.2.0
        toolbase uninstall aster --yes
    """
    from .envs import (
        walk_cache as _walk_cache,
        list_versions as _list_versions,
        find_slot as _find_slot,
        project_manifest_path as _project_manifest_path,
        remove_pin as _remove_pin,
        sort_versions as _sort_versions_for_display,
    )

    mode = _resolve_prompt_mode(yes, no_, no_input)

    # Parse name@version: if @ is present, target one slot; otherwise all versions.
    target_version: Optional[str] = None
    if "@" in name:
        bare, _, ver = name.partition("@")
        if not bare or not ver:
            raise click.UsageError(
                f"Bad name@version syntax: {name!r} (need both sides of @)."
            )
        name = bare
        target_version = ver

    versions = _list_versions(name)
    if not versions:
        console.print(f"[red]✗ Toolkit '{name}' is not installed.[/red]")
        console.print("\nList installed toolkits: [cyan]toolbase list[/cyan]")
        sys.exit(1)

    if target_version is not None:
        slot = _find_slot(name, target_version)
        if slot is None:
            console.print(
                f"[red]✗ {name} v{target_version} is not installed.[/red]"
            )
            console.print(
                f"Installed versions of {name}: "
                f"{', '.join(_sort_versions_for_display(versions))}"
            )
            sys.exit(1)
        targets = [slot]
        plural = f"{name} v{target_version}"
    else:
        targets = [_find_slot(name, v) for v in versions]
        targets = [t for t in targets if t is not None]
        if len(targets) == 1:
            plural = f"{name} v{targets[0].version}"
        else:
            plural = f"{name} ({len(targets)} versions: {', '.join(t.version for t in targets)})"

    console.print(f"\n[bold]Uninstalling {plural}[/bold]")
    for slot in targets:
        console.print(f"  Directory: [dim]{slot.path}[/dim]")
        meta = slot.install_meta or slot.legacy_meta
        env_type = meta.get('install_method') or meta.get('environment')
        env_name = meta.get('env_name')
        if meta.get('env_from'):
            console.print(
                f"  Environment: [dim]that of {name} {meta['env_from']}, "
                f"left in place[/dim]"
            )
        elif env_type == 'conda' and env_name:
            console.print(f"  Conda env: [dim]{env_name}[/dim]")

    # A slot installed with --env-from runs in another slot's environment.
    # Removing that one leaves it unable to start, so say which.
    going = {t.version for t in targets}
    for v in versions:
        if v in going:
            continue
        other = _find_slot(name, v)
        if other is None:
            continue
        donor = (other.install_meta or other.legacy_meta or {}).get('env_from')
        if donor in going:
            console.print(
                f"  [yellow]⚠ {name} {v} runs in the environment of "
                f"{donor} and will not start without it. Reinstall it "
                f"afterwards, or uninstall it too.[/yellow]"
            )

    # Uninstall is consequential.
    if not _confirm(
        "\nProceed?", default=False, mode=mode, consequential=True,
    ):
        console.print("[dim]Cancelled.[/dim]")
        sys.exit(0)

    for slot in targets:
        meta = slot.install_meta or slot.legacy_meta
        env_type = meta.get('install_method') or meta.get('environment')
        env_name = meta.get('env_name')
        # A slot that runs in another slot's environment owns none.
        if meta.get('env_from'):
            env_name = None
        # Remove conda env first.
        if env_type == 'conda' and env_name:
            with console.status(f"[bold blue]Removing conda environment '{env_name}'..."):
                cleanup_conda_environment(env_name)
            console.print(f"[green]✓ Removed conda environment '{env_name}'[/green]")
        try:
            shutil.rmtree(slot.path)
            console.print(f"[green]✓ Removed {slot.path}[/green]")
        except OSError as e:
            console.print(f"[red]✗ Could not remove {slot.path}: {e}[/red]")
            sys.exit(1)

    # If we removed all versions, prune the empty parent dir too.
    from .envs import cache_root as _cache_root
    name_dir = _cache_root() / name
    if name_dir.exists() and not any(name_dir.iterdir()):
        try:
            name_dir.rmdir()
        except OSError:
            pass

    # Update every manifest that could pin what we just deleted.
    #
    # - ``uninstall <name>``: remove the pin entirely.
    # - ``uninstall <name>@<ver>``: leave a pin that still names an
    #   installed version; drop one that names the slot we removed.
    #
    # The active project AND the default-project both get cleaned. The
    # binaries are gone globally, so a pin naming them dangles wherever
    # it lives — and ``tb install`` pins the default-project by default
    # (-g) even when run from inside a project, so cleaning only the
    # active one orphaned that pin and made serve skip the toolkit
    # everywhere the default-project applies.
    #
    # Uninstall never creates a project: absent manifests simply have no
    # pin to remove, which ``remove_pin`` treats as a no-op.
    _drop_stale_version_records(name)

    # Skills + default-loadout cleanup — only when ALL versions are gone.
    if not _list_versions(name):
        # Remove this toolkit's surfaced skills from every harness that has
        # a skill surface, at both scopes. connect surfaces them per-harness
        # per-scope; uninstall reaps them everywhere so no dangling guide
        # outlives its tools. Only this project's scope is reachable from
        # here — another checkout's .claude/skills is cleaned by its own
        # next connect, whose prune drops a toolkit that no longer exists.
        try:
            from .skills import unsurface_skills
            from .connect import all_adapters
            _, here = _resolve_connect_scope(
                user_scope=False, project_scope=False
            )
            for adapter in all_adapters():
                for scope, root in (("user", None), ("project", here)):
                    target = _skill_target_for(adapter, scope, root)
                    if target is None:
                        continue
                    removed_skills = unsurface_skills(name, target)
                    if removed_skills:
                        console.print(
                            f"[dim]  {len(removed_skills)} skill"
                            f"{'s' if len(removed_skills) != 1 else ''} removed "
                            f"from {_display_path(target.root)}/[/dim]"
                        )
        except Exception as e:
            console.print(
                f"[yellow]Could not clean up surfaced skill entries: {e}[/yellow]"
            )

        # Drop the toolkit from the default loadout(s) so an uninstalled
        # toolkit doesn't linger as a dangling reference. Named loadouts
        # are explicit user choices and left untouched (they surface a
        # clear skip at serve time if they reference a missing toolkit).
        _uninstall_cleanup_loadouts(name)

    console.print(f"\n[bold green]✓ Uninstalled {plural}[/bold green]")


def _clear_stale_loadout_versions(name, roots, remaining) -> None:
    """Drop a loadout ``versions:`` entry naming an uninstalled slot.

    Same rule as the manifest pins beside it: a version pointing at a
    slot that no longer exists makes serve skip the toolkit entirely,
    which is worse than falling back to whatever remains. Covers the
    committed and private layers of every root, plus the user loadout.
    """
    import yaml as _yaml
    from .serve.loadout_scaffold import set_version, default_loadout_path

    targets = [("user", None)]
    targets += [(scope, root) for root in roots
                for scope in ("project", "private")]
    seen = set()
    for scope, root in targets:
        try:
            path = default_loadout_path(scope, root)
        except Exception:
            continue
        if path in seen or not path.exists():
            continue
        seen.add(path)
        data = _yaml.safe_load(path.read_text()) or {}
        pinned = (data.get("versions") or {}).get(name)
        if pinned is None or (remaining and pinned in remaining):
            continue
        set_version(name, None, scope=scope, project_root=root)
        if remaining:
            console.print(
                f"[yellow]⚠ Cleared {name} {pinned} from "
                f"{_display_path(path)} — {', '.join(remaining)} "
                f"remain[/yellow]"
            )


def _uninstall_cleanup_loadouts(name: str) -> None:
    """Remove ``name`` from the user and active-project default loadouts.

    Best-effort: only touches an entry that exists, only the ``default``
    loadout, and never raises into the uninstall flow.
    """
    from .serve.loadout_scaffold import deactivate as _deactivate
    for scope, needs_root in (("user", False), ("project", True)):
        try:
            if needs_root:
                root, src = _resolve_active_project_root()
                res = _deactivate(name, scope="project", project_root=root)
            else:
                res = _deactivate(name, scope="user")
            if res.changed:
                console.print(
                    f"[dim]Removed {name} from the {scope} default loadout.[/dim]"
                )
        except Exception:
            pass


# ── tb reset ───────────────────────────────────────────────────────


@main.command(name="reset")
@click.option(
    "--dry-run", is_flag=True, default=False,
    help="Show what would be deleted, then exit. Removes nothing.",
)
@click.option(
    "--all", "all_mode", is_flag=True, default=False,
    help=(
        "Scorched-earth: remove cache/, toolkits/, downloads/, and "
        "default-project/. Preserves config.json (login state) and logs/. "
        "Preserves config/ unless --include-config is also passed."
    ),
)
@click.option(
    "--include-config", is_flag=True, default=False,
    help=(
        "Only with --all: also remove config/ (user-level toolkit "
        "config). Use when starting completely fresh."
    ),
)
@_interactive_options
def reset(dry_run, all_mode, include_config, yes, no_, no_input):
    """
    Clean up Toolbase state under ``~/.toolbase/``.

    \b
    Modes:
      tb reset                        Cutover mode. Removes the legacy
                                       0.4.x ``~/.toolbase/toolkits/``
                                       dir only. Preserves cache/,
                                       config/, default-project/,
                                       serve.yaml, logs/, config.json.

    \b
      tb reset --all                  Scorched-earth. Removes cache/,
                                       toolkits/, downloads/, and
                                       default-project/. Preserves
                                       config.json (login state) and
                                       logs/. Preserves config/ unless
                                       --include-config is also passed.
                                       Requires extra confirmation.

    \b
      tb reset --all --include-config Full fresh-start. As --all, plus
                                       removes config/ (user-level
                                       toolkit config / secrets).

    \b
    Common flags:
      --dry-run    List paths that would be deleted; remove nothing.
      --yes / -y   Skip confirmation prompts. Required for CI.
      --no         Refuse any confirmation (effectively a no-op).
      --no-input   Use defaults for prompts (default-N for reset
                   confirms, so reset becomes a no-op without --yes).

    Use the existing ``tb uninstall <name>`` for per-toolkit removal.
    ``tb reset`` is the bulk-clean / start-fresh hammer.
    """
    from .envs import legacy_toolkits_dir

    if include_config and not all_mode:
        raise click.UsageError(
            "--include-config requires --all. Use `tb reset --all "
            "--include-config` for a total fresh start."
        )

    mode = _resolve_prompt_mode(yes, no_, no_input)
    user_root = toolbase_config_dir()
    legacy_dir = legacy_toolkits_dir()

    # Build the deletion list for the current mode. Order matters
    # only for display; the actual rmtree is independent per entry.
    targets: List[Tuple[str, Path]] = []

    if all_mode:
        # Scorched earth. Always preserves config.json and logs/.
        targets.append(("cache/ (installed toolkit binaries)", user_root / "cache"))
        targets.append(("toolkits/ (legacy 0.4.x layout)", legacy_dir))
        targets.append(("downloads/ (cached downloads)", user_root / "downloads"))
        targets.append(("default-project/ (implicit project)", user_root / "default-project"))
        if include_config:
            targets.append(("config/ (user-level toolkit config + secrets)", user_root / "config"))
    else:
        # Cutover mode — only the 0.4.x layout.
        targets.append(("toolkits/ (legacy 0.4.x layout)", legacy_dir))

    # Filter to paths that actually exist on disk.
    existing = [(label, p) for label, p in targets if p.exists()]

    if not existing:
        if all_mode:
            console.print("[dim]Nothing to reset — none of the targeted directories exist.[/dim]")
        else:
            console.print(
                "[dim]Nothing to reset — no legacy 0.4.x install layout found.[/dim]"
            )
            console.print(
                "Try [cyan]tb reset --all[/cyan] for a full fresh-start, "
                "or [cyan]tb uninstall <name>[/cyan] for a single toolkit."
            )
        return

    # Always list paths before asking — no hidden deletions, per the brief.
    if dry_run:
        console.print(f"[bold]Dry-run: the following would be removed[/bold]")
    elif all_mode:
        console.print(f"[bold red]This will remove the following:[/bold red]")
    else:
        console.print(f"[bold]This will remove the legacy 0.4.x layout:[/bold]")

    for label, path in existing:
        console.print(f"  [yellow]{label}[/yellow]")
        console.print(f"    [dim]{path}[/dim]")

    # Always-preserved paths (helpful reassurance).
    if all_mode:
        preserved = ["config.json (login state)", "logs/"]
        if not include_config:
            preserved.append("config/ (user-level toolkit config)")
        console.print(f"\n[dim]Preserved: {', '.join(preserved)}[/dim]")

    if dry_run:
        console.print(f"\n[dim]Dry-run: nothing was deleted.[/dim]")
        return

    # Cutover-mode confirmation: default-N, consequential.
    if not all_mode:
        if not _confirm(
            "\nProceed with cutover cleanup?",
            default=False,
            mode=mode,
            consequential=True,
        ):
            console.print("[dim]Cancelled.[/dim]")
            return
    else:
        # Scorched-earth requires extra confirmation on top of the
        # standard one. Two prompts; both default-N; both consequential.
        if not _confirm(
            "\nProceed with full reset?",
            default=False,
            mode=mode,
            consequential=True,
        ):
            console.print("[dim]Cancelled.[/dim]")
            return
        if not _confirm(
            "Are you sure? This cannot be undone.",
            default=False,
            mode=mode,
            consequential=True,
        ):
            console.print("[dim]Cancelled.[/dim]")
            return

    # Suppress the heads-up message on subsequent tb invocations
    # within this Python process — purely cosmetic for tests that
    # invoke reset followed by another command.
    os.environ["TOOLBASE_SUPPRESS_LEGACY_WARNING"] = "1"

    errors = 0
    for label, path in existing:
        try:
            shutil.rmtree(path)
            console.print(f"[green]✓[/green] Removed {path}")
        except OSError as e:
            errors += 1
            console.print(f"[red]✗[/red] Could not remove {path}: {e}")

    if errors:
        console.print(
            f"\n[red]Done with {errors} error(s).[/red] Some paths could not be removed."
        )
        sys.exit(1)
    if all_mode:
        console.print(f"\n[bold green]✓ Reset complete.[/bold green]")
        console.print(
            "Reinstall toolkits with [cyan]tb install <name>[/cyan]."
        )
    else:
        console.print(f"\n[bold green]✓ Legacy layout removed.[/bold green]")
        console.print(
            "Reinstall toolkits with [cyan]tb install <name>[/cyan] "
            "to populate the new cache layout."
        )


def toolbase_config_dir() -> Path:
    """Return the active ``~/.toolbase/`` root.

    Reads ``toolbase.config.CONFIG_DIR`` at call time so test
    monkeypatching is respected (HANDOFF.md gotcha #12).
    """
    from . import config as _config_mod
    return _config_mod.CONFIG_DIR


@main.group(invoke_without_command=True)
@click.option(
    '--loadout', 'loadout_name', default=None, metavar='NAME',
    help=(
        'Serve a specific loadout this invocation (one-shot, does not '
        'persist). Without it, the active loadout is resolved from '
        'serve.yaml default.loadout, else the implicit "default" loadout.'
    ),
)
@click.option(
    '--dry-run', '-d', 'dry_run', is_flag=True, default=False,
    help='Print the active loadout and what it selects, then exit.',
)
@click.option(
    '--call-timeout', 'call_timeout', type=float, default=None,
    metavar='SECONDS',
    help=(
        'Per-tool-call timeout in seconds. Defaults to 60. Bump this for '
        'long-running workflows; the orchestrator will fail a '
        'call rather than block the agent forever if a tool wedges.'
    ),
)
@click.option(
    '--no-tui', is_flag=True, default=True,
    help='Run without TUI. Currently the only supported mode.',
)
@click.option(
    '--bare/--qualified', 'bare_flag', default=None,
    help=(
        'Advertise tools un-namespaced (<tool>) instead of the default '
        'qualified <toolkit>__<tool>. Overrides serve.yaml default.bare for '
        'this invocation. A name shared by two toolkits stays qualified (both '
        'callable) with a warning; the rest are served bare.'
    ),
)
@click.option(
    '--trace', 'trace_opt', is_flag=False, flag_value='', default=None,
    metavar='[DIR]',
    help=(
        'Record every tool call to DIR (default '
        '<project>/.toolbase/traces/<session>/). Overrides TOOLBASE_TRACE and '
        'serve.yaml trace for this invocation. See `tb trace`.'
    ),
)
@click.pass_context
def serve(ctx, loadout_name, dry_run, call_timeout, no_tui, bare_flag, trace_opt):
    """
    Start the MCP server for the active loadout's tools.

    Serves the tools selected by the active loadout. The active loadout is
    resolved in order: --loadout flag, then default.loadout in serve.yaml,
    then an implicit loadout named "default". If none resolve, serve errors
    with a hint — there is no "serve everything" fallback.

    You normally don't run this yourself: your agent harness (e.g. Claude
    Code) spawns it. Curate what's served with `tb activate` /
    `tb deactivate`, or manage named loadouts with `tb loadout`.

    \b
    Examples:
        tb serve                        # active loadout
        tb serve --loadout paper        # one-shot: serve the 'paper' loadout
        tb serve --dry-run              # preview the resolved selection

    \b
    Wire it into Claude Code (the canonical command is "toolbase"; "tb"
    is an alias):

    \b
        {"mcpServers": {"toolbase": {"command": "toolbase",
                                       "args": ["serve"]}}}
    """
    # Subcommand path: don't run the server, defer to the subcommand.
    if ctx.invoked_subcommand is not None:
        return

    if call_timeout is not None and call_timeout <= 0:
        console.print(
            "[red]✗ --call-timeout must be a positive number of seconds.[/red]"
        )
        sys.exit(2)

    from .serve.loadouts import resolve_loadout, NoActiveLoadoutError
    from .serve.config import ServeConfigError

    # Claim serve.log mirroring before anything else can take the singleton
    # (it locks serve_log on first construction; the orchestrator re-asks
    # idempotently later).
    from .logging.logger import get_logger as _get_logger
    _get_logger(serve_log=True)

    project_root, _src = _resolve_active_project_root()

    try:
        loadout = resolve_loadout(project_root, cli_loadout=loadout_name)
    except NoActiveLoadoutError as e:
        console.print(f"[red]{e}[/red]")
        sys.exit(1)
    except ServeConfigError as e:
        console.print(f"[red]Error in serve config:[/red] {e}")
        sys.exit(1)

    # Bare naming: explicit --bare/--qualified wins; else serve.yaml default.bare.
    if bare_flag is not None:
        bare = bare_flag
    else:
        from .serve.loadouts import load_merged_serve_config
        try:
            bare = load_merged_serve_config(project_root).default.bare
        except ServeConfigError:
            bare = False

    if dry_run:
        _print_resolution(loadout, bare=bare)
        return

    # Provenance trace: --trace, else TOOLBASE_TRACE, else serve.yaml trace.
    trace = None
    from .trace.session import resolve as _resolve_trace
    trace_dir, _why = _resolve_trace(project_root, trace_opt)
    if trace_dir is not None:
        from .trace import Trace
        trace = Trace(trace_dir,
                      base=project_root if _src != "fallback" else Path.cwd())

    # The MCP stdio protocol owns this process's stdin/stdout, so we do NOT
    # use the module-level `console` here (which writes to stdout). The
    # orchestrator builds its own stderr-bound Console.
    from .serve.orchestrator import DEFAULT_CALL_TIMEOUT_S, serve as _serve_entry
    timeout_s = call_timeout if call_timeout is not None else DEFAULT_CALL_TIMEOUT_S
    rc = _serve_entry(no_tui=True, loadout=loadout, call_timeout_s=timeout_s,
                      bare=bare, trace=trace)
    sys.exit(rc)


def _print_resolution(loadout, bare: bool = False) -> None:
    """Render --dry-run output: the active loadout and what it selects.

    Shows the loadout name + provenance, each selected toolkit and its
    per-toolkit curation (bundles / enabled / disabled), and the absolute
    serve.yaml blocklist. Exact served tools also depend on each toolkit's
    bundle membership and config-gating, so this is the selection view, not
    the final tool list — `tb list -v` gives the tool-level view.
    """
    console.print(
        f"\n[bold]Active loadout:[/bold] [cyan]{loadout.name}[/cyan] "
        f"[dim]({loadout.source})[/dim]"
    )
    console.print(
        f"[bold]Naming:[/bold] "
        + ("[yellow]bare <tool>[/yellow] (un-namespaced)" if bare
           else "qualified [cyan]<toolkit>__<tool>[/cyan]")
    )
    if not loadout.toolkits:
        console.print("  [dim](loadout selects no toolkits)[/dim]")
    for tk, sel in loadout.toolkits.items():
        if not sel.is_allowlist and not sel.disabled_tools:
            console.print(f"  [cyan]{tk}[/cyan] [dim](whole toolkit)[/dim]")
            continue
        console.print(f"  [cyan]{tk}[/cyan]")
        if sel.bundles is not None:
            console.print(
                f"    bundles: {', '.join(sel.bundles) or '(none)'}"
            )
        if sel.enabled_tools is not None:
            console.print(
                f"    enabled tools: {', '.join(sel.enabled_tools) or '(none)'}"
            )
        if sel.disabled_tools:
            console.print(
                f"    disabled tools: {', '.join(sel.disabled_tools)}"
            )

    if loadout.disabled_toolkits or loadout.disabled_tools:
        console.print(
            "\n[bold]Absolute blocklist (serve.yaml default.disabled):[/bold]"
        )
        if loadout.disabled_toolkits:
            console.print(
                f"  toolkits: {', '.join(loadout.disabled_toolkits)}"
            )
        if loadout.disabled_tools:
            console.print(f"  tools: {', '.join(loadout.disabled_tools)}")

    console.print(
        "\n[dim]Exact served tools also depend on bundle membership and "
        "config-gating. Run `tb list -v` for the tool-level view.[/dim]"
    )



# ── tb trace ────────────────────────────────────────────────────────────


@main.group(name="trace")
def trace_group():
    """
    Record every tool call (the provenance trace) and inspect the records.

    Off by default. With it on, each `toolbase serve` writes
    calls.jsonl and agents.jsonl to <project>/.toolbase/traces/<session>/,
    and each tool result ends with a `[toolbase call <id>]` line.

    \b
        tb trace on | off | status     # the project setting (serve.yaml trace)
        tb trace list                  # sessions in this project
        tb trace show <session|dir>    # agents, calls per agent and tool, failures
        tb trace export <session|dir> -o <record-dir>   # via tooltrace, if installed

    For one session without touching the project: TOOLBASE_TRACE=1 (and
    optionally TOOLBASE_TRACE_DIR), or `toolbase serve --trace [DIR]`.
    """


def _trace_set(value: bool) -> None:
    from .serve.config import ServeConfigError, load_serve_config, save_serve_config
    from .envs.paths import project_serve_config_path
    root = _cwd_project_root()
    path = project_serve_config_path(root)
    try:
        cfg = load_serve_config(path)
    except ServeConfigError as e:
        click.echo(f"Error in serve config: {e}", err=True)
        sys.exit(1)
    cfg.trace = value
    save_serve_config(cfg, path)
    from .trace.session import traces_dir
    if value:
        click.echo(f"Tracing on for {root} ({path}).")
        click.echo(f"Each toolbase serve started here now records to {traces_dir(root)}/.")
        click.echo("A serve already running picks it up when it next starts.")
    else:
        click.echo(f"Tracing off for {root} ({path}).")


@trace_group.command(name="on", short_help="Trace every serve in this project.")
def trace_on():
    """Set `trace: true` in the project's .toolbase/serve.yaml."""
    _trace_set(True)


@trace_group.command(name="off", short_help="Stop tracing in this project.")
def trace_off():
    """Set `trace: false` in the project's .toolbase/serve.yaml."""
    _trace_set(False)


@trace_group.command(name="status", short_help="Is tracing on, and where does it go.")
def trace_status():
    """Show whether a `toolbase serve` started here would trace, and why."""
    from .trace.session import env_switch, traces_dir, yaml_setting
    root, _src = _resolve_active_project_root()
    sw = env_switch(os.environ)
    yaml_on = yaml_setting(root)
    if sw is not None:
        on, why = sw, f"TOOLBASE_TRACE={os.environ.get('TOOLBASE_TRACE')}"
    else:
        on = bool(yaml_on)
        why = ("serve.yaml trace: true" if yaml_on else
               "serve.yaml trace: false" if yaml_on is False else "default (off)")
    click.echo(f"Tracing: {'on' if on else 'off'} ({why})")
    click.echo(f"Project: {root}")
    if os.environ.get("TOOLBASE_TRACE_DIR"):
        click.echo(f"Directory: {os.environ['TOOLBASE_TRACE_DIR']} (TOOLBASE_TRACE_DIR)")
    else:
        click.echo(f"Directory: {traces_dir(root)}/<session>/")
    from .trace.summary import list_sessions
    click.echo(f"Sessions recorded: {len(list_sessions(traces_dir(root)))}")


@trace_group.command(name="list", short_help="Trace sessions in this project.")
def trace_list():
    """List trace sessions: agents, calls, failures and time span."""
    from .trace.session import traces_dir
    from .trace.summary import format_list, list_sessions
    root, _src = _resolve_active_project_root()
    tdir = traces_dir(root)
    click.echo(format_list(tdir, list_sessions(tdir)))


def _resolve_trace_target(target: str) -> Path:
    """A trace directory, or a unique session-name prefix under this
    project's .toolbase/traces/; exits with a message otherwise."""
    from .trace.session import traces_dir
    from .trace.summary import is_trace_dir
    path = Path(target).expanduser()
    if not is_trace_dir(path):
        root, _src = _resolve_active_project_root()
        tdir = traces_dir(root)
        matches = sorted(p for p in tdir.glob(f"{target}*") if p.is_dir()) if tdir.is_dir() else []
        if len(matches) == 1:
            path = matches[0]
        elif len(matches) > 1:
            click.echo(f"'{target}' matches {len(matches)} sessions in {tdir}; be more specific.", err=True)
            sys.exit(1)
        else:
            click.echo(f"No trace at {target} (no calls.jsonl or agents.jsonl), "
                       f"and no session by that name in {tdir}.", err=True)
            sys.exit(1)
    return path


@trace_group.command(name="show", short_help="Summarize one trace.")
@click.argument("target")
def trace_show(target):
    """
    Summarize a trace: agents, calls per agent and tool, failures.

    TARGET is a trace directory, or a session name under this project's
    .toolbase/traces/ (a unique prefix is enough).
    """
    from .trace.summary import format_show
    click.echo(format_show(_resolve_trace_target(target)))


TOOLTRACE_HINT = ("Exporting and viewing traces is done by tooltrace, which is not installed "
                  "here: pip install git+https://github.com/tonymenzo/tooltrace, "
                  "then rerun this command.")


@trace_group.command(name="export", short_help="Write the run's record with a viewer (tooltrace).",
                     context_settings={"ignore_unknown_options": True, "allow_extra_args": True})
@click.argument("target")
@click.argument("args", nargs=-1, type=click.UNPROCESSED)
def trace_export(target, args):
    """
    Export a trace as the run's record: a shareable directory with an offline viewer.

    Delegates to `tooltrace export` (a separate package); every option after
    TARGET is passed through, e.g. -o record/ --sandbox DIR --commands
    claude:PATH --title NAME. TARGET is a trace directory or a session name
    in this project. Without tooltrace installed, says how to get it.
    """
    try:
        from tooltrace.cli import main as tooltrace_main
    except ImportError:
        click.echo(TOOLTRACE_HINT, err=True)
        sys.exit(1)
    path = _resolve_trace_target(target)
    sys.exit(tooltrace_main(["export", str(path), *args]))

@serve.command('enable', short_help='Persistently enable a toolkit by default.')
@click.argument('toolkit')
def serve_enable(toolkit):
    """Persistently enable a toolkit (remove from default.toolkits.disabled)."""
    from .serve.config import load_serve_config, save_serve_config

    cfg = load_serve_config()
    if toolkit not in cfg.default.disabled_toolkits:
        console.print(f"[dim]'{toolkit}' is already enabled by default.[/dim]")
        return
    cfg.default.disabled_toolkits.remove(toolkit)
    save_serve_config(cfg)
    console.print(f"[green]✓[/green] '{toolkit}' will be served by default.")


@serve.command('disable', short_help='Persistently disable a toolkit by default.')
@click.argument('toolkit')
def serve_disable(toolkit):
    """Persistently disable a toolkit from the default serve set."""
    from .serve.config import load_serve_config, save_serve_config

    cfg = load_serve_config()
    if toolkit in cfg.default.disabled_toolkits:
        console.print(f"[dim]'{toolkit}' is already disabled.[/dim]")
        return
    cfg.default.disabled_toolkits.append(toolkit)
    save_serve_config(cfg)
    console.print(f"[green]✓[/green] '{toolkit}' will be skipped by default.")


@serve.command('enable-tool', short_help='Persistently enable a single tool by default.')
@click.argument('qualified', metavar='TOOLKIT__TOOL')
def serve_enable_tool(qualified):
    """Persistently re-enable a tool (remove from default.tools.disabled)."""
    from .serve.config import (
        load_serve_config, save_serve_config, _split_tool, ServeConfigError,
    )

    try:
        _split_tool(qualified)
    except ServeConfigError as e:
        console.print(f"[red]{e}[/red]")
        sys.exit(2)

    cfg = load_serve_config()
    if qualified not in cfg.default.disabled_tools:
        console.print(f"[dim]'{qualified}' is already enabled by default.[/dim]")
        return
    cfg.default.disabled_tools.remove(qualified)
    save_serve_config(cfg)
    console.print(f"[green]✓[/green] '{qualified}' will be served by default.")


@serve.command('disable-tool', short_help='Persistently disable a single tool by default.')
@click.argument('qualified', metavar='TOOLKIT__TOOL')
def serve_disable_tool(qualified):
    """Persistently disable a single tool from the default serve set."""
    from .serve.config import (
        load_serve_config, save_serve_config, _split_tool, ServeConfigError,
    )

    try:
        _split_tool(qualified)
    except ServeConfigError as e:
        console.print(f"[red]{e}[/red]")
        sys.exit(2)

    cfg = load_serve_config()
    if qualified in cfg.default.disabled_tools:
        console.print(f"[dim]'{qualified}' is already disabled.[/dim]")
        return
    cfg.default.disabled_tools.append(qualified)
    save_serve_config(cfg)
    console.print(f"[green]✓[/green] '{qualified}' will be skipped by default.")


@serve.command('config')
@click.option('--show', 'action', flag_value='show', default='show',
              help='Print the current serve config (default).')
@click.option('--edit', 'action', flag_value='edit',
              help='Open the serve config in $EDITOR.')
@click.option('--path', 'action', flag_value='path',
              help='Print the path to the serve config file.')
def serve_config(action):
    """Show, edit, or locate the serve config file."""
    from .serve.config import SERVE_CONFIG_PATH

    if action == 'path':
        console.print(str(SERVE_CONFIG_PATH))
        return
    if action == 'edit':
        click.edit(filename=str(SERVE_CONFIG_PATH))
        return
    # show
    if not SERVE_CONFIG_PATH.exists():
        console.print(f"[dim]No serve config yet at {SERVE_CONFIG_PATH}.[/dim]")
        console.print(
            "[dim]It will be created when you run a `toolbase serve` "
            "subcommand that edits state.[/dim]"
        )
        return
    console.print(SERVE_CONFIG_PATH.read_text())


# ── activate / deactivate (casual-tier loadout editing) ────────────────


def _installed_toolkit_names() -> set:
    """Names of toolkits present in the cache (any version)."""
    try:
        from .envs import walk_cache
        return {e.name for e in walk_cache()}
    except Exception:
        return set()


def _resolve_loadout_scope(user_scope: bool, project_scope: bool):
    """Resolve activate/deactivate/create scope -> (scope, project_root).

    Default (and -l): the cwd's project -- the nearest ``.toolbase/`` above
    the cwd, or the cwd itself, creating ``.toolbase/`` there if there's none
    (mirrors ``tb install -l``). ``-g/--global`` forces the user layer.
    """
    if user_scope and project_scope:
        raise click.UsageError(
            "-g/--global and -l/--local are mutually exclusive."
        )
    if user_scope:
        return "user", None
    return "project", _cwd_project_root()


def _print_mutation(result) -> None:
    if result.changed:
        console.print(f"[green]✓[/green] {result.message}")
        console.print(f"  [dim]{result.path}[/dim]")
        console.print(
            "  [dim]See the active set with `tb list`, or `tb serve "
            "--dry-run`.[/dim]"
        )
    else:
        console.print(f"[dim]{result.message}[/dim]")


def _scope_flags(f):
    """Add the canonical scope options to a loadout-writing command.

    Loadouts and serve.yaml exist at user and project scope only — there
    is no gitignored variant of a loadout — so these commands take two
    of the three scope keys. See ``_resolve_scope``.
    """
    f = click.option(
        '-p', '--project', 'project_scope', is_flag=True, default=False,
        help="Operate on this project's default loadout (the default).",
    )(f)
    f = click.option(
        '-u', '--user', 'user_scope', is_flag=True, default=False,
        help='Operate on the user-level default loadout.',
    )(f)
    return f


def _skill_route(tk: str, sub: str):
    """The skill slug ``<tk>__<sub>`` names, or ``None`` if it names a tool.

    Returns the toolkit's own spelling rather than the user's, so what gets
    written into the loadout is canonical however it was typed --
    ``tk__my_guide`` and ``tk__my-guide`` both resolve to the one skill.
    That matching is what keeps a loadout written before slugs were
    hyphenated working, and it costs nothing to accept both on the command
    line too.

    ``None`` when ``sub`` matches no skill, and when it is *also* a tool
    name (existing tool references keep their meaning); on a genuine
    collision the tool wins and a note is printed.
    """
    from .skills import normalize_slug
    key = normalize_slug(sub)
    match = next(
        (s for s in sorted(_toolkit_skill_slugs(tk)) if normalize_slug(s) == key),
        None,
    )
    if match is None:
        return None
    if sub in _toolkit_declared_tool_names(tk):
        console.print(
            f"[yellow]Note: '{tk}__{sub}' names both a tool and a skill; "
            "acting on the tool. Rename the skill file to toggle it "
            "separately.[/yellow]"
        )
        return None
    return match


@main.command()
@click.argument('item')
@_scope_flags
def activate(item, user_scope, project_scope):
    """Activate a toolkit, bundle, tool, or skill in the default loadout.

    \b
    ITEM is one of:
      <toolkit>            whole toolkit      (tb activate heptapod)
      <toolkit>/<bundle>   one bundle         (tb activate heptapod/pythia)
      <toolkit>__<tool>    one tool           (tb activate heptapod__run_pythia)
      <toolkit>__<skill>   one skill          (tb activate heptapod__debug_guide)

    A `<toolkit>__<name>` item is treated as a skill when it matches a
    surfaced skill and not a tool. Skills are on by default; activating one
    just clears a previous `tb deactivate`.
    """
    from .serve.loadout_scaffold import (
        activate as _activate, activate_skill as _activate_skill,
        parse_item, LoadoutItemError,
    )

    scope, project_root = _resolve_loadout_scope(user_scope, project_scope)
    tk = item.split('/', 1)[0].split('__', 1)[0]
    if tk not in _installed_toolkit_names():
        console.print(f"[red]✗ '{tk}' is not installed.[/red]")
        console.print(f"Run [cyan]toolbase install {tk}[/cyan] first.")
        sys.exit(1)
    try:
        kind, tk2, sub = parse_item(item)
        skill_slug = _skill_route(tk2, sub) if kind == "tool" else None
        if skill_slug is not None:
            result = _activate_skill(
                tk2, skill_slug, scope=scope, project_root=project_root,
            )
            _print_mutation(result)
            # Activating clears a `tb deactivate`; it cannot clear a
            # bundle gate. Without this the command reports success (or
            # "already active") on a skill that stays unsurfaced, which
            # is the one case where the message and the outcome disagree.
            _warn_if_skill_is_gated(tk2, skill_slug)
            return
        result = _activate(item, scope=scope, project_root=project_root)
    except LoadoutItemError as e:
        console.print(f"[red]✗ {e}[/red]")
        sys.exit(2)
    _print_mutation(result)


def _warn_if_skill_is_gated(tk: str, slug: str) -> None:
    """Say so when a skill won't surface despite being active.

    A skill scoped to a bundle is withheld while that bundle's config
    keys are unset, and no amount of activating changes that -- the two
    are separate filters. Naming the keys turns a silent no-op into
    something actionable.
    """
    slot = _toolkit_slot_dir(tk)
    if slot is None:
        return
    row = next(
        (r for r in _toolkit_skill_status(tk, slot) if r[0] == slug), None)
    if row is None or row[1] != "gated":
        return
    bundle = row[2]
    console.print(
        f"[yellow]⚠ Not surfaced: {tk}__{slug} is scoped to the "
        f"{bundle} bundle, which isn't configured.[/yellow]"
    )
    missing = _missing_config_keys_for_bundle(tk, slot, bundle)
    if missing:
        console.print(
            f"    [dim]Set {', '.join(missing)} with "
            f"`tb config set {tk} <key> <value>`.[/dim]"
        )


def _missing_config_keys_for_bundle(tk: str, slot: Path, bundle: str) -> list:
    """Config keys the named bundle is waiting on, for a gated message."""
    try:
        from .serve.orchestrator import (
            discover_toolkits, _resolve_bundle_availability,
        )
        disc = next((d for d in discover_toolkits() if d.name == tk), None)
        if disc is None:
            return []
        availability, _map = _resolve_bundle_availability(disc)
        return list(availability.dropped_bundles.get(bundle) or [])
    except Exception:
        return []


@main.command()
@click.argument('item')
@_scope_flags
def deactivate(item, user_scope, project_scope):
    """Deactivate a toolkit, bundle, tool, or skill from the default loadout.

    \b
    ITEM forms match `tb activate` (toolkit, toolkit/bundle, toolkit__tool,
    toolkit__skill). A `<toolkit>__<name>` item is treated as a skill when
    it matches a surfaced skill and not a tool; deactivating it stops that
    guide from surfacing on the next `tb connect`.
    """
    from .serve.loadout_scaffold import (
        deactivate as _deactivate, deactivate_skill as _deactivate_skill,
        parse_item, LoadoutItemError,
    )

    scope, project_root = _resolve_loadout_scope(user_scope, project_scope)
    try:
        kind, tk2, sub = parse_item(item)
        skill_slug = _skill_route(tk2, sub) if kind == "tool" else None
        if skill_slug is not None:
            result = _deactivate_skill(
                tk2, skill_slug, scope=scope, project_root=project_root,
            )
        else:
            result = _deactivate(item, scope=scope, project_root=project_root)
    except LoadoutItemError as e:
        console.print(f"[red]✗ {e}[/red]")
        sys.exit(2)
    _print_mutation(result)


# ── tb loadout: named-loadout management (power tier) ──────────────────


@main.group()
def loadout():
    """Manage named loadouts (curated tool sets)."""
    pass


def _loadout_active_name(project_root):
    """Best-effort name of the active loadout, or None if unresolved."""
    from .serve.loadouts import (
        load_merged_serve_config, discover_loadouts,
        resolve_active_loadout_name,
    )
    from .serve.config import ServeConfigError
    try:
        merged = load_merged_serve_config(project_root)
        available = discover_loadouts(project_root)
        name, _src = resolve_active_loadout_name(merged, available)
        return name
    except ServeConfigError:
        return None


@loadout.command('list')
def loadout_list():
    """List all available loadouts (user + project), marking the active one."""
    from .serve.loadouts import discover_loadouts
    from .serve.config import ServeConfigError

    project_root, _src = _resolve_active_project_root()
    try:
        found = discover_loadouts(project_root)
    except ServeConfigError as e:
        console.print(f"[red]{e}[/red]")
        sys.exit(1)

    if not found:
        console.print("[dim]No loadouts defined.[/dim]\n")
        console.print(
            "Create one with [cyan]tb activate <toolkit>[/cyan] (builds the "
            "default loadout) or [cyan]tb loadout create <name>[/cyan]."
        )
        return

    active = _loadout_active_name(project_root)
    for name in sorted(found):
        prof = found[name]
        mark = "[green]*[/green]" if name == active else " "
        n_tk = len(prof.toolkits)
        console.print(
            f"{mark} [cyan]{name}[/cyan] [dim]({prof.scope}, "
            f"{n_tk} toolkit{'s' if n_tk != 1 else ''})[/dim]"
        )
    if active:
        console.print(f"\n[dim]* = active loadout[/dim]")


@loadout.command('show')
@click.argument('name', required=False)
def loadout_show(name):
    """Pretty-print a loadout (defaults to the active one)."""
    from .serve.loadouts import discover_loadouts
    from .serve.config import ServeConfigError

    project_root, _src = _resolve_active_project_root()
    try:
        found = discover_loadouts(project_root)
    except ServeConfigError as e:
        console.print(f"[red]{e}[/red]")
        sys.exit(1)

    if name is None:
        name = _loadout_active_name(project_root)
        if name is None:
            console.print("[red]No active loadout to show.[/red]")
            sys.exit(1)
    if name not in found:
        console.print(f"[red]No loadout named '{name}'.[/red]")
        sys.exit(1)

    prof = found[name]
    console.print(f"\n[bold]{name}[/bold] [dim]({prof.scope}: {prof.path})[/dim]")
    if not prof.toolkits:
        console.print("  [dim](selects no toolkits)[/dim]")
    for tk, sel in prof.toolkits.items():
        if not sel.is_allowlist and not sel.disabled_tools:
            console.print(f"  [cyan]{tk}[/cyan] [dim](whole toolkit)[/dim]")
            continue
        console.print(f"  [cyan]{tk}[/cyan]")
        if sel.bundles is not None:
            console.print(f"    bundles: {', '.join(sel.bundles) or '(none)'}")
        if sel.enabled_tools is not None:
            console.print(f"    enabled: {', '.join(sel.enabled_tools) or '(none)'}")
        if sel.disabled_tools:
            console.print(f"    disabled: {', '.join(sel.disabled_tools)}")


@loadout.command('path')
@click.argument('name')
def loadout_path_cmd(name):
    """Print the file path of a loadout."""
    from .serve.loadouts import discover_loadouts
    project_root, _src = _resolve_active_project_root()
    found = discover_loadouts(project_root)
    if name not in found:
        console.print(f"[red]No loadout named '{name}'.[/red]")
        sys.exit(1)
    print(found[name].path)


@loadout.command('create')
@click.argument('name')
@_scope_flags
@click.option('--from', 'from_loadout', default=None, metavar='LOADOUT',
              help='Scaffold from an existing loadout instead of default.')
@click.option('--empty', 'empty', is_flag=True, default=False,
              help='Create a minimal empty loadout.')
def loadout_create(name, user_scope, project_scope, from_loadout, empty):
    """Create a new named loadout (scaffolded from default unless overridden)."""
    from .serve.loadout_scaffold import _load, _save
    from .serve.loadouts import discover_loadouts

    scope, project_root = _resolve_loadout_scope(user_scope, project_scope)
    from .serve.loadout_scaffold import (
        user_loadouts_dir as _u, project_loadouts_dir as _p,
    )
    if scope == "user":
        dest = _u() / f"{name}.yaml"
    else:
        from .serve.loadout_scaffold import default_project_root as _dpr
        root = project_root if project_root is not None else _dpr()
        dest = _p(root) / f"{name}.yaml"

    if dest.exists():
        console.print(f"[red]Loadout '{name}' already exists at {dest}.[/red]")
        sys.exit(1)

    if empty:
        from ruamel.yaml.comments import CommentedMap
        data = CommentedMap()
        data["toolkits"] = CommentedMap()
        _save(dest, data)
    else:
        src_name = from_loadout or "default"
        found = discover_loadouts(project_root)
        if src_name in found:
            data = _load(found[src_name].path)
        elif from_loadout is not None:
            console.print(f"[red]No loadout named '{from_loadout}' to copy.[/red]")
            sys.exit(1)
        else:
            # No default to scaffold from — start blank.
            from ruamel.yaml.comments import CommentedMap
            data = CommentedMap()
            data["toolkits"] = CommentedMap()
        _save(dest, data)

    console.print(f"[green]✓[/green] Created loadout '{name}'.")
    console.print(f"  [dim]{dest}[/dim]")
    console.print(f"  [dim]Edit it: tb loadout edit {name}[/dim]")


@loadout.command('edit')
@click.argument('name', required=False)
@_scope_flags
def loadout_edit(name, user_scope, project_scope):
    """Open a loadout in $EDITOR (defaults to the active loadout).

    If the named loadout doesn't exist, it's scaffolded from the default
    loadout (or blank) before opening.
    """
    from .serve.loadouts import discover_loadouts
    from .serve.loadout_scaffold import _load, _save

    project_root_tuple = _resolve_active_project_root()
    project_root = project_root_tuple[0]
    found = discover_loadouts(project_root)

    if name is None:
        name = _loadout_active_name(project_root) or "default"

    if name in found:
        target = found[name].path
    else:
        scope, proot = _resolve_loadout_scope(user_scope, project_scope)
        if scope == "user":
            from .serve.loadout_scaffold import user_loadouts_dir as _u
            target = _u() / f"{name}.yaml"
        else:
            from .serve.loadout_scaffold import (
                project_loadouts_dir as _p, default_project_root as _dpr,
            )
            root = proot if proot is not None else _dpr()
            target = _p(root) / f"{name}.yaml"
        # Scaffold from default if present, else blank.
        data = _load(found["default"].path) if "default" in found else _load(target)
        _save(target, data)

    click.edit(filename=str(target))


@loadout.command('delete')
@click.argument('name')
@_scope_flags
@_interactive_options
def loadout_delete(name, user_scope, project_scope, yes, no_, no_input):
    """Delete a loadout file."""
    from .serve.loadouts import discover_loadouts

    mode = _resolve_prompt_mode(yes, no_, no_input)
    project_root, _src = _resolve_active_project_root()
    found = discover_loadouts(project_root)
    if name not in found:
        console.print(f"[red]No loadout named '{name}'.[/red]")
        sys.exit(1)
    target = found[name].path
    if not _confirm(
        f"Delete loadout '{name}' ({target})?", default=False, mode=mode,
        consequential=True,
    ):
        console.print("[dim]Cancelled.[/dim]")
        sys.exit(0)
    target.unlink()
    console.print(f"[green]✓[/green] Deleted loadout '{name}'.")


@loadout.command('set-default')
@click.argument('name')
@_scope_flags
def loadout_set_default(name, user_scope, project_scope):
    """Set the active loadout by writing default.loadout into serve.yaml."""
    from .serve.loadouts import discover_loadouts
    from .serve.config import load_serve_config, save_serve_config
    from .envs.paths import user_serve_config_path, project_serve_config_path

    scope, project_root = _resolve_loadout_scope(user_scope, project_scope)
    found = discover_loadouts(project_root)
    if name not in found:
        console.print(f"[red]No loadout named '{name}'.[/red]")
        console.print("Create it first with [cyan]tb loadout create[/cyan].")
        sys.exit(1)

    if scope == "user":
        path = user_serve_config_path()
    else:
        from .serve.loadout_scaffold import default_project_root as _dpr
        root = project_root if project_root is not None else _dpr()
        path = project_serve_config_path(root)

    cfg = load_serve_config(path)
    cfg.default.loadout = name
    save_serve_config(cfg, path)
    console.print(f"[green]✓[/green] Active loadout set to '{name}'.")
    console.print(f"  [dim]{path}[/dim]")


@loadout.command('tools')
@click.argument('toolkit', required=False)
def loadout_tools(toolkit):
    """List available bundles + tools across installed toolkits.

    Use as a reference while editing a loadout: the names shown here are
    what you pass to `tb activate` / `tb deactivate` and the `bundles:` /
    `tools:` fields in a loadout.
    """
    from .serve.orchestrator import discover_toolkits, _resolve_bundle_availability

    discoveries = [d for d in discover_toolkits() if d.skip_reason is None]
    if toolkit is not None:
        discoveries = [d for d in discoveries if d.name == toolkit]
        if not discoveries:
            console.print(f"[red]'{toolkit}' is not installed.[/red]")
            sys.exit(1)

    if not discoveries:
        console.print("[dim]No toolkits installed.[/dim]")
        return

    for disc in discoveries:
        availability, name_to_bundles = _resolve_bundle_availability(disc)
        # Invert: bundle -> [tools]; tools belonging to multiple bundles
        # appear under each of their bundles. Tools with no bundle land
        # in the ungrouped list.
        by_bundle: dict = {}
        ungrouped: list = []
        for tname, bs in name_to_bundles.items():
            if not bs:
                ungrouped.append(tname)
            else:
                for b in bs:
                    by_bundle.setdefault(b, []).append(tname)
        n_tools = len(name_to_bundles)
        console.print(
            f"\n[bold cyan]{disc.name}[/bold cyan] "
            f"[dim]({n_tools} tool{'s' if n_tools != 1 else ''} declared "
            f"in toolkit.yaml)[/dim]"
        )
        # Bundles (declared in bundles: block), with gating status.
        declared = set()
        if availability.has_bundles_block:
            declared = set(availability.available_bundles) | set(
                availability.dropped_bundles
            )
        for b in sorted(declared | set(by_bundle)):
            gated = ""
            if b in availability.dropped_bundles:
                miss = ", ".join(availability.dropped_bundles[b])
                gated = f"  [yellow](unavailable — needs config: {miss})[/yellow]"
            tools = sorted(by_bundle.get(b, []))
            console.print(f"  bundle [magenta]{b}[/magenta]{gated}")
            for t in tools:
                console.print(f"    {t}")
        if ungrouped:
            console.print("  [dim](no bundle)[/dim]")
            for t in sorted(ungrouped):
                console.print(f"    {t}")
        if n_tools == 0:
            console.print(
                "  [dim]Tools aren't enumerated in toolkit.yaml "
                "(implicit form); the full list is available at serve "
                "time.[/dim]"
            )


# ── tb connect: wire toolbase into an agent harness ────────────────────


def _resolve_connect_scope(user_scope: bool, project_scope: bool):
    """Connect scope -> (scope, project_root).

    Default is project-local: the client config for the directory you launch
    the agent from. The project root is the nearest ``.toolbase/`` above the
    cwd, or the cwd itself -- never the global ``default-project``, whose
    ``.mcp.json`` no client ever reads. ``-g/--global`` writes the user-wide
    config (e.g. ``~/.claude.json``) that every session sees.
    """
    if user_scope and project_scope:
        raise click.UsageError(
            "-g/--global and -l/--local are mutually exclusive."
        )
    if user_scope:
        return "user", None
    from .envs import find_project_root as _find_project_root
    cwd = Path.cwd()
    root = _find_project_root(cwd=cwd) or cwd
    return "project", root


def _toolbase_abspath() -> str:
    """Absolute path of the *running* toolbase binary.

    A harness launches the MCP server by exec'ing this command against its
    own process PATH — which for a venv/conda install often does not include
    the env's ``bin``, so a bare ``toolbase`` fails to launch. The absolute
    path is PATH-independent.

    Resolution prefers the ``toolbase`` beside the running interpreter
    (``sys.executable``'s ``bin/`` — where a console-script entry point
    lives, i.e. *this* toolbase), because ``shutil.which`` returns ``None``
    when toolbase isn't on the PATH at connect time (exactly the case that
    needs an absolute path). Falls back to ``which`` then bare.
    """
    import shutil
    bindir = Path(sys.executable).parent
    for cand in (bindir / "toolbase", bindir / "toolbase.exe"):
        if cand.exists():
            return str(cand)
    return shutil.which("toolbase") or "toolbase"


def _resolve_connect_command(*, abspath: bool, portable: bool, scope: str) -> str:
    """The command string to write into the harness's config.

    The absolute path is the default: a bare ``toolbase`` depends on the PATH
    inherited by the harness, which can differ from the shell that ran
    ``connect``. ``--portable`` is the explicit choice for a committed config
    that each teammate's PATH should resolve; ``--abspath`` remains an
    explicit spelling of the default. Scope does not affect this choice.
    """
    if abspath and portable:
        raise click.UsageError("--abspath and --portable are mutually exclusive.")
    if portable:
        return "toolbase"
    return _toolbase_abspath()


def _resolve_connect_env(*, portable: bool) -> Optional[Dict[str, str]]:
    """Environment to write into the harness's server entry, or ``None``.

    The harness starts ``tb serve`` with its own environment, not the shell
    that ran ``connect``. When ``TOOLBASE_HOME`` moved the user root, a
    serve that doesn't inherit it looks under ``~/.toolbase``, finds no
    installs, and serves nothing. Writing the resolved root into the entry
    pins serve to the root ``connect`` saw.

    ``--portable`` writes no env: it makes a config to commit and share,
    and an absolute path from this machine would be wrong on the next one.
    Each user's harness then has to inherit ``TOOLBASE_HOME`` itself.
    """
    from .config import CONFIG_DIR, TOOLBASE_HOME_ENV, user_root_overridden
    if portable or not user_root_overridden():
        return None
    return {TOOLBASE_HOME_ENV: str(CONFIG_DIR)}


def _activated_toolkit_dirs(cli_loadout: Optional[str] = None) -> "dict[str, Path]":
    """``{name: slot_dir}`` for each activated, ready toolkit.

    "Activated" means the active loadout names it and serve.yaml doesn't
    blocklist it — the same set whose tools get served over MCP. Skills
    follow the tools: we surface a guide only for a toolkit whose tools the
    agent can actually reach. Best-effort; returns ``{}`` on any error."""
    try:
        from .serve.orchestrator import discover_toolkits
    except Exception:
        return {}
    _resolved, active = _list_resolve_active(cli_loadout)
    dirs: "dict[str, Path]" = {}
    for d in discover_toolkits():
        if d.name in active and d.skip_reason is None:
            dirs[d.name] = d.path
    return dirs


def _toolkit_slot_dir(name: str):
    """The installed slot directory for ``name``, or ``None`` if not found."""
    try:
        from .serve.orchestrator import discover_toolkits
    except Exception:
        return None
    for d in discover_toolkits():
        if d.name == name and d.skip_reason is None:
            return d.path
    return None


def _toolkit_skill_slugs(name: str) -> set:
    """Bare surfaced-skill slugs a toolkit ships (``debug-guide`` etc.)."""
    slot = _toolkit_slot_dir(name)
    if slot is None:
        return set()
    from .skills import discover_skills
    return {s.slug for s in discover_skills(slot)}


def _resolve_skill_selection(name: str, cli_loadout: Optional[str] = None):
    """The active loadout's ``ToolkitSelection`` for ``name``, or None.

    One resolution for both skill lists. Resolving per list meant two full
    ``resolve_loadout()`` passes -- a directory walk and a YAML parse each --
    for every toolkit every read command printed.
    """
    _resolved, _active = _list_resolve_active(cli_loadout)
    if _resolved is None:
        return None
    return _resolved.toolkits.get(name)


def _resolve_disabled_skills(name: str, cli_loadout: Optional[str] = None) -> set:
    """Bare skill slugs the active loadout blocklists for ``name``.

    Returned canonicalised (``skills.normalize_slug``) so an entry written
    before slugs were hyphenated still matches the skill it names."""
    from .skills import normalize_slug
    sel = _resolve_skill_selection(name, cli_loadout)
    if sel is None:
        return set()
    return {normalize_slug(s) for s in (getattr(sel, "disabled_skills", []) or [])}


def _resolve_enabled_skills(name: str, cli_loadout: Optional[str] = None):
    """The active loadout's ``skills.enabled`` allowlist for ``name``.

    Returns None when the loadout declares none, which means "surface
    everything past bundle gating" -- a fresh install hands over the toolkit's
    manual without anyone opting in to each page. A list is authoritative.
    """
    sel = _resolve_skill_selection(name, cli_loadout)
    if sel is None:
        return None
    return getattr(sel, "enabled_skills", None)


def _toolkit_skill_status(name: str, toolkit_dir: Path,
                          cli_loadout: Optional[str] = None) -> "list[tuple]":
    """A toolkit's skills and whether each would be surfaced.

    Returns ``[(slug, state, bundle)]`` sorted by slug, where state is one
    of ``toolbase.skills.SKILL_STATES``: ``"on"``, ``"off"`` (deactivated in
    the active loadout), ``"not-enabled"`` (the loadout declares
    ``skills.enabled`` and this is not in it), or ``"gated"`` (scoped to a
    bundle whose config requirements aren't met, so its tools aren't served
    either and the guide would mislead). ``bundle`` is the skill's
    ``bundle:`` frontmatter (``None`` for a toolkit-wide skill) whatever the
    state — it is what groups a skill under its bundle in ``tb list -v``,
    which is as true of one that is off as of one that is gated.

    One function because four surfaces report this -- ``tb list -v``,
    ``tb status``, ``tb skills``, and the surfacing ``tb connect`` actually
    performs -- and they answer the same question. The decision itself is
    ``loadouts.skill_state_for_selection``, the same one ``surface_skills``
    goes through, so what is shown is what would be written into a harness.
    Deriving the state here from parts is what let the reasons drift.
    """
    from .skills import discover_skills, parse_frontmatter
    from .serve.loadouts import skill_state_for_selection

    sources = discover_skills(toolkit_dir)
    if not sources:
        return []
    selection = _resolve_skill_selection(name, cli_loadout)
    available = _available_bundles_for_surface(name, toolkit_dir)

    rows = []
    for src in sources:
        bundle = None
        try:
            fm, _body = parse_frontmatter(
                src.doc.read_text(encoding="utf-8"))
            bundle = fm.bundle if fm else None
        except Exception:
            # An unreadable guide is the author's problem, not a reason
            # to hide the skill from a listing.
            pass
        state = skill_state_for_selection(
            src.slug, bundle, selection,
            bundle_available=(available is None or bundle in available),
        )
        rows.append((src.slug, state, bundle))
    return sorted(rows)


def _skill_target_for(adapter, scope, project_root):
    """``adapter.skill_target(scope, project_root)``, or ``None`` if this
    harness has no skill surface at that scope. Never raises: a scope the
    adapter rejects is reported as "no surface" rather than failing a
    connect whose MCP entry was already written."""
    try:
        return adapter.skill_target(scope, project_root)
    except Exception:
        return None


def _surface_skills_for_connect(
    adapter, scope, project_root, *, no_skills: bool = False,
) -> None:
    """Sync every activated toolkit's skills into ``adapter``'s skill surface
    for ``scope``.

    A sync, not an append. Surfacing writes what should be there and
    ``prune_skills`` removes the toolbase-owned entries that shouldn't —
    a toolkit no longer in the loadout, a skill you ran ``tb deactivate``
    on, a bundle whose gate has closed. Without the prune those keep being
    read by the harness long after every read command stopped listing them.

    Best-effort: a failure never fails the connect, and a toolkit whose
    surfacing raised is excluded from the prune so an unrelated error can't
    cost it the skills it already had.
    """
    if no_skills:
        return
    target = _skill_target_for(adapter, scope, project_root)
    if target is None:
        return  # this harness has no skill surface at this scope
    _clear_legacy_skill_surfaces(adapter)
    from .skills import prune_skills, surface_skills
    dirs = _activated_toolkit_dirs()
    surfaced: list = []
    failed: set = set()
    for name, slot in sorted(dirs.items()):
        try:
            surfaced += surface_skills(
                name, slot, target,
                available_bundles=_available_bundles_for_surface(name, slot),
                disabled_slugs=_resolve_disabled_skills(name),
                enabled_slugs=_resolve_enabled_skills(name),
            )
        except Exception as e:
            failed.add(name)
            console.print(
                f"[yellow]Could not surface {name} skills to {target.root}: {e}[/yellow]"
            )
    if surfaced:
        console.print(
            f"[dim]  {len(surfaced)} skill"
            f"{'s' if len(surfaced) != 1 else ''} → "
            f"{_display_path(target.root)}/[/dim]"
        )
    try:
        stale = prune_skills(
            target, keep=set(surfaced), skip_owners=failed,
        )
    except Exception as e:
        console.print(
            f"[yellow]Could not prune stale skills from {target.root}: {e}[/yellow]"
        )
        stale = []
    if stale:
        console.print(
            f"[dim]  {len(stale)} no longer active, removed: "
            f"{', '.join(sorted(stale))}[/dim]"
        )
    _note_other_scope_skills(adapter, scope, project_root)


def _note_other_scope_skills(adapter, scope, project_root) -> None:
    """Say when the *other* scope's surface also holds toolbase skills.

    Both scopes are read at once, so skills surfaced at user scope stay in
    front of the agent in this project too — the same guide twice, and a
    `tb deactivate` here won't touch the copy over there. Cheap to say,
    and invisible otherwise until the duplicate shows up in the harness.
    """
    other = "user" if scope == "project" else "project"
    if other == "project" and project_root is None:
        return
    target = _skill_target_for(adapter, other, project_root)
    if target is None or not target.root.exists():
        return
    from .skills import owned_slugs
    try:
        held = owned_slugs(target)
    except Exception:
        return
    if not held:
        return
    console.print(
        f"[dim]  note: {len(held)} toolbase skill"
        f"{'s' if len(held) != 1 else ''} also surfaced at {other} scope "
        f"({_display_path(target.root)}/); {adapter.name} reads both. "
        f"Clear that one with `tb disconnect {adapter.name} "
        f"{'-u' if other == 'user' else '-p'}`.[/dim]"
    )


def _clear_legacy_skill_surfaces(adapter) -> None:
    """Remove toolbase-owned skills from surfaces this adapter has moved off.

    Codex grew a native skill directory, so the flat prompt files an older
    toolbase wrote are now a duplicate of every skill, stripped of its
    frontmatter. Best-effort, and silent when there is nothing to clear."""
    from .skills import unsurface_all
    for stale in adapter.legacy_skill_targets():
        try:
            removed = unsurface_all(stale)
        except Exception:
            continue  # a leftover we can't clear must never fail the connect
        if removed:
            console.print(
                f"[dim]  {len(removed)} skill"
                f"{'s' if len(removed) != 1 else ''} removed from the old "
                f"{_display_path(stale.root)}/ surface[/dim]"
            )


def _unsurface_skills_for_connect(adapter, scope, project_root) -> None:
    """Remove every toolbase-owned skill from ``adapter``'s skill surface for
    ``scope`` (called on ``connect --remove`` / ``disconnect``). Scoped so
    unwiring one scope leaves the other's skills alone, exactly as it leaves
    the other's MCP entry alone. Best-effort."""
    _clear_legacy_skill_surfaces(adapter)
    target = _skill_target_for(adapter, scope, project_root)
    if target is None:
        return
    from .skills import unsurface_all
    try:
        removed = unsurface_all(target)
    except Exception as e:
        console.print(
            f"[yellow]Could not remove skills from {target.root}: {e}[/yellow]"
        )
        return
    if removed:
        console.print(
            f"[dim]  {len(removed)} skill"
            f"{'s' if len(removed) != 1 else ''} removed from "
            f"{_display_path(target.root)}/[/dim]"
        )


@main.command()
@click.argument('harness', required=False)
@_scope_flags
@click.option('--loadout', 'loadout_name', default=None, metavar='NAME',
              help='Also set NAME as the active loadout (writes default.loadout).')
@click.option('--remove', 'remove', is_flag=True, default=False,
              help="Remove the toolbase entry from the harness's config.")
@click.option('--dry-run', 'dry_run', is_flag=True, default=False,
              help='Print the intended write without changing anything.')
@click.option('--abspath', 'abspath', is_flag=True, default=False,
              help='Force the absolute toolbase binary path (PATH-independent). '
                   'This is the default.')
@click.option('--portable', 'portable', is_flag=True, default=False,
              help='Force the bare `toolbase` command, resolved via the '
                   "harness's PATH — use for a committed config shared "
                   'across machines.')
@click.option('--list', 'do_list', is_flag=True, default=False,
              help='Show where toolbase is wired across harnesses, then exit.')
@click.option('--harnesses', 'do_harnesses', is_flag=True, default=False,
              help='List supported harnesses and detection status, then exit.')
@click.option('--out', 'out_path', default=None, metavar='PATH',
              help='(orchestral) Path for the generated agent script '
                   '(default: .toolbase/agent.py).')
@click.option('--force', 'force', is_flag=True, default=False,
              help='(orchestral) Overwrite an existing generated script.')
@click.option('--no-skills', 'no_skills', is_flag=True, default=False,
              help="Don't surface the activated toolkits' skills into the "
                   "harness (wire the MCP server only).")
def connect(harness, user_scope, project_scope, loadout_name, remove, dry_run,
            abspath, portable, do_list, do_harnesses, out_path, force, no_skills):
    """Wire toolbase into an agent harness.

    \b
    Claude Code, Codex, OpenCode, and Antigravity are MCP clients: this writes a
    server entry into the harness's config. Orchestral is a Python library, not a
    config-file harness, so it writes a runnable agent script you launch yourself.

    \b
    Examples:
        tb connect claude-code              # project: .mcp.json here (default)
        tb connect claude-code -u           # user: ~/.claude.json (every session)
        tb connect antigravity -u           # agy CLI + IDE: ~/.gemini/config/
        tb connect claude-code --loadout paper
        tb connect claude-code --remove
        tb connect orchestral               # write .toolbase/agent.py
        tb connect orchestral --loadout paper --out my_agent.py
        tb connect --list                   # where is toolbase wired?
        tb connect --harnesses              # which harnesses are supported?
    """
    from .connect import (
        get_adapter, all_adapters, available_adapter_names,
    )
    from .connect.base import HarnessConfigError
    from .connect.orchestral import is_orchestral_available

    if do_harnesses:
        for ad in all_adapters():
            avail = ad.is_available()
            mark = "[green]✓[/green]" if avail.detected else "[dim]·[/dim]"
            console.print(f"{mark} [cyan]{ad.name}[/cyan] [dim]({avail.detail})[/dim]")
        # Orchestral is a library harness, not a config-file one -- list it apart.
        oavail = is_orchestral_available()
        omark = "[green]✓[/green]" if oavail else "[dim]·[/dim]"
        odetail = (
            "orchestral library importable; writes a runnable agent script"
            if oavail
            else "orchestral library not importable"
        )
        console.print(f"{omark} [cyan]orchestral[/cyan] [dim]({odetail})[/dim]")
        return

    if do_list:
        # Resolve the project the same way connect *writes* (cwd's .toolbase/
        # or the cwd itself), not the read-side default-project fallback --
        # otherwise --list misses a .mcp.json sitting in a dir that has no
        # .toolbase/ yet.
        _, project_root = _resolve_connect_scope(
            user_scope=False, project_scope=False
        )
        _connect_print_status(all_adapters(), project_root)
        return

    if harness is None:
        console.print(
            "[red]Specify a harness, e.g. [cyan]tb connect claude-code[/cyan], "
            "or use --list / --harnesses.[/red]"
        )
        sys.exit(2)

    if harness == "orchestral":
        _connect_orchestral(
            loadout_name=loadout_name, out=out_path, force=force,
            dry_run=dry_run, remove=remove,
        )
        return

    try:
        adapter = get_adapter(harness)
    except KeyError:
        console.print(
            f"[red]Unknown harness '{harness}'. Available: "
            f"{', '.join(available_adapter_names())}, orchestral.[/red]"
        )
        sys.exit(2)

    scope, project_root = _resolve_connect_scope(user_scope, project_scope)

    if remove:
        try:
            removed = adapter.uninstall(
                scope=scope, project_root=project_root, server_name="toolbase",
            )
        except HarnessConfigError as e:
            console.print(f"[red]✗ {e}[/red]")
            sys.exit(1)
        path = adapter.config_path(scope, project_root)
        if removed:
            console.print(
                f"[green]✓[/green] Unwired [dim]{_display_path(path)}[/dim]"
            )
        else:
            console.print(f"[dim]No toolbase entry in {path}; nothing to remove.[/dim]")
        _unsurface_skills_for_connect(adapter, scope, project_root)
        return

    command = _resolve_connect_command(abspath=abspath, portable=portable, scope=scope)
    serve_env = _resolve_connect_env(portable=portable)
    try:
        path = adapter.install(
            scope=scope, project_root=project_root, server_name="toolbase",
            command=command, args=["serve"], env=serve_env, dry_run=dry_run,
        )
    except HarnessConfigError as e:
        console.print(f"[red]✗ {e}[/red]")
        sys.exit(1)
    except ValueError as e:
        console.print(f"[red]✗ {e}[/red]")
        sys.exit(2)

    env_note = (
        f" with TOOLBASE_HOME={serve_env['TOOLBASE_HOME']}" if serve_env else ""
    )
    if dry_run:
        console.print(
            f"[dim]Would write toolbase ({command} serve){env_note} "
            f"to {path}.[/dim]"
        )
        return

    console.print(
        f"[green]✓[/green] Wired {harness}{env_note} "
        f"[dim]{_display_path(path)}[/dim]"
    )
    if portable:
        from .config import user_root_overridden
        if user_root_overridden():
            console.print(
                "[yellow]⚠ TOOLBASE_HOME is set but --portable writes no "
                "environment; the harness must inherit TOOLBASE_HOME for "
                "`tb serve` to find your installs.[/yellow]"
            )

    # --loadout: set the active loadout in the matching serve.yaml scope.
    if loadout_name is not None:
        _connect_set_loadout(loadout_name, scope, project_root)

    # Sync the activated toolkits' skills into the scope we just wired
    # (best-effort).
    _surface_skills_for_connect(
        adapter, scope, project_root, no_skills=no_skills,
    )

    if scope == "project":
        note = adapter.project_scope_note()
        if note:
            console.print(f"[dim]  {note}[/dim]")


def _connect_set_loadout(loadout_name, scope, project_root) -> None:
    """Validate + write default.loadout into the matching serve.yaml."""
    from .serve.loadouts import discover_loadouts
    from .serve.config import load_serve_config, save_serve_config
    from .envs.paths import user_serve_config_path, project_serve_config_path
    from .serve.loadout_scaffold import default_project_root as _dpr

    found = discover_loadouts(project_root)
    if loadout_name not in found:
        console.print(
            f"[yellow]Wired, but no loadout named '{loadout_name}' exists "
            "— default.loadout not set. Create it with "
            f"[cyan]tb loadout create {loadout_name}[/cyan].[/yellow]"
        )
        return
    if scope == "user":
        path = user_serve_config_path()
    else:
        root = project_root if project_root is not None else _dpr()
        path = project_serve_config_path(root)
    cfg = load_serve_config(path)
    cfg.default.loadout = loadout_name
    save_serve_config(cfg, path)
    console.print(f"[green]✓[/green] Active loadout set to '{loadout_name}'.")


def _connect_print_status(adapters, project_root) -> None:
    """Render `tb connect --list`: registrations + a binary freshness check."""
    import shutil
    any_present = False
    console.print("\n[bold]toolbase harness registrations:[/bold]")
    if project_root is not None:
        console.print(f"  [dim]project scope → {project_root}[/dim]")
    for ad in adapters:
        try:
            entries = ad.status(project_root)
        except Exception as e:
            # A broken/unreadable single adapter (e.g. a missing optional
            # parser dep) must not crash the whole listing.
            console.print(
                f"  [yellow]·[/yellow] [yellow]{ad.name}: could not read "
                f"config ({e})[/yellow]"
            )
            continue
        for entry in entries:
            if entry.present:
                any_present = True
                console.print(
                    f"  [green]✓[/green] [cyan]{entry.harness}[/cyan] "
                    f"[dim]({entry.scope})[/dim]  {entry.path}  "
                    f"[dim]→ {entry.command} "
                    f"{' '.join(entry.args or [])}[/dim]"
                )
            else:
                console.print(
                    f"  [dim]·[/dim] [dim]{entry.harness} ({entry.scope}): "
                    f"not wired ({entry.path})[/dim]"
                )
    if not any_present:
        console.print("  [dim](toolbase is not wired into any harness yet)[/dim]")
        console.print(
            "\nWire it with [cyan]tb connect claude-code[/cyan]."
        )
        return
    # Freshness: does the PATH-resolved toolbase match what's wired?
    which = shutil.which("toolbase")
    console.print(
        f"\n[dim]Current `toolbase` on PATH: {which or '(not found!)'}[/dim]"
    )


def _orchestral_script_path(out=None, *, accept_legacy=False):
    """Resolve the orchestral launcher path: ``--out`` if given, else
    ``<project-root>/.toolbase/agent.py`` (project discovered by walking
    up from the cwd; falls back to the cwd when not in a project).

    ``accept_legacy`` is for the read side (``tb orchestral``, ``--remove``):
    when the current default doesn't exist but an older
    ``.toolbase/orchestral.py`` does, return that instead so an existing
    checkout keeps working. The write side never uses it -- new scaffolds
    always take the current name (the legacy one shadows the ``orchestral``
    package; see ``connect/orchestral.py``).
    """
    from pathlib import Path as _Path
    from .connect.orchestral import DEFAULT_SCRIPT_NAME, LEGACY_SCRIPT_NAME
    from .envs import find_project_root

    if out:
        return _Path(out)
    root = find_project_root() or _Path.cwd()
    path = root / ".toolbase" / DEFAULT_SCRIPT_NAME
    if accept_legacy and not path.exists():
        legacy = root / ".toolbase" / LEGACY_SCRIPT_NAME
        if legacy.exists():
            return legacy
    return path


def _warn_if_loadout_selects_nothing(loadout_name) -> None:
    """Warn at connect time if the loadout the scaffold will serve is empty.

    Without this the user only finds out at launch, as a bare
    ``RuntimeError: no toolkits could be started`` from deep inside the
    orchestrator. Best-effort: an unresolvable loadout is not a reason to
    refuse to write the scaffold, so any failure here is silent.
    """
    from pathlib import Path as _Path
    from .envs import find_project_root
    from .serve.loadouts import resolve_loadout

    try:
        root = find_project_root() or _Path.cwd()
        loadout = resolve_loadout(root, cli_loadout=loadout_name)
    except Exception:
        return
    if loadout.toolkits:
        return
    console.print(
        f"[yellow]Note: loadout '{loadout.name}' currently serves no "
        "toolkits[/yellow] — the agent would start with zero tools."
    )
    console.print(
        "  [dim]Activate one with[/dim] [cyan]tb activate <toolkit>[/cyan]"
        "[dim], then check with[/dim] [cyan]tb serve --dry-run[/cyan][dim].[/dim]"
    )


def _connect_orchestral(*, loadout_name, out, force, dry_run, remove) -> None:
    """Handle `tb connect orchestral`: write (or remove) a runnable agent
    script at ``<project>/.toolbase/agent.py``. Orchestral is a library
    harness, not a config-file one, so "connecting" means scaffolding the code
    that hands toolbase's tools to an orchestral Agent -- the user owns the
    agent (LLM, prompt, launch modality). Launch it with `tb orchestral`.
    """
    from .connect.orchestral import (
        agent_script, is_orchestral_available, GENERATED_MARKER,
        LEGACY_SCRIPT_NAME,
    )

    path = _orchestral_script_path(out, accept_legacy=remove)

    if remove:
        if not path.exists():
            console.print(
                f"[dim]No agent script at {path}; nothing to remove.[/dim]"
            )
            return
        first_line = path.read_text(encoding="utf-8").split("\n", 1)[0]
        if not first_line.startswith(GENERATED_MARKER):
            console.print(
                f"[yellow]{path} wasn't generated by toolbase (no marker) "
                "-- refusing to delete. Remove it yourself if you meant to."
                "[/yellow]"
            )
            sys.exit(1)
        path.unlink()
        console.print(f"[green]✓[/green] Removed {path}.")
        return

    content = agent_script(loadout_name)

    if dry_run:
        console.print(f"[dim]Would write the following to {path}:[/dim]\n")
        console.print(content)
        return

    if path.exists() and not force:
        console.print(
            f"[yellow]{path} already exists.[/yellow] Use [cyan]--force[/cyan] "
            "to overwrite, or [cyan]--out PATH[/cyan] to write elsewhere."
        )
        sys.exit(1)

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    console.print(f"[green]✓[/green] Wrote orchestral agent scaffold to {path}.")

    # A scaffold from 0.8.1 or earlier next to the new one is not just
    # clutter: it is named `orchestral.py`, sits in the same directory, and
    # that directory heads `sys.path` at launch -- so it shadows the
    # `orchestral` package the new script imports. Retire it (marker-checked,
    # same rule as --remove).
    legacy = path.parent / LEGACY_SCRIPT_NAME
    if legacy.exists() and legacy != path:
        try:
            first = legacy.read_text(encoding="utf-8").split("\n", 1)[0]
        except OSError:
            first = ""
        if first.startswith(GENERATED_MARKER):
            legacy.unlink()
            console.print(
                f"  [dim]Removed the superseded {legacy.name} (it shadowed "
                "the orchestral package).[/dim]"
            )
        else:
            console.print(
                f"[yellow]Warning: {legacy} is not toolbase-generated, so it "
                "was left alone — but it shadows the orchestral package and "
                "will break this script. Rename it.[/yellow]"
            )

    if not is_orchestral_available():
        console.print(
            "[yellow]Note: the orchestral package isn't importable here; "
            "the script needs it (and an LLM API key) at runtime.[/yellow]"
        )
    _warn_if_loadout_selects_nothing(loadout_name)
    console.print(
        "[dim]Configure orchestral (LLM + API key), then launch with "
        "[cyan]tb orchestral[/cyan].[/dim]"
    )


@main.command()
@click.argument('harness')
@_scope_flags
@click.option('--all', 'all_scopes', is_flag=True, default=False,
              help='Remove from BOTH the user and project config at once.')
def disconnect(harness, user_scope, project_scope, all_scopes):
    """Remove toolbase from a harness (alias for `tb connect --remove`).

    \b
    Defaults to THIS project's config (the .mcp.json here); -g removes the
    user-wide config (~/.claude.json); --all removes both at once.
    """
    from .connect import get_adapter, available_adapter_names
    from .connect.base import HarnessConfigError

    if harness == "orchestral":
        _connect_orchestral(
            loadout_name=None, out=None, force=False, dry_run=False,
            remove=True,
        )
        return

    if all_scopes and (user_scope or project_scope):
        raise click.UsageError(
            "--all can't be combined with -g/--global or -l/--local."
        )

    try:
        adapter = get_adapter(harness)
    except KeyError:
        console.print(
            f"[red]Unknown harness '{harness}'. Available: "
            f"{', '.join(available_adapter_names())}, orchestral.[/red]"
        )
        sys.exit(2)

    if all_scopes:
        _, proj_root = _resolve_connect_scope(
            user_scope=False, project_scope=False
        )
        targets = [("user", None), ("project", proj_root)]
    else:
        targets = [_resolve_connect_scope(user_scope, project_scope)]

    for scope, project_root in targets:
        try:
            removed = adapter.uninstall(
                scope=scope, project_root=project_root, server_name="toolbase",
            )
        except HarnessConfigError as e:
            console.print(f"[red]✗ {e}[/red]")
            continue
        path = adapter.config_path(scope, project_root)
        if removed:
            console.print(
                f"[green]✓[/green] Unwired [dim]{_display_path(path)}[/dim]"
            )
        else:
            console.print(
                f"[dim]No toolbase entry in {path}; nothing to remove.[/dim]"
            )
        # Per scope, in the same loop: --all-scopes has to clear both
        # surfaces, and a single-scope disconnect must not touch the other.
        _unsurface_skills_for_connect(adapter, scope, project_root)


@main.command()
@click.option('--script', 'script', default=None, metavar='PATH',
              help='Path to the agent script (default: .toolbase/agent.py).')
def orchestral(script):
    """Launch your orchestral agent script (the one `tb connect orchestral`
    wrote). This just runs `python .toolbase/agent.py` -- the script owns
    the agent (LLM, prompt, launch modality); toolbase only runs it.

    \b
    Examples:
        tb connect orchestral        # scaffold .toolbase/agent.py
        tb orchestral                # run it
    """
    import subprocess
    from pathlib import Path as _Path
    from .envs import find_project_root

    from .connect.orchestral import LEGACY_SCRIPT_NAME

    path = _orchestral_script_path(script, accept_legacy=True)
    if not path.exists():
        console.print(
            f"[red]No agent script at {path}.[/red] Create one with "
            "[cyan]tb connect orchestral[/cyan] first."
        )
        sys.exit(1)
    if path.name == LEGACY_SCRIPT_NAME:
        # Older scaffold: its own directory heads sys.path at launch, so the
        # file shadows the `orchestral` package it imports and the run dies
        # on `from orchestral import Agent`. Say so before it happens.
        console.print(
            f"[yellow]{path} is an older scaffold whose filename shadows the "
            "orchestral package; it cannot import it.[/yellow]"
        )
        console.print(
            "  [dim]Re-scaffold with[/dim] [cyan]tb connect orchestral "
            "--force[/cyan][dim] (your old file is removed) or copy your "
            "edits into .toolbase/agent.py.[/dim]"
        )
        sys.exit(1)
    # Run with the interpreter toolbase runs under (toolbase + orchestral live
    # there), cwd = the project root so the script resolves the active loadout
    # and orchestral persists its conversation under the project.
    root = find_project_root() or _Path.cwd()
    console.print(f"[dim]Running {path} ...[/dim]")
    rc = subprocess.run([sys.executable, str(path)], cwd=str(root)).returncode
    sys.exit(rc)


@main.command()
@click.option(
    '-n', '--lines', 'lines', type=int, default=50,
    help='Number of lines to show from the tail (default 50).',
)
@click.option(
    '-f/-F', '--follow/--no-follow', 'follow', default=True,
    help='Follow the log as new lines are appended (default: follow).',
)
@click.option(
    '--all', 'show_all', is_flag=True, default=False,
    help='Show the whole log, not just the tail. Implies --no-follow unless -f is also given.',
)
@click.option(
    '--raw', is_flag=True, default=False,
    help='Include the JSON mirror lines (the lines starting with "# ") in the output.',
)
def logs(lines, follow, show_all, raw):
    """
    Tail the serve log.

    The orchestrator writes structured events and tool-call traces to
    ~/.toolbase/logs/serve.log whenever toolbase serve is running.
    This command renders that log with colors so you can watch tool calls
    fire in real time while Claude Code uses them.

    \b
    Examples:
        tb logs                   # tail and follow (Ctrl-C to stop)
        tb logs --no-follow       # last 50 lines, then exit
        tb logs -n 200            # last 200 lines and follow
        tb logs --all --no-follow # full log to stdout
    """
    from .logging.logger import SERVE_LOG_PATH
    import time

    log_path = SERVE_LOG_PATH

    if not log_path.exists():
        console.print(
            "[dim]No serve log yet at "
            f"{log_path}.[/dim]"
        )
        console.print(
            "[dim]Start `toolbase serve` (or have Claude Code launch it) "
            "to generate one.[/dim]"
        )
        sys.exit(0)

    def _render(line: str) -> None:
        """Print one log line with appropriate styling, or skip it."""
        stripped = line.rstrip("\n")
        if not stripped:
            console.print()
            return
        # JSON mirror lines start with "# {...}" — usually skip; the human
        # line just above carries the same info.
        if stripped.startswith("# {"):
            if raw:
                console.print(f"[dim]{stripped}[/dim]")
            return
        # Session marker bars / banner: highlight in bold.
        if stripped.startswith("═") or stripped.startswith("serve session started") or stripped.startswith("pid "):
            console.print(f"[bold cyan]{stripped}[/bold cyan]")
            return
        # Prune banner.
        if stripped.startswith("# --- serve.log pruned"):
            console.print(f"[dim]{stripped}[/dim]")
            return
        # Tool call completion lines carry ✓ / ✗.
        if "✓ Completed" in stripped:
            console.print(f"[green]{stripped}[/green]")
            return
        if "✗ Failed" in stripped:
            console.print(f"[red]{stripped}[/red]")
            return
        # Event lines: "[ts] event=<name> ..."
        if " event=" in stripped:
            # Color by level cue in the message: warn/error tokens win, else dim.
            lower = stripped.lower()
            if "level=error" in lower or "crashed" in lower or "failed_permanently" in lower:
                console.print(f"[red]{stripped}[/red]")
            elif "level=warn" in lower or "skipped" in lower or "restarting" in lower:
                console.print(f"[yellow]{stripped}[/yellow]")
            else:
                console.print(f"[cyan]{stripped}[/cyan]")
            return
        # Tool call start / output lines.
        if "::" in stripped:
            console.print(stripped)
            return
        # Fallback.
        console.print(f"[dim]{stripped}[/dim]")

    # Initial dump: either the whole file, or the last N lines.
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            if show_all:
                initial = f.read().splitlines(keepends=True)
            else:
                # Read the whole file then keep last N — fine for serve.log
                # (capped at ~10 MB) and avoids reverse-seek complexity.
                initial = f.readlines()[-lines:]
            for line in initial:
                _render(line)
            offset = f.tell()
    except OSError as e:
        console.print(f"[red]Could not read {log_path}: {e}[/red]")
        sys.exit(1)

    if not follow and not show_all:
        return
    if show_all and not follow:
        return

    # Follow mode: poll for appended lines. Handles file truncation/rotation
    # by detecting size shrink and re-opening from the start.
    try:
        while True:
            try:
                size = log_path.stat().st_size
            except FileNotFoundError:
                # File was removed; wait for it to come back.
                time.sleep(1.0)
                continue
            if size < offset:
                # File was truncated or replaced; restart from the beginning.
                offset = 0
                console.print("[dim]--- log rotated, re-reading ---[/dim]")
            if size > offset:
                with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                    f.seek(offset)
                    for line in f:
                        _render(line)
                    offset = f.tell()
            time.sleep(0.5)
    except KeyboardInterrupt:
        # Quiet exit on Ctrl-C — no traceback noise.
        return


# A login shell inside an image: bash where the image has it, sh otherwise.
_CONTAINER_SHELL = [
    "/bin/sh", "-c",
    "if command -v bash >/dev/null 2>&1; then exec bash; else exec sh; fi",
]


def _toolkit_command(
    toolkit_name: str,
    command: List[str],
    *,
    tty: bool,
) -> Tuple[List[str], Dict[str, str]]:
    """Resolve ``(argv, env)`` that run ``command`` in a toolkit's environment.

    Uses the version that serves here (pins and editable checkouts
    resolve exactly as for ``tb serve``). A container toolkit runs in its
    image with serve's mounts, ``HOME`` and environment; a venv toolkit
    runs on the host with its venv first on PATH; a conda toolkit runs
    through ``conda run``. ``command`` empty means an interactive shell.
    """
    from .serve.orchestrator import (
        _resolve_state_config,
        _strip_caller_env_activation,
        container_launch_command,
        discover_toolkits,
    )

    disc = next((d for d in discover_toolkits() if d.name == toolkit_name), None)
    if disc is None:
        raise click.ClickException(
            f"{toolkit_name} is not installed. Run `tb install {toolkit_name}` first."
        )
    if disc.skip_reason:
        raise click.ClickException(
            f"{toolkit_name} cannot run here: {disc.skip_reason}"
        )

    env_type = disc.env_type
    if env_type == "container":
        # Config only decides which host paths to mount; an incomplete
        # config must not stop someone from opening a shell to fix things.
        state_config, _reason = _resolve_state_config(disc)
        inner = list(command) or list(_CONTAINER_SHELL)
        extra_env = {}
        if os.environ.get("TERM"):
            extra_env["TERM"] = os.environ["TERM"]
        argv = container_launch_command(
            disc, inner, state_config=state_config or {}, tty=tty,
            extra_env=extra_env,
        )
        return argv, dict(os.environ)

    env = _strip_caller_env_activation(dict(os.environ))
    inner = list(command) or [os.environ.get("SHELL") or "/bin/sh"]
    if env_type == "venv":
        python_path = disc.meta.get("python_path")
        if not python_path:
            raise click.ClickException(
                f"{toolkit_name} has no recorded interpreter; reinstall it."
            )
        venv_bin = Path(python_path).parent
        env["PATH"] = str(venv_bin) + os.pathsep + env.get("PATH", "")
        env["VIRTUAL_ENV"] = str(venv_bin.parent)
        return inner, env
    if env_type == "conda":
        env_name = disc.meta.get("env_name")
        if not env_name:
            raise click.ClickException(
                f"{toolkit_name} has no recorded conda env; reinstall it."
            )
        return ["conda", "run", "--no-capture-output", "-n", env_name] + inner, env
    raise click.ClickException(
        f"{toolkit_name} has an unsupported environment: {env_type!r}"
    )


def _run_in_toolkit(toolkit_name: str, command: List[str]) -> None:
    """Replace this process with ``command`` in the toolkit's environment,
    so the terminal, signals and exit status belong to the command."""
    tty = sys.stdin.isatty() and sys.stdout.isatty()
    argv, env = _toolkit_command(toolkit_name, command, tty=tty)
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        os.execvpe(argv[0], argv, env)
    except FileNotFoundError:
        raise click.ClickException(f"{argv[0]}: command not found")


@main.command(name="call")
@click.argument("tool", required=False)
@click.argument("arguments", required=False)
@click.option("--list", "list_", is_flag=True, help="List the tools that can be called here.")
@click.option("--describe", "describe_", is_flag=True, help="Print TOOL's description and arguments.")
@click.option("--client-path", is_flag=True,
              help="Print the directory to put on PYTHONPATH for `from toolbase_client import call`.")
@click.option("--raw", is_flag=True, help="Print the result exactly as the tool gave it, with its call line.")
def call_cmd(tool, arguments, list_, describe_, client_path, raw):
    """
    Call a served tool from a shell or a script.

    The call goes to the harness that serves this agent's tools, so it is
    checked, run and traced as the agent's own call would be. It works only
    where the harness has turned it on (it sets TOOLBASE_CALL_FILE, or
    TOOLBASE_CALL_URL and TOOLBASE_CALL_TOKEN). ARGUMENTS is a JSON object,
    or `-` to read one from standard input. The exit status is 1 when the
    tool fails.

    From Python, `from toolbase_client import call` does the same
    (`tb call --client-path` prints the directory holding that module).

    \b
    Examples:
        tb call --list
        tb call --describe ComputeDecayRate
        tb call ComputeDecayRate '{"process": "h -> s s", "mass": 30}'
        tb call NaturalUnitsConverter '{"query": "100 GeV to kg"}'
    """
    from ._client import toolbase_client as client

    if client_path:
        click.echo(str(Path(client.__file__).resolve().parent))
        return
    try:
        if list_:
            for t in client.tools():
                first = (t["description"].strip().splitlines() or [""])[0]
                click.echo(f"{t['name']}\t{first[:110]}")
            return
        if not tool:
            raise click.UsageError("name a tool, or use --list")
        if describe_:
            entry = client.describe(tool)
            click.echo(entry["name"])
            click.echo(entry["description"].strip())
            click.echo(json.dumps(entry["input_schema"], indent=2))
            return
        text = sys.stdin.read() if arguments == "-" else (arguments or "{}")
        try:
            args = json.loads(text)
        except ValueError as exc:
            raise click.UsageError(f"ARGUMENTS is not JSON: {exc}")
        if not isinstance(args, dict):
            raise click.UsageError("ARGUMENTS is a JSON object of the tool's arguments")
        result = client.call_tool(tool, args, check=False)
    except client.NotAvailable as exc:
        raise click.ClickException(str(exc))
    except client.ToolError as exc:
        raise click.ClickException(str(exc))
    click.echo(result.text.rstrip("\n"))
    if result.call_id and raw:
        click.echo(f"[toolbase call {result.call_id}]")
    elif result.call_id:
        click.echo(f"[toolbase call {result.call_id}]", err=True)
    if result.failed:
        sys.exit(1)


@main.command(
    name="exec",
    context_settings={"ignore_unknown_options": True, "allow_interspersed_args": False},
)
@click.argument("toolkit_name")
@click.argument("command", nargs=-1, required=True, type=click.UNPROCESSED)
def exec_cmd(toolkit_name, command):
    """
    Run a command in a toolkit's environment.

    The command sees what the toolkit's tools see: for a container toolkit,
    its image, with the project, toolkit and configured paths mounted at the
    same paths and the same HOME; for a venv or conda toolkit, its
    interpreter and installed programs. Use it for one-time setup a program
    in the image needs (activating a licence, say), for debugging, or to
    run a program the toolkit ships without installing it on the host.

    \b
    Examples:
        tb exec mytoolkit -- python -c "import sys; print(sys.version)"
        tb exec mytoolkit -- sometool --version
    """
    command = list(command)
    # With option parsing handed to the command, Click passes the
    # conventional ``--`` separator through; it is not part of the command.
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        raise click.UsageError(
            "Give a command to run, or use `tb shell` for an interactive shell."
        )
    _run_in_toolkit(toolkit_name, command)


@main.command(name="shell")
@click.argument("toolkit_name")
def shell_cmd(toolkit_name):
    """
    Open an interactive shell in a toolkit's environment.

    The same environment as `tb exec`: a container toolkit's image with
    serve's mounts, or a venv/conda toolkit's interpreter first on PATH.
    Exit the shell to return.
    """
    _run_in_toolkit(toolkit_name, [])


def create_tarball(source_dir: Path, output_path: Path, toolkit_name: str):
    """
    Create a gzipped tarball of the toolkit.

    Excludes build/VCS/editor cruft AND consumer-side state that a dir
    accumulates when it doubles as a place you install/serve the toolkit
    from: .toolbase/ (manifest, loadouts, project config), .mcp.json,
    .codex/ and .agents/ (harness wiring with machine-specific paths), and
    .claude/ (local agent settings). Publishing those would leak local
    state and absolute paths into the public package.

    Args:
        source_dir: Source directory to package
        output_path: Where to write the tarball
        toolkit_name: Name of the toolkit (not used in arcname)
    """
    exclude_patterns = {
        '.git', '__pycache__', '.pyc', '.DS_Store',
        'venv', '.venv', '.pytest_cache', '.mypy_cache',
        '.egg-info', 'dist', 'build', '.tox', 'htmlcov',
        '.coverage', '.env', '.vscode', '.idea',
        # Consumer/harness state — never part of the published toolkit.
        '.toolbase', '.mcp.json', '.claude', '.codex', '.agents',
        'node_modules',
    }

    def should_exclude(path: Path) -> bool:
        """Check if path should be excluded from tarball."""
        rel_path = path.relative_to(source_dir)

        # Check each part of the path
        for part in rel_path.parts:
            if part in exclude_patterns:
                return True
            # Check for patterns like *.pyc
            if part.endswith('.pyc') or part.endswith('.pyo'):
                return True
            if '.egg-info' in part:
                return True

        return False

    with tarfile.open(output_path, 'w:gz') as tar:
        # Iterate files only (not directories) and add them non-recursively.
        # ``tar.add(dir, recursive=True)`` (the default) would walk the tree
        # itself and add everything inside, bypassing should_exclude — that's
        # how __pycache__/ contents leak in, and how every regular file
        # ends up duplicated (once via the dir walk, once via this loop).
        # Tarfile creates intermediate directory entries automatically when
        # we add a file at a nested arcname.
        for item in source_dir.rglob('*'):
            if not item.is_file():
                continue
            if should_exclude(item):
                continue
            arcname = item.relative_to(source_dir)
            tar.add(item, arcname=arcname, recursive=False)


if __name__ == '__main__':
    main()
