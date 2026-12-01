"""
Container environments: a toolkit whose environment is an OCI image.

A toolkit offers an image in its manifest::

    environment:
      container:
        image: ghcr.io/owner/mytoolkit-env:1.0.0
        python: python3        # interpreter inside the image (default)
      type: container          # optional: install in the image by default

Without ``type: container`` the image is an option: the toolkit installs
into a venv as before, and into the image with ``tb install --container``
(or ``--image``). With it, the image is how the toolkit installs.

The image is the toolkit's *environment* -- its Python with the toolkit's
dependencies, ``orchestral-ai`` and ``mcp``, plus any external software. The
toolkit's *code* still lives in the cache slot, exactly as for a venv
toolkit, and is mounted read-only into the container at serve. Toolbase never
installs anything into an image.

Runtime-agnostic by design. The same image runs under:

- ``docker`` / ``podman`` (OCI runtimes, images live in the runtime's store);
- ``apptainer`` / ``singularity`` (HPC; the image is converted once to a
  ``.sif`` file kept in the cache slot).

Which runtime a machine uses is chosen by ``TOOLBASE_CONTAINER_RUNTIME``, or
else the first found on PATH in ``RUNTIME_SEARCH_ORDER``, and is recorded in
the install metadata because what was pulled is runtime-specific.

``TOOLBASE_CONTAINER_RUNTIME=inside`` says toolbase is itself running inside
the toolkit's image (an image that carries toolbase and a harness as well as
the toolkit's environment). Nothing is pulled, mounted or wrapped: the image's
interpreter runs the toolkit host directly, and the image's config file is
read in place. It is never chosen automatically.

The serve wire is unchanged: the orchestrator's ``MCPClient`` spawns the
runtime's ``run``/``exec`` command, which wraps the same
``python -P -m toolbase._toolkit_host ...`` argv a venv toolkit runs, and
talks MCP over that process's stdio. Every host path is mounted at the *same
absolute path* inside the container, so paths a tool returns or receives mean
the same thing on both sides.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

ENV_TYPE = "container"

OCI_RUNTIMES = ("podman", "docker")
SIF_RUNTIMES = ("apptainer", "singularity")
RUNTIME_SEARCH_ORDER = OCI_RUNTIMES + SIF_RUNTIMES
# Not a program: toolbase is already inside the image. Only by request.
INSIDE_RUNTIME = "inside"
# An image built to run this way can name itself here (a reference or digest)
# so installs made inside it record which image they ran in.
IMAGE_ENV_VAR = "TOOLBASE_CONTAINER_IMAGE"
RUNTIME_ENV_VAR = "TOOLBASE_CONTAINER_RUNTIME"
EXTRA_BINDS_ENV_VAR = "TOOLBASE_CONTAINER_BINDS"

# Where the toolbase package is mounted inside the container. The host-side
# staged directory is a *symlink* to the package, which would dangle inside a
# container, so the real package directory is mounted here instead.
TOOLBASE_MOUNT_ROOT = "/opt/toolbase"

SIF_FILENAME = "env.sif"

# Minimum interpreter inside the image: the host argv uses ``-P`` (3.11+), and
# the toolbase package the host imports requires 3.12.
MIN_PYTHON = (3, 12)

# A file an image may ship to configure its toolkit: a flat YAML mapping of
# the toolkit's ``config:`` keys to values valid *inside* the image, e.g.
# ``tool_path: /opt/sometool``. It becomes the lowest config layer, below the
# user and project layers, so anything a user sets still wins.
IMAGE_CONFIG_PATH = "/etc/toolbase/config.yaml"

# Runs inside the image at install. It needs nothing beyond the interpreter
# and the two packages a toolkit host needs; the config file is returned as
# text and parsed on the host, so images need no YAML library.
_PROBE = (
    "import json, os, sys, orchestral, mcp; "
    f"p = {IMAGE_CONFIG_PATH!r}; "
    "t = open(p).read() if os.path.isfile(p) else None; "
    "print(json.dumps({'python': '%d.%d.%d' % sys.version_info[:3], "
    "'config': t}))"
)


class ContainerError(RuntimeError):
    """A container environment cannot be set up or run."""


@dataclass(frozen=True)
class ContainerSpec:
    """The ``environment:`` block of a container toolkit."""
    image: str
    python: str = "python3"


@dataclass(frozen=True)
class ProbeResult:
    """What install learns by running the image once."""
    python_version: str
    config: Dict[str, Any]


@dataclass(frozen=True)
class Bind:
    """A host path mounted into the container."""
    source: str
    target: str
    read_only: bool = False


def offers_container(env_config: Any) -> bool:
    """The manifest's ``environment:`` names an image to run in."""
    return isinstance(env_config, Mapping) and env_config.get("container") is not None


