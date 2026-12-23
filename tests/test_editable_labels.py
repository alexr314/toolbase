"""Several linked checkouts of one toolkit, each in its own slot.

``tb install -e <path>`` links a checkout into ``cache/<name>/editable/``,
one slot per toolkit for the whole machine. Two worktrees of a toolkit, or
a session that builds a toolkit while another directory keeps serving the
usual checkout, need more than one. ``--as <label>`` links into
``editable-<label>``, and ``--env-from <slot>`` lets such a slot run in the
environment another slot already has.

A labelled slot keeps every rule of the plain one: it never wins the
unpinned fallback, it serves only where a pin names it, and a pin to it is
machine-only.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from click.testing import CliRunner

from toolbase import cli
from toolbase import config as toolbase_config
from toolbase.envs import (
    add_pin,
    cache_dir,
    list_versions,
    read_install_meta,
    write_install_meta,
)
from toolbase.envs.resolve import (
    EDITABLE,
    HIGHEST,
    PINNED,
    editable_label,
    editable_slot,
    is_editable,
    resolve_version,
    sort_versions,
)


# ── names (pure) ────────────────────────────────────────────────────────


class TestSlotNames:
    def test_plain_and_labelled(self):
        assert editable_slot() == "editable"
        assert editable_slot("fix1") == "editable-fix1"
        assert editable_slot("wt-2.b_c") == "editable-wt-2.b_c"

    @pytest.mark.parametrize("bad", [
        "", "A", "Fix", "-x", "x-", "x--y", "a/b", "a b", ".x", "x" * 49,
    ])
    def test_refuses_a_label_that_is_not_one_plain_token(self, bad):
        with pytest.raises(ValueError):
            editable_slot(bad)

    def test_is_editable(self):
        assert is_editable("editable")
        assert is_editable("editable-fix1")
        assert not is_editable("editable-")
        assert not is_editable("editable-Fix")
        assert not is_editable("1.2.0")
        assert not is_editable("1.2.0-editable")
        assert not is_editable(None)

    def test_label_round_trips(self):
        assert editable_label(editable_slot("fix1")) == "fix1"
        assert editable_label("editable") is None
        assert editable_label("1.2.0") is None


class TestResolution:
    def test_a_labelled_slot_loses_the_unpinned_fallback(self):
        r = resolve_version(["editable-fix1", "1.0.0", "editable"])
        assert r.version == "1.0.0" and r.reason == HIGHEST

    def test_labelled_slots_sort_below_every_numbered_version(self):
        assert sort_versions(["editable-a", "0.0.1", "editable"])[0] == "0.0.1"

    def test_a_pin_picks_one_checkout_among_several(self):
        have = ["1.0.0", "editable", "editable-a", "editable-b"]
        r = resolve_version(have, pin="editable-b")
        assert r.version == "editable-b" and r.reason == PINNED

    def test_a_pin_to_the_plain_slot_does_not_pick_a_labelled_one(self):
        r = resolve_version(["1.0.0", "editable-a"], pin="editable")
        assert not r.ok


# ── install ─────────────────────────────────────────────────────────────


def _source(parent: Path, name: str = "kit", version: str = "0.1.0") -> Path:
    tk = parent / name
    tk.mkdir(parents=True)
    (tk / "toolkit.yaml").write_text(yaml.safe_dump({
        "name": name, "version": version, "description": "test toolkit",
        "author": "tester", "category": "utils",
        "tools": [{"name": "hello", "function": "tools.hello",
                   "description": "x"}],
    }))
    (tk / "tools").mkdir()
    (tk / "tools" / "__init__.py").write_text("from .hello import hello\n")
    (tk / "tools" / "hello.py").write_text("def hello():\n    return '{}'\n")
    (tk / "requirements.txt").write_text("")
    return tk


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A private toolbase home, a working directory, and a stubbed venv
    build that records each call."""
    home = tmp_path / "_home" / ".toolbase"
    home.mkdir(parents=True)
    monkeypatch.setattr(toolbase_config, "CONFIG_DIR", home)
    from toolbase import skills as skills_mod
    monkeypatch.setattr(skills_mod, "CLAUDE_SKILLS_DIR", tmp_path / "skills")
    work = tmp_path / "_cwd"
    work.mkdir()
    monkeypatch.chdir(work)

    builds = []

    def fake_setup_venv(toolkit_path: Path, console, *, extra_pip_specs=None):
        builds.append(Path(toolkit_path))
        venv = Path(toolkit_path) / ".venv"
        (venv / "bin").mkdir(parents=True, exist_ok=True)
        py = venv / "bin" / "python"
        py.write_text("#!/bin/sh\n")
        return py

    monkeypatch.setattr(cli, "setup_venv_environment", fake_setup_venv)
    return SimpleNamespace(home=home, work=work, builds=builds, tmp=tmp_path)


