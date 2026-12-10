"""Which functions did each recent commit change?

`git log -p -U0` gives, for every commit, the changed line ranges per file.
A range is mapped to the function that contains it:
  * if the file has not changed since that commit, by the function's current
    line range (exact);
  * otherwise by the hunk header, which git fills with the enclosing
    `func ...` line, and by `func` lines inside the hunk itself.
"""
import re
import subprocess
from dataclasses import dataclass, field

_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@ ?(.*)$")
_LINE_COMMENT = re.compile(r"//.*$")
_BLOCK_COMMENT = re.compile(r"/\*.*?\*/")


def _code(line: str) -> str:
    """A line without comments and whitespace: what the compiler sees."""
    line = _BLOCK_COMMENT.sub("", line)
    line = _LINE_COMMENT.sub("", line)
    return "".join(line.split())


def is_cosmetic(diff_lines: list[str]) -> bool:
    """True if a change only touched comments or formatting."""
    removed = sorted(c for c in (_code(l[1:]) for l in diff_lines if l.startswith("-")) if c)
    added = sorted(c for c in (_code(l[1:]) for l in diff_lines if l.startswith("+")) if c)
    return removed == added


_FUNC_LINE = re.compile(r"func\s+(?:\(\s*\w*\s*\*?\s*(?P<recv>\w+)(?:\[[^\]]*\])?\s*\)\s*)?(?P<name>\w+)\s*[\[(]")


@dataclass
class Commit:
    sha: str
    author: str
    date: str
    subject: str
    order: int  # 0 = newest
    root: bool = False  # the first commit: an initial import, not a change
    changes: dict = field(default_factory=dict)  # func_id -> {"added": n, "removed": n, "lines": [..]}
    files: set = field(default_factory=set)


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True).stdout


def read_commits(repo: str, funcs: list[dict], limit: int = 30) -> list[Commit]:
    raw = git(repo, "log", f"-n{limit}", "-p", "-U0", "--no-color", "--no-ext-diff",
              "--format=%x1e%H%x1f%an%x1f%aI%x1f%P%x1f%s", "--", "*.go")
    by_file: dict[str, list[dict]] = {}
    for f in funcs:
        by_file.setdefault(f["file"], []).append(f)
    unchanged_cache: dict[tuple, bool] = {}

    def unchanged_since(sha, path):
        key = (sha, path)
        if key not in unchanged_cache:
            r = subprocess.run(["git", "diff", "--quiet", sha, "HEAD", "--", path], cwd=repo)
            unchanged_cache[key] = r.returncode == 0
        return unchanged_cache[key]

    def by_name(path, name, recv):
        for f in by_file.get(path, []):
            if f["name"] == name and (recv is None or f.get("recv", "").lstrip("*").split("[")[0] == recv):
                return f
        return None

    commits = []
    for order, record in enumerate(r for r in raw.split("\x1e") if r.strip()):
        header, _, body = record.partition("\n")
        sha, author, date, parents, subject = header.split("\x1f")
        c = Commit(sha=sha, author=author, date=date, subject=subject.strip(), order=order, root=not parents.strip())
        path = None
        lines = body.split("\n")
        i = 0
        while i < len(lines):
            line = lines[i]
            if line.startswith("+++ "):
                path = None if line.endswith("/dev/null") else line[6:] if line.startswith("+++ b/") else line[4:]
                if path:
                    c.files.add(path)
            m = _HUNK.match(line)
            if m and path:
                start = int(m[1])
                count = int(m[2]) if m[2] is not None else 1
                header_ctx = m[3]
                hunk = []
                i += 1
                while i < len(lines) and lines[i][:1] in ("+", "-", "\\") and not lines[i].startswith(("+++ ", "--- ")):
                    hunk.append(lines[i])
                    i += 1
                exact = unchanged_since(sha, path)

                def at_line(ln):
                    for f in by_file.get(path, []):
                        if f["start"] <= ln <= f["end"]:
                            return f["id"]
                    return None

                # Walk the hunk, attributing every line to one function: by its
                # line number when the file is unchanged since this commit, else by
                # the nearest `func` line (the hunk header gives the first one).
                hm = _FUNC_LINE.search(header_ctx)
                hf = by_name(path, hm["name"], hm["recv"]) if hm else None
                current = at_line(start) if exact else (hf["id"] if hf else None)
                ln = start
                for l in hunk:
                    if l.startswith("\\"):
                        continue
                    fm = _FUNC_LINE.search(l[1:])
                    if fm:
                        f = by_name(path, fm["name"], fm["recv"])
                        if f:
                            current = f["id"]
                    if exact and l.startswith("+"):
                        current = at_line(ln) or current
                    if l.startswith("+"):
                        ln += 1
                    if current:
                        ch = c.changes.setdefault(current, {"added": 0, "removed": 0, "lines": []})
                        ch["added" if l.startswith("+") else "removed"] += 1
                        ch["lines"].append(l)
                continue
            i += 1
        commits.append(c)
    return commits
