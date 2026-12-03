"""A non-editable path install copies the toolkit, not everything that
happens to sit in a development checkout."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from toolbase.cli import _copy_source_into_slot

git = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def _tree(root: Path) -> set:
    return {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()}


def _write(root: Path, files: dict) -> None:
    for rel, text in files.items():
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                   check=True, capture_output=True)


def _checkout(root: Path) -> None:
    root.mkdir()
    _write(root, {
        "toolkit.yaml": "name: kit\nversion: 0.1.0\n", "tools/a.py": "A = 1\n",
        ".gitignore": "build/\n*.log\ntarget/\n", ".toolbase/loadouts/kit.yaml": "x: 1\n",
        ".claude/skills/s.md": "a tracked skill\n",
    })
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "one")


@git
def test_from_a_checkout_only_what_belongs_to_it_is_copied(tmp_path):
    src, slot = tmp_path / "src", tmp_path / "slot"
    _checkout(src)
    _write(src, {
        "tools/new.py": "NEW = 1\n",                         # untracked, not ignored: work in progress
        "build/out.bin": "x", "run.log": "x", "app/target/big.o": "x",   # ignored
        "tools/__pycache__/a.cpython-313.pyc": "x",
    })
    # Another checkout inside it, which git neither tracks nor ignores: a worktree an agent made.
    _git(src, "worktree", "add", "-q", "-b", "side", str(src / ".claude" / "worktrees" / "agent-1"))
    _write(src / ".claude" / "worktrees" / "agent-1", {"big/output.bin": "x"})
    (src / "tools" / "a.py").write_text("A = 2\n")           # modified, not committed
    slot.mkdir()
    left_out = _copy_source_into_slot(src, slot)
    assert _tree(slot) == {"toolkit.yaml", "tools/a.py", "tools/new.py", ".gitignore",
                           ".toolbase/loadouts/kit.yaml", ".claude/skills/s.md"}
    assert (slot / "tools" / "a.py").read_text() == "A = 2\n"
    assert left_out >= 3


@git
def test_a_file_deleted_in_the_working_tree_is_not_missed(tmp_path):
    src, slot = tmp_path / "src", tmp_path / "slot"
    _checkout(src)
    (src / "tools" / "a.py").unlink()
    slot.mkdir()
    _copy_source_into_slot(src, slot)
    assert "tools/a.py" not in _tree(slot) and "toolkit.yaml" in _tree(slot)


@git
def test_a_toolkit_folder_its_repository_ignores_is_copied_whole(tmp_path):
    outer, slot = tmp_path / "outer", tmp_path / "slot"
    outer.mkdir()
    _write(outer, {".gitignore": "kit/\n", "readme": "x"})
    _git(outer, "init", "-q")
    _git(outer, "add", "-A")
    _git(outer, "commit", "-qm", "one")
    _write(outer / "kit", {"toolkit.yaml": "name: kit\n", "tools/a.py": "A = 1\n", "data/table.dat": "1\n"})
    slot.mkdir()
    assert _copy_source_into_slot(outer / "kit", slot) == 0
    assert _tree(slot) == {"toolkit.yaml", "tools/a.py", "data/table.dat"}


@git
def test_a_toolkit_in_a_subfolder_of_a_checkout(tmp_path):
    repo, slot = tmp_path / "repo", tmp_path / "slot"
    repo.mkdir()
    _write(repo, {"kit/toolkit.yaml": "name: kit\n", "kit/tools/a.py": "A = 1\n", "other/b.py": "B = 1\n",
                  ".gitignore": "*.tmp\n", "kit/scratch.tmp": "x"})
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "one")
    slot.mkdir()
    assert _copy_source_into_slot(repo / "kit", slot) == 1
    assert _tree(slot) == {"toolkit.yaml", "tools/a.py"}


def test_outside_a_checkout_the_folder_is_copied_less_environments_and_caches(tmp_path, monkeypatch):
    src, slot = tmp_path / "src", tmp_path / "slot"
    src.mkdir()
    _write(src, {
        "toolkit.yaml": "name: kit\n", "tools/a.py": "A = 1\n", "data/build/table.dat": "kept: not a cache\n",
        ".venv/bin/python": "x", "tools/__pycache__/a.pyc": "x", "tools/b.pyc": "x",
        "web/node_modules/pkg/index.js": "x", ".pytest_cache/v": "x", ".claude/skills/s.md": "kept\n",
    })
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))     # whatever encloses the test folder
    slot.mkdir()
    assert _copy_source_into_slot(src, slot) == 0
    assert _tree(slot) == {"toolkit.yaml", "tools/a.py", "data/build/table.dat", ".claude/skills/s.md"}


def test_without_git_the_folder_is_copied(tmp_path, monkeypatch):
    src, slot = tmp_path / "src", tmp_path / "slot"
    src.mkdir()
    _write(src, {"toolkit.yaml": "name: kit\n", "tools/a.py": "A = 1\n"})
    monkeypatch.setenv("PATH", str(tmp_path / "nothing"))
    slot.mkdir()
    assert _copy_source_into_slot(src, slot) == 0
    assert _tree(slot) == {"toolkit.yaml", "tools/a.py"}