def _install(*args):
    return CliRunner().invoke(
        cli.main, ["install", *args, "--no-input"], catch_exceptions=False,
    )


class TestInstallAs:
    def test_links_into_its_own_slot(self, env):
        src = _source(env.tmp / "a")
        r = _install("-e", str(src), "--as", "fix1")
        assert r.exit_code == 0, r.output
        slot = cache_dir("kit", "editable-fix1")
        assert (slot / "tools").resolve() == (src / "tools").resolve()
        meta = read_install_meta(slot)
        assert meta["version"] == "editable-fix1"
        assert meta["editable"] is True
        assert Path(meta["source_path"]).resolve() == src.resolve()

    def test_two_checkouts_and_the_plain_one_coexist(self, env):
        a = _source(env.tmp / "a")
        b = _source(env.tmp / "b")
        c = _source(env.tmp / "c")
        assert _install("-e", str(a)).exit_code == 0
        assert _install("-e", str(b), "--as", "one").exit_code == 0
        assert _install("-e", str(c), "--as", "two").exit_code == 0
        assert set(list_versions("kit")) == {
            "editable", "editable-one", "editable-two"}
        for slot, src in (("editable", a), ("editable-one", b),
                          ("editable-two", c)):
            assert (cache_dir("kit", slot) / "tools").resolve() == (
                src / "tools").resolve()

    def test_reinstalling_one_label_leaves_the_others(self, env):
        a = _source(env.tmp / "a")
        b = _source(env.tmp / "b")
        _install("-e", str(a), "--as", "one")
        _install("-e", str(b), "--as", "two")
        moved = _source(env.tmp / "a2")
        assert _install("-e", str(moved), "--as", "one").exit_code == 0
        assert (cache_dir("kit", "editable-one") / "tools").resolve() == (
            moved / "tools").resolve()
        assert (cache_dir("kit", "editable-two") / "tools").resolve() == (
            b / "tools").resolve()

    def test_does_not_serve_until_a_pin_names_it(self, env):
        src = _source(env.tmp / "a")
        _install(str(src))                       # 0.1.0, copied
        r = _install("-e", str(src), "--as", "fix1")
        assert "0.1.0 still serves here" in r.output
        assert "tb use kit@editable-fix1" in r.output

    def test_refuses_a_bad_label(self, env):
        src = _source(env.tmp / "a")
        r = _install("-e", str(src), "--as", "Not OK")
        assert r.exit_code != 0
        assert "--as" in r.output
        assert list_versions("kit") == []

    def test_needs_an_editable_install(self, env):
        src = _source(env.tmp / "a")
        r = _install(str(src), "--as", "fix1")
        assert r.exit_code != 0
        assert "editable install" in r.output


