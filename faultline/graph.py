"""Build the code graph of a Go repository in a Relate store."""
import json
import os
import subprocess
from pathlib import Path

import relate

from .history import is_cosmetic, read_commits
from .names import canonical, short
from .testrun import Failure, run_tests

GOGRAPH = Path(__file__).parent / "gograph"

SCHEMA = """\
Nodes
  (:Package  {path})
  (:File     {path})                                   path relative to the repo root
  (:Function {id, key, short, name, recv, pkg, file, start, end, test})
                                                       id is the go/types name, e.g. (*example.com/m/pkg.T).Method;
                                                       short is readable, e.g. (*pkg.T).Method; test = true for TestXxx
  (:Var      {id})                                     package-level variable
  (:Commit   {sha, short, author, date, subject, order, root})   order 0 = newest; root = the initial commit
  (:Failure  {id, test, package, summary, output})     a test that failed in the last run

Relationships
  (:Package)-[:CONTAINS]->(:File)-[:DEFINES]->(:Function)
  (:Function)-[:CALLS {kind}]->(:Function)       kind: 'call' (direct call), 'ref' (function value taken),
                                                 'dynamic' (may run through a handler table, see via)
  (:Function)-[:READS]->(:Var)   (:Function)-[:WRITES]->(:Var)
  (:Commit)-[:CHANGED {added, removed, cosmetic, diff}]->(:Function)   cosmetic = only comments/formatting
  (:Commit)-[:TOUCHED]->(:File)
  (:Failure)-[:FAILED_IN]->(:Function)           the test function itself
  (:Failure)-[:POINTS_AT {file, line}]->(:Function)   a file:line printed in the failure output
  (:Failure)-[:IN_STACK {depth}]->(:Function)    a frame of a panic stack trace
"""