def requires_container(env_config: Any) -> bool:
    """The manifest makes the image how the toolkit installs."""
    return isinstance(env_config, Mapping) and env_config.get("type") == ENV_TYPE


def parse_spec(env_config: Any) -> ContainerSpec:
    """Validate the ``environment.container`` block of a manifest."""
    block = env_config.get("container") if isinstance(env_config, Mapping) else None
    if block is None:
        raise ContainerError(
            "environment.container is required to run in a container "
            "(environment: {container: {image: <ref>}})"
        )
    if not isinstance(block, Mapping):
        raise ContainerError("environment.container must be a mapping")
    image = block.get("image")
    if not isinstance(image, str) or not image.strip():
        raise ContainerError(
            "environment.container.image is required "
            "(e.g. ghcr.io/owner/mytoolkit-env:1.0.0)"
        )
    python = block.get("python", "python3")
    if not isinstance(python, str) or not python.strip():
        raise ContainerError(
            "environment.container.python must be a non-empty string"
        )
    return ContainerSpec(image=image.strip(), python=python.strip())


# ── Runtime selection ────────────────────────────────────────────────────


def select_runtime(
    preferred: Optional[str] = None,
    *,
    which: Callable[[str], Optional[str]] = shutil.which,
    environ: Optional[Mapping[str, str]] = None,
) -> str:
    """Return the container runtime to use on this machine.

    ``preferred`` (or ``$TOOLBASE_CONTAINER_RUNTIME``) must be available if
    given; otherwise the first runtime on PATH in ``RUNTIME_SEARCH_ORDER``.
    """
    environ = os.environ if environ is None else environ
    wanted = preferred or environ.get(RUNTIME_ENV_VAR) or None
    if wanted == INSIDE_RUNTIME:
        return INSIDE_RUNTIME
    if wanted:
        if wanted not in RUNTIME_SEARCH_ORDER:
            raise ContainerError(
                f"unknown container runtime {wanted!r}; expected one of "
                f"{', '.join(RUNTIME_SEARCH_ORDER)}, or {INSIDE_RUNTIME!r} "
                "when toolbase runs inside the image"
            )
        if not which(wanted):
            raise ContainerError(
                f"container runtime {wanted!r} is not on PATH"
            )
        return wanted
    for name in RUNTIME_SEARCH_ORDER:
        if which(name):
            return name
    raise ContainerError(
        "this toolkit runs in a container, but no container runtime was "
        f"found on PATH (looked for {', '.join(RUNTIME_SEARCH_ORDER)}). "
        "Install one, or set "
        f"{RUNTIME_ENV_VAR} to the runtime's command name."
    )


def is_sif_runtime(runtime: str) -> bool:
    return runtime in SIF_RUNTIMES


def is_inside(runtime: Optional[str]) -> bool:
    """Toolbase runs inside the image: commands run directly, unwrapped."""
    return runtime == INSIDE_RUNTIME


# ── Install: pull, pin, probe ────────────────────────────────────────────

Runner = Callable[..., subprocess.CompletedProcess]


def _run(runner: Runner, argv: Sequence[str], what: str) -> str:
    try:
        proc = runner(list(argv), capture_output=True, text=True)
    except FileNotFoundError as e:
        raise ContainerError(f"{what}: {e}") from e
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise ContainerError(f"{what} failed ({proc.returncode}): {detail[-800:]}")
    return proc.stdout or ""