class TestEnvFrom:
    def test_builds_no_environment_and_uses_the_donor_interpreter(self, env):
        src = _source(env.tmp / "a")
        assert _install(str(src)).exit_code == 0          # 0.1.0 builds one
        assert len(env.builds) == 1
        work = _source(env.tmp / "b")
        r = _install("-e", str(work), "--as", "fix1", "--env-from", "0.1.0")
        assert r.exit_code == 0, r.output
        assert len(env.builds) == 1                       # none built
        slot = cache_dir("kit", "editable-fix1")
        assert not (slot / ".venv").exists()
        meta = read_install_meta(slot)
        donor = read_install_meta(cache_dir("kit", "0.1.0"))
        assert meta["python_path"] == donor["python_path"]
        assert meta["env_from"] == "0.1.0"
        assert meta["install_method"] == "venv"

    def test_refuses_a_donor_that_is_not_installed(self, env):
        src = _source(env.tmp / "a")
        r = _install("-e", str(src), "--as", "fix1", "--env-from", "9.9.9")
        assert r.exit_code != 0
        assert "not installed" in r.output
        assert list_versions("kit") == []

    def test_refuses_itself_as_donor(self, env):
        src = _source(env.tmp / "a")
        _install("-e", str(src), "--as", "fix1")
        r = _install("-e", str(src), "--as", "fix1",
                     "--env-from", "editable-fix1")
        assert r.exit_code != 0
        assert "itself" in r.output
        # The existing slot is untouched by the refused install.
        assert (cache_dir("kit", "editable-fix1") / ".venv").is_dir()

    def test_refuses_a_donor_that_itself_borrows(self, env):
        src = _source(env.tmp / "a")
        _install(str(src))
        _install("-e", str(src), "--as", "one", "--env-from", "0.1.0")
        r = _install("-e", str(src), "--as", "two", "--env-from", "editable-one")
        assert r.exit_code != 0
        assert "Name 0.1.0 instead" in r.output

    def test_refuses_a_donor_whose_interpreter_is_gone(self, env):
        src = _source(env.tmp / "a")
        _install(str(src))
        py = Path(read_install_meta(cache_dir("kit", "0.1.0"))["python_path"])
        py.unlink()
        r = _install("-e", str(src), "--as", "one", "--env-from", "0.1.0")
        assert r.exit_code != 0
        assert "no venv or conda environment" in r.output

    def test_cannot_be_combined_with_a_container(self, env):
        src = _source(env.tmp / "a")
        _install(str(src))
        r = _install("-e", str(src), "--as", "one", "--env-from", "0.1.0",
                     "--container")
        assert r.exit_code != 0
        assert "--env-from" in r.output


# ── use, list, serve, uninstall ─────────────────────────────────────────


def _slot(name: str, version: str, **extras) -> Path:
    slot = cache_dir(name, version)
    slot.mkdir(parents=True, exist_ok=True)
    if is_editable(version):
        extras = {"editable": True, "source_path": f"/src/{version}", **extras}
    write_install_meta(
        slot, name=name, version=version,
        install_method=extras.pop("install_method", "venv"),
        python_version="3.12", extras=extras,
    )
    return slot


class TestUse:
    def test_a_labelled_pin_goes_to_the_machine_only_layer(self, env):
        _slot("kit", "1.0.0")
        _slot("kit", "editable-fix1")
        (env.work / ".toolbase").mkdir()
        r = CliRunner().invoke(
            cli.main, ["use", "kit@editable-fix1"], catch_exceptions=False)
        assert r.exit_code == 0, r.output
        assert "machine-only" in r.output
        assert "kit now serves editable-fix1" in r.output
        assert "default.local.yaml" in r.output

    def test_two_directories_serve_two_checkouts(self, env, monkeypatch):
        from toolbase.envs.resolve import active_pins
        _slot("kit", "1.0.0")
        _slot("kit", "editable-one")
        _slot("kit", "editable-two")
        seen = {}
        for label in ("one", "two"):
            d = env.tmp / f"proj-{label}"
            (d / ".toolbase").mkdir(parents=True)
            monkeypatch.chdir(d)
            r = CliRunner().invoke(
                cli.main, ["use", f"kit@editable-{label}"],
                catch_exceptions=False)
            assert r.exit_code == 0, r.output
            seen[label] = active_pins(d).get("kit")
        assert seen == {"one": "editable-one", "two": "editable-two"}
        # A directory that pinned nothing still gets the released version.
        monkeypatch.chdir(env.work)
        assert resolve_version(
            list_versions("kit"), pin=active_pins().get("kit"),
        ).version == "1.0.0"


