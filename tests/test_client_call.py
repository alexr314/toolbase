"""Calling served tools from a script: the standard-library client, `tb call`, and the trace's origin."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from click.testing import CliRunner

from toolbase import client
from toolbase._client import toolbase_client
from toolbase.cli import main as cli
from toolbase.trace import Trace, build_call_record, current_origin, origin, read_jsonl
from toolbase.trace.capture import CallCapture

TOOLS = [
    {"name": "kit__ComputeWidthTool", "description": "A width.\nMore.", "inputSchema": {"type": "object", "properties": {"mass": {"type": "number"}}}},
    {"name": "kit__Echo", "description": "Says it back.", "inputSchema": {"type": "object"}},
    {"name": "other__Echo", "description": "Says it back too.", "inputSchema": {"type": "object"}},
]


class _Endpoint(BaseHTTPRequestHandler):
    seen: list = []
    sse = False

    def log_message(self, *a):  # quiet
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).seen.append((self.headers.get("Authorization"), request))
        if self.headers.get("Authorization") != "Bearer good":
            self.send_response(401); self.end_headers(); self.wfile.write(b"no"); return
        params = request.get("params") or {}
        if request["method"] == "tools/list":
            result = {"tools": TOOLS}
        else:
            name, args = params["name"], params.get("arguments") or {}
            if name == "kit__ComputeWidthTool":
                if args.get("mass", 0) < 0:
                    text, bad = json.dumps({"status": "error", "message": "negative mass"}), False
                else:
                    text, bad = json.dumps({"status": "ok", "width": 2.0 * args["mass"]}) + "\n[toolbase call c-abc123]", False
            elif name == "kit__Echo":
                text, bad = str(args.get("say", "")), bool(args.get("fail"))
            else:
                text, bad = "Error: nothing here", False
            result = {"content": [{"type": "text", "text": text}], "isError": bad}
        answer = {"jsonrpc": "2.0", "id": request["id"], "result": result}
        if type(self).sse:
            body = ("event: message\ndata: " + json.dumps(answer) + "\n\n").encode()
            kind = "text/event-stream"
        else:
            body, kind = json.dumps(answer).encode(), "application/json"
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def endpoint(monkeypatch, tmp_path):
    _Endpoint.seen, _Endpoint.sse = [], False
    server = HTTPServer(("127.0.0.1", 0), _Endpoint)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    where = tmp_path / "call.json"
    where.write_text(json.dumps({"url": f"http://127.0.0.1:{server.server_port}/mcp", "token": "good"}))
    monkeypatch.setenv("TOOLBASE_CALL_FILE", str(where))
    monkeypatch.delenv("TOOLBASE_CALL_URL", raising=False)
    monkeypatch.setattr(toolbase_client, "_resolved", {})
    yield where
    server.shutdown()


def test_a_script_calls_a_tool_by_its_short_name_and_reads_its_result(endpoint):
    out = client.call("ComputeWidth", mass=30)
    assert out == {"status": "ok", "width": 60.0} and out["width"] == 60.0
    assert out.call_id == "c-abc123" and not out.failed and "toolbase call" not in out.text
    sent = _Endpoint.seen[-1][1]["params"]
    assert sent["name"] == "kit__ComputeWidthTool" and sent["arguments"] == {"mass": 30}
    said = sent["_meta"]["toolbase/origin"]
    assert said["kind"] == "script" and said["pid"] > 0 and set(said) == {"kind", "script", "pid", "cwd"}
    # The tools are listed once to find the name, not again for the next call.
    client.call("ComputeWidth", mass=1)
    assert [r["method"] for _, r in _Endpoint.seen].count("tools/list") == 1
    _Endpoint.sse = True                                  # an endpoint that answers as an event stream
    assert client.call("kit__ComputeWidthTool", mass=2)["width"] == 4.0


def test_a_failed_tool_stops_the_script(endpoint):
    with pytest.raises(client.ToolError, match="negative mass") as caught:
        client.call("ComputeWidth", mass=-1)
    assert caught.value.result["status"] == "error" and caught.value.result.failed
    with pytest.raises(client.ToolError):
        client.call("kit__Echo", say="x", fail=True)       # the endpoint's own error flag
    assert client.call_tool("kit__Echo", {"say": "x", "fail": True}, check=False).failed
    said = client.call("kit__Echo", say="plain words")      # not JSON: kept as text
    assert said == {"result": "plain words"} and said.text == "plain words" and said.call_id is None
    with pytest.raises(client.ToolError, match="more than one tool"):
        client.call("Echo")
    with pytest.raises(client.ToolError, match="no tool named"):
        client.call("Absent")


def test_tools_are_listed_and_described(endpoint):
    assert [t["name"] for t in client.tools()] == [t["name"] for t in TOOLS]
    assert client.describe("ComputeWidth")["input_schema"]["properties"] == {"mass": {"type": "number"}}


def test_without_an_endpoint_it_says_so(monkeypatch, tmp_path):
    monkeypatch.delenv("TOOLBASE_CALL_FILE", raising=False)
    monkeypatch.delenv("TOOLBASE_CALL_URL", raising=False)
    with pytest.raises(client.NotAvailable, match="not on here"):
        client.tools()
    monkeypatch.setenv("TOOLBASE_CALL_FILE", str(tmp_path / "absent.json"))
    with pytest.raises(client.NotAvailable, match="cannot read"):
        client.tools()


def test_a_wrong_token_and_a_dead_endpoint_are_errors(endpoint, monkeypatch):
    data = json.loads(endpoint.read_text())
    endpoint.write_text(json.dumps({**data, "token": "bad"}))
    with pytest.raises(client.ToolError, match="401"):
        client.tools()
    monkeypatch.delenv("TOOLBASE_CALL_FILE")
    monkeypatch.setenv("TOOLBASE_CALL_URL", "http://127.0.0.1:9/mcp")
    with pytest.raises(client.ToolError, match="cannot reach"):
        client.tools()


def test_the_client_runs_alone_under_any_python(endpoint, tmp_path):
    """The module imports nothing from toolbase: a script under another interpreter puts its directory on
    PYTHONPATH and imports it by its own name."""
    where = CliRunner().invoke(cli, ["call", "--client-path"]).output.strip()
    assert (Path(where) / "toolbase_client.py").is_file()
    script = tmp_path / "scan.py"
    script.write_text("from toolbase_client import call\nprint(sum(call('ComputeWidth', mass=m)['width'] for m in (1, 2, 3)))\n")
    env = {"PYTHONPATH": where, "TOOLBASE_CALL_FILE": str(endpoint), "PATH": "/usr/bin:/bin"}
    done = subprocess.run([sys.executable, "-S", "-E", "-c",
                           f"import sys; sys.path.insert(0, {where!r}); exec(open({str(script)!r}).read())"],
                          env=env, capture_output=True, text=True)
    assert done.stdout.strip() == "12.0", done.stderr
    import ast
    tree = ast.parse((Path(where) / "toolbase_client.py").read_text())
    imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names} | {
        (n.module or "").split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert imported <= {"__future__", "json", "os", "re", "sys", "urllib"}, imported


def test_tb_call_from_a_shell(endpoint):
    run = CliRunner(mix_stderr=False) if "mix_stderr" in CliRunner.__init__.__code__.co_varnames else CliRunner()
    listed = run.invoke(cli, ["call", "--list"])
    assert listed.exit_code == 0 and "kit__ComputeWidthTool\tA width." in listed.output
    shown = run.invoke(cli, ["call", "--describe", "ComputeWidth"])
    assert shown.exit_code == 0 and '"mass"' in shown.output
    ok = run.invoke(cli, ["call", "ComputeWidth", '{"mass": 5}'])
    assert ok.exit_code == 0 and json.loads(ok.stdout.strip().splitlines()[0]) == {"status": "ok", "width": 10.0}
    piped = run.invoke(cli, ["call", "ComputeWidth", "-"], input='{"mass": 7}')
    assert piped.exit_code == 0 and '"width": 14.0' in piped.stdout
    bad = run.invoke(cli, ["call", "ComputeWidth", '{"mass": -1}'])
    assert bad.exit_code == 1 and "negative mass" in bad.stdout
    assert run.invoke(cli, ["call", "ComputeWidth", "not json"]).exit_code == 2
    assert run.invoke(cli, ["call"]).exit_code == 2


def test_the_trace_says_which_calls_a_script_made(tmp_path):
    """A harness wraps a script's call in trace.origin; the record carries it. The agent's own calls have none,
    and their records are as they always were."""
    plain = build_call_record(id="c-1", agent="ag-1", toolkit="kit", version="1", tool="T", args={}, ok=True,
                              error=None, result="r", ts_start="a", ts_end="b", files=[])
    assert "origin" not in plain and list(plain)[-1] == "parent"
    assert current_origin() is None
    trace = Trace(tmp_path / "trace", agent="ag-1")
    with origin({"kind": "script", "script": "/w/scan.py", "argv": ["scan.py", "--key", "SECRET_MARKER"], "pid": 12,
                 "cwd": "/w", "anything": {"else": "SECRET_MARKER"}}):
        assert current_origin()["kind"] == "script"
        scripted = CallCapture(trace, toolkit="kit", tool="T", version="1", base=None)
    direct = CallCapture(trace, toolkit="kit", tool="T", version="1", base=None)
    for capture in (scripted, direct):
        capture.reached = True
        capture.finish({}, "fine")
    first, second = read_jsonl(trace.dir / "calls.jsonl")
    assert first["origin"] == {"kind": "script", "script": "/w/scan.py", "cwd": "/w", "pid": 12}
    assert "SECRET_MARKER" not in json.dumps(first)             # a command line is never kept
    assert "origin" not in second
    with origin(None):
        assert current_origin() is None


def test_a_tools_own_argument_may_have_any_name(endpoint):
    """`name`, `tool`, `check` and `_check` are arguments some tool takes: none is the client's."""
    client.call("kit__Echo", name="example", tool="t", check="c", _check=1, say="hello")
    assert _Endpoint.seen[-1][1]["params"]["arguments"] == {"name": "example", "tool": "t", "check": "c", "_check": 1, "say": "hello"}
    client.call_tool("kit__Echo", {"name": "example", "arguments": [1], "check": False})
    assert _Endpoint.seen[-1][1]["params"]["arguments"] == {"name": "example", "arguments": [1], "check": False}
    done = CliRunner().invoke(cli, ["call", "kit__Echo", '{"name": "example", "say": "from the shell"}'])
    assert done.exit_code == 0 and "from the shell" in done.output
    assert _Endpoint.seen[-1][1]["params"]["arguments"]["name"] == "example"


