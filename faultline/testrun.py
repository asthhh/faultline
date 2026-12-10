"""Run `go test -json` and turn every failing test into a Failure record."""
import json
import re
import subprocess
from dataclasses import dataclass, field

from .names import canonical_from_trace

_FILE_LINE = re.compile(r"(\w+\.go):(\d+)")
_FRAME = re.compile(r"^\s*([\w./\-]+\.(?:\(\*?\w+\)\.)?[\w.]+)\(")


@dataclass
class Failure:
    package: str
    test: str
    output: str
    summary: str
    locations: list = field(default_factory=list)  # (file, line)
    frames: list = field(default_factory=list)  # canonical function keys from a panic trace


def run_tests(repo: str, pattern: str = "./...", run: str | None = None) -> list[Failure]:
    cmd = ["go", "test", "-json", "-count=1"]
    if run:
        cmd += ["-run", run]
    cmd.append(pattern)
    proc = subprocess.run(cmd, cwd=repo, capture_output=True, text=True)
    return parse_events(proc.stdout)


def parse_events(stream: str) -> list[Failure]:
    outputs: dict[tuple, list[str]] = {}
    failed = []
    for line in stream.splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        test = ev.get("Test")
        if not test:
            continue
        top = test.split("/")[0]  # subtests roll up into their parent
        key = (ev.get("Package", ""), top)
        if ev.get("Action") == "output":
            outputs.setdefault(key, []).append(ev.get("Output", ""))
        elif ev.get("Action") == "fail" and test == top:
            failed.append(key)

    failures = []
    for pkg, test in failed:
        text = "".join(outputs.get((pkg, test), []))
        interesting = [l.strip() for l in text.splitlines()
                       if l.strip() and not l.strip().startswith(("=== RUN", "--- FAIL", "=== PAUSE", "=== CONT"))]
        f = Failure(package=pkg, test=test, output=text, summary=" ".join(interesting[:3])[:400])
        f.locations = [(m[1], int(m[2])) for m in _FILE_LINE.finditer(text)]
        for l in text.splitlines():
            m = _FRAME.match(l)
            if m:
                key = canonical_from_trace(m[1])
                if key and key not in f.frames:
                    f.frames.append(key)
        failures.append(f)
    return failures