class TestList:
    def test_names_the_labelled_slot_when_no_plain_one_exists(self, env):
        _slot("kit", "1.0.0")
        _slot("kit", "editable-fix1")
        r = CliRunner().invoke(cli.main, ["list"], catch_exceptions=False)
        assert "checkout not served" in r.output
        assert "tb use kit@editable-fix1" in r.output

    def test_names_the_plain_slot_first(self, env):
        _slot("kit", "1.0.0")
        _slot("kit", "editable-fix1")
        _slot("kit", "editable")
        r = CliRunner().invoke(cli.main, ["list"], catch_exceptions=False)
        assert "tb use kit@editable`" in r.output.replace("\n", "")

    def test_no_warning_once_a_labelled_slot_is_pinned(self, env):
        from toolbase.envs import default_project_root, project_manifest_path
        _slot("kit", "1.0.0")
        _slot("kit", "editable-fix1")
        add_pin(project_manifest_path(default_project_root()),
                "kit", "editable-fix1")
        r = CliRunner().invoke(cli.main, ["list"], catch_exceptions=False)
        assert "checkout not served" not in r.output


def _entry(name, version, source_path=None):
    return SimpleNamespace(
        name=name, version=version,
        legacy_meta={"environment": "venv", "python_path": "x",
                     "python_version": "3.12", "version": version},
        install_meta=(
            {"editable": True, "source_path": source_path,
             "install_method": "venv"}
            if is_editable(version) else {"install_method": "venv"}
        ),
        path=Path(f"/cache/{name}/{version}"),
    )


@pytest.fixture
def discovered(tmp_path, monkeypatch):
    from toolbase.serve import orchestrator as orch

    def run(entries):
        monkeypatch.setattr("toolbase.envs.walk_cache", lambda: entries)
        monkeypatch.setattr(
            "toolbase.cli._resolve_active_project_root",
            lambda: (tmp_path, "test"))
        monkeypatch.setattr(
            "toolbase.envs.project_manifest_path",
            lambda root: tmp_path / "manifest.yaml")
        return {d.name: d for d in orch.discover_toolkits()}

    return run


class TestServe:
    def test_a_pinned_labelled_slot_serves(self, discovered, tmp_path):
        add_pin(tmp_path / "manifest.yaml", "kit", "editable-two")
        d = discovered([_entry("kit", "2.3.0"),
                        _entry("kit", "editable-one", "/src/one"),
                        _entry("kit", "editable-two", "/src/two")])
        assert d["kit"].path.name == "editable-two"
        assert "shadow_note" not in d["kit"].meta

    def test_the_note_names_a_labelled_slot(self, discovered, tmp_path):
        d = discovered([_entry("kit", "2.3.0"),
                        _entry("kit", "editable-one", "/src/one")])
        assert d["kit"].path.name == "2.3.0"
        note = d["kit"].meta.get("shadow_note", "")
        assert "/src/one" in note
        assert "tb use kit@editable-one" in note

    def test_the_note_counts_the_other_checkouts(self, discovered, tmp_path):
        d = discovered([_entry("kit", "2.3.0"),
                        _entry("kit", EDITABLE, "/src/plain"),
                        _entry("kit", "editable-one", "/src/one")])
        note = d["kit"].meta.get("shadow_note", "")
        assert "/src/plain" in note and "1 more linked" in note
        assert "tb use kit@editable`" in note

    def test_the_trace_version_carries_the_label(self, tmp_path):
        from toolbase.serve import orchestrator as orch
        (tmp_path / "toolkit.yaml").write_text("name: kit\nversion: 1.4.0\n")
        for slot, want in (("editable", "1.4.0+editable"),
                           ("editable-fix1", "1.4.0+editable-fix1"),
                           ("1.4.0", "1.4.0")):
            disc = SimpleNamespace(meta={"version": slot}, path=tmp_path)
            assert orch._served_version(disc) == want


