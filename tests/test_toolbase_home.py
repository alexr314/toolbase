"""``TOOLBASE_HOME``: moving the user-scope root off ``~/.toolbase``."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from toolbase import cli, config


# ── config.user_root ───────────────────────────────────────────────────


def test_default_is_dot_toolbase_under_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert config.user_root() == tmp_path / ".toolbase"
    assert not config.user_root_overridden()


def test_env_overrides_root(tmp_path, monkeypatch):
    monkeypatch.setenv("TOOLBASE_HOME", str(tmp_path / "tbroot"))
    assert config.user_root() == tmp_path / "tbroot"
    assert config.user_root_overridden()


def test_blank_env_is_unset(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TOOLBASE_HOME", "   ")
    assert config.user_root() == tmp_path / ".toolbase"
    assert not config.user_root_overridden()


def test_tilde_and_vars_expand(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SCRATCH", str(tmp_path / "scratch"))
    monkeypatch.setenv("TOOLBASE_HOME", "~/a")
    assert config.user_root() == tmp_path / "a"
    monkeypatch.setenv("TOOLBASE_HOME", "$SCRATCH/tb")
    assert config.user_root() == tmp_path / "scratch" / "tb"


def test_relative_value_is_made_absolute(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TOOLBASE_HOME", "rel/tb")
    root = config.user_root()
    assert root.is_absolute()
    assert root == tmp_path / "rel" / "tb"


def test_config_dir_follows_env_at_import(tmp_path):
    """CONFIG_DIR, fixed at import, is created under TOOLBASE_HOME and
    nothing is written to the real home."""
    home = tmp_path / "home"
    home.mkdir()
    root = tmp_path / "scratch" / "tb"
    env = {**os.environ, "HOME": str(home), "TOOLBASE_HOME": str(root)}
    out = subprocess.run(
        [sys.executable, "-c",
         "import toolbase.config as c; print(c.CONFIG_DIR)"],
        env=env, capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert Path(out) == root
    assert (root / "logs").is_dir()
    assert not (home / ".toolbase").exists()


# ── call-time resolvers in setup/ ──────────────────────────────────────


def test_setup_paths_follow_env(tmp_path, monkeypatch):
    from toolbase.setup import runner, validate_cache

    monkeypatch.setenv("TOOLBASE_HOME", str(tmp_path / "tb"))
    assert validate_cache.default_cache_path().parent == tmp_path / "tb" / "cache"
    data, cache, logs = runner._toolbase_dirs("kit")
    assert data == tmp_path / "tb" / "data" / "kit"
    assert cache == tmp_path / "tb" / "downloads" / "kit"
    assert logs == tmp_path / "tb" / "logs"


# ── tb connect writes the root into the server entry ───────────────────


def test_connect_env_none_by_default():
    assert cli._resolve_connect_env(portable=False) is None


def test_connect_env_pins_root_when_overridden(tmp_path, monkeypatch):
    monkeypatch.setenv("TOOLBASE_HOME", str(tmp_path / "tb"))
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path / "tb")
    assert cli._resolve_connect_env(portable=False) == {
        "TOOLBASE_HOME": str(tmp_path / "tb"),
    }


def test_connect_env_portable_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("TOOLBASE_HOME", str(tmp_path / "tb"))
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path / "tb")
    assert cli._resolve_connect_env(portable=True) is None


def test_claude_code_entry_carries_env(tmp_path):
    from toolbase.connect.claude_code import ClaudeCodeAdapter

    path = ClaudeCodeAdapter().install(
        scope="project", project_root=tmp_path, server_name="toolbase",
        command="/abs/toolbase", args=["serve"],
        env={"TOOLBASE_HOME": "/scratch/tb"},
    )
    entry = json.loads(path.read_text())["mcpServers"]["toolbase"]
    assert entry["env"] == {"TOOLBASE_HOME": "/scratch/tb"}
