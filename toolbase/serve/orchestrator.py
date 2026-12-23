"""
Orchestrator for ``toolbase serve`` (MVP, ``--no-tui`` mode only).

Responsibilities:

1. Discover installed toolkits via ``~/.toolbase/toolkits/*/.tb_meta.json``.
2. Classify each as ready / skipped (docker, needs_setup, broken).
3. Print a scannable startup banner.
4. For each ready toolkit, hand the spawn argv to an Orchestral 1.4
   ``MCPClient`` in stdio mode; the client owns the subprocess and the
   wire is the subprocess's own stdin/stdout pipe (no port, no HTTP).
5. ``MCPClient.connect()`` spawns the host and completes the MCP handshake.
6. Build proxy tools (namespaced ``<toolkit>__<tool>``) and aggregate them.
7. Start ``orchestral.mcp.MCPServer`` on stdio (Claude Code talks to it).
8. On shutdown, disconnect each client (which terminates its subprocess).

Transport note: the orchestrator↔subprocess wire is **persistent stdio**
(the client holds one long-lived session per toolkit). The HTTP-loopback
design — port-bind handshake, FastMCP, ``_wait_for_port_ready`` — was
retired in 0.4.1. See ``docs/SERVE_ARCHITECTURE.md`` (carries a superseded
banner) for the historical HTTP rationale.

Out of scope for the MVP (deferred per direction):

- Per-call timeout enforcement (relies on MCPClient's default).
- TUI-facing event subscription API.
- Hot reload.

Implemented post-MVP:

- Auto-restart of crashed per-toolkit subprocesses with exponential
  backoff (1s, 4s, 16s; budget 3). See §3.3 of SERVE_ARCHITECTURE.md.

See ``docs/SERVE_ARCHITECTURE.md`` for the full design.
"""

from __future__ import annotations

import enum
import json
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from rich.console import Console

from . import outcome as _outcome
from ..config import CONFIG_DIR, LOGS_DIR, TOOLKITS_DIR
from ..envs.cache import LEGACY_META_FILE
from ..envs.resolve import EDITABLE, is_editable
from ..logging.logger import ToolLogger, get_logger


# NOTE 2026-05-22: ``HOST_HANDSHAKE_TIMEOUT_S`` and ``HOST_PORT_READY_TIMEOUT_S``
# were removed here — dead HTTP-loopback constants the 0.4.1 stdio cutover
# left behind (defined, referenced nowhere). With stdio there is no port to
# poll for accept-readiness; ``MCPClient.connect()`` completes the MCP
# handshake over the subprocess's own pipes. See the retirement note further
# down (``_wait_for_port_ready``/``_start_stderr_pump``).
#
# The MCPClient's `timeout` parameter governs *both* the initial stdio
# connect and each subsequent call. We default it to 60 s so long-running
# tool calls don't fail prematurely.
#
# History (2026-05-06): the original code passed a `MCP_CONNECT_TIMEOUT_S
# = 10.0` constant here, which Orchestral applied as the per-call timeout
# too — silently capping every tool at 10 s, *worse* than Orchestral's
# 30 s default. Renamed and bumped to 60 s. Override per-invocation with
# `toolbase serve --call-timeout SECONDS`.
DEFAULT_CALL_TIMEOUT_S = 60.0
SHUTDOWN_GRACEFUL_S = 5.0

# Restart policy for a per-toolkit subprocess that crashes *after* a
# successful initial connect (i.e. CRASHED in the lifecycle state machine).
#
# Initial-launch failures do NOT consume this budget — if `start()` can't
# bring a toolkit up (spawn failed, handshake timed out, MCPClient connect
# failed), the orchestrator skips that toolkit immediately and keeps
# serving the rest. Restart budget is reserved for *runtime* crashes
# (subprocess died mid-call, OOM-killed between calls). Configuration
# bugs don't get fixed by restarting three times in 21 seconds; flakes do.
RESTART_BUDGET = 3
RESTART_BACKOFF_S = (1.0, 4.0, 16.0)


class ToolkitState(enum.Enum):
    """Per-toolkit lifecycle state. See SERVE_ARCHITECTURE.md §3.7."""
    DISCOVERED = "discovered"  # walked, classified, not yet spawned
    STARTING = "starting"      # spawn → handshake → connect in flight
    READY = "ready"            # MCPClient connected; calls succeeding
    CRASHED = "crashed"        # detected dead; restart pending or running
    FAILED = "failed"          # restart budget exhausted; terminal
    STOPPED = "stopped"        # user toggled off (TUI hook; unused now)


# ── data classes ────────────────────────────────────────────────────────


@dataclass
class ToolkitDiscovery:
    """A single toolkit discovered in TOOLKITS_DIR. Pre-launch state."""
    name: str
    path: Path
    meta: Dict[str, Any]
    skip_reason: Optional[str] = None  # human-readable; None = ready

    @property
    def env_type(self) -> str:
        return self.meta.get("environment", "unknown")

    @property
    def python_version(self) -> str:
        return self.meta.get("python_version", "?")


@dataclass
class ToolkitRuntime:
    """A successfully spawned toolkit, post-connect.

    As of 0.4.1, ``mcp_client`` (an Orchestral 1.4 ``MCPClient`` in
    stdio mode) owns the subprocess lifecycle. The orchestrator never
    holds a ``Popen`` handle directly, never knows the port (there is
    none — the wire is the subprocess's own stdin/stdout pipe), and
    never pumps stderr (the host writes to the per-toolkit log file
    itself via ``TOOLBASE_HOST_LOG``).

    ``discovery`` is held so a restart can rebuild the spawn argv
    without re-walking TOOLKITS_DIR or re-reading metadata.
    """
    name: str
    path: Path
    upstream_tool_names: List[str]
    mcp_client: Any  # orchestral.mcp.MCPClient (stdio transport)
    # Restart machinery. See RESTART_BUDGET / RESTART_BACKOFF_S.
    state: ToolkitState = ToolkitState.READY
    restart_attempts: int = 0
    # Serializes restart kickoff so parallel tool calls on the same
    # crashed toolkit don't double-spawn the restart thread.
    restart_lock: threading.Lock = field(default_factory=threading.Lock)
    # Original discovery record; needed to re-spawn on restart.
    discovery: Optional[ToolkitDiscovery] = None
    # Last error seen on a permanently-failed toolkit (for the agent-facing
    # message and the `toolkit_permanently_failed` telemetry).
    last_error: str = ""


# ── discovery ───────────────────────────────────────────────────────────


# Install-metadata keys a container slot carries (see envs/container.py).
_CONTAINER_META_KEYS = (
    "runtime", "image", "image_ref", "image_digest", "image_id",
    "sif_path", "container_python", "image_config", "declared_image",
    "editable", "source_path",
)


def discover_toolkits(
    toolkits_dir: Optional[Path] = None,
    *,
    pins: Optional[Dict[str, str]] = None,
) -> List[ToolkitDiscovery]:
    """Discover installed toolkits from the 0.5.0 cache layout.

    ``pins`` are version choices the caller already holds, ``{toolkit:
    slot}``, and they win over the active project's for the toolkits they
    name. A caller that serves a loadout it resolved itself passes that
    loadout's ``versions`` here; without them the slot would be chosen by
    whatever project the current directory happens to be in, which need
    not be the one the loadout came from.

    Walks ``~/.toolbase/cache/<name>/<version>/`` via
    ``toolbase.envs.walk_cache``. For each entry, selects the version
    pinned in the active project's manifest if a pin exists; otherwise
    falls back to the only-installed-version when there's exactly one,
    or the highest version when there are several (with a soft warning
    on the skip channel).

    The ``toolkits_dir`` parameter is retained as a back-compat hook for
    tests that still pass it; if non-None, the function reverts to the
    legacy walk over that directory (used by the existing test suite
    pending its migration). Production callers should pass ``None``
    (the default) so the cache walker is used.
    """
    if toolkits_dir is not None:
        return _legacy_discover_toolkits(toolkits_dir)

    from ..envs import walk_cache, active_pins, resolve_version

    entries = walk_cache()
    if not entries:
        return []

    # Pins from the active project, both layers merged (local wins per
    # name). ``active_pins`` imports cli lazily to avoid a circular
    # dependency at module load, and yields {} on any read failure.
    pin_by_name: Dict[str, str] = dict(active_pins())
    if pins:
        pin_by_name.update(pins)

    # Group cache entries by name.
    by_name: Dict[str, List] = {}
    for e in entries:
        by_name.setdefault(e.name, []).append(e)

    found: List[ToolkitDiscovery] = []
    for name in sorted(by_name):
        candidates = by_name[name]
        resolution = resolve_version(
            [c.version for c in candidates], pin=pin_by_name.get(name),
        )
        skip_extra = None

        if resolution.ok:
            chosen = next(
                c for c in candidates if c.version == resolution.version)
        else:
            # Pin exists but no matching slot — the install was deleted
            # outside our knowledge. Skip with a clear reason. Use the
            # first candidate's path for the discovery record so the
            # banner still shows the name.
            chosen = candidates[0]
            skip_extra = resolution.describe()

        # An editable slot that isn't serving is the classic confusion:
        # you edit code, nothing changes, because a numbered slot won the
        # unpinned fallback. Selection stays deterministic — an editable
        # checkout is opt-in, so that linking one doesn't change what
        # every directory on the machine runs — but we say so and give
        # the one command that opts in. Carried in meta so both the serve
        # banner and `tb list` can surface it.
        shadow_note = None
        editable_slots = [c for c in candidates if is_editable(c.version)]
        if (editable_slots and skip_extra is None
                and chosen is not None and not is_editable(chosen.version)):
            # The plain slot first: it is the one a bare `-e` made.
            editable_slots.sort(key=lambda c: (c.version != EDITABLE, c.version))
            first = editable_slots[0]
            src = (first.install_meta or {}).get("source_path", "?")
            more = (
                f" ({len(editable_slots) - 1} more linked)"
                if len(editable_slots) > 1 else ""
            )
            shadow_note = (
                f"your editable checkout (→ {src}){more} is NOT what serves; "
                f"{chosen.version} is ({resolution.describe()}) — "
                f"`tb use {name}@{first.version}` to serve the checkout"
            )

        # Build the legacy-shaped meta dict that the rest of the
        # orchestrator expects.
        meta = dict(chosen.legacy_meta)
        if shadow_note:
            meta["shadow_note"] = shadow_note
        if not meta.get("environment") and chosen.install_meta.get("install_method"):
            meta["environment"] = chosen.install_meta["install_method"]
            meta.setdefault(
                "python_version",
                chosen.install_meta.get("python_version", "?"),
            )
            for k in ("python_path", "env_name", *_CONTAINER_META_KEYS):
                if k not in meta and k in chosen.install_meta:
                    meta[k] = chosen.install_meta[k]

        skip: Optional[str] = skip_extra
        if not skip:
            env = meta.get("environment")
            if env == "docker":
                skip = "Docker mode (not yet supported)"
            elif env not in ("venv", "conda", "container"):
                skip = f"unknown environment type: {env!r}"
        if not skip:
            # A venv whose base interpreter was deleted still looks
            # perfectly installed. Catch it here rather than letting
            # spawn fail with "mcp connect failed: [Errno 2]".
            from ..envs import interpreter_problem
            problem = interpreter_problem(meta)
            if problem:
                skip = f"{problem} — run `tb clean`, then reinstall"
            elif meta.get("environment") == "container":
                from ..envs.container import readiness_problem
                problem = readiness_problem(meta)
                if problem:
                    skip = problem

        found.append(ToolkitDiscovery(
            name=name, path=chosen.path, meta=meta, skip_reason=skip,
        ))
    return found


