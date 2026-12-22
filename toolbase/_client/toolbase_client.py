"""Call the tools a harness serves, from a script.

    from toolbase_client import call, call_tool, tools, describe

    out = call("ComputeWidth", mass=30)                 # arguments by name
    out = call_tool("ComputeWidth", {"mass": 30})       # or as a mapping
    print(out["width"], out.call_id)

An agent normally calls a tool by asking for it, and reads the result. A
script calls it the same way through the harness's own endpoint, so the call
is checked, run and traced exactly as the agent's own would be, and only what
the script prints reaches the agent.

The harness says where the endpoint is: TOOLBASE_CALL_FILE names a JSON file
``{"url": ..., "token": ...}``, or TOOLBASE_CALL_URL and TOOLBASE_CALL_TOKEN
give them directly. With neither set, calling from a script is not on.

This file uses the standard library only and imports nothing from toolbase,
so it runs under whatever Python the script does: put its directory on
PYTHONPATH (``tb call --client-path`` prints it). ``toolbase.client``
re-exports it where toolbase itself is installed.
"""
from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request

__all__ = ["call", "call_tool", "tools", "describe", "Result", "ToolError", "NotAvailable"]

ORIGIN_META = "toolbase/origin"
_CALL_LINE = re.compile(r"\n?\[toolbase call (c-[0-9A-Za-z]+)\]\s*$")
_FAILED = ("Error: ", "[MCP Error]")
_TIMEOUT_S = float(os.environ.get("TOOLBASE_CALL_TIMEOUT", "86400"))


class NotAvailable(RuntimeError):
    """No endpoint to call: the harness has not turned calling from scripts on."""


class ToolError(RuntimeError):
    """The tool was called and failed, or could not be called. ``result`` is
    what came back (a ``Result``), when anything did."""

    def __init__(self, message, result=None):
        super().__init__(message)
        self.result = result


class Result(dict):
    """What a tool returned: its JSON object as a dict (``{"result": value}``
    when it returned something else), with ``text`` (the result as the agent
    would read it), ``call_id`` (its id in the trace, or None) and ``failed``."""

    text = ""
    call_id = None
    failed = False


def _endpoint():
    path = os.environ.get("TOOLBASE_CALL_FILE")
    if path:
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            return str(data["url"]), str(data.get("token") or "")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise NotAvailable(f"cannot read TOOLBASE_CALL_FILE ({path}): {exc}") from None
    url = os.environ.get("TOOLBASE_CALL_URL")
    if url:
        return url, os.environ.get("TOOLBASE_CALL_TOKEN", "")
    raise NotAvailable(
        "calling tools from a script is not on here (no TOOLBASE_CALL_FILE or TOOLBASE_CALL_URL); "
        "call the tool directly instead"
    )


_next_id = [0]


def _rpc(method, params):
    url, token = _endpoint()
    _next_id[0] += 1
    body = json.dumps({"jsonrpc": "2.0", "id": _next_id[0], "method": method, "params": params}).encode()
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        # A local endpoint: never through a proxy the environment names.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=_TIMEOUT_S) as response:
            raw = response.read().decode("utf-8", "replace")
            kind = response.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise ToolError(f"the tool endpoint answered {exc.code}: {detail}") from None
    except (urllib.error.URLError, OSError) as exc:
        raise ToolError(f"cannot reach the tool endpoint: {getattr(exc, 'reason', exc)}") from None
    message = None
    if "text/event-stream" in kind:
        for line in raw.splitlines():
            if line.startswith("data:"):
                try:
                    candidate = json.loads(line[5:].strip())
                except ValueError:
                    continue
                if isinstance(candidate, dict) and ("result" in candidate or "error" in candidate):
                    message = candidate
    else:
        try:
            message = json.loads(raw)
        except ValueError:
            message = None
    if not isinstance(message, dict):
        raise ToolError(f"the tool endpoint sent something that is not an answer: {raw[:200]!r}")
    if message.get("error"):
        err = message["error"]
        raise ToolError(str(err.get("message") if isinstance(err, dict) else err))
    return message.get("result") or {}