def _sif_source(image: str) -> str:
    """The URI Apptainer pulls from: an explicit scheme is kept, a bare OCI
    reference is read from a registry with ``docker://``."""
    return image if "://" in image else f"docker://{image}"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return "sha256:" + h.hexdigest()


def pull(
    runtime: str,
    spec: ContainerSpec,
    slot: Path,
    *,
    runner: Runner = subprocess.run,
) -> Dict[str, Any]:
    """Fetch the image and return install metadata pinning what was fetched.

    The returned ``image_ref`` is what serve runs: for OCI runtimes the
    repository digest (``repo@sha256:...``) when the registry provides one,
    so a moved tag never changes an installed toolkit; for SIF runtimes the
    ``.sif`` path inside the slot.
    """
    meta: Dict[str, Any] = {"runtime": runtime, "image": spec.image,
                            "container_python": spec.python}
    if is_inside(runtime):
        # Already in the image: record what it says it is, fetch nothing.
        here = (os.environ.get(IMAGE_ENV_VAR) or "").strip() or spec.image
        meta["image_ref"] = here
        meta["image_digest"] = here.split("@", 1)[1] if "@" in here else None
        return meta
    if is_sif_runtime(runtime):
        sif = slot / SIF_FILENAME
        _run(runner, [runtime, "pull", "--force", str(sif), _sif_source(spec.image)],
             f"{runtime} pull {spec.image}")
        meta["sif_path"] = str(sif)
        meta["image_ref"] = str(sif)
        meta["image_digest"] = _sha256_file(sif) if sif.exists() else None
        return meta

    _run(runner, [runtime, "pull", spec.image], f"{runtime} pull {spec.image}")
    digests = _run(
        runner,
        [runtime, "image", "inspect", "--format", "{{join .RepoDigests \"\\n\"}}", spec.image],
        f"{runtime} image inspect {spec.image}",
    ).split()
    image_id = _run(
        runner,
        [runtime, "image", "inspect", "--format", "{{.Id}}", spec.image],
        f"{runtime} image inspect {spec.image}",
    ).strip()
    repo = _repository(spec.image)
    pinned = next((d for d in digests if d.split("@", 1)[0] == repo), None)
    pinned = pinned or (digests[0] if digests else None)
    meta["image_id"] = image_id or None
    meta["image_digest"] = pinned.split("@", 1)[1] if pinned and "@" in pinned else image_id or None
    # A locally built image has no repository digest; run it by ID.
    meta["image_ref"] = pinned or image_id or spec.image
    return meta


def _repository(image: str) -> str:
    """``repo[:tag][@digest]`` → ``repo`` (a registry port is not a tag)."""
    ref = image.split("@", 1)[0]
    last = ref.rsplit("/", 1)[-1]
    if ":" in last:
        ref = ref[: len(ref) - len(last)] + last.split(":", 1)[0]
    return ref


def probe(
    runtime: str,
    image_ref: str,
    python: str,
    *,
    runner: Runner = subprocess.run,
) -> ProbeResult:
    """Check the image can host a toolkit; read its Python version and the
    config it provides at ``IMAGE_CONFIG_PATH``."""
    if is_inside(runtime):
        argv = [python, "-c", _PROBE]
    elif is_sif_runtime(runtime):
        argv = [runtime, "exec", "--cleanenv", image_ref, python, "-c", _PROBE]
    else:
        argv = [runtime, "run", "--rm", image_ref, python, "-c", _PROBE]
    try:
        out = _run(runner, argv, "probing the image")
    except ContainerError as e:
        raise ContainerError(
            f"{e}\nThe image must provide `{python}` with orchestral-ai and "
            "mcp installed (toolbase does not install into images)."
        ) from e
    lines = out.strip().splitlines()
    try:
        report = json.loads(lines[-1])
        version = report["python"]
        parts = tuple(int(p) for p in version.split(".")[:2])
    except (IndexError, KeyError, TypeError, ValueError):
        raise ContainerError(f"could not read the image probe output: {out!r}")
    if parts < MIN_PYTHON:
        raise ContainerError(
            f"the image's {python} is {version}; container toolkits need "
            f"Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+"
        )
    return ProbeResult(
        python_version=version,
        config=parse_image_config(report.get("config")),
    )


