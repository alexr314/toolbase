"""Container environments: manifest, runtime choice, install, serve argv.

Unit tests run with a stub runner/which. The integration tests at the bottom
install and serve a real toolkit through ``fake_container_runtime.py``, a
``docker`` stand-in that runs the "container" as a local process -- so the
whole path (install metadata → discovery → runtime argv → toolkit host →
MCP handshake → tool call) is exercised without a container runtime.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from toolbase.envs import container as ct


# ── manifest ─────────────────────────────────────────────────────────────


def test_parse_spec_defaults_python():
    spec = ct.parse_spec({"container": {"image": "ghcr.io/o/env:1"}})
    assert spec == ct.ContainerSpec(image="ghcr.io/o/env:1", python="python3")


@pytest.mark.parametrize("block", [
    {"type": "container"},
    {"container": "ghcr.io/o/env:1"},
    {"container": {"image": ""}},
    {"container": {"image": "x", "python": ""}},
])
def test_parse_spec_rejects_incomplete(block):
    with pytest.raises(ct.ContainerError):
        ct.parse_spec(block)


def test_offers_and_requires_container():
    offered = {"python": "3.12", "container": {"image": "x:1"}}
    assert ct.offers_container(offered) and not ct.requires_container(offered)
    required = {**offered, "type": "container"}
    assert ct.offers_container(required) and ct.requires_container(required)
    assert not ct.offers_container({"python": "3.12"})


def _manifest(**extra):
    base = {"name": "demo", "version": "0.1.0", "description": "d",
            "author": "a", "category": "other"}
    base.update(extra)
    return base


def test_manifest_validation_accepts_container_and_legacy():
    from toolbase.validation import ToolkitMetadata
    ToolkitMetadata(**_manifest(environment={
        "type": "container", "container": {"image": "img:1"}}))
    ToolkitMetadata(**_manifest(environment={
        "python": "3.12", "container": {"image": "img:1"}}))
    ToolkitMetadata(**_manifest(environment={"python": "3.12"}))
    ToolkitMetadata(**_manifest())


@pytest.mark.parametrize("env", [
    {"type": "docker", "container": {"image": "x"}},
    {"type": "container"},
    {"container": {"python": "python3"}},
    "container",
])
def test_manifest_validation_rejects_bad_environment(env):
    from pydantic import ValidationError
    from toolbase.validation import ToolkitMetadata
    with pytest.raises(ValidationError):
        ToolkitMetadata(**_manifest(environment=env))


def test_detect_environment_type_container_is_explicit_only(tmp_path):
    import click
    from toolbase.cli import detect_environment_type
    offered = {"environment": {"container": {"image": "x"}}}
    assert detect_environment_type(tmp_path, offered)[0] == "venv"
    assert detect_environment_type(tmp_path, offered, container=True)[0] == "container"
    required = {"environment": {"type": "container", "container": {"image": "x"}}}
    assert detect_environment_type(tmp_path, required)[0] == "container"
    with pytest.raises(click.UsageError, match="does not offer a container"):
        detect_environment_type(tmp_path, {"name": "plain"}, container=True)
    # A Dockerfile alone keeps its legacy (refused) docker mode.
    (tmp_path / "Dockerfile").write_text("FROM scratch\n")
    assert detect_environment_type(tmp_path, {})[0] == "docker"


# ── runtime selection ────────────────────────────────────────────────────


def _which(*present):
    return lambda name: f"/usr/bin/{name}" if name in present else None


def test_select_runtime_search_order():
    assert ct.select_runtime(which=_which("docker", "apptainer"), environ={}) == "docker"
    assert ct.select_runtime(which=_which("podman", "docker"), environ={}) == "podman"
    assert ct.select_runtime(which=_which("apptainer"), environ={}) == "apptainer"


def test_select_runtime_env_override_and_errors():
    env = {ct.RUNTIME_ENV_VAR: "apptainer"}
    assert ct.select_runtime(which=_which("docker", "apptainer"), environ=env) == "apptainer"
    with pytest.raises(ct.ContainerError, match="not on PATH"):
        ct.select_runtime(which=_which("docker"), environ=env)
    with pytest.raises(ct.ContainerError, match="unknown container runtime"):
        ct.select_runtime("lxc", which=_which("docker"), environ={})
    with pytest.raises(ct.ContainerError, match="no container runtime"):
        ct.select_runtime(which=_which(), environ={})


# ── pull / probe ─────────────────────────────────────────────────────────


class _Runner:
    def __init__(self, outputs):
        self.outputs = outputs  # list of (match, returncode, stdout)
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        for match, rc, out in self.outputs:
            if match(argv):
                return subprocess.CompletedProcess(argv, rc, out, "boom" if rc else "")
        return subprocess.CompletedProcess(argv, 0, "", "")


def test_pull_oci_pins_repo_digest(tmp_path):
    digest = "sha256:" + "1" * 64
    runner = _Runner([
        (lambda a: "{{.Id}}" in a, 0, "sha256:" + "2" * 64 + "\n"),
        (lambda a: "inspect" in a, 0,
         f"other/mirror@sha256:{'9' * 64}\nghcr.io/o/env@{digest}\n"),
    ])
    meta = ct.pull("docker", ct.ContainerSpec("ghcr.io/o/env:1.0"), tmp_path, runner=runner)
    assert runner.calls[0] == ["docker", "pull", "ghcr.io/o/env:1.0"]
    assert meta["image_ref"] == f"ghcr.io/o/env@{digest}"
    assert meta["image_digest"] == digest
    assert meta["runtime"] == "docker"


def test_pull_local_image_runs_by_id(tmp_path):
    image_id = "sha256:" + "3" * 64
    runner = _Runner([
        (lambda a: "{{.Id}}" in a, 0, image_id + "\n"),
        (lambda a: "inspect" in a, 0, "\n"),
    ])
    meta = ct.pull("podman", ct.ContainerSpec("localenv:dev"), tmp_path, runner=runner)
    assert meta["image_ref"] == image_id


def test_pull_sif_writes_into_slot(tmp_path):
    def runner(argv, **kw):
        Path(argv[3]).write_bytes(b"sif")
        return subprocess.CompletedProcess(argv, 0, "", "")
    meta = ct.pull("apptainer", ct.ContainerSpec("ghcr.io/o/env:1"), tmp_path, runner=runner)
    assert meta["sif_path"] == str(tmp_path / ct.SIF_FILENAME)
    assert meta["image_ref"] == meta["sif_path"]
    assert meta["image_digest"].startswith("sha256:")


def test_pull_failure_is_reported(tmp_path):
    runner = _Runner([(lambda a: a[1] == "pull", 1, "")])
    with pytest.raises(ct.ContainerError, match="pull"):
        ct.pull("docker", ct.ContainerSpec("x:1"), tmp_path, runner=runner)


def test_repository_strips_tag_not_registry_port():
    assert ct._repository("ghcr.io/o/env:1.0") == "ghcr.io/o/env"
    assert ct._repository("localhost:5000/env:1") == "localhost:5000/env"
    assert ct._repository("env@sha256:abc") == "env"


def _probe_out(python="3.12.4", config=None):
    return json.dumps({"python": python, "config": config}) + "\n"


def test_probe_checks_python_version():
    ok = _Runner([(lambda a: True, 0, _probe_out())])
    assert ct.probe("docker", "img", "python3", runner=ok).python_version == "3.12.4"
    old = _Runner([(lambda a: True, 0, _probe_out("3.10.1"))])
    with pytest.raises(ct.ContainerError, match="3.12"):
        ct.probe("docker", "img", "python3", runner=old)
    missing = _Runner([(lambda a: True, 1, "")])
    with pytest.raises(ct.ContainerError, match="orchestral-ai and mcp"):
        ct.probe("docker", "img", "python3", runner=missing)
    garbled = _Runner([(lambda a: True, 0, "not json\n")])
    with pytest.raises(ct.ContainerError, match="probe output"):
        ct.probe("docker", "img", "python3", runner=garbled)


def test_probe_reads_image_config():
    runner = _Runner([(lambda a: True, 0,
                       _probe_out(config="tool_path: /opt/tool\nfast: true\n"))])
    result = ct.probe("docker", "img", "python3", runner=runner)
    assert result.config == {"tool_path": "/opt/tool", "fast": True}
    assert ct.IMAGE_CONFIG_PATH in runner.calls[0][-1]


@pytest.mark.parametrize("text,expected", [
    (None, {}), ("", {}), ("# nothing\n", {}),
    ("a: 1\nb: null\n", {"a": 1}),
])
def test_parse_image_config(text, expected):
    assert ct.parse_image_config(text) == expected


@pytest.mark.parametrize("text", ["- a\n- b\n", "a: [1, 2]\n", "a: {b: 1}\n", "a: [\n"])
def test_parse_image_config_rejects_non_flat(text):
    with pytest.raises(ct.ContainerError):
        ct.parse_image_config(text)


def test_image_config_only_for_container_slots():
    cfg = {"tool_path": "/opt/tool"}
    assert ct.image_config({"install_method": "container", "image_config": cfg}) == cfg
    assert ct.image_config({"environment": "container", "image_config": cfg}) == cfg
    assert ct.image_config({"environment": "venv", "image_config": cfg}) == {}
    assert ct.image_config(None) == {}


# ── readiness ────────────────────────────────────────────────────────────


def test_readiness_problem(tmp_path):
    w = _which("docker", "apptainer")
    assert ct.readiness_problem({"runtime": "docker", "image_ref": "x"}, which=w) is None
    assert "not on PATH" in ct.readiness_problem({"runtime": "podman", "image_ref": "x"}, which=w)
    assert "missing" in ct.readiness_problem(
        {"runtime": "apptainer", "sif_path": str(tmp_path / "none.sif")}, which=w)
    (tmp_path / "e.sif").write_bytes(b"")
    assert ct.readiness_problem(
        {"runtime": "apptainer", "sif_path": str(tmp_path / "e.sif")}, which=w) is None


# ── binds and argv ───────────────────────────────────────────────────────


def _binds(tmp_path, **kw):
    for d in ("work", "logs", "slot", "tb", "home"):
        (tmp_path / d).mkdir(exist_ok=True)
    return ct.collect_binds(
        toolkit_dir=tmp_path / "slot", toolbase_pkg_dir=tmp_path / "tb",
        logs_dir=tmp_path / "logs", workdir=tmp_path / "work",
        home_dir=tmp_path / "home", **kw,
    )


def test_binds_are_same_path_except_toolbase(tmp_path):
    binds = _binds(tmp_path)
    by_src = {b.source: b for b in binds}
    assert by_src[str(tmp_path / "slot")].read_only
    assert not by_src[str(tmp_path / "work")].read_only
    tb = by_src[str(tmp_path / "tb")]
    assert tb.target == "/opt/toolbase/toolbase" and tb.read_only
    for b in binds:
        if b is not tb:
            assert b.source == b.target


def test_binds_mount_host_config_paths_only(tmp_path):
    outside = tmp_path / "external-install"
    outside.mkdir()
    (tmp_path / "work").mkdir()
    inside_work = tmp_path / "work" / "runs"
    inside_work.mkdir()
    binds = _binds(tmp_path, config_values=[
        str(outside), str(inside_work), "/opt/only-in-image", "relative/path", 3,
    ])
    sources = {b.source for b in binds}
    assert str(outside) in sources                # host path → mounted
    assert str(inside_work) not in sources        # already under the workdir
    assert "/opt/only-in-image" not in sources    # image-only value


def test_extra_binds(tmp_path):
    binds = _binds(tmp_path, extra=["/scratch:/scratch:ro", "/project"])
    by_src = {b.source: b for b in binds}
    assert by_src["/scratch"].read_only
    assert by_src["/project"].target == "/project" and not by_src["/project"].read_only
    assert ct.extra_binds_from_env({ct.EXTRA_BINDS_ENV_VAR: "/a,/b:ro"}) == ["/a", "/b:ro"]


def test_run_argv_docker_and_podman():
    binds = [ct.Bind("/w", "/w"), ct.Bind("/s", "/s", True)]
    argv = ct.run_argv("docker", "img@sha256:x", ["python3", "-P"],
                       binds=binds, env={"A": "1"}, workdir="/w", uid=501, gid=20)
    assert argv[:5] == ["docker", "run", "-i", "--rm", "--init"]
    assert ["--user", "501:20"] == argv[5:7]
    assert ["-v", "/s:/s:ro"] == argv[argv.index("/s:/s:ro") - 1: argv.index("/s:/s:ro") + 1]
    assert argv[-3:] == ["img@sha256:x", "python3", "-P"]
    assert "-e" in argv and "A=1" in argv
    pod = ct.run_argv("podman", "img", ["python3"], binds=[], env={}, workdir="/w", uid=501)
    assert "--userns=keep-id" in pod and "--user" not in pod


def test_run_argv_apptainer():
    binds = [ct.Bind("/w", "/w"), ct.Bind("/tb", "/opt/toolbase/toolbase", True)]
    argv = ct.run_argv("apptainer", "/c/env.sif", ["python3", "-m", "x"],
                       binds=binds, env={"A": "1"}, workdir="/w")
    assert argv[:3] == ["apptainer", "exec", "--cleanenv"]
    assert argv[argv.index("--bind") + 1] == "/w:/w,/tb:/opt/toolbase/toolbase:ro"
    assert argv[argv.index("--env") + 1] == "A=1"
    assert argv[-4:] == ["/c/env.sif", "python3", "-m", "x"]


def test_build_host_command_wraps_toolkit_host(tmp_path, monkeypatch):
    from toolbase.serve import orchestrator as orch
    monkeypatch.setattr(orch, "CONFIG_DIR", tmp_path / "cfg")
    monkeypatch.setattr(orch, "LOGS_DIR", tmp_path / "logs")
    monkeypatch.chdir(tmp_path)
    disc = orch.ToolkitDiscovery(
        name="demo", path=tmp_path,
        meta={"environment": "container", "runtime": "docker",
              "image_ref": "img@sha256:x", "container_python": "python3"},
    )
    argv = orch._build_host_command(disc, state_config={"base_directory": str(tmp_path)})
    i = argv.index("img@sha256:x")
    assert argv[i + 1:i + 5] == ["python3", "-P", "-m", "toolbase._toolkit_host"]
    assert argv[argv.index("--toolkit-dir") + 1] == str(tmp_path)
    env = {argv[j + 1].split("=", 1)[0]: argv[j + 1].split("=", 1)[1]
           for j, a in enumerate(argv[:i]) if a == "-e"}
    assert env["PYTHONPATH"] == ct.TOOLBASE_MOUNT_ROOT
    assert env["TOOLBASE_CONTAINER_RUNTIME"] == "docker"
    assert env["HOME"] == str(tmp_path / "cfg" / "container-home" / "demo")


# ── integration through the fake runtime ─────────────────────────────────

FAKE_RUNTIME = Path(__file__).with_name("fake_container_runtime.py")


@pytest.fixture
def fake_docker(tmp_path, monkeypatch):
    """Put a ``docker`` stand-in first on PATH; return its call log."""
    bindir = tmp_path / "_bin"
    bindir.mkdir()
    shim = bindir / "docker"
    shim.write_text(f"#!/bin/sh\nexec {sys.executable} {FAKE_RUNTIME} \"$@\"\n")
    shim.chmod(shim.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "runtime.log"
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_RUNTIME_LOG", str(log))
    monkeypatch.setenv("FAKE_IMAGE_PYTHON", sys.executable)
    monkeypatch.setenv(ct.RUNTIME_ENV_VAR, "docker")
    return log


def _calls(log: Path):
    return [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []


def _container_toolkit(parent: Path, name="ctrdemo") -> Path:
    tk = parent / name
    (tk / "tools").mkdir(parents=True)
    (tk / "toolkit.yaml").write_text(yaml.safe_dump({
        "name": name, "version": "0.1.0", "description": "d", "author": "a",
        "category": "other",
        "environment": {"type": "container",
                        "container": {"image": "ghcr.io/o/ctrdemo-env:0.1"}},
        "tools": [{"name": "where", "function": "tools.where", "description": "x"}],
    }))
    (tk / "tools" / "__init__.py").write_text(
        "import json, os\n"
        "from orchestral import define_tool\n\n"
        "@define_tool\n"
        "def where() -> str:\n"
        "    \"\"\"Report the container environment.\"\"\"\n"
        "    return json.dumps({'cwd': os.getcwd(),\n"
        "        'runtime': os.environ.get('TOOLBASE_CONTAINER_RUNTIME'),\n"
        "        'leaked': os.environ.get('TB_HOST_ONLY')})\n\n"
        "TOOLS = [where]\n"
    )
    (tk / "requirements.txt").write_text("")
    return tk


@pytest.fixture
def isolated_home(tmp_path, monkeypatch):
    fake_home = tmp_path / "_home" / ".toolbase"
    fake_home.mkdir(parents=True)
    from toolbase import config as cfg
    from toolbase import skills as skills_mod
    monkeypatch.setattr(cfg, "CONFIG_DIR", fake_home)
    monkeypatch.setattr(skills_mod, "CLAUDE_SKILLS_DIR", tmp_path / "claude-skills")
    return fake_home


def _install(src: Path):
    from toolbase import cli
    return CliRunner().invoke(cli.main, ["install", str(src)], catch_exceptions=False)


def test_install_records_pinned_image(tmp_path, fake_docker, isolated_home):
    src = _container_toolkit(tmp_path / "src")
    result = _install(src)
    assert result.exit_code == 0, result.output
    assert "container" in result.output
    from toolbase.envs import walk_cache
    entry = next(e for e in walk_cache() if e.name == "ctrdemo")
    im = entry.install_meta
    assert im["install_method"] == "container"
    assert im["runtime"] == "docker"
    assert im["image_ref"] == f"ghcr.io/o/ctrdemo-env@sha256:{'ab' * 32}"
    assert im["python_version"] == "%d.%d.%d" % sys.version_info[:3]
    assert not (entry.path / ".venv").exists()
    verbs = [c[0] for c in _calls(fake_docker)]
    assert verbs[:1] == ["pull"] and "run" in verbs   # pulled, then probed


def test_install_fails_cleanly_when_pull_fails(tmp_path, fake_docker, isolated_home, monkeypatch):
    monkeypatch.setenv("FAKE_PULL_FAIL", "1")
    src = _container_toolkit(tmp_path / "src")
    from toolbase import cli
    result = CliRunner().invoke(cli.main, ["install", str(src)])
    assert result.exit_code != 0
    assert "pull access denied" in result.output
    from toolbase.envs import walk_cache
    assert not [e for e in walk_cache() if e.name == "ctrdemo"]


def test_serve_spawns_toolkit_inside_container(tmp_path, fake_docker, isolated_home, monkeypatch):
    src = _container_toolkit(tmp_path / "src")
    assert _install(src).exit_code == 0

    from toolbase.serve import orchestrator as orch
    monkeypatch.setattr(orch, "CONFIG_DIR", isolated_home)
    monkeypatch.setattr(orch, "LOGS_DIR", isolated_home / "logs")
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.setenv("TB_HOST_ONLY", "must-not-leak")

    disc = next(d for d in orch.discover_toolkits() if d.name == "ctrdemo")
    assert disc.skip_reason is None, disc.skip_reason
    assert disc.env_type == "container"

    o = orch.Orchestrator(bare=True)
    result, err = o._spawn_and_connect(disc)
    assert err is None, err
    try:
        assert any("where" in t.lower() for t in result.upstream_tools)
        tool = next(t for t in result.upstream_tools if "where" in t.lower())
        out = json.loads(result.client.call_tool(tool, {}))
    finally:
        result.client.disconnect()
    assert out["runtime"] == "docker"
    assert Path(out["cwd"]).resolve() == project.resolve()
    assert out["leaked"] is None   # only allow-listed env reaches the container

    run = next(c for c in _calls(fake_docker) if c[0] == "run" and "-i" in c)
    assert run[run.index("-w") + 1] == str(project.resolve())


def test_status_reports_missing_runtime_and_clean_keeps_slot(
        tmp_path, fake_docker, isolated_home, monkeypatch):
    """A runtime that vanished from PATH is an issue in ``tb status`` but
    never makes ``tb clean`` delete the install (on a cluster it's usually an
    unloaded module)."""
    src = _container_toolkit(tmp_path / "src")
    assert _install(src).exit_code == 0
    # A PATH with no runtime on it at all: /usr/bin holds a real docker on
    # some machines (GitHub's runners among them).
    empty = tmp_path / "no-runtime"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.chdir(tmp_path)
    from toolbase import cli
    status = CliRunner().invoke(cli.main, ["status"], catch_exceptions=False)
    assert "container runtime 'docker' is not on PATH" in status.output
    clean = CliRunner().invoke(cli.main, ["clean", "--yes"])
    from toolbase.envs import walk_cache
    assert [e for e in walk_cache() if e.name == "ctrdemo"], clean.output


# ── the image's config layer ─────────────────────────────────────────────


def _schema(*fields):
    from toolbase.setup import parse_config_block
    return parse_config_block(list(fields))


def test_load_state_config_uses_image_layer_below_stored(tmp_path):
    from toolbase.setup import load_state_config, save_config
    schema = _schema(
        {"name": "tool_path", "type": "path", "required": True, "must_exist": True},
        {"name": "level", "type": "integer"},
    )
    image = {"tool_path": "/opt/only-in-image", "level": 2}
    res = load_state_config("demo", schema, base=tmp_path, base_layer=image)
    assert res.ok, res.skip_reason()
    # Image values describe the image: no host existence check.
    assert res.state_config == {"tool_path": "/opt/only-in-image", "level": 2}

    save_config("demo", {"level": 5}, base=tmp_path)
    res = load_state_config("demo", schema, base=tmp_path, base_layer=image)
    assert res.state_config["level"] == 5   # a stored value wins


def test_load_state_config_checks_user_paths_on_host(tmp_path):
    from toolbase.setup import load_state_config, save_config
    schema = _schema(
        {"name": "tool_path", "type": "path", "required": True, "must_exist": True},
    )
    save_config("demo", {"tool_path": str(tmp_path / "missing")}, base=tmp_path)
    res = load_state_config("demo", schema, base=tmp_path,
                            base_layer={"tool_path": "/opt/tool"})
    assert not res.ok and res.invalid


def test_resolve_toolkit_config_base_layer(tmp_path):
    from toolbase.envs.config import resolve_toolkit_config
    (tmp_path / "project").mkdir()
    merged = resolve_toolkit_config(
        "demo", tmp_path / "project", user_base=tmp_path / "user",
        base_layer={"tool_path": "/opt/tool"},
    )
    assert merged == {"tool_path": "/opt/tool"}


def test_install_setup_does_not_prompt_for_image_values(tmp_path):
    from toolbase.setup import load_config, run_install_setup
    schema = _schema(
        {"name": "tool_path", "type": "path", "required": True},
        {"name": "token", "type": "secret", "required": True},
    )
    result = run_install_setup(
        "demo", schema, mode="skip", base=tmp_path,
        provided={"tool_path": "/opt/tool"},
    )
    assert "tool_path" in result.fields_filled
    assert result.fields_skipped_required == ["token"]
    stored = load_config("demo", base=tmp_path)
    assert "tool_path" not in stored   # stays with the image, not written


# ── install: config from the image, --image ──────────────────────────────


def _with_config_block(src: Path) -> Path:
    data = yaml.safe_load((src / "toolkit.yaml").read_text())
    data["config"] = [{"name": "tool_path", "type": "path", "required": True,
                       "must_exist": True, "description": "x"}]
    data["bundles"] = {"tool": {"requires": ["tool_path"]}}
    data["tools"][0]["bundle"] = "tool"
    (src / "toolkit.yaml").write_text(yaml.safe_dump(data))
    return src


def test_install_records_image_config_and_serve_uses_it(
        tmp_path, fake_docker, isolated_home, monkeypatch):
    image_cfg = tmp_path / "image-config.yaml"
    image_cfg.write_text("tool_path: /opt/only-in-image\n")
    monkeypatch.setenv("FAKE_IMAGE_CONFIG", str(image_cfg))
    src = _with_config_block(_container_toolkit(tmp_path / "src"))
    result = _install(src)
    assert result.exit_code == 0, result.output
    assert "Image configures: tool_path" in result.output

    from toolbase.envs import walk_cache
    entry = next(e for e in walk_cache() if e.name == "ctrdemo")
    assert entry.install_meta["image_config"] == {"tool_path": "/opt/only-in-image"}

    from toolbase.serve import orchestrator as orch
    monkeypatch.chdir(tmp_path)
    disc = next(d for d in orch.discover_toolkits() if d.name == "ctrdemo")
    state, reason = orch._resolve_state_config(disc)
    assert reason is None, reason
    assert state["tool_path"] == "/opt/only-in-image"
    availability, _ = orch._resolve_bundle_availability(disc)
    assert availability.is_bundle_available("tool")

    from toolbase import cli
    shown = CliRunner().invoke(cli.main, ["config", "show", "ctrdemo"],
                               catch_exceptions=False)
    assert "/opt/only-in-image" in shown.output and "from image" in shown.output


def test_install_image_override(tmp_path, fake_docker, isolated_home):
    src = _container_toolkit(tmp_path / "src")
    from toolbase import cli
    result = CliRunner().invoke(
        cli.main, ["install", str(src), "--image", "localhost/ctrdemo-env:custom"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    from toolbase.envs import walk_cache
    im = next(e for e in walk_cache() if e.name == "ctrdemo").install_meta
    assert im["image"] == "localhost/ctrdemo-env:custom"
    assert im["declared_image"] == "ghcr.io/o/ctrdemo-env:0.1"
    assert ["pull", "localhost/ctrdemo-env:custom"] in _calls(fake_docker)


def test_install_image_rejected_without_offered_container(tmp_path, isolated_home):
    src = _container_toolkit(tmp_path / "src")
    data = yaml.safe_load((src / "toolkit.yaml").read_text())
    del data["environment"]
    (src / "toolkit.yaml").write_text(yaml.safe_dump(data))
    from toolbase import cli
    for flags in (["--image", "x:1"], ["--container"]):
        result = CliRunner().invoke(cli.main, ["install", str(src), *flags])
        assert result.exit_code == 2, result.output
        assert "does not offer a container image" in result.output


def test_offered_container_installs_on_request(tmp_path, fake_docker, isolated_home,
                                               monkeypatch):
    """An offered (not required) image is used only with --container; the
    default install of the same toolkit is a venv."""
    src = _container_toolkit(tmp_path / "src")
    data = yaml.safe_load((src / "toolkit.yaml").read_text())
    data["environment"].pop("type")
    (src / "toolkit.yaml").write_text(yaml.safe_dump(data))
    from toolbase import cli
    result = CliRunner().invoke(cli.main, ["install", str(src), "--container"],
                                catch_exceptions=False)
    assert result.exit_code == 0, result.output
    from toolbase.envs import walk_cache
    im = next(e for e in walk_cache() if e.name == "ctrdemo").install_meta
    assert im["install_method"] == "container"

    venv_built = []
    monkeypatch.setattr(cli, "setup_venv_environment",
                        lambda path, console, **kw: venv_built.append(path)
                        or (Path(path) / ".venv" / "bin" / "python"))
    result = CliRunner().invoke(cli.main, ["install", str(src), "--rebuild"],
                                catch_exceptions=False)
    assert result.exit_code == 0, result.output
    assert venv_built
    im = next(e for e in walk_cache() if e.name == "ctrdemo").install_meta
    assert im["install_method"] == "venv"


# ── tb exec / tb shell ───────────────────────────────────────────────────


def test_toolkit_command_container(tmp_path, fake_docker, isolated_home, monkeypatch):
    assert _install(_container_toolkit(tmp_path / "src")).exit_code == 0
    monkeypatch.chdir(tmp_path)
    from toolbase import cli
    argv, _env = cli._toolkit_command("ctrdemo", ["sometool", "--version"], tty=True)
    assert argv[:2] == ["docker", "run"] and "-t" in argv
    assert argv[-2:] == ["sometool", "--version"]
    argv, _env = cli._toolkit_command("ctrdemo", [], tty=False)
    assert "-t" not in argv and argv[-3:-1] == ["/bin/sh", "-c"]


def test_toolkit_command_venv(tmp_path, monkeypatch):
    from toolbase import cli
    from toolbase.serve import orchestrator as orch
    py = tmp_path / "venv" / "bin" / "python"
    disc = orch.ToolkitDiscovery(name="plain", path=tmp_path,
                                 meta={"environment": "venv", "python_path": str(py)})
    monkeypatch.setattr(orch, "discover_toolkits", lambda: [disc])
    argv, env = cli._toolkit_command("plain", ["which", "python"], tty=False)
    assert argv == ["which", "python"]
    assert env["PATH"].split(os.pathsep)[0] == str(py.parent)
    assert env["VIRTUAL_ENV"] == str(py.parent.parent)


def test_toolkit_command_unknown_toolkit(monkeypatch):
    import click
    from toolbase import cli
    from toolbase.serve import orchestrator as orch
    monkeypatch.setattr(orch, "discover_toolkits", lambda: [])
    with pytest.raises(click.ClickException, match="not installed"):
        cli._toolkit_command("nope", ["true"], tty=False)


def test_exec_runs_in_container_end_to_end(tmp_path, fake_docker):
    """A real ``tb exec`` process: it replaces itself with the runtime
    command, so the command's output and exit status are what return."""
    home = tmp_path / "home"
    home.mkdir()
    env = dict(os.environ, HOME=str(home),
               PYTHONPATH=str(Path(__file__).resolve().parents[1]))
    src = _container_toolkit(tmp_path / "src")
    tb = [sys.executable, "-m", "toolbase.cli"]
    inst = subprocess.run(tb + ["install", str(src)], env=env, cwd=tmp_path,
                          capture_output=True, text=True)
    assert inst.returncode == 0, inst.stdout + inst.stderr
    run = subprocess.run(
        tb + ["exec", "ctrdemo", "--", "python3", "-c",
              "import os, sys; print(os.getcwd()); "
              "print(os.environ.get('TOOLBASE_CONTAINER_RUNTIME')); sys.exit(3)"],
        env=env, cwd=tmp_path, capture_output=True, text=True,
    )
    assert run.returncode == 3, run.stderr
    cwd, runtime = run.stdout.split()
    assert Path(cwd).resolve() == tmp_path.resolve() and runtime == "docker"


