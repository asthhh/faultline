"""Draw the evidence for a failure as a picture, straight from the Relate store.

    python demo/draw_evidence.py demo/ember-demo.rl demo/evidence.png
Needs Graphviz (`dot`) on PATH.
"""
import subprocess
import sys

import relate

from faultline import trace

store, out = sys.argv[1], sys.argv[2]
with relate.connect(store) as db:
    fail = trace.failures(db)[0]
    res = trace.suspects(db, fail["id"])
    top = res["suspects"][0]
    runtime = list(db.execute(
        "MATCH p = SHORTEST 1 (t:Function {name: $test})-[:CALLS]->+(h:Function {name: 'handle'}) "
        "MATCH q = SHORTEST 1 (h)-[:CALLS]->+(f:Function {id: $fid}) "
        "RETURN [n IN nodes(p) | n.short] + tail([n IN nodes(q) | n.short]) AS path, "
        "[r IN relationships(p) | r.kind] + [r IN relationships(q) | r.kind] AS kinds",
        {"test": fail["test"], "fid": top["id"]}))[0]
    handlers = list(db.execute(
        "MATCH (d:Function {short: $d})-[:CALLS {kind: 'dynamic'}]->(h) RETURN count(h) AS n",
        {"d": runtime["path"][-2]}))[0]["n"]
    others = [s for s in res["suspects"][1:3]]

E = lambda s: s.replace('"', '\\"')
lines = ['digraph G {', 'rankdir=TB; bgcolor="#0d1117"; pad=0.5; nodesep=0.6; ranksep=0.42; ratio=compress;',
         'node [fontname="DejaVu Sans Mono", fontsize=13, style="rounded,filled", shape=box, color="#30363d", '
         'fillcolor="#161b22", fontcolor="#c9d1d9", penwidth=1.4];',
         'edge [color="#8b949e", fontname="DejaVu Sans", fontsize=11, fontcolor="#8b949e", penwidth=1.4];']
lines.append(f'fail [label="✗ {E(fail["test"])}\\n{E(fail["summary"].split(": ", 1)[-1])}", '
             'fillcolor="#3d1d20", color="#ff7b72", fontcolor="#ffa198"];')
for i, name in enumerate(runtime["path"]):
    style = ', fillcolor="#3a2a14", color="#f0883e", fontcolor="#ffd8b5", penwidth=2.4' if i == len(runtime["path"]) - 1 else ""
    lines.append(f'n{i} [label="{E(name)}"{style}];')
lines.append('fail -> n0 [label="FAILED_IN", color="#ff7b72", fontcolor="#ff7b72"];')
for i, kind in enumerate(runtime["kinds"]):
    attrs = 'style=dashed, color="#d2a8ff", fontcolor="#d2a8ff", label="CALLS (dynamic,\\nvia commands table)"' \
        if kind == "dynamic" else 'label="CALLS"'
    lines.append(f'n{i} -> n{i + 1} [{attrs}];')
lines.append(f'more [label="+{handlers - 1} other\\nhandlers", shape=plaintext, style="", fontcolor="#6e7681"];')
lines.append(f'n{len(runtime["path"]) - 2} -> more [style=dotted, color="#6e7681", arrowhead=none];')
lines.append(f'c0 [label="commit {top["commit"]}\\n{E(top["subject"])}\\n\\n+ {E(top["diff"].splitlines()[-1][1:].split("//")[0].strip())}", '
             'shape=note, fillcolor="#1f2d1f", color="#3fb950", fontcolor="#aff5b4"];')
lines.append(f'c0 -> n{len(runtime["path"]) - 1} [label="  CHANGED\\n  score {top["score"]}", color="#3fb950", fontcolor="#3fb950", penwidth=2.4];')
for j, s in enumerate(others):
    lines.append(f'o{j} [label="{E(s["fn"])}", fillcolor="#161b22", fontcolor="#6e7681"];')
    lines.append(f'oc{j} [label="commit {s["commit"]}\\n{E(s["subject"])}", shape=note, fillcolor="#161b22", '
                 'color="#30363d", fontcolor="#6e7681"];')
    lines.append(f'oc{j} -> o{j} [label="CHANGED · {s["score"]}", color="#484f58", fontcolor="#6e7681"];')
lines.append(f'{{rank=same; c0; n{len(runtime["path"]) - 1};}}')
lines.append('{rank=same; ' + " ".join(f"oc{j};" for j in range(len(others))) + '}')
lines.append('}')
subprocess.run(["dot", "-Tpng", "-Gdpi=150", "-o", out], input="\n".join(lines), text=True, check=True)
print("wrote", out)