def _legacy_discover_toolkits(toolkits_dir: Path) -> List[ToolkitDiscovery]:
    """0.4.x walker — still used by tests that haven't migrated yet.

    Walks a flat ``<dir>/<name>/.tb_meta.json`` shape. Production
    code paths use the cache walker via ``discover_toolkits(None)``.
    """
    found: List[ToolkitDiscovery] = []
    if not toolkits_dir.exists():
        return found

    for entry in sorted(toolkits_dir.iterdir()):
        if not entry.is_dir():
            continue
        meta_file = entry / LEGACY_META_FILE
        if not meta_file.exists():
            found.append(ToolkitDiscovery(
                name=entry.name, path=entry, meta={},
                skip_reason=f"missing {LEGACY_META_FILE} (broken install)",
            ))
            continue
        try:
            meta = json.loads(meta_file.read_text())
        except Exception:
            found.append(ToolkitDiscovery(
                name=entry.name, path=entry, meta={},
                skip_reason=f"unreadable {LEGACY_META_FILE}",
            ))
            continue

        skip: Optional[str] = None
        env = meta.get("environment")
        if env == "docker":
            skip = "Docker mode (not yet supported)"
        elif env not in ("venv", "conda", "container"):
            skip = f"unknown environment type: {env!r}"

        found.append(ToolkitDiscovery(
            name=entry.name, path=entry, meta=meta, skip_reason=skip,
        ))
    return found