def test_exec_requires_a_command(monkeypatch):
    from toolbase import cli
    called = []
    monkeypatch.setattr(cli, "_run_in_toolkit", lambda name, cmd: called.append(cmd))
    assert CliRunner().invoke(cli.main, ["exec", "demo", "--"]).exit_code == 2
    assert CliRunner().invoke(cli.main, ["exec", "demo", "--", "a", "-x"]).exit_code == 0
    assert CliRunner().invoke(cli.main, ["exec", "demo", "b", "--flag"]).exit_code == 0
    assert called == [["a", "-x"], ["b", "--flag"]]


def test_image_values_are_never_mounted_from_host(tmp_path, monkeypatch):
    """An image value names a path inside the image. Even when the host has
    a directory at that path, it must not be mounted over the image's."""
    from toolbase.serve import orchestrator as orch
    monkeypatch.setattr(orch, "CONFIG_DIR", tmp_path / "cfg")
    monkeypatch.setattr(orch, "LOGS_DIR", tmp_path / "logs")
    (tmp_path / "work").mkdir()
    monkeypatch.chdir(tmp_path / "work")   # keep the paths below outside it
    host_dir = tmp_path / "shared-prefix"
    host_dir.mkdir()
    user_dir = tmp_path / "user-install"
    user_dir.mkdir()
    disc = orch.ToolkitDiscovery(
        name="demo", path=tmp_path,
        meta={"environment": "container", "runtime": "docker", "image_ref": "img",
              "image_config": {"prefix": str(host_dir), "other": str(user_dir)}},
    )
    argv = orch._build_host_command(disc, state_config={
        "prefix": str(host_dir),          # from the image: not mounted
        "other": str(tmp_path / "x"),     # user override of an image key
        "mine": str(user_dir),            # user value: mounted
    })
    mounts = [argv[i + 1] for i, a in enumerate(argv) if a == "-v"]
    assert not any(m.startswith(f"{host_dir}:") for m in mounts)
    assert any(m.startswith(f"{user_dir}:") for m in mounts)