def test_a_value_on_the_command_line_does_not_reach_the_request(endpoint, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["tb", "call", "kit__Echo", '{"api_key": "SECRET_MARKER"}'])
    client.call_tool("kit__Echo", {"say": "x"})
    assert "SECRET_MARKER" not in json.dumps(_Endpoint.seen[-1][1]["params"]["_meta"])


# ── whether a forwarded call failed, for a harness that relays a script's call ──


def _forwarder(tmp_path, trace):
    import runpy

    helper = runpy.run_path(str(Path(__file__).with_name("test_trace.py")))
    return helper["_orch"](tmp_path, trace, result="plain words, a real result")


@pytest.mark.parametrize("traced", [False, True])
def test_the_forwarder_says_whether_a_call_failed(tmp_path, traced):
    """The forwarder answers a failure with text, for an agent to read. A harness relaying a script's call
    needs the fact: the same one the trace records, with tracing on or off."""
    from toolbase.serve.orchestrator import ToolkitState
    from toolbase.serve.outcome import capture_outcome

    trace = Trace(tmp_path / "trace", agent="ag-1") if traced else None
    orch, forward, upstream = _forwarder(tmp_path, trace)

    def run():
        with capture_outcome() as outcome:
            text = forward("Tool", {})
        return outcome, text

    def last_ok():
        return read_jsonl(trace.calls_path)[-1]["ok"] if traced else None

    outcome, text = run()                                              # a real result, which is plain text
    assert outcome.ok is True and outcome.error is None and "plain words" in text
    assert last_ok() in (True, None)

    upstream.call_tool.side_effect = ValueError("bad input")           # the toolkit raised
    outcome, text = run()
    assert outcome.ok is False and "bad input" in outcome.error and "failed after" in text
    assert last_ok() in (False, None)

    upstream.call_tool.side_effect = None
    upstream.call_tool.return_value = "Error: the tool refused"        # the tool's own failure, as text
    outcome, text = run()
    assert outcome.ok is False and last_ok() in (False, None)

    upstream.call_tool.return_value = "fine"
    for state in (ToolkitState.FAILED, ToolkitState.CRASHED, ToolkitState.STARTING):
        orch._runtimes["demo"].state = state                           # never reached the toolkit
        orch._schedule_restart = lambda rt: None
        outcome, text = run()
        assert outcome.ok is False and text.startswith("Tool unavailable"), state
        assert last_ok() in (False, None)
    orch._runtimes["demo"].state = ToolkitState.READY
    outcome, text = run()
    assert outcome.ok is True

    assert forward("Tool", {}) is not None                             # with nobody asking, nothing changes
    with capture_outcome() as untouched:
        pass
    assert untouched.ok is None