def _resolve_state_config(
    disc: ToolkitDiscovery,
    overrides: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Validate the toolkit's stored config against its declared schema.

    Returns ``(state_config_dict, skip_reason)``. Exactly one is non-None:

    - ``({...}, None)`` — config is valid (or the toolkit has no
      ``config:`` block, in which case ``state_config_dict`` is empty).
      The orchestrator passes the dict to the host subprocess via
      ``--state-config <json>``.
    - ``(None, reason)`` — the toolkit declared required fields the
      user hasn't filled in, or stored values fail validation. The
      orchestrator skips this toolkit with ``reason`` in the banner.

    ``overrides`` is the embedder's ``config_overrides`` (see
    ``Orchestrator.__init__``). A field the embedder supplies counts as
    filled in: it satisfies a required field and clears a stored-but-
    invalid one, because the override is what the host will actually
    receive. Without this a caller could pass the exact value a toolkit
    demands and still watch it get skipped for lacking that value.

    Imports the setup module lazily so a malformed ``config:`` block
    in some other toolkit can't take down the whole orchestrator
    startup. Per-toolkit failures stay per-toolkit.
    """
    # Read the toolkit's published `config:` block from its toolkit.yaml.
    # The metadata file (.tb_meta.json) doesn't carry it because the
    # block is the toolkit author's published schema, not user data.
    yaml_path = disc.path / "toolkit.yaml"
    if not yaml_path.exists():
        # Broken install at this point shouldn't happen — discover
        # already filtered missing metadata — but be defensive.
        return None, "toolkit.yaml missing (broken install)"

    try:
        import yaml as _yaml
        with open(yaml_path, "r") as f:
            tk_data = _yaml.safe_load(f) or {}
    except Exception as e:
        return None, f"unreadable toolkit.yaml: {e}"

    raw_block = tk_data.get("config") or []
    has_setup_py = (disc.path / "setup.py").exists()
    declares_setup = bool(tk_data.get("setup_script"))

    # Tier-1 declarative validation (config: block).
    state_config: Dict[str, Any] = {}
    if raw_block:
        try:
            from ..setup import parse_config_block, load_state_config
        except Exception as e:
            return None, f"setup module unavailable: {e}"

        try:
            schema = parse_config_block(raw_block)
        except Exception as e:
            return None, f"invalid config: schema in toolkit.yaml: {e}"

        # Phase 4 (0.5.0): resolve via two-layer user→project merge.
        # Discovery of the active project is delegated to the CLI helper
        # (lazy-imported here to avoid a circular at module load).
        try:
            from ..cli import _resolve_active_project_root
            project_root, _source = _resolve_active_project_root()
        except Exception:
            project_root = None

        from ..envs.container import image_config
        resolution = load_state_config(
            disc.name, schema, project_root=project_root,
            base_layer=image_config(disc.meta),
        )
        if overrides:
            # Anything the embedder supplies is going to reach the host, so
            # it can't also be "missing" or "invalid". Drop those complaints
            # before the go/no-go check.
            supplied = set(overrides)
            resolution.missing_required = [
                n for n in resolution.missing_required if n not in supplied
            ]
            resolution.invalid = [
                (n, e) for (n, e) in resolution.invalid if n not in supplied
            ]
        if not resolution.ok:
            return None, "config incomplete — " + (resolution.skip_reason() or "unknown")
        state_config = dict(resolution.state_config)

    # Tier-2 validate(ctx) — only if the toolkit declares setup_script
    # AND has a setup.py at root. Both checks are needed because a
    # toolkit could ship one without the other (broken state we surface
    # explicitly at validate / publish time, but be defensive here).
    if declares_setup and has_setup_py:
        try:
            from ..setup import validate_setup_script_cached
        except Exception as e:
            return None, f"setup module unavailable: {e}"
        try:
            v_result = validate_setup_script_cached(disc.name)
        except Exception as e:
            return None, f"validate(ctx) failed to run: {e}"
        if not v_result.ok:
            msg = v_result.message or "validate(ctx) returned False"
            return None, f"validate(ctx) failed — {msg}"

    return state_config, None


# ── subprocess launch ───────────────────────────────────────────────────


def _read_tools_spec(toolkit_path: Path) -> List[Dict[str, Any]]:
    """Extract the ``tools:`` list from the toolkit's yaml, if present.

    Returns ``[]`` when the yaml is missing, malformed, or carries no
    ``tools:`` field — the host treats that as "fall back to implicit
    tools/__init__.py discovery", which is the legacy path. Each
    returned entry is a dict with at least ``name`` and either
    ``module`` (explicit form) or ``function`` (implicit form).
    """
    yaml_path = toolkit_path / "toolkit.yaml"
    if not yaml_path.is_file():
        return []
    try:
        import yaml as pyyaml  # PyYAML; bundled with toolbase's deps
        data = pyyaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(data, dict):
        return []
    tools = data.get("tools")
    if not isinstance(tools, list):
        return []
    out: List[Dict[str, Any]] = []
    for entry in tools:
        if not isinstance(entry, dict):
            continue
        # Pass through only the fields the host consumes.
        cleaned: Dict[str, Any] = {}
        for key in ("name", "module", "function", "description"):
            if key in entry:
                cleaned[key] = entry[key]
        if "name" in cleaned and ("module" in cleaned or "function" in cleaned):
            out.append(cleaned)
    return out


def _toolkit_is_skills_only(toolkit_path: Path) -> bool:
    """True for a "skill pack": a toolkit that declares no tools and has no
    implicit ``tools/__init__.py`` package, so it serves nothing over MCP and
    ships only ``skills/`` guides.

    Both conditions are needed because :func:`_read_tools_spec` returns ``[]``
    for an implicit-form toolkit too (it discovers tools via
    ``tools/__init__.py`` rather than the yaml). The serve orchestrator skips
    launching a skill pack — there is no host to run — but it stays fully
    discoverable, so ``tb activate`` + ``tb connect`` still surface its
    skills."""
    if _read_tools_spec(toolkit_path):
        return False
    return not (toolkit_path / "tools" / "__init__.py").exists()


def _read_bundles_and_membership(
    toolkit_path: Path,
) -> Tuple[Optional[Dict[str, Dict[str, Any]]], Dict[str, List[str]]]:
    """Extract the ``bundles:`` block and per-tool bundle membership.

    Returns ``(bundles_block, name_to_bundles)``:

    - ``bundles_block``: the parsed ``bundles:`` mapping, or
      ``None`` if the toolkit doesn't declare one (backward compat —
      no gating in that case).
    - ``name_to_bundles``: tool name → list of bundle names the tool
      belongs to (empty list = no bundle declared = always-available).
      Empty mapping if the yaml is missing or malformed (gate-evaluation
      falls back to "all served").

    Accepts both the historical singular form (``bundle: foo``) and the
    list form (``bundle: [foo, bar]``); both are normalised to a list.

    Defensive reading: any malformed shape returns the safe fallback
    (no block, empty membership), matching how ``_read_tools_spec``
    handles parse failures.
    """
    yaml_path = toolkit_path / "toolkit.yaml"
    if not yaml_path.is_file():
        return None, {}
    try:
        import yaml as pyyaml
        data = pyyaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    except Exception:
        return None, {}
    if not isinstance(data, dict):
        return None, {}

    raw_block = data.get("bundles")
    bundles_block: Optional[Dict[str, Dict[str, Any]]] = None
    if isinstance(raw_block, dict) and raw_block:
        # Keep only mapping-shaped entries; ignore malformed ones rather
        # than failing the whole serve startup. Validation at publish
        # time is the gate for shape correctness.
        cleaned_block: Dict[str, Dict[str, Any]] = {}
        for bname, bentry in raw_block.items():
            if not isinstance(bname, str):
                continue
            if isinstance(bentry, dict):
                cleaned_block[bname] = dict(bentry)
            elif bentry is None:
                # YAML ``foo:`` with no value parses as None — treat
                # as an empty bundle entry (no requires).
                cleaned_block[bname] = {}
        if cleaned_block:
            bundles_block = cleaned_block

    # Tool names in toolkit.yaml are the BaseTool subclass names
    # (PascalCase, e.g. ``InspireSearchTool``). The toolkit host
    # registers each instance under either an explicit
    # ``display_name:`` from the same yaml entry or — fallback — the
    # class name with the ``Tool`` suffix stripped (PascalCase
    # preserved). The orchestrator's per-tool filter loop iterates
    # ``spawn.client.get_tool_definitions()`` and looks each name up
    # in this dict; keying by the raw PascalCase ``Tool``-suffixed
    # name would make every lookup miss, ``tool_bundles`` would come
    # back ``[]``, and ``tool_is_served`` would silently skip both
    # the install-scope and config gates. Resolve the key the same
    # way the host does so the orchestrator and host agree.
    name_to_bundles: Dict[str, List[str]] = {}
    tools = data.get("tools") if isinstance(data, dict) else None
    if isinstance(tools, list):
        for entry in tools:
            if not isinstance(entry, dict):
                continue
            tool_name = entry.get("name")
            if not isinstance(tool_name, str):
                continue
            yaml_display = entry.get("display_name")
            if isinstance(yaml_display, str) and yaml_display:
                mcp_name = yaml_display
            else:
                mcp_name = _tool_yaml_name_to_mcp_name(tool_name)
            bundle = entry.get("bundle")
            if isinstance(bundle, str) and bundle:
                name_to_bundles[mcp_name] = [bundle]
            elif isinstance(bundle, list):
                name_to_bundles[mcp_name] = [
                    b for b in bundle if isinstance(b, str) and b
                ]
            else:
                name_to_bundles[mcp_name] = []

    return bundles_block, name_to_bundles


def _tool_yaml_name_to_mcp_name(class_name: str) -> str:
    """Convert a toolkit.yaml ``tools[].name`` value to the name the
    host-side ``MCPServer`` advertises on the wire.

    Mirrors the toolbase host's default in
    ``_toolkit_host._import_explicit_tools`` — strip a trailing
    ``Tool`` suffix from the class name and keep PascalCase. The
    lookups in ``ToolkitOrchestrator._connect_one`` iterate the
    MCP-advertised names, so ``name_to_bundles`` has to be keyed the
    same way for the install-scope and config-gating filters to fire.

    Authors can override per-tool by setting ``display_name:`` on the
    ``toolkit.yaml`` entry or by passing ``display_name=`` to
    ``@define_tool`` — both override the derived default at the host.
    For those, ``_read_bundles_and_membership`` keys ``name_to_bundles``
    by the explicit ``display_name`` rather than calling this helper.

    Delegates to ``toolbase.naming.mcp_tool_name`` so the strip-``Tool`` rule
    has exactly one definition shared with the host and external consumers.
    """
    from ..naming import mcp_tool_name
    return mcp_tool_name(class_name)


def _resolve_bundle_availability(
    disc: "ToolkitDiscovery",
    overrides: Optional[Dict[str, Any]] = None,
) -> Tuple[Any, Dict[str, List[str]]]:
    """Evaluate this toolkit's ``bundles:`` against its resolved config.

    Returns ``(BundleAvailability, name_to_bundles)``. The orchestrator
    uses ``BundleAvailability.is_bundle_available(bundle)`` per bundle
    of each tool at spawn time to decide whether to expose it; a tool
    with multiple declared bundles is served if any are available.

    Resolution sourcing: same two-layer user→project merge that the
    Phase 3C-1 declarative path uses, via
    ``envs.config.resolve_toolkit_config``. Project layer overrides
    user layer key-by-key (see ``envs/config.py``). The ``<NEEDS
    VALUE>`` sentinel counts as unset, matching the existing
    state-config gate semantics one level up.

    ``overrides`` (the embedder's ``config_overrides``) is merged last,
    for the same reason the state-config gate honors it: a bundle whose
    ``requires:`` key the embedder supplies in-process is satisfied, so
    gating it on the stored file alone would hide tools the caller just
    configured.

    On any read failure (no toolkit.yaml, malformed file, etc.),
    returns an empty availability that gates nothing — pass-through
    behavior so a broken yaml doesn't take down all toolkits.
    """
    from .bundles import (
        BundleAvailability,
        evaluate_bundles,
    )

    bundles_block, name_to_bundles = _read_bundles_and_membership(
        disc.path
    )

    # Resolve the two-layer config for this toolkit. The active project
    # root is resolved via the CLI helper (lazy import to break the
    # circular dependency; see HANDOFF.md gotcha #17).
    resolved_config: Dict[str, Any] = {}
    try:
        from ..envs.config import resolve_toolkit_config
        try:
            from ..cli import _resolve_active_project_root
            project_root, _src = _resolve_active_project_root()
        except Exception:
            project_root = None
        if project_root is not None:
            from ..envs.container import image_config
            resolved_config = resolve_toolkit_config(
                disc.name, project_root,
                base_layer=image_config(disc.meta),
            )
    except Exception:
        # Pass-through on any error — better to over-serve than block
        # startup over a config-resolution glitch.
        resolved_config = {}

    if overrides:
        resolved_config = {**resolved_config, **overrides}

    availability = evaluate_bundles(bundles_block, resolved_config)
    return availability, name_to_bundles


def _build_host_command(
    disc: ToolkitDiscovery,
    *,
    state_config: Optional[Dict[str, Any]] = None,
    container_env: Optional[Dict[str, str]] = None,
) -> List[str]:
    """Return the argv for spawning the per-toolkit host subprocess.

    ``state_config`` is the validated Phase 3C-1 config dict (flat
    ``{state_field: value}``) for the toolkit. ``None`` or empty dict
    is serialized to ``""`` for the host's empty-input fast path.
    """
    state_arg = ""
    if state_config:
        state_arg = json.dumps(state_config, ensure_ascii=False)
    tools_spec = _read_tools_spec(disc.path)
    tools_spec_arg = ""
    if tools_spec:
        tools_spec_arg = json.dumps(tools_spec, ensure_ascii=False)
    base_args = [
        # ``-P`` (Python 3.11+) drops the implicit cwd/script-dir entry from
        # this interpreter's sys.path (same effect as PYTHONSAFEPATH=1), so a
        # toolkit dir can't shadow an installed package. Unlike the env var,
        # the flag is NOT inherited by child subprocesses the toolkit spawns —
        # external tools (e.g. MadGraph's own python helpers) keep normal
        # script-dir resolution. See _build_host_env and test_host_import_isolation.
        "-P",
        "-m", "toolbase._toolkit_host",
        "--toolkit-dir", str(disc.path),
        "--name", disc.name,
        "--state-config", state_arg,
        "--tools-spec", tools_spec_arg,
    ]
    if disc.env_type == "venv":
        python_exe = disc.meta.get("python_path")
        if not python_exe:
            raise RuntimeError(
                f"venv toolkit {disc.name!r} has no python_path in metadata"
            )
        return [python_exe] + base_args
    if disc.env_type == "conda":
        env_name = disc.meta.get("env_name")
        if not env_name:
            raise RuntimeError(
                f"conda toolkit {disc.name!r} has no env_name in metadata"
            )
        # --no-capture-output so stderr (and our stdout handshake) flow through.
        return [
            "conda", "run", "--no-capture-output", "-n", env_name,
            "python",
        ] + base_args
    if disc.env_type == "container":
        # ``container_env``: variables the host must see. A wrapped container
        # gets only what its command line names, never the spawn environment.
        return _build_container_command(
            disc, base_args, state_config=state_config, extra_env=container_env)
    raise RuntimeError(f"unsupported env_type {disc.env_type!r}")


def _container_home(toolkit_name: str) -> Path:
    """A writable HOME for an OCI container run as the caller's uid.

    The caller's uid usually has no passwd entry (and so no home) in the
    image; tools that cache under ``~`` would then fail. One directory per
    toolkit, kept across sessions so those caches persist.
    """
    home = CONFIG_DIR / "container-home" / toolkit_name
    home.mkdir(parents=True, exist_ok=True)
    return home


def _build_container_command(
    disc: ToolkitDiscovery,
    base_args: List[str],
    *,
    state_config: Optional[Dict[str, Any]] = None,
    workdir: Optional[Path] = None,
    extra_env: Optional[Dict[str, str]] = None,
) -> List[str]:
    """Wrap the host argv in the recorded runtime's run/exec command.

    The toolkit host inside is the same ``python -P -m
    toolbase._toolkit_host`` a venv toolkit runs; only the launcher differs.
    """
    python = disc.meta.get("container_python") or "python3"
    from ..envs.container import is_inside
    if is_inside(disc.meta.get("runtime")):
        # Toolbase is in the image already: the same argv a venv toolkit
        # runs, with the image's interpreter (env from _build_host_env).
        return [python] + base_args
    return container_launch_command(
        disc, [python] + base_args,
        state_config=state_config, workdir=workdir,
        extra_env={
            # The toolbase package is mounted read-only; don't try to
            # write its bytecode.
            "PYTHONDONTWRITEBYTECODE": "1",
            "TOOLBASE_HOST_LOG": str(LOGS_DIR.resolve() / f"{disc.name}.log"),
            **(extra_env or {}),
        },
    )


def container_launch_command(
    disc: ToolkitDiscovery,
    inner: List[str],
    *,
    state_config: Optional[Dict[str, Any]] = None,
    workdir: Optional[Path] = None,
    tty: bool = False,
    extra_env: Optional[Dict[str, str]] = None,
) -> List[str]:
    """The runtime command that runs ``inner`` in a container toolkit's image.

    Shared by serve (the toolkit host) and ``tb exec`` / ``tb shell``, so a
    command run by hand sees exactly the mounts, ``HOME`` and environment
    the toolkit's tools do. Mounts are same-path (see
    ``envs.container.collect_binds``), so every path means the same thing
    inside and outside.
    """
    from ..envs import container as ct

    meta = disc.meta
    runtime = meta.get("runtime")
    image_ref = meta.get("image_ref")
    if not runtime or not image_ref:
        raise RuntimeError(
            f"container toolkit {disc.name!r} has no runtime/image_ref in metadata"
        )
    if ct.is_inside(runtime):
        return list(inner)
    workdir = Path(workdir or os.getcwd()).resolve()
    LOGS_DIR.mkdir(parents=True, exist_ok=True)

    home = None if ct.is_sif_runtime(runtime) else _container_home(disc.name)
    editable_src = meta.get("source_path") if meta.get("editable") else None
    # A value the image itself provides names a path inside the image; a
    # host directory at the same path must not be mounted over it.
    provided = ct.image_config(meta)
    host_values = [
        v for k, v in (state_config or {}).items()
        if k not in provided or provided[k] != v
    ]
    binds = ct.collect_binds(
        toolkit_dir=Path(disc.path).resolve(),
        toolbase_pkg_dir=_toolbase_package_dir(),
        logs_dir=LOGS_DIR.resolve(),
        workdir=workdir,
        home_dir=home,
        editable_source=Path(editable_src).resolve() if editable_src else None,
        config_values=host_values,
        extra=ct.extra_binds_from_env(),
    )
    env = {
        "PYTHONPATH": ct.TOOLBASE_MOUNT_ROOT,
        "PYTHONUNBUFFERED": "1",
        # Let a toolkit find its own environment, e.g. to wrap a batch
        # job's payload in ``apptainer exec <sif>``.
        "TOOLBASE_CONTAINER_RUNTIME": runtime,
        "TOOLBASE_CONTAINER_IMAGE": image_ref,
    }
    if home is not None:
        env["HOME"] = str(home)
    env.update(extra_env or {})
    uid, gid = ct.host_ids()
    return ct.run_argv(
        runtime, image_ref, inner,
        binds=binds, env=env, workdir=str(workdir), uid=uid, gid=gid, tty=tty,
    )


# Environment variables never stripped by ``_strip_caller_env_activation``,
# even when their value references the caller's active prefix. These compose
# search paths (rather than binding a package to a single foreign install), and
# tools/loaders rely on them; the toolkit's own launcher and PATH resolution
# manage what belongs on them.
_HOST_ENV_KEEP = frozenset({
    "PATH", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH",
    "DYLD_FALLBACK_LIBRARY_PATH", "MANPATH", "INFOPATH",
})


def _strip_caller_env_activation(env: Dict[str, str]) -> Dict[str, str]:
    """Drop variables bound to the CALLER's activated conda/virtualenv prefix.

    A toolkit runs in its OWN isolated env. But toolbase is frequently invoked
    from *inside* an activated conda/virtual environment (a harness's env, a
    developer shell), and that env's ``activate.d`` scripts export variables
    bound to the caller's prefix -- package data/config paths (``PYTHIA8DATA``,
    ``ROOTSYS``, ``GSETTINGS_SCHEMA_DIR``, ``XML_CATALOG_FILES``, ...) and build
    flags (``CFLAGS``, ``LDFLAGS``, ``CMAKE_ARGS``, ...). Inherited by the
    toolkit host and the external tools it spawns, these point the toolkit's
    OWN bundled software at the caller's install and cause instance/version
    mismatches -- e.g. a toolkit's Pythia 8.317 loading the caller env's 8.312
    xmldoc via ``PYTHIA8DATA`` and aborting on a version check.

    Any variable whose value references the caller's active prefix
    (``CONDA_PREFIX`` / ``VIRTUAL_ENV``) is removed so the toolkit's own env is
    authoritative. This is prefix-scoped, not a hardcoded name list, so it
    covers whatever a given activation injected. ``_HOST_ENV_KEEP`` (PATH-like
    search paths), toolbase's own vars, and conda bookkeeping (``CONDA_*``) are
    preserved. Mutates and returns ``env``.
    """
    prefixes = []
    for var in ("CONDA_PREFIX", "VIRTUAL_ENV"):
        val = env.get(var)
        if val:
            prefixes.append(os.path.normpath(val) + os.sep)
    if not prefixes:
        return env
    for key in list(env):
        if key in _HOST_ENV_KEEP or key.startswith(("CONDA", "TOOLBASE")):
            continue
        value = env.get(key) or ""
        if any(pfx in (os.path.normpath(value) + os.sep) or pfx in value
               for pfx in prefixes):
            del env[key]
    return env


def _toolbase_package_dir() -> Path:
    """Absolute path of the running ``toolbase`` package directory."""
    import toolbase as _tb
    _tb_file = getattr(_tb, "__file__", None)
    if _tb_file:
        return Path(_tb_file).resolve().parent
    # Namespace-package / some editable layouts leave ``__file__`` None;
    # ``__path__`` still points at the package dir.
    return Path(next(iter(_tb.__path__))).resolve()


def _staged_toolbase_path() -> Optional[Path]:
    """Return a directory whose ONLY importable entry is ``toolbase``.

    This is what the per-toolkit host gets on ``PYTHONPATH``, and the
    "only" is the entire point. ``PYTHONPATH`` entries land ahead of the
    toolkit venv's ``site-packages``, so handing over the directory that
    merely *contains* toolbase means the whole serving environment
    shadows the toolkit's own: under a normal (non-editable) install
    that directory is ``site-packages``, and ``mcp``, ``numpy``,
    ``pydantic`` and ``orchestral`` all resolve to the orchestrator's
    copies instead of the venv's. The per-toolkit venv then supplies only
    what the serving env happens to lack and never wins a conflict --
    which defeats the isolation the subprocess design exists to provide,
    and makes a toolkit's behavior depend on whichever machine serves it.

    A directory holding a single ``toolbase`` symlink gives the host what
    it needs and nothing more. That is affordable because the host's
    dependency footprint on the toolbase side is pure-Python and tiny:
    ``_toolkit_host`` imports the stdlib, ``orchestral``, and
    ``toolbase.naming`` (via ``toolbase/__init__``) -- no third-party
    package. ``orchestral`` and ``mcp`` come from the venv, where
    ``tb install`` puts them on purpose.

    Staged under ``~/.toolbase/hostpath/<hash of the package path>`` so
    two toolbase installs (an editable checkout and a released one, say)
    never collide. The symlink is revalidated on every call and replaced
    atomically, so an upgraded or moved install self-heals.

    Returns ``None`` if the staging directory can't be created (a
    filesystem without symlinks, a read-only home); the caller then falls
    back to the historical leaky-but-working behavior rather than failing
    to serve.
    """
    import hashlib

    pkg_dir = _toolbase_package_dir()
    key = hashlib.sha256(str(pkg_dir).encode("utf-8")).hexdigest()[:12]
    stage = CONFIG_DIR / "hostpath" / key
    link = stage / "toolbase"
    try:
        # Fast path: already staged and still pointing where we think.
        if link.is_symlink() and Path(os.readlink(link)) == pkg_dir:
            return stage
        stage.mkdir(parents=True, exist_ok=True)
        # Build beside the target and rename over it, so a concurrent serve
        # either sees the old link or the new one -- never a missing one.
        tmp = stage / f".toolbase.{os.getpid()}"
        if tmp.is_symlink() or tmp.exists():
            tmp.unlink()
        tmp.symlink_to(pkg_dir, target_is_directory=True)
        os.replace(tmp, link)
        return stage
    except (OSError, NotImplementedError):
        return None


def _build_host_env(toolkit_path: Path, toolkit_name: str,
                    *, venv_bin: Optional[str] = None,
                    keep_activation: bool = False) -> Dict[str, str]:
    """Compose the subprocess environment for the per-toolkit host.

    ``venv_bin`` (the toolkit's venv ``bin`` dir, for venv toolkits) is
    prepended to PATH so the toolkit's own interpreter and console scripts take
    precedence over whatever sits first on the caller's inherited PATH.

    The toolkit's interpreter doesn't have ``toolbase`` installed, only
    ``orchestral-ai`` and ``mcp``. We need ``toolbase._toolkit_host`` to
    be importable, so ``PYTHONPATH`` carries a staged directory holding
    nothing but a ``toolbase`` symlink -- see ``_staged_toolbase_path``
    for why exposing the package's real parent directory instead leaks
    the entire serving environment into the toolkit's venv.

    The caller's activated-conda/venv pollution is first stripped (see
    ``_strip_caller_env_activation``) so the toolkit's isolated env is
    authoritative for its own bundled software. ``keep_activation`` skips
    that for a toolkit served inside its own image, where the caller's
    environment *is* the toolkit's (the image sets it) and stripping it would
    remove the data paths its programs need.

    We also pass ``TOOLBASE_HOST_LOG`` so the host can redirect its
    stderr into ``~/.toolbase/logs/<toolkit>.log``. Pre-0.4.1 the
    orchestrator captured the host's stderr via ``Popen(stderr=PIPE)``
    and pumped it to that file; with Orchestral 1.4's MCPClient owning
    the subprocess lifecycle, the orchestrator can no longer intercept
    stderr, so the host writes directly. Same destination, simpler
    plumbing.
    """
    env = os.environ.copy()
    if not keep_activation:
        env = _strip_caller_env_activation(env)
    staged = _staged_toolbase_path()
    # Fall back to the package's real parent when staging is unavailable.
    # That re-leaks the serving env, but a leaky serve beats no serve.
    pkg_parent = str(staged if staged is not None
                     else _toolbase_package_dir().parent)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        pkg_parent + (os.pathsep + existing if existing else "")
    )
    env["PYTHONUNBUFFERED"] = "1"
    # The host is launched as ``python -m toolbase._toolkit_host`` with cwd
    # at the toolkit dir, and ``-m`` prepends cwd to sys.path. A toolkit that
    # ships a top-level dir named like an installed package (the scaffold's
    # ``mcp/`` is the canonical trap) would then shadow that package -- e.g.
    # ``import mcp`` resolves to the toolkit's ``mcp/`` instead of the MCP SDK.
    # That cwd/script-dir entry is suppressed via the ``-P`` interpreter flag
    # in the host argv (see _build_host_argv), NOT a PYTHONSAFEPATH env var:
    # the flag isolates only the host interpreter, whereas the env var is
    # inherited by every child subprocess a toolkit spawns and breaks external
    # tools that rely on the implicit script-dir sys.path (e.g. MadGraph's
    # bin/internal/ufomodel/write_param_card.py doing ``from parameters ...``).
    env["TOOLBASE_HOST_LOG"] = str(LOGS_DIR / f"{toolkit_name}.log")
    if venv_bin:
        # Put the toolkit venv's bin first on PATH. External tools the toolkit
        # spawns (e.g. MadGraph via ``#!/usr/bin/env python3``) then resolve to
        # the venv interpreter -- which carries the toolkit's declared deps --
        # rather than whatever python happens to sit first on the caller's PATH
        # (a homebrew/system python that lacks those deps is a common trap).
        existing_path = env.get("PATH", "")
        env["PATH"] = venv_bin + (
            os.pathsep + existing_path if existing_path else "")
    return env


def _prepare_per_toolkit_log(toolkit_name: str, pid_hint: str = "") -> None:
    """Pre-create or rotate the per-toolkit log before host startup.

    The host opens this same path (passed via ``TOOLBASE_HOST_LOG``)
    and appends to it. Running this first ensures rotation happens
    BEFORE the host writes its first line, and that we add a session
    separator the user can grep for in long log files.
    """
    log_path = LOGS_DIR / f"{toolkit_name}.log"
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    _prune_per_toolkit_log_if_oversized(log_path)
    try:
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(
                f"\n--- session {time.strftime('%Y-%m-%d %H:%M:%S')}"
                f"{' ' + pid_hint if pid_hint else ''} ---\n"
            )
    except OSError:
        # Logging is best-effort; never block startup over it.
        pass


PER_TOOLKIT_LOG_MAX_BYTES = 5 * 1024 * 1024   # 5 MB
PER_TOOLKIT_LOG_TAIL_BYTES = 2 * 1024 * 1024  # keep ~last 2 MB on prune


def _prune_per_toolkit_log_if_oversized(log_path: Path) -> None:
    """Tail-prune a per-toolkit stderr log if it grew past the size cap.

    Mirrors the serve.log strategy: read the last ~tail bytes, drop any
    partial leading line, rewrite the file. Cheaper than a true rolling
    rotation and good enough for stderr-noise capture.
    """
    try:
        if not log_path.exists():
            return
        size = log_path.stat().st_size
        if size <= PER_TOOLKIT_LOG_MAX_BYTES:
            return
        import os as _os
        with open(log_path, "rb") as f:
            f.seek(-PER_TOOLKIT_LOG_TAIL_BYTES, _os.SEEK_END)
            tail = f.read()
        nl = tail.find(b"\n")
        if nl != -1:
            tail = tail[nl + 1:]
        with open(log_path, "wb") as f:
            f.write(b"# --- log pruned to last ~2 MB ---\n")
            f.write(tail)
    except Exception:
        # Pruning is best-effort; never block startup over it.
        pass


# NOTE 2026-05-07: ``_wait_for_port_ready`` and ``_start_stderr_pump`` were
# retired with the HTTP-loopback machinery. The stdio MCP path has no port
# (the wire is the subprocess's own stdin/stdout pipe), and the host
# writes directly to its per-toolkit log file via ``TOOLBASE_HOST_LOG``
# rather than relying on the orchestrator to pump its stderr.


def _served_version(disc: Optional[ToolkitDiscovery]) -> Optional[str]:
    """The toolkit version this serve is running, for the trace. An editable
    slot reports its checkout's ``toolkit.yaml`` version as ``<v>+editable``
    (``<v>+editable-<label>`` for a labelled one)."""
    if disc is None:
        return None
    v = (disc.meta or {}).get("version")
    if v and not is_editable(v):
        return str(v)
    declared = None
    try:
        import yaml
        with open(disc.path / "toolkit.yaml", "r", encoding="utf-8") as f:
            declared = (yaml.safe_load(f) or {}).get("version")
    except Exception:
        declared = None
    if is_editable(v):
        # ``1.4.0+editable``, or ``1.4.0+editable-<label>`` for a labelled slot.
        return f"{declared}+{v}" if declared else str(v)
    return str(declared) if declared else None


# ── orchestrator ────────────────────────────────────────────────────────


class Orchestrator:
    """Holds discovered toolkits, running subprocesses, MCP clients."""

    def __init__(
        self,
        *,
        console: Optional[Console] = None,
        toolkits_dir: Optional[Path] = None,
        loadout: Optional[Any] = None,  # serve.loadouts.ResolvedLoadout
        call_timeout_s: float = DEFAULT_CALL_TIMEOUT_S,
        config_overrides: Optional[Dict[str, Any]] = None,
        bare: bool = False,
        trace: Optional[Any] = None,  # toolbase.trace.Trace
    ):
        self.console = console or Console(stderr=True)
        # Stderr console because stdin/stdout are owned by MCP stdio in the
        # serve flow — anything we print to stdout would corrupt the
        # protocol stream.
        #
        # ``toolkits_dir`` is None in production — the 0.5.0 cache layout
        # discovers via ``walk_cache()``. Some tests still pass an explicit
        # legacy path; that path takes the back-compat walker.
        self.toolkits_dir = toolkits_dir
        self.logger = get_logger(serve_log=True)
        self._runtimes: Dict[str, ToolkitRuntime] = {}
        self._proxy_tools: List[Any] = []
        self._shutdown_initiated = False
        # The active loadout (``serve.loadouts.ResolvedLoadout``) decides
        # which toolkits and which tools per toolkit to expose. None means
        # "serve every discovered toolkit, uncurated" — used by lower-level
        # callers (e.g. crash-recovery tests). The CLI always resolves a
        # loadout and passes it, so the "no active loadout" requirement is
        # enforced at the CLI boundary, not here.
        self._loadout = loadout
        self._call_timeout_s = call_timeout_s
        # Per-serve state-config overrides, merged over every toolkit's
        # resolved config before host spawn. The embedding harness uses
        # this to scope file-aware tools to its own working directory
        # (e.g. a benchmark runner pointing ``base_directory`` at the
        # trial sandbox); keys a toolkit doesn't declare as StateFields
        # are ignored by the host's injection.
        self._config_overrides = dict(config_overrides or {})
        # Bare mode: advertise un-namespaced <tool> names instead of the
        # default <toolkit>__<tool>. Opt-in (CLI --bare / serve.yaml
        # default.bare) because it re-introduces cross-toolkit name clashes,
        # which the default namespacing avoids.
        self._bare = bool(bare)
        # Per-toolkit {toolkit, advertised, served, hidden} summaries, filled
        # during start(). Lets an in-process embedder see how many tools were
        # dropped (and flag it) without scraping serve.log.
        self._tool_report: List[Dict[str, Any]] = []
        # Provenance trace (``toolbase.trace.Trace``), off when None. Every
        # call through this orchestrator is recorded for ``trace.agent``.
        self.trace = trace
        self._trace_bases: Dict[str, Optional[str]] = {}
        self._trace_versions: Dict[str, Optional[str]] = {}
        self._trace_errors = 0
        self._trace_registered_agent = False

    @property
    def tool_report(self) -> List[Dict[str, Any]]:
        """Per-toolkit serve summary from the last ``start()``: one
        ``{toolkit, advertised, served, hidden}`` dict each. ``hidden > 0``
        means tools were dropped by the loadout / bundle selection / config
        gating."""
        return list(self._tool_report)

    def _selection_for(self, name: str):
        """Return the ``ToolkitSelection`` for a toolkit under the active
        loadout, or ``None`` when no loadout is active (serve-all mode)."""
        if self._loadout is None:
            return None
        return self._loadout.toolkits.get(name)

    # ── startup ─────────────────────────────────────────────────────────

    def start(self) -> List[Any]:
        """Discover, spawn, connect, build proxy tools. Returns the list.

        Raises ``RuntimeError`` only if no toolkit is ready to serve at all
        (so the user gets a clear "nothing to do" instead of a silent stdio
        server with zero tools).
        """
        self.logger.log_event("serve_started", message="orchestrator booting")
        self._tool_report = []  # reset so a re-start() doesn't accumulate

        # The loadout this orchestrator was given carries its own version
        # choices; they pick the slots, wherever the process was started.
        loadout_pins = (
            dict(getattr(self._loadout, "versions", None) or {})
            if self._loadout is not None else {}
        )
        discoveries = discover_toolkits(self.toolkits_dir, pins=loadout_pins)
        if not discoveries:
            self.console.print(
                "[yellow]No toolkits installed.[/yellow] "
                "Install one with: [cyan]toolbase install <name>[/cyan]"
            )
            raise RuntimeError("no toolkits installed")

        # Filter discoveries to the active loadout: only toolkits named in
        # the loadout are served, minus the absolute serve.yaml blocklist.
        # When no loadout is active (serve-all mode) every discovered
        # toolkit is served.
        if self._loadout is not None:
            served = set(self._loadout.toolkits.keys())
            disabled_tk = set(self._loadout.disabled_toolkits)
            for d in discoveries:
                if d.skip_reason is not None:
                    continue
                if d.name in disabled_tk:
                    d.skip_reason = "disabled in serve.yaml"
                elif d.name not in served:
                    d.skip_reason = (
                        f"not in active loadout '{self._loadout.name}'"
                    )
            for w in self._loadout.warnings:
                self.console.print(f"  [yellow]warning:[/yellow] {w}")

        # Skip launching skill packs (toolkits with no tools). They have no
        # host to serve; their skills surface via `tb connect`. Marked here
        # (not in discover_toolkits) so they stay discoverable/activatable.
        for d in discoveries:
            if d.skip_reason is None and _toolkit_is_skills_only(d.path):
                d.skip_reason = "skills-only toolkit (no tools to serve)"

        self._print_startup_banner_pre(discoveries)

        ready = [d for d in discoveries if d.skip_reason is None]
        for d in ready:
            self._launch_one(d)

        # Print second half of the banner (final status + tool count).
        self._print_startup_banner_post()
        if self._bare:
            # Bare mode: a name shared by two toolkits can't be served bare
            # without one shadowing the other, so those tools fall back to
            # their qualified <toolkit>__<tool> form (never dropped).
            self._disambiguate_bare_collisions()
        else:
            # Default (namespaced): overlaps are harmless; just flag them.
            self._warn_name_collisions()

        if not self._runtimes:
            SKILLS_ONLY = "skills-only toolkit (no tools to serve)"
            not_in_loadout = (
                f"not in active loadout '{self._loadout.name}'"
                if self._loadout is not None else None
            )
            skillpacks = sorted(
                d.name for d in discoveries if d.skip_reason == SKILLS_ONLY
            )
            # Toolkits the loadout actually selected (i.e. not dropped for
            # being out of the active loadout). If every one of those is a
            # skill pack, there is genuinely nothing to serve — not a
            # misconfiguration — so say that instead of the generic error.
            selected = [d for d in discoveries if d.skip_reason != not_in_loadout]
            if skillpacks and selected and all(
                d.skip_reason == SKILLS_ONLY for d in selected
            ):
                raise RuntimeError(
                    "only skill packs are active ("
                    + ", ".join(skillpacks)
                    + "); they ship skills, not tools, so there is nothing to "
                    "serve over MCP. Their skills surface via `tb connect "
                    "<harness>`. Activate a toolkit that has tools to run "
                    "`tb serve`."
                )
            raise RuntimeError("no toolkits could be started")

        return self._proxy_tools

    def _disambiguate_bare_collisions(self) -> None:
        """In bare mode two toolkits exposing the same tool name would yield
        two identically-named wire tools the agent can't tell apart. Rather
        than pick a winner and drop the rest (which would make a real tool
        uncallable), fall the *colliding* tools back to their qualified
        ``<toolkit>__<tool>`` form so both stay callable — bare naming is
        applied only where it's unambiguous. Non-colliding tools keep their
        bare name. One warning per collided name. Never blocks serving."""
        from collections import defaultdict

        groups: Dict[str, List[Any]] = defaultdict(list)
        for p in self._proxy_tools:
            groups[p._stk_namespaced_name].append(p)

        for bare_name, group in groups.items():
            if len(group) < 2:
                continue
            toolkits = sorted(getattr(p, "_stk_toolkit", "?") for p in group)
            # Re-point each colliding proxy at its qualified name. The proxy's
            # get_name()/get_tool_spec() read _stk_namespaced_name, so this is
            # all it takes to change the advertised name.
            for p in group:
                tk = getattr(p, "_stk_toolkit", "?")
                p._stk_namespaced_name = f"{tk}__{p._stk_upstream_name}"
            qualified = ", ".join(f"{tk}__{bare_name}" for tk in toolkits)
            self.console.print(
                f"  [yellow]⚠[/yellow] bare mode: tool [bold]{bare_name}[/bold] "
                f"is provided by {toolkits} — served qualified ({qualified}) so "
                "both stay callable. Set a toolkit.yaml display_name to give one "
                "a distinct bare name."
            )
            self.logger.log_event(
                "bare_collision_qualified", tool=bare_name,
                toolkits=",".join(toolkits), level="warn",
            )

    def _warn_name_collisions(self) -> None:
        """One warning per bare tool name exposed by more than one served
        toolkit. Harmless under the default ``<toolkit>__<tool>`` form (the
        prefix keeps them distinct on the wire), but surfaced because it's a
        real clash if tools are ever served un-namespaced and is usually a sign
        of overlapping toolkits. Deterministic order (toolkits sorted) so the
        message is stable across restarts."""
        from ..naming import find_name_collisions

        tools_by_toolkit = {
            name: rt.upstream_tool_names for name, rt in self._runtimes.items()
        }
        for tool_name, toolkits in find_name_collisions(tools_by_toolkit).items():
            wire = " / ".join(f"{tk}__{tool_name}" for tk in toolkits)
            self.console.print(
                f"  [yellow]⚠[/yellow] tool [bold]{tool_name}[/bold] is provided "
                f"by {len(toolkits)} active toolkits {toolkits} — served "
                f"distinctly as {wire} (a clash only if served un-namespaced)"
            )
            self.logger.log_event(
                "tool_name_collision", tool=tool_name,
                toolkits=",".join(toolkits), level="warn",
            )

    def _print_startup_banner_pre(self, discoveries: List[ToolkitDiscovery]) -> None:
        self.console.print("\n[bold]Checking installed toolkits...[/bold]")
        for d in discoveries:
            if d.skip_reason is None:
                # We don't yet know tool count for ready ones — fill in
                # after launch. Show "loading" placeholder.
                env = d.env_type
                self.console.print(
                    f"  [dim]…[/dim] [cyan]{d.name:<18}[/cyan] loading ({env})"
                )
            else:
                self.console.print(
                    f"  [yellow]⊘[/yellow] [dim]{d.name:<18}[/dim] "
                    f"[dim]skipped — {d.skip_reason}[/dim]"
                )
                self.logger.log_event(
                    "toolkit_skipped",
                    toolkit=d.name,
                    message=d.skip_reason,
                )
        self.console.print()  # blank line

    def _print_startup_banner_post(self) -> None:
        """After launches complete, print the final per-toolkit verdict."""
        # We don't try to overwrite the "loading" lines (terminal-dependent
        # cursor games we don't want); we just print the final status.
        self.console.print("[bold]Toolkit launch results:[/bold]")
        for name, rt in self._runtimes.items():
            tcount = len(rt.upstream_tool_names)
            self.console.print(
                f"  [green]✓[/green] [cyan]{name:<18}[/cyan] "
                f"ready ({tcount} tool{'s' if tcount != 1 else ''})"
            )
        # Tools that failed to launch were already logged inline by _launch_one.
        total_tools = sum(
            len(rt.upstream_tool_names) for rt in self._runtimes.values()
        )
        self.console.print(
            f"\nStarting MCP server with [bold]{len(self._runtimes)}[/bold] "
            f"toolkit{'s' if len(self._runtimes) != 1 else ''} "
            f"([bold]{total_tools}[/bold] tool{'s' if total_tools != 1 else ''})..."
        )

    # ── per-toolkit launch ──────────────────────────────────────────────

    @dataclass
    class _SpawnResult:
        """Internal: artifacts of a successful spawn → connect sequence.

        Pre-0.4.1 this carried a Popen handle, stderr pump thread, and
        port. With Orchestral 1.4's stdio MCPClient, all of that lives
        inside the client itself — we just hold the client + the tool
        list it surfaced via MCP's ``tools/list``.
        """
        upstream_tools: List[str]
        client: Any  # orchestral.mcp.MCPClient (stdio transport)

    def _spawn_and_connect(
        self,
        disc: ToolkitDiscovery,
        *,
        state_config: Optional[Dict[str, Any]] = None,
    ) -> Tuple[Optional["Orchestrator._SpawnResult"], Optional[str]]:
        """Construct an MCPClient over stdio and connect.

        The MCPClient owns the host subprocess: ``connect()`` spawns it
        with the given ``server_command``, runs the MCP handshake,
        caches the tool list, and holds the session open until
        ``disconnect()``.

        Returns ``(SpawnResult, None)`` on success or ``(None, error)``
        on failure. On failure, the (possibly-spawned) subprocess is
        torn down via ``client.disconnect()``.

        ``state_config`` is forwarded to the host via ``--state-config``
        JSON so ``_inject_state_into_tools`` can populate
        ``@define_tool(state=[...])`` fields before any tool call lands.
        """
        # Pre-create the per-toolkit log so the host's
        # TOOLBASE_HOST_LOG redirect lands in a real file with a
        # session-separator header.
        _prepare_per_toolkit_log(disc.name)

        cmd = _build_host_command(
            disc, state_config=state_config,
            container_env={"TOOLBASE_TRACE_HOST": "1"} if self.trace is not None else None,
        )
        venv_bin = None
        if disc.env_type == "venv":
            python_exe = disc.meta.get("python_path")
            if python_exe:
                venv_bin = os.path.dirname(python_exe)
        from ..envs.container import is_inside
        env = _build_host_env(
            disc.path, disc.name, venv_bin=venv_bin,
            keep_activation=(disc.env_type == "container"
                             and is_inside(disc.meta.get("runtime"))),
        )
        if self.trace is not None:
            env["TOOLBASE_TRACE_HOST"] = "1"
            self._trace_bases[disc.name] = (state_config or {}).get("base_directory")

        try:
            from orchestral.mcp import MCPClient
            client = MCPClient(
                server_command=cmd,
                env=env,
                timeout=self._call_timeout_s,
            )
        except Exception as e:
            return None, f"could not construct MCPClient: {e}"

        try:
            client.connect()
        except Exception as e:
            # connect() raises if the host died before MCP init or if
            # the handshake failed. We try to disconnect anyway in case
            # the persistent loop did spawn a subprocess that needs
            # reaping.
            try:
                client.disconnect()
            except Exception:
                pass
            return None, f"mcp connect failed: {e}"

        # MCPClient caches the tool list during connect via tools/list.
        try:
            tool_defs = client.get_tool_definitions()
            upstream_tools = [d["name"] for d in tool_defs]
        except Exception as e:
            try:
                client.disconnect()
            except Exception:
                pass
            return None, f"could not list tools after connect: {e}"

        self.logger.log_event(
            "subprocess_spawned",
            toolkit=disc.name,
            message=f"interpreter={disc.env_type}",
        )

        return Orchestrator._SpawnResult(
            upstream_tools=upstream_tools,
            client=client,
        ), None

    def _launch_one(self, disc: ToolkitDiscovery) -> None:
        """Spawn host, read handshake, connect MCPClient, build proxies.

        On any failure: log clearly, skip this toolkit, keep going with
        the rest. Initial-launch failures do NOT consume the per-toolkit
        restart budget — see the comment on ``RESTART_BUDGET``.

        Phase 3C-1: before spawning, resolve the toolkit's stored
        config against its declared schema. Missing required fields or
        invalid values short-circuit to a skip with a clear pointer to
        ``toolbase config edit <toolkit>``.
        """
        # Resolve declarative state-config first. A missing-required-
        # field condition means we never spawn.
        state_config, config_err = _resolve_state_config(
            disc, self._config_overrides,
        )
        if config_err is not None:
            self.console.print(
                f"  [red]✗[/red] [dim]{disc.name:<18}[/dim] "
                f"[red]{config_err}[/red]"
            )
            self.console.print(
                f"     [dim]Edit:[/dim] "
                f"~/.toolbase/config/{disc.name}.yaml"
            )
            self.console.print(
                f"     [dim]Or:[/dim] "
                f"toolbase config edit {disc.name}"
            )
            self.logger.log_event(
                "toolkit_skipped", toolkit=disc.name,
                message=config_err, level="warn",
            )
            return

        if self._config_overrides:
            state_config = {**(state_config or {}), **self._config_overrides}
        spawn, err = self._spawn_and_connect(disc, state_config=state_config)
        if err is not None:
            self.console.print(
                f"  [red]✗[/red] [dim]{disc.name:<18}[/dim] [red]{err}[/red]"
            )
            self.logger.log_event(
                "toolkit_skipped", toolkit=disc.name,
                message=err, level="error",
            )
            return
        assert spawn is not None  # for type checkers

        # Touch ``.last_used`` so ``tb list`` shows the slot was activated.
        # Best-effort — touch_last_used never raises.
        try:
            from ..envs import touch_last_used as _touch_last_used
            _touch_last_used(disc.path)
        except Exception:
            pass

        self.logger.log_event(
            "mcp_client_connected", toolkit=disc.name,
            tool_count=len(spawn.upstream_tools),
        )

        # Build proxies from the canonical MCP listing (richer schema info
        # than the bare tool name list in the handshake).
        from .proxy_tool import make_proxy_tool
        from .bundles import format_skip_log_line

        # The active loadout's per-toolkit selection (bundles / enabled /
        # disabled). None when no loadout is active (serve-all mode).
        sel = self._selection_for(disc.name)

        # Global absolute blocklist of qualified tool names (serve.yaml
        # default.disabled.tools), restricted to this toolkit.
        global_disabled: set = set()
        if self._loadout is not None:
            prefix = f"{disc.name}__"
            for q in self._loadout.disabled_tools:
                if q.startswith(prefix):
                    global_disabled.add(q.split("__", 1)[1])

        # 0.5.1: evaluate bundles against the resolved two-layer
        # config. Tools whose ``bundle:`` field names an unavailable
        # bundle are dropped from the served set. One stderr line per
        # dropped bundle, fired once at startup (NOT per call).
        # Editable-shadow warning (set at discovery): the developer's
        # source checkout exists but a numbered slot is what serves.
        note = (disc.meta or {}).get("shadow_note")
        if note:
            self.console.print(f"  [yellow]⚠[/yellow] [dim]{disc.name}: {note}[/dim]")
            self.logger.log_event(
                "editable_shadowed", toolkit=disc.name,
                message=note, level="warn",
            )

        availability, name_to_bundles = _resolve_bundle_availability(
            disc, self._config_overrides,
        )
        if availability.dropped_bundles:
            for bname, missing in availability.dropped_bundles.items():
                line = format_skip_log_line(disc.name, bname, missing)
                # stderr console for visibility + serve.log for grepping.
                self.console.print(f"  [yellow]⊘[/yellow] [dim]{line}[/dim]")
                self.logger.log_event(
                    "bundle_skipped",
                    toolkit=disc.name,
                    bundle=bname,
                    reason="missing_config",
                    missing_keys=",".join(missing),
                    level="warn",
                )

        # Subset-install gating: read which bundles were installed in
        # the cache slot. None means "the whole toolkit" (legacy and
        # full installs both); a set means "this subset only — tools
        # outside it can't be served because their pip deps aren't in
        # the venv."
        from ..envs.cache import installed_bundles as _installed_bundles
        installed_list = _installed_bundles(disc.path)
        installed_set = set(installed_list) if installed_list is not None else None

        # Forwarder is bound to the toolkit *name*, not the client. The
        # forwarder looks up the live MCPClient on every call so a restart
        # that swaps the client is picked up transparently.
        from .loadouts import tool_is_served

        exposed_tools: List[str] = []
        forward = self._make_forwarder(disc.name)
        skipped_install = 0
        n_advertised = 0
        for defn in spawn.client.get_tool_definitions():
            n_advertised += 1
            upstream_name = defn["name"]
            tool_bundles = name_to_bundles.get(upstream_name, [])
            if not tool_is_served(
                upstream_name, tool_bundles, sel, availability,
                global_disabled, installed_bundles=installed_set,
            ):
                # Count tools dropped specifically because of
                # subset-install gating, for a single startup log line.
                if (
                    installed_set is not None
                    and tool_bundles
                    and not any(b in installed_set for b in tool_bundles)
                ):
                    skipped_install += 1
                continue
            # Default: qualified <toolkit>__<tool>. Bare mode: the un-prefixed
            # <tool> (upstream_name is already the resolved display name).
            wire_name = upstream_name if self._bare else f"{disc.name}__{upstream_name}"
            proxy = make_proxy_tool(
                upstream_name=upstream_name,
                namespaced_name=wire_name,
                description=defn.get("description") or "",
                input_schema=defn.get("inputSchema") or {
                    "type": "object", "properties": {}, "required": []
                },
                forward=forward,
            )
            proxy._stk_toolkit = disc.name  # for bare-mode collision resolution
            self._proxy_tools.append(proxy)
            exposed_tools.append(upstream_name)

        # One info-level line per toolkit if subset-install skipped any
        # tools. Helps the user understand "where did my tools go?" when
        # they installed a narrow bundle subset.
        if skipped_install > 0:
            installed_repr = ",".join(sorted(installed_set or set())) or "(base only)"
            self.console.print(
                f"  [dim]{disc.name}: {skipped_install} tool"
                f"{'s' if skipped_install != 1 else ''} skipped — "
                f"installed bundles: {installed_repr}[/dim]"
            )
            self.logger.log_event(
                "tools_skipped_subset_install",
                toolkit=disc.name,
                skipped_count=skipped_install,
                installed_bundles=installed_repr,
            )

        # Catch-all visibility: whenever fewer tools are served than the
        # toolkit advertised, say so — regardless of reason (active loadout,
        # bundle selection, config gating, subset install, disabled list). The
        # subset-install line above only covers one reason and only fires when
        # `tool_bundles` is non-empty, so tools that match no served bundle
        # would otherwise vanish with no signal at any log level. This is the
        # line that turns "why did I only get 1 of 54 tools?" from a mystery
        # into a log entry. Recorded per toolkit so an in-process embedder
        # (e.g. a benchmark runner) can read it back from `self._tool_report`.
        n_served = len(exposed_tools)
        n_hidden = n_advertised - n_served
        report = {
            "toolkit": disc.name,
            "advertised": n_advertised,
            "served": n_served,
            "hidden": n_hidden,
        }
        self._tool_report.append(report)
        if n_advertised > 0 and n_served == 0:
            # Nothing survived the filters — an actual "you'll get no tools"
            # misconfiguration, worth a real warning.
            self.console.print(
                f"  [yellow]⚠[/yellow] {disc.name}: advertised {n_advertised} "
                "tools but serving 0 — all filtered out by the active loadout / "
                "bundle selection / config gating"
            )
            self.logger.log_event(
                "tools_all_hidden", toolkit=disc.name, advertised=n_advertised,
                level="warn",
            )
        elif n_hidden > 0:
            # A loadout serving a subset of a toolkit's tools is normal; report
            # the count as info (no alarm) so "where did the rest go?" is
            # answerable without implying something broke.
            self.console.print(
                f"  [dim]{disc.name}: serving {n_served} of {n_advertised} "
                f"tools ({n_hidden} not in the active loadout's bundles)[/dim]"
            )
            self.logger.log_event(
                "tools_hidden", toolkit=disc.name, served=n_served,
                advertised=n_advertised, hidden=n_hidden,
            )

        self._runtimes[disc.name] = ToolkitRuntime(
            name=disc.name,
            path=disc.path,
            upstream_tool_names=exposed_tools,
            mcp_client=spawn.client,
            state=ToolkitState.READY,
            discovery=disc,
        )
        self.logger.log_event(
            "toolkit_loaded", toolkit=disc.name,
            tool_count=len(exposed_tools),
        )

    # ── restart machinery (subprocess crash recovery) ──────────────────

    # See SERVE_ARCHITECTURE.md §3.3 / §3.7 and RESTART_BUDGET above.

    @staticmethod
    def _is_crash_exception(exc: BaseException) -> bool:
        """Decide whether an exception from ``client.call_tool`` indicates
        the subprocess died (vs. the tool itself raising).

        Crash signals: connection-class errors and Orchestral's
        ``MCPSubprocessDiedError`` (the canonical signal under stdio
        transport — the persistent-session loop sets ``_subprocess_died``
        and the next call_tool raises this exception). Tool exceptions
        (RuntimeError, ValueError, etc. raised inside the tool body)
        are *not* crashes — Orchestral catches those upstream and turns
        them into ``isError=True`` MCP results that come back through
        the wire normally; we only see them when something more
        fundamental is wrong.

        Pre-0.4.1 the load-bearing check was ``proc.poll() is not
        None``; with MCPClient owning the subprocess that lever isn't
        ours to pull, but ``MCPSubprocessDiedError`` covers the same
        class of failure with strictly less ambiguity.
        """
        # MCPSubprocessDiedError is the explicit "host process died"
        # signal under Orchestral 1.4 stdio. Match by class name so
        # this module doesn't have to import orchestral.mcp eagerly
        # (it's a heavy import via mcp SDK).
        cls_name = type(exc).__name__
        if cls_name == "MCPSubprocessDiedError":
            return True
        # ConnectionError covers most stdlib-level cases (connection
        # refused, reset, etc.).
        if isinstance(exc, ConnectionError):
            return True
        if cls_name in (
            "ConnectError",         # httpx: TCP connect failed (HTTP transport, kept for safety)
            "RemoteProtocolError",  # httpx: server closed connection mid-stream
            "ReadError",            # httpx: socket read failed
            "BrokenPipeError",      # stdio pipe closed mid-write
        ):
            return True
        # ExceptionGroup / TaskGroup wrapped errors (anyio): unwrap one level.
        inner = getattr(exc, "exceptions", None)
        if inner:
            return any(Orchestrator._is_crash_exception(e) for e in inner)
        return False

    def _classify_call_failure(
        self, rt: ToolkitRuntime, exc: BaseException
    ) -> bool:
        """Return True iff the failure represents a subprocess crash.

        Combines the exception-shape heuristic with the MCPClient's
        ``_subprocess_died`` flag (set by the persistent-session loop
        when the connection drops). Even an unfamiliar exception type
        is a crash if the underlying subprocess is gone.
        """
        if self._is_crash_exception(exc):
            return True
        try:
            return bool(getattr(rt.mcp_client, "_subprocess_died", False))
        except Exception:
            return False

    def _schedule_restart(self, rt: ToolkitRuntime) -> None:
        """If no restart is in flight, start one on a background thread.

        The lock guarantees exactly one restart attempt is queued per
        crash event, even when parallel tool calls all detect the same
        crashed subprocess.
        """
        with rt.restart_lock:
            if rt.state == ToolkitState.STARTING:
                # A restart is already running; nothing to do.
                return
            if rt.state == ToolkitState.FAILED:
                # Permanently failed; no further restart attempts.
                return
            if rt.restart_attempts >= RESTART_BUDGET:
                rt.state = ToolkitState.FAILED
                self.logger.log_event(
                    "toolkit_permanently_failed", toolkit=rt.name,
                    message=rt.last_error or "restart budget exhausted",
                    level="error",
                    attempts=rt.restart_attempts,
                    final_error=rt.last_error or "",
                )
                return
            attempt = rt.restart_attempts + 1
            backoff = RESTART_BACKOFF_S[
                min(attempt - 1, len(RESTART_BACKOFF_S) - 1)
            ]
            rt.state = ToolkitState.STARTING
            self.logger.log_event(
                "restart_scheduled", toolkit=rt.name,
                attempt=attempt, backoff_s=backoff,
            )
            t = threading.Thread(
                target=self._attempt_restart,
                args=(rt, attempt, backoff),
                name=f"restart-{rt.name}-{attempt}",
                daemon=True,
            )
            t.start()

    def _attempt_restart(
        self, rt: ToolkitRuntime, attempt: int, backoff_s: float
    ) -> None:
        """Wait ``backoff_s``, then try to spawn-and-connect again.

        Runs on a daemon thread. On success, swaps in the new subprocess
        and client and returns to READY. On failure, increments the
        attempt counter; if budget remains, schedules the next attempt;
        otherwise marks the toolkit FAILED.
        """
        if self._shutdown_initiated:
            return
        time.sleep(backoff_s)
        if self._shutdown_initiated:
            return

        self.logger.log_event(
            "restart_attempt", toolkit=rt.name, attempt=attempt,
        )

        if rt.discovery is None:
            # Defensive: shouldn't happen for a runtime we built.
            rt.state = ToolkitState.FAILED
            rt.last_error = "missing discovery record"
            self.logger.log_event(
                "toolkit_permanently_failed", toolkit=rt.name,
                message="missing discovery record", level="error",
                attempts=attempt, final_error="missing discovery record",
            )
            return

        # Best-effort cleanup of the prior MCPClient. Each MCPClient
        # owns a daemon thread running its own asyncio loop; abandoning
        # them across many restarts would leak threads and event-loop
        # state. Disconnect failures are non-fatal (the client may
        # already be in a broken state from the connection drop).
        try:
            rt.mcp_client.disconnect()
        except Exception:
            pass

        # MCPClient.disconnect() above tears down the subprocess via the
        # MCP SDK's stdio_client context manager, so we don't need a
        # separate Popen.kill() pass here. Pre-0.4.1 the orchestrator
        # held the Popen handle directly and had to reap it manually.

        # Re-resolve state-config on restart in case the user edited the
        # config file between sessions (the file is canonical; we always
        # read fresh). Same shape as initial launch: a config error here
        # marks the toolkit failed for this restart attempt.
        state_config, config_err = _resolve_state_config(
            rt.discovery, self._config_overrides,
        )
        if config_err is not None:
            rt.restart_attempts = attempt
            rt.last_error = config_err
            self.logger.log_event(
                "restart_failed", toolkit=rt.name,
                attempt=attempt, message=config_err, level="warn",
            )
            rt.state = ToolkitState.FAILED
            self.logger.log_event(
                "toolkit_permanently_failed", toolkit=rt.name,
                message=config_err, level="error",
                attempts=attempt, final_error=config_err,
            )
            return

        if self._config_overrides:
            state_config = {**(state_config or {}), **self._config_overrides}
        spawn, err = self._spawn_and_connect(
            rt.discovery, state_config=state_config,
        )
        if err is not None:
            rt.restart_attempts = attempt
            rt.last_error = err
            self.logger.log_event(
                "restart_failed", toolkit=rt.name,
                attempt=attempt, message=err, level="warn",
            )
            if attempt >= RESTART_BUDGET:
                rt.state = ToolkitState.FAILED
                self.logger.log_event(
                    "toolkit_permanently_failed", toolkit=rt.name,
                    message=err, level="error",
                    attempts=attempt, final_error=err,
                )
                # Note: we deliberately do NOT send an MCP
                # `tools/list_changed` notification here. Orchestral's
                # MCPServer exposes no public surface for arbitrary
                # notifications; logging is the best we can do today.
                # See HANDOFF.md "upstream-blocked" entry.
            else:
                # State stays STARTING via _schedule_restart's transition;
                # reset to CRASHED so the next call's _schedule_restart
                # treats it as a fresh schedule (not a reentry). Then
                # schedule the next attempt with the longer backoff.
                rt.state = ToolkitState.CRASHED
                self._schedule_restart(rt)
            return

        # Success. Swap in the new client; keep the same ToolkitRuntime
        # object so the proxy's forwarder (which looks up by name) sees
        # the new client on its next call.
        assert spawn is not None
        rt.mcp_client = spawn.client
        rt.state = ToolkitState.READY
        rt.restart_attempts = attempt
        rt.last_error = ""
        # Per SERVE_ARCHITECTURE.md §3.3: "at most 3 restarts per toolkit
        # per orchestrator session." We count *attempts* (success or
        # failure), not failures. A toolkit that crashes 3 separate times
        # in one session is suspect — silently restarting forever masks
        # the bug. The 4th crash transitions to FAILED via _schedule_restart.
        self.logger.log_event(
            "restart_succeeded", toolkit=rt.name,
            attempt=attempt,
            tool_count=len(spawn.upstream_tools),
        )

    def _make_forwarder(self, toolkit_name: str):
        """Return a closure that the proxy uses to invoke an upstream tool.

        Bound to the toolkit *name*, not its MCPClient. The forwarder
        resolves the live runtime on each call so a restart that swaps
        in a fresh client is picked up transparently. Crash detection
        and restart scheduling happen here.
        """
        logger = self.logger

        def forward(upstream_name: str, kwargs: Dict[str, Any]) -> str:
            if self.trace is not None:
                result = self._traced_call(toolkit_name, upstream_name, kwargs, _forward)
            else:
                result = _forward(upstream_name, kwargs, None)
            # For a caller that asked (serve.outcome.capture_outcome): whether
            # that was a result or the account of a failure.
            _outcome.finished(result)
            return result

        def _forward(upstream_name: str, kwargs: Dict[str, Any], tc) -> str:
            # ``tc`` is the trace capture (None when tracing is off).
            rt = self._runtimes.get(toolkit_name)
            if rt is None:
                # Should not happen — runtime is created before any proxy
                # tool that references it. Defensive.
                _outcome.failed(f"{toolkit_name} runtime not registered")
                return (
                    f"Tool unavailable: {toolkit_name} runtime not registered."
                )

            # If the toolkit is in a non-ready state, return guidance
            # without attempting the call. This covers two cases:
            #   - CRASHED: a prior call detected a dead subprocess; a
            #     restart is in flight or will be scheduled by this call.
            #   - FAILED: budget exhausted; no point trying.
            if rt.state == ToolkitState.FAILED:
                _outcome.failed(f"{toolkit_name} is marked failed for this serve session")
                return (
                    f"Tool unavailable: subprocess crashed "
                    f"{rt.restart_attempts} times. Marked failed for this "
                    f"serve session. Run toolbase logs for details."
                )
            if rt.state in (ToolkitState.CRASHED, ToolkitState.STARTING):
                # Make sure a restart is queued (idempotent thanks to lock).
                self._schedule_restart(rt)
                _outcome.failed(f"{toolkit_name} is restarting")
                return (
                    f"Tool unavailable: restart in progress "
                    f"(attempt {rt.restart_attempts + 1} of {RESTART_BUDGET}). "
                    f"Retry shortly."
                )

            tid = logger.log_tool_start(toolkit_name, upstream_name, kwargs)
            t0 = time.monotonic()
            try:
                if tc is None:
                    result = rt.mcp_client.call_tool(upstream_name, kwargs)
                else:
                    result = tc.call(rt, upstream_name, kwargs)
                    if tc.is_error:
                        _outcome.failed(result)
                duration = time.monotonic() - t0
                logger.log_tool_complete(tid, duration=duration, success=True)
                return result
            except Exception as e:
                duration = time.monotonic() - t0
                # Some exceptions (httpx ReadTimeout, anyio cancellations,
                # etc.) stringify to empty. Fall back to the class name so
                # the user gets *something* useful rather than a bare colon.
                detail = str(e) or type(e).__name__
                logger.log_tool_complete(
                    tid, duration=duration, success=False, error=detail,
                )
                if tc is not None:
                    tc.error = detail
                _outcome.failed(detail)

                if self._classify_call_failure(rt, e):
                    # Subprocess died. Transition to CRASHED, schedule
                    # restart, return guidance.
                    rt.state = ToolkitState.CRASHED
                    rt.last_error = detail
                    self.logger.log_event(
                        "subprocess_crashed", toolkit=toolkit_name,
                        message=detail, level="warn",
                        state_before="ready",
                    )
                    self._schedule_restart(rt)
                    next_attempt = min(
                        rt.restart_attempts + 1, RESTART_BUDGET
                    )
                    return (
                        f"Tool unavailable: subprocess crashed. Automatic "
                        f"restart scheduled (attempt {next_attempt} of "
                        f"{RESTART_BUDGET}). Retry in a few seconds."
                    )

                # Tool error (or transient non-crash failure). Surface
                # the failure to the upstream MCP client (Claude Code)
                # as an error string. Don't touch toolkit state.
                return f"{upstream_name} failed after {duration:.1f}s: {detail}"

        return forward

    # ── provenance trace ────────────────────────────────────────────────

    def _traced_call(self, toolkit_name: str, upstream_name: str,
                     kwargs: Dict[str, Any], inner) -> str:
        """Run ``inner`` with a trace capture, write the record, append the
        call id to the result. Any trace failure is logged and swallowed:
        the call's own result always goes back."""
        try:
            from ..trace.capture import CallCapture
            rt = self._runtimes.get(toolkit_name)
            tc = CallCapture(
                self.trace, toolkit=toolkit_name, tool=upstream_name,
                version=self._trace_version(toolkit_name, rt),
                base=self._trace_bases.get(toolkit_name),
            )
        except Exception as e:
            self._trace_error(f"could not start capture: {e}")
            return inner(upstream_name, kwargs, None)
        result = inner(upstream_name, kwargs, tc)
        try:
            tc.finish(kwargs, result)
        except Exception as e:
            self._trace_error(f"could not write call record: {e}")
            return result
        line = f"[toolbase call {tc.id}]"
        if not isinstance(result, str):
            return result
        if not result:
            return line
        return result + ("" if result.endswith("\n") else "\n") + line

    def _trace_version(self, toolkit_name: str, rt) -> Optional[str]:
        if toolkit_name not in self._trace_versions:
            self._trace_versions[toolkit_name] = (
                _served_version(rt.discovery) if rt is not None else None)
        return self._trace_versions[toolkit_name]

    def _trace_error(self, message: str) -> None:
        self._trace_errors += 1
        if self._trace_errors <= 10:
            try:
                self.logger.log_event("trace_error", message=message, level="warn")
            except Exception:
                pass

    def _register_serve_agent(self, client_info: Optional[Dict[str, Any]]) -> None:
        """Plain ``toolbase serve``: register the session's one agent, named
        from the MCP client's ``initialize`` info."""
        if self.trace is None or self._trace_registered_agent:
            return
        name = (client_info or {}).get("name")
        version = (client_info or {}).get("version")
        label = " ".join(x for x in (name, version) if x) or "toolbase serve"
        try:
            self.trace.register_agent(label=label, harness=name)
            self._trace_registered_agent = True
        except Exception as e:
            self._trace_error(f"could not register agent: {e}")

    # ── serve loop ──────────────────────────────────────────────────────

    def run_mcp_stdio(self) -> None:
        """Run the upstream MCP stdio server. Blocks until shutdown."""
        from orchestral.mcp import MCPServer
        if self.trace is not None:
            from ..trace.mcp_hooks import serve_server_class
            MCPServer = serve_server_class(MCPServer, self._register_serve_agent)
        server = MCPServer(
            tools=self._proxy_tools,
            name="toolbase",
            use_display_names=False,  # we already namespaced with __
        )
        try:
            server.run()
        except KeyboardInterrupt:
            pass

    # ── shutdown ────────────────────────────────────────────────────────

    def shutdown(self) -> None:
        """Disconnect MCP clients, terminate child subprocesses cleanly."""
        if self._shutdown_initiated:
            return
        self._shutdown_initiated = True
        self.logger.log_event("serve_shutting_down")
        if self._trace_registered_agent:
            try:
                self.trace.end_agent()
            except Exception as e:
                self._trace_error(f"could not end agent: {e}")

        for name, rt in list(self._runtimes.items()):
            # MCPClient.disconnect() tears down both the persistent
            # session and the underlying subprocess (via the MCP SDK's
            # stdio_client context manager); pre-0.4.1 we had to
            # SIGTERM Popen ourselves.
            try:
                rt.mcp_client.disconnect()
                self.logger.log_event(
                    "mcp_client_disconnected", toolkit=name,
                )
            except Exception:
                pass

    def _kill_DEPRECATED(self, proc, name: Optional[str] = None) -> None:
        """Graceful → SIGTERM → SIGKILL.

        Pre-0.4.1 the orchestrator owned the Popen handle directly and
        had to reap it itself. With ``MCPClient.disconnect()`` handling
        teardown, this method is unused. Kept temporarily so any leaked
        external caller (mocked in old tests, etc.) still imports
        cleanly until Day 4 sweeps the test suite.
        """
        if proc.poll() is not None:
            return
        try:
            proc.terminate()
            try:
                proc.wait(timeout=SHUTDOWN_GRACEFUL_S)
                return
            except subprocess.TimeoutExpired:
                pass
            proc.kill()
            proc.wait(timeout=2.0)
        except Exception as e:
            if name:
                self.logger.log_event(
                    "subprocess_crashed", toolkit=name,
                    message=f"shutdown error: {e}", level="warn",
                )

    # ── context manager ────────────────────────────────────────────────

    def __enter__(self) -> "Orchestrator":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.shutdown()