# ── inside: toolbase running in the toolkit's own image ──────────────────


def test_inside_runtime_is_by_request_only():
    assert ct.select_runtime(which=_which(), environ={ct.RUNTIME_ENV_VAR: "inside"}) == "inside"
    assert ct.select_runtime("inside", which=_which(), environ={}) == "inside"
    with pytest.raises(ct.ContainerError):          # never found by searching
        ct.select_runtime(which=_which(), environ={})


def test_inside_pulls_and_wraps_nothing(tmp_path, monkeypatch):
    runner = _Runner([])
    spec = ct.ContainerSpec(image="ghcr.io/o/env:1")
    monkeypatch.delenv(ct.IMAGE_ENV_VAR, raising=False)
    meta = ct.pull("inside", spec, tmp_path, runner=runner)
    assert runner.calls == []
    assert meta["runtime"] == "inside" and meta["image_ref"] == "ghcr.io/o/env:1"
    monkeypatch.setenv(ct.IMAGE_ENV_VAR, "ghcr.io/o/app@sha256:feed")
    meta = ct.pull("inside", spec, tmp_path, runner=runner)
    assert meta["image_ref"] == "ghcr.io/o/app@sha256:feed"
    assert meta["image_digest"] == "sha256:feed"
    inner = ["python3", "-m", "x"]
    assert ct.run_argv("inside", "img", inner, binds=[ct.Bind("/a", "/a")],
                       env={"K": "V"}, workdir="/w") == inner


