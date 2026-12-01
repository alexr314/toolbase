#!/usr/bin/env python3
"""A stand-in for ``docker``/``podman`` used by the container tests.

It implements just enough of the CLI for toolbase's install and serve paths
and runs the "container" as a local process:

- ``pull IMAGE`` succeeds;
- ``image inspect --format F IMAGE`` prints a repository digest or an ID;
- ``run ... IMAGE CMD...`` checks the mounts are same-path (except the
  toolbase package mount), then executes CMD locally with *only* the ``-e``
  variables, in the ``-w`` directory. The image's interpreter is
  ``$FAKE_IMAGE_PYTHON``; the toolbase mount is emulated with a staged
  directory on ``PYTHONPATH``. The image's filesystem is emulated for one
  file: references to ``/etc/toolbase/config.yaml`` in the command are
  pointed at ``$FAKE_IMAGE_CONFIG`` (or at a path that does not exist).

Every invocation is appended (as JSON) to ``$FAKE_RUNTIME_LOG``.
"""

import json
import os
import sys
import tempfile

TOOLBASE_TARGET = "/opt/toolbase/toolbase"
IMAGE_CONFIG = "/etc/toolbase/config.yaml"


def log(argv):
    path = os.environ.get("FAKE_RUNTIME_LOG")
    if path:
        with open(path, "a") as fh:
            fh.write(json.dumps(argv) + "\n")


def fail(msg):
    sys.stderr.write(f"fake runtime: {msg}\n")
    sys.exit(125)


def main(argv):
    log(argv)
    if not argv:
        fail("no command")
    cmd, rest = argv[0], argv[1:]
    if cmd == "pull":
        if os.environ.get("FAKE_PULL_FAIL"):
            fail(f"pull access denied for {rest[-1]}")
        return 0
    if cmd == "image" and rest[:1] == ["inspect"]:
        fmt, image = rest[rest.index("--format") + 1], rest[-1]
        repo = image.split("@")[0].rsplit(":", 1)[0] if "/" in image or ":" in image else image
        if "RepoDigests" in fmt:
            print(f"{repo}@sha256:{'ab' * 32}")
        else:
            print(f"sha256:{'cd' * 32}")
        return 0
    if cmd != "run":
        fail(f"unsupported command {cmd}")

    binds, env, workdir = [], {}, None
    i = 0
    flags_with_value = {"-v": "bind", "-e": "env", "-w": "workdir", "--user": "user"}
    while i < len(rest) and rest[i].startswith("-"):
        flag = rest[i]
        if flag in flags_with_value:
            value = rest[i + 1]
            kind = flags_with_value[flag]
            if kind == "bind":
                binds.append(value)
            elif kind == "env":
                k, _, v = value.partition("=")
                env[k] = v
            elif kind == "workdir":
                workdir = value
            i += 2
        else:
            i += 1
    image, inner = rest[i], rest[i + 1:]
    if not inner:
        fail("no command to run in the image")

    toolbase_src = None
    for b in binds:
        parts = b.split(":")
        src, dst = parts[0], parts[1]
        if dst == TOOLBASE_TARGET:
            toolbase_src = src
        elif src != dst:
            fail(f"bind is not same-path: {b}")
        if not os.path.exists(src):
            fail(f"bind source does not exist: {src}")

    child_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    child_env.update(env)
    if toolbase_src:
        stage = tempfile.mkdtemp(prefix="fake-ctr-")
        os.symlink(toolbase_src, os.path.join(stage, "toolbase"))
        child_env["PYTHONPATH"] = stage
    image_config = os.environ.get("FAKE_IMAGE_CONFIG") or "/nonexistent/config.yaml"
    inner = [a.replace(IMAGE_CONFIG, image_config) for a in inner]
    image_python = os.environ.get("FAKE_IMAGE_PYTHON", sys.executable)
    if inner[0].startswith("python"):
        inner = [image_python] + inner[1:]
    if workdir:
        os.chdir(workdir)
    os.execve(inner[0], inner, child_env)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
