"""faultline command line.

  faultline ingest REPO      build the graph: functions, calls, commits, failing tests
  faultline trace            rank the recent changes that most likely broke each failing test
  faultline agent            let an LLM investigate through the graph and explain the cause
  faultline cypher QUERY     query the graph yourself
  faultline source REPO FN   print a function's source
  faultline schema           print the graph schema
"""
import argparse
import json
import os
import sys

import relate

from . import __version__, agent, graph, tools, trace

DEFAULT_STORE = "faultline.rl"


def main(argv=None):
    p = argparse.ArgumentParser(prog="faultline", description="Trace a failing Go test to the change that broke it.")
    p.add_argument("--version", action="version", version=f"faultline {__version__}")
    p.add_argument("--store", default=DEFAULT_STORE, help="Relate store: a .rl file or a directory (default faultline.rl)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("ingest", help="build the graph from a Go repository")
    s.add_argument("repo")
    s.add_argument("--commits", type=int, default=30, help="how many recent commits to read (default 30)")
    s.add_argument("--no-tests", action="store_true", help="do not run go test")
    s.add_argument("--run", help="only run tests matching this regexp")

    s = sub.add_parser("trace", help="rank suspect changes for failing tests")
    s.add_argument("--test", help="only this failing test (name or Failure id)")
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("agent", help="LLM investigation (needs GEMINI_API_KEY or OPENAI_API_KEY)")
    s.add_argument("repo")
    s.add_argument("--test", help="failing test to investigate (default: the first one)")

    s = sub.add_parser("cypher", help="run a read-only Cypher query")
    s.add_argument("query")

    s = sub.add_parser("source", help="print a function's source (for agents)")
    s.add_argument("repo")
    s.add_argument("function", help="id, short name (server.cmdTTL) or plain name")

    sub.add_parser("schema", help="print the graph schema")
    a = p.parse_args(argv)

    if a.cmd == "schema":
        print(graph.SCHEMA)
        return
    if a.cmd == "ingest":
        print(f"faultline: building the graph of {a.repo} in {a.store}")
        stats = graph.build(a.repo, a.store, commits=a.commits, tests=not a.no_tests, run=a.run)
        print(f"done: {stats['functions']} functions, {stats['edges']} edges, {stats['commits']} commits, "
              f"{stats['failures']} failing tests")
        return

    if not os.path.exists(a.store):
        sys.exit(f"no store at {a.store}: run `faultline ingest REPO` first")
    db = relate.connect(a.store)

    if a.cmd == "cypher":
        print(tools.run_cypher(db, a.query, limit=200))
        return
    if a.cmd == "source":
        print(tools.read_function(db, a.repo, a.function))
        return

    fails = trace.failures(db)
    if a.test:
        fails = [f for f in fails if a.test in (f["id"], f["test"])]
    if not fails:
        print("no failing tests in the graph")
        return

    if a.cmd == "trace":
        results = [trace.suspects(db, f["id"]) for f in fails]
        if a.json:
            print(json.dumps(results, indent=2, ensure_ascii=False, default=str))
        else:
            print("\n\n".join(trace.report(r) for r in results))
    elif a.cmd == "agent":
        base, key, model = agent.provider()
        f = fails[0]
        print(f"faultline agent ({model}) investigating {f['test']}")
        print(agent.run(db, a.repo, f["id"], base, key, model))


if __name__ == "__main__":
    main()
