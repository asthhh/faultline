"""Rank the changes most likely to have broken a failing test.

The idea: a test can only be broken by code it can reach. So, in the graph,
walk from the failing test along CALLS edges (shortest path to every
reachable function), keep the functions that recent commits CHANGED, and
score each (function, commit) pair:

    score = recency x proximity x evidence
      recency   = 1 / (1 + commit order)          newest commit first
      proximity = 1 / (1 + 0.25 x hops)           closer to the test first
      evidence  = 1 + 1.5 (name matches a word of the failure message)
                    + 2   (function is in a panic stack trace)
                    + 2   (failure output points at a line in it)
                  x 0.1 if the change only touched comments or formatting
                  x 0.2 if it is the initial commit, x 0.5 if the function was brand new
"""
import re

STOP = {"got", "want", "wanted", "expected", "error", "errors", "integer", "nil", "the", "and", "for", "with",
        "test", "tests", "fail", "failed", "panic", "line", "value", "true", "false", "string", "should", "not",
        "but", "was", "has", "have", "from", "into", "goroutine", "running"}

REACH = ("MATCH p = SHORTEST 1 (t:Function {id: $test})-[:CALLS]->+(f:Function) "
         "RETURN f.id AS id, length(p) AS hops, [n IN nodes(p) | n.short] AS path, "
         "[r IN relationships(p) | r.kind] AS kinds")

CHANGES = ("MATCH (c:Commit)-[ch:CHANGED]->(f:Function) WHERE f.id IN $ids "
           "RETURN c.sha AS sha, c.short AS commit, c.order AS ord, c.root AS root, c.subject AS subject, c.author AS author, "
           "f.id AS id, f.short AS fn, f.name AS name, f.file AS file, ch.added AS added, ch.removed AS removed, "
           "ch.cosmetic AS cosmetic, ch.diff AS diff")


def failures(db):
    return list(db.execute("MATCH (x:Failure) RETURN x.id AS id, x.test AS test, x.package AS package, "
                           "x.summary AS summary ORDER BY x.id"))


def keywords(text: str) -> set[str]:
    words = set()
    text = re.sub(r"[\w./-]+\.go(:\d+)?", " ", text or "")  # file names are not clues
    for w in re.findall(r"[A-Za-z][A-Za-z0-9]{2,}", text):
        parts = re.findall(r"[A-Z]{2,}(?![a-z])|[A-Z]?[a-z]+|[0-9]+", w) or [w]
        for p in [w] + parts:
            if len(p) >= 3 and p.lower() not in STOP:
                words.add(p.lower())
    return words


def suspects(db, failure_id: str, limit: int = 5) -> dict:
    fail = list(db.execute("MATCH (x:Failure {id: $id})-[:FAILED_IN]->(t:Function) "
                           "RETURN x.summary AS summary, x.test AS test, t.id AS tid, t.short AS tshort",
                           {"id": failure_id}))
    if not fail:
        raise SystemExit(f"no failure {failure_id!r} in the graph (run `faultline ingest` with tests)")
    fail = fail[0]

    reach = {r["id"]: r for r in db.execute(REACH, {"test": fail["tid"]})}
    reach[fail["tid"]] = {"id": fail["tid"], "hops": 0, "path": [fail["tshort"]], "kinds": []}

    stack = {r["id"] for r in db.execute("MATCH (:Failure {id: $id})-[:IN_STACK]->(f) RETURN f.id AS id",
                                         {"id": failure_id})}
    pointed = {r["id"] for r in db.execute("MATCH (:Failure {id: $id})-[:POINTS_AT]->(f) RETURN f.id AS id",
                                           {"id": failure_id})}
    words = keywords(fail["summary"])

    rows = []
    for ch in db.execute(CHANGES, {"ids": list(reach)}):
        r = reach[ch["id"]]
        name = ch["name"].lower()
        matched = sorted(w for w in words if w in name and len(w) >= 3)
        why = []
        evidence = 1.0
        if matched:
            evidence += 1.5
            why.append(f"name matches '{matched[0]}' from the failure message")
        if ch["id"] in stack:
            evidence += 2
            why.append("appears in the panic stack trace")
        if ch["id"] in pointed and r["hops"] > 0:
            evidence += 2
            why.append("the failure output points into it")
        if ch["cosmetic"]:
            evidence *= 0.1
            why.append("but only comments or formatting changed")
        elif ch["root"]:
            evidence *= 0.2
            why.append("but only as part of the initial import")
        elif ch["removed"] == 0:
            evidence *= 0.5
            why.append("the function was new in that commit")
        recency = 1 / (1 + ch["ord"])
        proximity = 1 / (1 + 0.25 * r["hops"])
        ago = "the newest commit" if ch["ord"] == 0 else ("1 commit ago" if ch["ord"] == 1 else f"{ch['ord']} commits ago")
        why.insert(0, f"changed in {ago}" if ch["ord"] == 0 else f"changed {ago}")
        why.insert(1, "is the failing test itself" if r["hops"] == 0 else ("1 call away from the test" if r["hops"] == 1 else f"{r['hops']} calls away from the test"))
        rows.append(dict(ch, hops=r["hops"], path=r["path"], kinds=r["kinds"],
                         score=round(recency * proximity * evidence, 4), why=why))
    rows.sort(key=lambda x: -x["score"])

    # A commit is as suspicious as the most suspicious function it changed.
    # (Summing would blame big commits, such as the initial import, for everything.)
    commits = {}
    for row in rows:
        c = commits.setdefault(row["sha"], {"sha": row["sha"], "commit": row["commit"], "subject": row["subject"],
                                            "ord": row["ord"], "score": 0.0, "functions": []})
        c["score"] = max(c["score"], row["score"])
        c["functions"].append(row["fn"])
    # Each function once, with its most suspicious change.
    best, seen = [], set()
    for row in rows:
        if row["id"] not in seen:
            seen.add(row["id"])
            best.append(row)
    rows = best
    ranked_commits = sorted(commits.values(), key=lambda c: -c["score"])

    return {"failure": failure_id, "test": fail["test"], "summary": fail["summary"], "reachable": len(reach),
            "suspects": rows[:limit], "commits": ranked_commits[:3]}


def render_path(path, kinds) -> str:
    out = [path[0]]
    for name, kind in zip(path[1:], kinds):
        out.append(("⇢ " if kind == "dynamic" else "→ ") + name)
    return " ".join(out)


def report(result: dict) -> str:
    lines = [f"FAILED  {result['test']}", f"        {result['summary']}", "",
             f"The test can reach {result['reachable']} functions. Recent changes among them, most likely first:", ""]
    if not result["suspects"]:
        lines.append("  none of the recent commits changed code this test can reach")
    for i, s in enumerate(result["suspects"], 1):
        lines.append(f"  {i}. {s['fn']}   in {s['commit']} \"{s['subject']}\"   score {s['score']}")
        lines.append(f"     path: {render_path(s['path'], s['kinds'])}")
        lines.append(f"     why:  {'; '.join(s['why'])}")
        if i == 1 and s["diff"]:
            lines.append("     diff:")
            lines += [f"       {d}" for d in s["diff"].splitlines()[:8]]
        lines.append("")
    if result["commits"]:
        top = result["commits"][0]
        lines.append(f"Most likely culprit: commit {top['commit']} \"{top['subject']}\"")
        lines.append("(⇢ = call through a dynamic handler table)")
    return "\n".join(lines)
