"""Tools an agent (LLM or coding agent) uses to investigate a failure.

Every tool is read-only: the graph is evidence, the agent must not edit it.
"""
import json
import re
import subprocess
from pathlib import Path

from . import trace

WRITE = re.compile(r"\b(CREATE|MERGE|DELETE|DETACH|SET|REMOVE|DROP|LOAD|CALL)\b", re.I)


def run_cypher(db, query: str, limit: int = 50) -> str:
    if WRITE.search(query):
        return "error: only read queries (MATCH ... RETURN) are allowed"
    try:
        rows = list(db.execute(query))
    except Exception as e:  # the agent sees the error and can fix its query
        return f"error: {e}"
    more = f"\n... {len(rows) - limit} more rows" if len(rows) > limit else ""
    return json.dumps(rows[:limit], default=str, ensure_ascii=False) + more


def read_function(db, repo: str, func: str) -> str:
    rows = list(db.execute("MATCH (f:Function) WHERE f.id = $q OR f.short = $q OR f.name = $q "
                           "RETURN f.id AS id, f.file AS file, f.start AS start, f.end AS end LIMIT 3", {"q": func}))
    if not rows:
        return f"error: no function {func!r}; use the short name, e.g. (*store.DB).Get or server.cmdTTL"
    out = []
    for r in rows:
        src = (Path(repo) / r["file"]).read_text().splitlines()[r["start"] - 1:r["end"]]
        body = "\n".join(f"{r['start'] + i:5d}  {l}" for i, l in enumerate(src))
        out.append(f"// {r['id']}  ({r['file']}:{r['start']})\n{body}")
    return "\n\n".join(out)[:6000]


def git_show(repo: str, commit: str, path: str | None = None) -> str:
    if not re.fullmatch(r"[0-9a-fA-F]{4,40}", commit):
        return "error: commit must be a hex sha"
    args = ["git", "show", "--stat", "-p", "--no-color", commit]
    if path:
        args += ["--", path]
    out = subprocess.run(args, cwd=repo, capture_output=True, text=True).stdout
    return out[:6000] or "error: no such commit"


def suggest(db, failure_id: str) -> str:
    r = trace.suspects(db, failure_id)
    return json.dumps({"reachable": r["reachable"],
                       "suspects": [{k: s[k] for k in ("fn", "commit", "subject", "hops", "score", "why")}
                                    for s in r["suspects"]],
                       "commits": r["commits"]}, ensure_ascii=False)


SPECS = [
    {"name": "run_cypher",
     "description": "Run a read-only Cypher query on the code graph and get JSON rows back.",
     "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}},
    {"name": "read_function",
     "description": "Source code of a function, by id, short name (e.g. server.cmdTTL) or plain name.",
     "parameters": {"type": "object", "properties": {"function": {"type": "string"}}, "required": ["function"]}},
    {"name": "git_show",
     "description": "The diff of a commit, optionally limited to one file path.",
     "parameters": {"type": "object", "properties": {"commit": {"type": "string"}, "path": {"type": "string"}},
                    "required": ["commit"]}},
    {"name": "suggest_suspects",
     "description": "faultline's heuristic ranking of recent changes the failing test can reach. A starting point, not proof.",
     "parameters": {"type": "object", "properties": {"failure_id": {"type": "string"}}, "required": ["failure_id"]}},
]


def call(name: str, args: dict, db, repo: str) -> str:
    if name == "run_cypher":
        return run_cypher(db, args.get("query", ""))
    if name == "read_function":
        return read_function(db, repo, args.get("function", ""))
    if name == "git_show":
        return git_show(repo, args.get("commit", ""), args.get("path"))
    if name == "suggest_suspects":
        return suggest(db, args.get("failure_id", ""))
    return f"error: unknown tool {name}"