class TestUninstall:
    def test_removing_a_borrower_leaves_the_donor_environment(
        self, env, monkeypatch,
    ):
        removed = []
        monkeypatch.setattr(cli, "cleanup_conda_environment", removed.append)
        _slot("kit", "1.0.0", install_method="conda", env_name="kit-env")
        _slot("kit", "editable-fix1", install_method="conda",
              env_name="kit-env", env_from="1.0.0")
        r = CliRunner().invoke(
            cli.main, ["uninstall", "kit@editable-fix1", "--yes"],
            catch_exceptions=False)
        assert r.exit_code == 0, r.output
        assert removed == []
        assert "left in place" in r.output
        assert list_versions("kit") == ["1.0.0"]

    def test_removing_a_donor_says_which_slot_stops_working(self, env):
        _slot("kit", "1.0.0")
        _slot("kit", "editable-fix1", env_from="1.0.0")
        r = CliRunner().invoke(
            cli.main, ["uninstall", "kit@1.0.0", "--yes"],
            catch_exceptions=False)
        assert r.exit_code == 0, r.output
        flat = " ".join(r.output.split())
        assert "kit editable-fix1 runs in the environment of 1.0.0" in flat


# ── a loadout's own pins choose the slot ────────────────────────────────


class TestPinsHandedToDiscovery:
    """A harness that resolves a loadout itself, for a project that is not
    the current directory, hands its ``versions`` to discovery."""

    def test_given_pins_choose_the_slot(self, discovered):
        from toolbase.serve import orchestrator as orch
        discovered([_entry("kit", "2.3.0"),
                    _entry("kit", "editable-one", "/src/one")])
        got = {d.name: d for d in orch.discover_toolkits(
            pins={"kit": "editable-one"})}
        assert got["kit"].path.name == "editable-one"
        assert "shadow_note" not in got["kit"].meta

    def test_given_pins_win_over_the_active_project(self, discovered, tmp_path):
        from toolbase.serve import orchestrator as orch
        add_pin(tmp_path / "manifest.yaml", "kit", "2.3.0")
        discovered([_entry("kit", "2.3.0"), _entry("kit", "3.0.0"),
                    _entry("kit", "editable-one", "/src/one")])
        got = {d.name: d for d in orch.discover_toolkits(
            pins={"kit": "editable-one"})}
        assert got["kit"].path.name == "editable-one"

    def test_a_toolkit_the_given_pins_do_not_name_keeps_its_pin(
        self, discovered, tmp_path,
    ):
        from toolbase.serve import orchestrator as orch
        add_pin(tmp_path / "manifest.yaml", "other", "1.0.0")
        discovered([_entry("other", "1.0.0"), _entry("other", "2.0.0"),
                    _entry("kit", "2.3.0"),
                    _entry("kit", "editable-one", "/src/one")])
        got = {d.name: d for d in orch.discover_toolkits(
            pins={"kit": "editable-one"})}
        assert got["other"].path.name == "1.0.0"
        assert got["kit"].path.name == "editable-one"

    def test_a_given_pin_to_a_missing_slot_serves_nothing(self, discovered):
        from toolbase.serve import orchestrator as orch
        discovered([_entry("kit", "2.3.0")])
        got = {d.name: d for d in orch.discover_toolkits(
            pins={"kit": "editable-gone"})}
        assert got["kit"].skip_reason is not None
        assert "editable-gone" in got["kit"].skip_reason

    def test_the_orchestrator_passes_its_loadout_versions(self, monkeypatch):
        from toolbase.serve import orchestrator as orch
        from toolbase.serve.loadouts import ResolvedLoadout, ToolkitSelection
        seen = {}

        def fake_discover(toolkits_dir=None, *, pins=None):
            seen["pins"] = pins
            return []

        monkeypatch.setattr(orch, "discover_toolkits", fake_discover)
        loadout = ResolvedLoadout(
            name="t", source="test",
            toolkits={"kit": ToolkitSelection()},
            versions={"kit": "editable-one"},
        )
        import io
        from rich.console import Console
        o = orch.Orchestrator(console=Console(file=io.StringIO()),
                              loadout=loadout)
        with pytest.raises(RuntimeError):
            o.start()
        assert seen["pins"] == {"kit": "editable-one"}
