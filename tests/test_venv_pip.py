"""setup_venv_environment runs pip as `python -m pip` and bootstraps it when the venv has none."""

import subprocess
from pathlib import Path

import pytest
from rich.console import Console

from toolbase import cli

_real_run = subprocess.run


def _pipless_venv(calls):
    """subprocess.run that builds the venv without pip and records pip installs instead of running them."""
    def run(cmd, *args, **kwargs):
        cmd = [str(c) for c in cmd]
        calls.append(cmd)
        if cmd[1:3] == ['-m', 'venv']:
            return _real_run(cmd + ['--without-pip'], *args, **kwargs)
        if 'install' in cmd:
            return subprocess.CompletedProcess(cmd, 0)
        return _real_run(cmd, *args, **kwargs)
    return run


def test_pipless_venv_is_bootstrapped(tmp_path: Path, monkeypatch):
    calls: list = []
    monkeypatch.setattr(cli.subprocess, "run", _pipless_venv(calls))
    monkeypatch.setattr(cli, "_run_pip_with_progress", lambda cmd, *a, **k: calls.append(list(cmd)))

    python = cli.setup_venv_environment(tmp_path, Console(quiet=True))

    assert _real_run([str(python), "-m", "pip", "--version"], capture_output=True).returncode == 0
    assert any("ensurepip" in c for c in calls)
    installs = [c for c in calls if "install" in c]
    assert installs and all(c[:3] == [str(python), "-m", "pip"] for c in installs)


def test_missing_ensurepip_gives_clear_error(tmp_path: Path, monkeypatch):
    def run(cmd, *args, **kwargs):
        cmd = [str(c) for c in cmd]
        if cmd[1:3] == ['-m', 'venv']:
            return _real_run(cmd + ['--without-pip'], *args, **kwargs)
        if "ensurepip" in cmd:
            raise subprocess.CalledProcessError(1, cmd)
        return _real_run(cmd, *args, **kwargs)
    monkeypatch.setattr(cli.subprocess, "run", run)

    with pytest.raises(RuntimeError, match="without pip"):
        cli.setup_venv_environment(tmp_path, Console(quiet=True))