# ── module-level entrypoint used by CLI ─────────────────────────────────


def serve(
    *,
    no_tui: bool = True,
    loadout: Optional[Any] = None,
    call_timeout_s: float = DEFAULT_CALL_TIMEOUT_S,
    bare: bool = False,
    trace: Optional[Any] = None,
) -> int:
    """Top-level entry point for ``toolbase serve``.

    For now ``no_tui=False`` is rejected (TUI not implemented yet).

    ``loadout`` is the resolved active loadout (``serve.loadouts.
    ResolvedLoadout``) that decides which toolkits and tools to serve.
    The CLI resolves it before calling here; None means "serve every
    discovered toolkit, uncurated" (lower-level / test path).

    ``call_timeout_s`` is the upper bound on each upstream tool call as
    enforced by Orchestral's MCPClient. Default 60 s.

    ``bare`` advertises un-namespaced ``<tool>`` names instead of the default
    qualified ``<toolkit>__<tool>``. A name shared by two toolkits can't be
    served bare unambiguously, so those tools fall back to their qualified
    form (both stay callable) with a warning; bare naming applies to the rest.

    ``trace`` (a ``toolbase.trace.Trace``) records every call; the session's
    agent is registered from the MCP client's info at the first call.
    """
    if not no_tui:
        raise NotImplementedError("TUI mode not yet implemented; use --no-tui")

    # Console must write to stderr so it doesn't corrupt the MCP stdio
    # stream we're handing to Claude Code.
    console = Console(stderr=True)
    orch = Orchestrator(
        console=console, loadout=loadout, call_timeout_s=call_timeout_s,
        bare=bare, trace=trace,
    )
    if trace is not None:
        console.print(f"[dim]Tracing tool calls to {trace.dir}[/dim]")

    try:
        orch.start()
    except RuntimeError as e:
        console.print(f"[red]Cannot start serve: {e}[/red]")
        return 1
    except Exception as e:
        console.print(f"[red]Startup failed: {e}[/red]")
        import traceback
        console.print(f"[dim]{traceback.format_exc()}[/dim]")
        orch.shutdown()
        return 2

    # Install signal handlers so a Ctrl-C tears subprocesses down cleanly.
    def _sigterm(*_):
        orch.shutdown()
        sys.exit(0)
    signal.signal(signal.SIGTERM, _sigterm)
    signal.signal(signal.SIGINT, _sigterm)

    # If stdin is a TTY, a human ran `toolbase serve` directly. The next
    # thing to happen would be silence forever (this process waits on stdin
    # for MCP JSON-RPC), which looks identical to a hang and is misleading:
    # Claude Code does NOT connect to a running serve, it spawns its own
    # subprocess. So make the framing honest.
    if sys.stdin.isatty():
        console.print(
            "\n[dim]This is a standalone serve process. It will idle until "
            "an MCP client writes JSON-RPC to its stdin.[/dim]"
        )
        console.print(
            "[dim]Note: Claude Code spawns its own `toolbase serve` "
            "subprocess; it does not connect to this one.[/dim]"
        )
        console.print(
            "[dim]To watch tool calls Claude Code makes, run "
            "`toolbase logs` in another terminal. Press Ctrl-C to stop.[/dim]"
        )

    try:
        orch.run_mcp_stdio()
        return 0
    finally:
        orch.shutdown()