def parse_image_config(text: Optional[str]) -> Dict[str, Any]:
    """Parse the text of an image's ``IMAGE_CONFIG_PATH``.

    The file is a flat mapping of config keys to scalar values (the same
    shape as a toolkit's config layer files). Absent or empty means the
    image provides no config.
    """
    if not text or not text.strip():
        return {}
    import yaml

    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ContainerError(f"{IMAGE_CONFIG_PATH} in the image is not valid YAML: {e}")
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ContainerError(f"{IMAGE_CONFIG_PATH} in the image must be a mapping")
    config: Dict[str, Any] = {}
    for key, value in data.items():
        if not isinstance(key, str):
            raise ContainerError(f"{IMAGE_CONFIG_PATH}: key {key!r} is not a string")
        if not (value is None or isinstance(value, (str, int, float, bool))):
            raise ContainerError(
                f"{IMAGE_CONFIG_PATH}: {key} must be a scalar, "
                f"got {type(value).__name__}"
            )
        if value is not None:
            config[key] = value
    return config


def image_config(meta: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """The config an installed container slot's image provides ({} for any
    other slot). ``meta`` is the slot's install metadata."""
    if not meta or meta.get("environment", meta.get("install_method")) != ENV_TYPE:
        return {}
    provided = meta.get("image_config")
    return dict(provided) if isinstance(provided, Mapping) else {}


def image_config_for_slot(slot_dir: Path) -> Dict[str, Any]:
    """``image_config`` read from a slot directory's install metadata."""
    from .cache import read_install_meta

    try:
        meta = read_install_meta(Path(slot_dir))
    except Exception:
        return {}
    return image_config(meta)


# ── Serve: readiness and the run argv ────────────────────────────────────


def readiness_problem(
    meta: Mapping[str, Any],
    *,
    which: Callable[[str], Optional[str]] = shutil.which,
) -> Optional[str]:
    """Why a container slot can't be served, or None.

    Cheap by design (called for every toolkit at serve startup and by
    ``tb status``): the runtime must be on PATH and, for SIF runtimes, the
    ``.sif`` file must exist. An OCI image removed from the runtime's store
    surfaces at spawn with the runtime's own message.
    """
    runtime = meta.get("runtime")
    if not runtime:
        return "container install has no recorded runtime"
    if is_inside(runtime):
        python = meta.get("container_python") or "python3"
        if not which(python):
            return (f"installed inside its image, but {python!r} is not on "
                    "PATH here (this install only serves inside that image)")
        return None
    if not which(runtime):
        return f"container runtime {runtime!r} is not on PATH"
    if is_sif_runtime(runtime):
        sif = meta.get("sif_path")
        if not sif or not Path(sif).exists():
            return f"container image {sif or '(none)'} is missing"
    elif not meta.get("image_ref"):
        return "container install has no recorded image"
    return None


def collect_binds(
    *,
    toolkit_dir: Path,
    toolbase_pkg_dir: Path,
    logs_dir: Path,
    workdir: Path,
    home_dir: Optional[Path] = None,
    editable_source: Optional[Path] = None,
    config_values: Iterable[Any] = (),
    extra: Iterable[str] = (),
) -> List[Bind]:
    """Mounts for one toolkit host. Same-path everywhere except toolbase.

    Path-typed config values (any absolute string that exists on the host)
    are mounted read-write so a user-pinned output directory or their own
    install of some external program is visible inside. Values that exist
    only inside the image (``/opt/sometool``) don't exist on the host and
    are left alone.

    ``extra`` entries are ``src[:dst][:ro]`` strings (from
    ``$TOOLBASE_CONTAINER_BINDS``), for HPC scratch or project filesystems.
    """
    binds: List[Bind] = []

    def add(src: Path, *, ro: bool, target: Optional[str] = None) -> None:
        s = str(src)
        if any(b.source == s for b in binds):
            return
        binds.append(Bind(source=s, target=target or s, read_only=ro))

    add(workdir, ro=False)
    add(logs_dir, ro=False)
    if home_dir is not None:
        add(home_dir, ro=False)
    add(toolkit_dir, ro=True)
    if editable_source is not None:
        add(editable_source, ro=True)
    add(toolbase_pkg_dir, ro=True, target=f"{TOOLBASE_MOUNT_ROOT}/toolbase")
    for value in config_values:
        if isinstance(value, str) and os.path.isabs(value):
            p = Path(value).expanduser()
            if p.exists() and not _covered(p, binds):
                add(p, ro=False)
    for spec in extra:
        bind = parse_bind(spec)
        if bind and not any(b.source == bind.source for b in binds):
            binds.append(bind)
    return binds


def _covered(path: Path, binds: Sequence[Bind]) -> bool:
    """Already visible through a writable same-path bind of a parent."""
    for b in binds:
        if b.read_only or b.source != b.target:
            continue
        try:
            path.relative_to(b.source)
            return True
        except ValueError:
            continue
    return False


def parse_bind(spec: str) -> Optional[Bind]:
    spec = spec.strip()
    if not spec:
        return None
    parts = spec.split(":")
    ro = False
    if parts[-1] in ("ro", "rw"):
        ro = parts.pop() == "ro"
    src = parts[0]
    dst = parts[1] if len(parts) > 1 and parts[1] else src
    return Bind(source=src, target=dst, read_only=ro)


def extra_binds_from_env(environ: Optional[Mapping[str, str]] = None) -> List[str]:
    environ = os.environ if environ is None else environ
    raw = environ.get(EXTRA_BINDS_ENV_VAR, "")
    return [s for s in raw.split(",") if s.strip()]


def run_argv(
    runtime: str,
    image_ref: str,
    inner: Sequence[str],
    *,
    binds: Sequence[Bind],
    env: Mapping[str, str],
    workdir: str,
    uid: Optional[int] = None,
    gid: Optional[int] = None,
    tty: bool = False,
) -> List[str]:
    """The runtime command that runs ``inner`` inside the image.

    stdin stays attached (``-i``): it is the MCP wire. ``tty`` allocates a
    terminal for interactive use (never for serve, where a terminal would
    corrupt the byte stream; Apptainer passes the caller's through
    unasked). ``--init`` reaps the
    processes a toolkit starts (external programs may spawn many) when the
    session ends.
    Only ``env`` reaches the container -- the host environment does not.

    Inside the image there is nothing to wrap: ``inner`` is returned as is,
    and the caller's environment (the image's own) applies.
    """
    if is_inside(runtime):
        return list(inner)
    if is_sif_runtime(runtime):
        argv = [runtime, "exec", "--cleanenv", "--pwd", workdir]
        if binds:
            argv += ["--bind", ",".join(_bind_str(b) for b in binds)]
        for k, v in env.items():
            argv += ["--env", f"{k}={v}"]
        return argv + [image_ref] + list(inner)

    argv = [runtime, "run", "-i", "--rm", "--init"]
    if tty:
        argv.append("-t")
    if runtime == "podman":
        # Rootless podman: map the caller to the same uid inside, so files
        # written to mounts are owned by them.
        argv.append("--userns=keep-id")
    elif uid is not None:
        argv += ["--user", f"{uid}:{gid if gid is not None else uid}"]
    argv += ["-w", workdir]
    for b in binds:
        argv += ["-v", _bind_str(b)]
    for k, v in env.items():
        argv += ["-e", f"{k}={v}"]
    return argv + [image_ref] + list(inner)


def _bind_str(b: Bind) -> str:
    return f"{b.source}:{b.target}" + (":ro" if b.read_only else "")


def host_ids() -> Tuple[Optional[int], Optional[int]]:
    getuid = getattr(os, "getuid", None)
    getgid = getattr(os, "getgid", None)
    return (getuid() if getuid else None, getgid() if getgid else None)