def extract(repo: str) -> dict:
    """Run the Go helper; it needs a Go toolchain, which the repo needs anyway."""
    out = subprocess.run(["go", "run", ".", os.path.abspath(repo)], cwd=GOGRAPH,
                         capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


def _batches(rows, n=500):
    for i in range(0, len(rows), n):
        yield rows[i:i + n]


def build(repo: str, store: str, commits: int = 30, tests: bool = True, run: str | None = None,
          failures: list[Failure] | None = None, log=print) -> dict:
    data = extract(repo)
    for k in ("packages", "funcs", "edges", "var_uses"):
        data[k] = data.get(k) or []
    if data.get("errors"):
        log(f"  warning  {len(data['errors'])} type-check errors, the call graph may be incomplete: {data['errors'][0]}")
    funcs = data["funcs"]
    ids = {f["id"] for f in funcs}
    log(f"  parsed   {len(data['packages'])} packages, {len(funcs)} functions")

    history = read_commits(repo, funcs, limit=commits)
    log(f"  history  {len(history)} commits, {sum(len(c.changes) for c in history)} function changes")

    if failures is None:
        failures = run_tests(repo, run=run) if tests else []
    log(f"  tests    {len(failures)} failing")

    db = relate.connect(store)
    db.execute("MATCH (n) DETACH DELETE n")
    for label, prop in [("Function", "id"), ("Function", "key"), ("Commit", "sha"), ("File", "path"),
                        ("Var", "id"), ("Package", "path")]:
        db.execute(f"CREATE INDEX {label.lower()}_{prop} IF NOT EXISTS FOR (n:{label}) ON (n.{prop})")

    db.execute("UNWIND $rows AS r CREATE (:Package {path: r})", {"rows": data["packages"]})
    files = sorted({f["file"] for f in funcs} | {p for c in history for p in c.files})
    db.execute("UNWIND $rows AS r CREATE (:File {path: r})", {"rows": files})
    fn_rows = [dict(f, key=canonical(f["id"]), short=short(f["id"]), recv=f.get("recv", "")) for f in funcs]
    for b in _batches(fn_rows):
        db.execute("UNWIND $rows AS r CREATE (:Function {id: r.id, key: r.key, short: r.short, name: r.name, "
                   "recv: r.recv, pkg: r.pkg, file: r.file, start: r.start, end: r.end, test: r.test})",
                   {"rows": b})
    db.execute("UNWIND $rows AS r MATCH (p:Package {path: r.pkg}), (f:File {path: r.file}) MERGE (p)-[:CONTAINS]->(f)",
               {"rows": [{"pkg": f["pkg"], "file": f["file"]} for f in funcs]})
    for b in _batches([{"file": f["file"], "id": f["id"]} for f in funcs]):
        db.execute("UNWIND $rows AS r MATCH (f:File {path: r.file}), (fn:Function {id: r.id}) CREATE (f)-[:DEFINES]->(fn)",
                   {"rows": b})

    # Calls between functions of this module (the standard library is left out).
    edges = [e for e in data["edges"] if e["from"] in ids and e["to"] in ids and e["from"] != e["to"]]
    # Dynamic dispatch through package-level tables: if init() puts handlers
    # into `commands` and dispatch() reads `commands`, dispatch may call any of them.
    readers, writers = {}, {}
    for u in data["var_uses"]:
        (writers if u["write"] else readers).setdefault(u["var"], set()).add(u["func"])
    refs = {}
    for e in edges:
        if e["kind"] == "ref":
            refs.setdefault(e["from"], set()).add(e["to"])
    dynamic = []
    for var, ws in writers.items():
        targets = set().union(*(refs.get(w, set()) for w in ws))
        for r in readers.get(var, set()) - ws:
            dynamic += [{"from": r, "to": t, "kind": "dynamic", "via": var} for t in targets if t != r]
    all_edges = [dict(e, via="") for e in edges] + dynamic
    for b in _batches(all_edges):
        db.execute("UNWIND $rows AS r MATCH (a:Function {id: r.from}), (b:Function {id: r.to}) "
                   "CREATE (a)-[:CALLS {kind: r.kind, via: r.via}]->(b)", {"rows": b})
    log(f"  graph    {len(edges)} calls/refs + {len(dynamic)} dynamic-dispatch edges")

    vars_ = sorted({u["var"] for u in data["var_uses"]})
    db.execute("UNWIND $rows AS r CREATE (:Var {id: r})", {"rows": vars_})
    uses = [u for u in data["var_uses"] if u["func"] in ids]
    for rel, write in (("WRITES", True), ("READS", False)):
        db.execute(f"UNWIND $rows AS r MATCH (f:Function {{id: r.func}}), (v:Var {{id: r.var}}) MERGE (f)-[:{rel}]->(v)",
                   {"rows": [u for u in uses if u["write"] == write]})

    db.execute("UNWIND $rows AS r CREATE (:Commit {sha: r.sha, short: r.short, author: r.author, date: r.date, "
               "subject: r.subject, order: r.order, root: r.root})",
               {"rows": [{"sha": c.sha, "short": c.sha[:7], "author": c.author, "date": c.date,
                          "subject": c.subject, "order": c.order, "root": c.root} for c in history]})
    changed = [{"sha": c.sha, "id": fid, "added": ch["added"], "removed": ch["removed"],
                "cosmetic": is_cosmetic(ch["lines"]), "diff": "\n".join(ch["lines"])[:2000]}
               for c in history for fid, ch in c.changes.items() if fid in ids]
    for b in _batches(changed):
        db.execute("UNWIND $rows AS r MATCH (c:Commit {sha: r.sha}), (f:Function {id: r.id}) "
                   "CREATE (c)-[:CHANGED {added: r.added, removed: r.removed, cosmetic: r.cosmetic, diff: r.diff}]->(f)", {"rows": b})
    touched = [{"sha": c.sha, "path": p} for c in history for p in c.files]
    db.execute("UNWIND $rows AS r MATCH (c:Commit {sha: r.sha}), (f:File {path: r.path}) CREATE (c)-[:TOUCHED]->(f)",
               {"rows": touched})

    _load_failures(db, failures, funcs)
    db.close()  # checkpoints the store to disk
    return {"functions": len(funcs), "edges": len(all_edges), "commits": len(history), "failures": len(failures)}


def _load_failures(db, failures, funcs):
    by_base = {}
    for f in funcs:
        by_base.setdefault(os.path.basename(f["file"]), []).append(f)
    by_key = {canonical(f["id"]): f["id"] for f in funcs}
    for fl in failures:
        fid = f"{fl.package}.{fl.test}"
        db.execute("CREATE (:Failure {id: $id, test: $test, package: $pkg, summary: $summary, output: $output})",
                   {"id": fid, "test": fl.test, "pkg": fl.package, "summary": fl.summary, "output": fl.output[:4000]})
        db.execute("MATCH (x:Failure {id: $id}), (t:Function {id: $tid}) CREATE (x)-[:FAILED_IN]->(t)",
                   {"id": fid, "tid": fid})
        seen = set()
        for base, line in fl.locations:
            for f in by_base.get(base, []):
                if f["start"] <= line <= f["end"] and (f["id"], line) not in seen:
                    seen.add((f["id"], line))
                    db.execute("MATCH (x:Failure {id: $id}), (fn:Function {id: $fn}) "
                               "CREATE (x)-[:POINTS_AT {file: $file, line: $line}]->(fn)",
                               {"id": fid, "fn": f["id"], "file": base, "line": line})
        for depth, key in enumerate(fl.frames):
            if key in by_key:
                db.execute("MATCH (x:Failure {id: $id}), (fn:Function {id: $fn}) CREATE (x)-[:IN_STACK {depth: $d}]->(fn)",
                           {"id": fid, "fn": by_key[key], "d": depth})