def test_inside_readiness_needs_the_image_python():
    meta = {"runtime": "inside", "container_python": "python3", "image_ref": "x"}
    assert ct.readiness_problem(meta, which=_which("python3")) is None
    assert "only serves inside" in ct.readiness_problem(meta, which=_which())


def test_inside_host_command_and_env_keep_the_image_environment(tmp_path, monkeypatch):
    from toolbase.serve import orchestrator as orch
    monkeypatch.setattr(orch, "CONFIG_DIR", tmp_path / "cfg")
    monkeypatch.setattr(orch, "LOGS_DIR", tmp_path / "logs")
    disc = orch.ToolkitDiscovery(
        name="demo", path=tmp_path,
        meta={"environment": "container", "runtime": "inside",
              "image_ref": "img", "container_python": "python3"},
    )
    argv = orch._build_host_command(disc, state_config={})
    assert argv[:4] == ["python3", "-P", "-m", "toolbase._toolkit_host"]
    # The image's own activation (data paths under its prefix) must survive.
    monkeypatch.setenv("CONDA_PREFIX", "/opt/conda")
    monkeypatch.setenv("PYTHIA8DATA", "/opt/conda/share/Pythia8/xmldoc")
    assert "PYTHIA8DATA" not in orch._build_host_env(tmp_path, "demo")
    kept = orch._build_host_env(tmp_path, "demo", keep_activation=True)
    assert kept["PYTHIA8DATA"] == "/opt/conda/share/Pythia8/xmldoc"


