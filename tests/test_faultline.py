"""End-to-end tests on a tiny Go module built in a temp dir.

Needs go and git on PATH. Run with: python -m pytest tests
"""
import json
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import relate

from faultline import agent, graph, names, testrun, trace

pytestmark = pytest.mark.skipif(not shutil.which("go") or not shutil.which("git"), reason="needs go and git")

GO_MOD = "module example.com/calc\n\ngo 1.22\n"
CALC_V1 = """package calc

var ops = map[string]func(int, int) int{}

func init() {
	ops["add"] = add
	ops["mul"] = mul
}

func add(a, b int) int { return a + b }

func mul(a, b int) int { return a * b }

func Apply(op string, a, b int) int { return ops[op](a, b) }

func Twice(x int) int { return Apply("add", x, x) }
"""
TEST = """package calc

import "testing"

func TestTwice(t *testing.T) {
	if got := Twice(21); got != 42 {
		t.Fatalf("Twice(21): got %d, want 42", got)
	}
}

func TestMul(t *testing.T) {
	if got := Apply("mul", 6, 7); got != 42 {
		t.Fatalf("mul: got %d, want 42", got)
	}
}
"""


def sh(cwd, *args):
    subprocess.run(args, cwd=cwd, check=True, capture_output=True)


@pytest.fixture(scope="module")
def repo(tmp_path_factory):
    d = tmp_path_factory.mktemp("calc")
    (d / "go.mod").write_text(GO_MOD)
    (d / "calc.go").write_text(CALC_V1)
    (d / "calc_test.go").write_text(TEST)
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    os.environ.update(env)
    sh(d, "git", "init", "-q")
    sh(d, "git", "add", ".")
    sh(d, "git", "commit", "-qm", "calc")
    # bug: add subtracts (reached from TestTwice only through the ops table)
    (d / "calc.go").write_text(CALC_V1.replace("return a + b", "return a - b"))
    sh(d, "git", "commit", "-qam", "refactor add")
    # newer, harmless change in a function TestTwice also reaches
    (d / "calc.go").write_text((d / "calc.go").read_text().replace('Apply("add", x, x)', 'Apply("add", x, x) /* doubles */'))
    sh(d, "git", "commit", "-qam", "comment Twice")
    return d


@pytest.fixture(scope="module")
def store(repo, tmp_path_factory):
    path = str(tmp_path_factory.mktemp("store") / "calc.rl")
    stats = graph.build(str(repo), path, log=lambda *_: None)
    assert stats["failures"] == 1
    return path


def test_names_roundtrip():
    assert names.canonical("(*example.com/m/pkg.T).Get") == "example.com/m/pkg.T.Get"
    assert names.canonical_from_trace("example.com/m/pkg.(*T).Get(0xc000, 0x1)") == "example.com/m/pkg.T.Get"
    assert names.canonical_from_trace("example.com/m/pkg.F.func1()") == "example.com/m/pkg.F"
    assert names.short("(*example.com/m/pkg.T).Get") == "(*pkg.T).Get"


def test_cosmetic_changes():
    from faultline.history import is_cosmetic
    assert is_cosmetic(["-\treturn x  ", "+\treturn x // why"])
    assert not is_cosmetic(["-\treturn (ms + 500) / 1000", "+\treturn (ms - 1) / 1000 // round down"])


def test_dynamic_dispatch_edge(store):
    with relate.connect(store) as db:
        rows = list(db.execute("MATCH (a:Function {name: 'Apply'})-[r:CALLS {kind: 'dynamic'}]->(b) RETURN b.name AS n ORDER BY n"))
        rows = list(rows)
    assert [r["n"] for r in rows] == ["add", "mul"]


def test_trace_blames_the_bug_not_the_newest_commit(store):
    with relate.connect(store) as db:
        fails = trace.failures(db)
        result = trace.suspects(db, fails[0]["id"])
    assert [f["test"] for f in fails] == ["TestTwice"]
    assert result["suspects"][0]["name"] == "add"
    assert result["commits"][0]["subject"] == "refactor add"
    assert "⇢" in trace.render_path(result["suspects"][0]["path"], result["suspects"][0]["kinds"])


def test_parse_panic_frames():
    stream = "\n".join(json.dumps(e) for e in [
        {"Action": "output", "Package": "example.com/m", "Test": "TestX", "Output": "panic: boom\n"},
        {"Action": "output", "Package": "example.com/m", "Test": "TestX",
         "Output": "example.com/m/store.(*DB).Get(0xc0001)\n"},
        {"Action": "fail", "Package": "example.com/m", "Test": "TestX"},
    ])
    [f] = testrun.parse_events(stream)
    assert f.frames == ["example.com/m/store.DB.Get"]


class FakeLLM(BaseHTTPRequestHandler):
    """Speaks just enough of the chat-completions protocol: one tool call, then an answer."""
    requests = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeLLM.requests.append(body)
        if not any(m["role"] == "tool" for m in body["messages"]):
            msg = {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_1", "type": "function",
                "function": {"name": "run_cypher", "arguments": json.dumps(
                    {"query": "MATCH (c:Commit)-[:CHANGED]->(f:Function {name: 'add'}) RETURN c.subject AS s ORDER BY c.order"})}}]}
        else:
            tool_out = [m for m in body["messages"] if m["role"] == "tool"][-1]["content"]
            msg = {"role": "assistant", "content": f"Cause: refactor add. Evidence: {tool_out}"}
        data = json.dumps({"choices": [{"message": msg}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


def test_agent_loop_runs_tools(store, repo):
    srv = HTTPServer(("127.0.0.1", 0), FakeLLM)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with relate.connect(store) as db:
            fid = trace.failures(db)[0]["id"]
            answer = agent.run(db, str(repo), fid, f"http://127.0.0.1:{srv.server_port}", "k", "fake",
                               log=lambda *_: None)
    finally:
        srv.shutdown()
    assert "refactor add" in answer
    assert FakeLLM.requests[0]["tools"][0]["function"]["name"] == "run_cypher"
    assert FakeLLM.requests[-1]["messages"][-1]["role"] == "tool"


def test_cypher_tool_is_read_only(store):
    from faultline import tools
    with relate.connect(store) as db:
        assert tools.run_cypher(db, "MATCH (n) DETACH DELETE n").startswith("error")
        assert '"n"' in tools.run_cypher(db, "MATCH (f:Function) RETURN count(f) AS n")