def tools():
    """The tools this agent may call: [{"name", "description", "input_schema"}]."""
    out, cursor = [], None
    while True:
        page = _rpc("tools/list", {"cursor": cursor} if cursor else {})
        for t in page.get("tools") or []:
            out.append({"name": t.get("name"), "description": t.get("description") or "",
                        "input_schema": t.get("inputSchema") or t.get("input_schema") or {}})
        cursor = page.get("nextCursor")
        if not cursor:
            return out


def _plain(name):
    name = str(name)
    return name[:-4] if name.endswith("Tool") else name


def _resolve(name, listed):
    """The served name for ``name``: itself, or the one tool whose name after
    ``<toolkit>__`` is it (with or without a Tool suffix)."""
    names = [t["name"] for t in listed]
    if name in names:
        return name
    want = _plain(name)
    hits = [n for n in names if _plain(n.split("__", 1)[-1]) == want or _plain(n) == want]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise ToolError(f"no tool named {name!r} is served to this agent (tools() lists them)")
    raise ToolError(f"{name!r} names more than one tool: {', '.join(sorted(hits))}")


def describe(name):
    """One tool's entry from ``tools()``, by its full or short name."""
    listed = tools()
    full = _resolve(name, listed)
    return next(t for t in listed if t["name"] == full)


def _origin():
    """What the script says of itself, for the trace: which program, where
    it ran and its process. Never its arguments: a command line can carry
    values (a key, a password) that the trace removes from a call's own
    arguments."""
    main = sys.modules.get("__main__")
    script = getattr(main, "__file__", None) or (sys.argv[0] if sys.argv and sys.argv[0] else None)
    return {"kind": "script", "script": os.path.abspath(script) if script else None,
            "pid": os.getpid(), "cwd": os.getcwd()}


_resolved = {}


def call(tool, /, **arguments):
    """Call a tool with its arguments by name and return its ``Result``:
    ``call("ComputeWidth", mass=30)``. ``tool`` is the tool's name as the
    agent sees it, or its short name; it is positional, so a tool's own
    argument may be called ``tool`` or ``name``. A tool that fails raises
    ``ToolError``, so a loop stops at the first failure. ``call_tool`` takes
    the arguments as a mapping and can return a failed result instead."""
    return call_tool(tool, arguments)


def call_tool(tool, arguments=None, *, check=True):
    """``call`` with the arguments as a mapping, whatever their names.
    ``check=False`` returns a failed result (``result.failed``) instead of
    raising ``ToolError``."""
    arguments = dict(arguments or {})
    if tool not in _resolved:
        _resolved[tool] = _resolve(tool, tools())
    answer = _rpc("tools/call", {"name": _resolved[tool], "arguments": arguments,
                                 "_meta": {ORIGIN_META: _origin()}})
    text = "\n".join(c.get("text", "") for c in answer.get("content") or []
                     if isinstance(c, dict) and c.get("type") == "text")
    found = _CALL_LINE.search(text)
    body = text[: found.start()] if found else text
    try:
        value = json.loads(body)
    except ValueError:
        value = body
    result = Result(value if isinstance(value, dict) else {"result": value})
    result.text, result.call_id = body, (found.group(1) if found else None)
    # The endpoint says whether the call failed (the judgement the trace
    # records). A tool that answered, but with an account of its own failure
    # ({"status": "error"}, {"ok": false}, "Error: ..."), counts too: a loop
    # should not carry on past either.
    result.failed = bool(answer.get("isError") or answer.get("is_error")) or body.startswith(_FAILED) or (
        isinstance(value, dict) and (value.get("status") == "error" or value.get("ok") is False))
    if result.failed and check:
        raise ToolError(f"{tool} failed: {body.strip()[:600]}", result)
    return result