def test_inside_install_and_serve_end_to_end(tmp_path, isolated_home, monkeypatch):
    """Install and serve with no runtime on PATH at all: the 'image' is this
    interpreter, and its environment reaches the tool unfiltered."""
    monkeypatch.setenv(ct.RUNTIME_ENV_VAR, "inside")
    monkeypatch.setenv(ct.IMAGE_ENV_VAR, "ghcr.io/o/appliance:1")
    bindir = tmp_path / "_bin"
    bindir.mkdir()
    shim = bindir / "python3"      # a shim, so the venv's packages stay visible
    shim.write_text(f"#!/bin/sh\nexec {sys.executable} \"$@\"\n")
    shim.chmod(shim.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    src = _container_toolkit(tmp_path / "src")
    result = _install(src)
    assert result.exit_code == 0, result.output

    from toolbase.envs import walk_cache
    im = next(e for e in walk_cache() if e.name == "ctrdemo").install_meta
    assert im["runtime"] == "inside" and im["image_ref"] == "ghcr.io/o/appliance:1"

    from toolbase.serve import orchestrator as orch
    monkeypatch.setattr(orch, "CONFIG_DIR", isolated_home)
    monkeypatch.setattr(orch, "LOGS_DIR", isolated_home / "logs")
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    disc = next(d for d in orch.discover_toolkits() if d.name == "ctrdemo")
    assert disc.skip_reason is None, disc.skip_reason
    result, err = orch.Orchestrator(bare=True)._spawn_and_connect(disc)
    assert err is None, err
    try:
        tool = next(t for t in result.upstream_tools if "where" in t.lower())
        out = json.loads(result.client.call_tool(tool, {}))
    finally:
        result.client.disconnect()
    assert out["runtime"] == "inside"


def test_inside_installs_a_toolkit_that_declares_no_image(tmp_path, isolated_home, monkeypatch):
    """Inside an image, ``--container`` puts any toolkit in that image; outside
    one the same toolkit is still refused."""
    src = _container_toolkit(tmp_path / "src")
    manifest = yaml.safe_load((src / "toolkit.yaml").read_text())
    del manifest["environment"]
    (src / "toolkit.yaml").write_text(yaml.safe_dump(manifest))
    from toolbase import cli
    refused = CliRunner().invoke(cli.main, ["install", str(src), "--container"])
    assert refused.exit_code != 0 and "does not offer" in refused.output

    monkeypatch.setenv(ct.RUNTIME_ENV_VAR, "inside")
    monkeypatch.setenv(ct.IMAGE_ENV_VAR, "ghcr.io/o/appliance:1")
    bindir = tmp_path / "_bin"
    bindir.mkdir()
    shim = bindir / "python3"
    shim.write_text(f"#!/bin/sh\nexec {sys.executable} \"$@\"\n")
    shim.chmod(shim.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    result = CliRunner().invoke(cli.main, ["install", str(src), "--container"],
                                catch_exceptions=False)
    assert result.exit_code == 0, result.output
    from toolbase.envs import walk_cache
    entry = next(e for e in walk_cache() if e.name == "ctrdemo")
    assert entry.install_meta["runtime"] == "inside"
    assert entry.install_meta["image_ref"] == "ghcr.io/o/appliance:1"
    assert not (entry.path / ".venv").exists()


def test_wrapped_container_receives_named_host_variables(tmp_path, monkeypatch):
    """What the host must see goes on the runtime's command line: a wrapped
    container never inherits the spawn environment."""
    from toolbase.serve import orchestrator as orch
    monkeypatch.setattr(orch, "CONFIG_DIR", tmp_path / "cfg")
    monkeypatch.setattr(orch, "LOGS_DIR", tmp_path / "logs")
    monkeypatch.chdir(tmp_path)
    disc = orch.ToolkitDiscovery(
        name="demo", path=tmp_path,
        meta={"environment": "container", "runtime": "docker",
              "image_ref": "img@sha256:x", "container_python": "python3"},
    )
    argv = orch._build_host_command(
        disc, state_config={}, container_env={"TOOLBASE_TRACE_HOST": "1"})
    i = argv.index("img@sha256:x")
    assert "TOOLBASE_TRACE_HOST=1" in argv[:i]
    assert "TOOLBASE_TRACE_HOST=1" not in orch._build_host_command(disc, state_config={})
