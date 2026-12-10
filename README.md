# faultline

**A Go test just failed. Which change broke it?**

faultline turns a Go repository into a graph in [Relate](https://relatedb.ai) (functions, calls, commits and failing tests), then walks from the failing test through everything it can reach to the recent change that most likely caused the failure, and shows the call path as evidence. An AI agent can then investigate the same graph with Cypher and explain the cause.

```
$ faultline --store demo/ember-demo.rl trace
FAILED  TestKeysAndTTL
        server_test.go:147: TTL post:1: got (integer) 99, want (integer) 100

The test can reach 154 functions. Recent changes among them, most likely first:

  1. server.cmdTTL   in e3c506d "TTL: round down so a key never outlives the TTL we report"   score 0.5556
     path: server.TestKeysAndTTL → server.startServer → server.New → (*server.Server).loadAOF → (*server.Server).dispatch ⇢ server.cmdTTL
     why:  changed 1 commit ago; 5 calls away from the test; name matches 'ttl' from the failure message
     diff:
       -		c.w.Int((ms + 500) / 1000)
       +		c.w.Int((ms - 1) / 1000) // never report more time than is left

  2. server.quoteArgs   in 223e7a2 "Show longer argument previews in unknown-command errors"   score 0.4444
     ...
Most likely culprit: commit e3c506d "TTL: round down so a key never outlives the TTL we report"
```

The culprit is **not** the newest commit: "blame the last commit" would have pointed at `quoteArgs`, a function that only formats error messages.

## Why a graph

"What could have broken this test?" is a question about **connections**: the test calls a helper, the helper starts a server, the server dispatches commands through a lookup table, and one handler in that table changed yesterday. Files and line numbers do not show that chain; a graph does, and one Cypher query walks it:

```cypher
MATCH p = SHORTEST 1 (t:Function {name: 'TestKeysAndTTL'})-[:CALLS]->+(f:Function {name: 'cmdTTL'})
RETURN [n IN nodes(p) | n.short] AS path
```

faultline also models what a plain call graph misses: **dynamic dispatch through handler tables**. When `init()` fills `var commands = map[string]*command{...}` with handler functions and `dispatch()` reads `commands`, faultline adds `dispatch ⇢ handler` edges (`kind: 'dynamic'`). Without them the trail from a test to a Redis command handler would stop at `dispatch`.

## How it works

```mermaid
flowchart LR
    R[Go repo] --> G[gograph<br/>go/parser + go/types]
    R --> H[git log -p -U0]
    R --> T[go test -json]
    G -->|functions, calls, refs,<br/>package vars| L[(Relate store<br/>faultline.rl)]
    H -->|which commit changed<br/>which function| L
    T -->|failing tests, file:line,<br/>panic frames| L
    L --> S[faultline trace<br/>heuristic ranking]
    L --> A[faultline agent<br/>LLM + Cypher tools]
    L --> C[any coding agent<br/>prompts/investigate.md]
```

1. **Structure.** A small Go program ([`gograph`](faultline/gograph/main.go)) type-checks every package with `go/types`, so `s.db.Get(k)` resolves to `(*store.DB).Get`, not just "some Get". It records every function with its file and line range, every call, every function value that is taken (`ref`), and every read/write of a package-level variable.
2. **History.** `git log -p -U0` gives the changed lines of each recent commit. Each changed line is attributed to the function containing it, by line number when the file has not changed since, otherwise by the nearest `func` line. Changes that only touch comments or formatting are flagged `cosmetic`.
3. **Failures.** `go test -json` gives the failing tests, the `file:line` locations they print and, on a panic, the stack frames, which are matched back to graph nodes.
4. **Trace.** From each failing test: shortest call path to every reachable function, keep the ones recent commits changed, and score each change:

   | factor | value |
   |---|---|
   | recency | `1 / (1 + commit order)`: newest commit first |
   | proximity | `1 / (1 + 0.25 × hops)`: closer to the test first |
   | evidence | `1` + `1.5` if the function name matches a word of the failure message, `+2` if it is in the panic stack, `+2` if the failure output points into it |
   | discount | `× 0.1` cosmetic change, `× 0.2` initial import, `× 0.5` function brand new in that commit |

   A commit is as suspicious as the most suspicious function it changed (a sum would blame big commits, such as the initial import, for everything).
5. **Investigate.** The score is a starting point, not proof. `faultline agent` gives an LLM read-only tools over the same graph (`run_cypher`, `read_function`, `git_show`, `suggest_suspects`) and asks it to verify the suspects and explain the cause. Any coding agent can do the same with the CLI and [`prompts/investigate.md`](prompts/investigate.md); see a full run in [`demo/agent-session.md`](demo/agent-session.md).

## How faultline uses Relate, and which mode

- **Mode: single file.** The graph lives in one `.rl` file (`--store faultline.rl` by default; the demo's is [`demo/ember-demo.rl`](demo/ember-demo.rl), 475 KB). A single file is easy to attach to a CI run, send to a teammate or commit next to a bug report: whoever opens it sees the same graph. A directory store also works (`--store ./faultline-graph`).
- **Embedded, in-process.** faultline opens the store with the `relate-db` Python package: no server, no setup, the graph is rebuilt in about 2 seconds for a 200-function project.
- **Cypher does the heavy lifting.** Reachability and evidence paths are `SHORTEST 1 (...)-[:CALLS]->+(...)` queries; loading uses parameterized `UNWIND $rows` batches and indexes on `Function.id`, `Commit.sha`, `File.path`.
- **The agent's main tool is Cypher.** The schema (`faultline schema`) goes into the agent's system prompt, so the model writes its own graph queries to check hypotheses, such as "which other tests reach this function and still pass?".

## Try it

Needs Python 3.10+, Go and git.

```bash
git clone https://github.com/asthhh/faultline && cd faultline
pip install -e .

# The demo store is committed: explore it right away
faultline --store demo/ember-demo.rl trace
faultline --store demo/ember-demo.rl cypher "MATCH (f:Function)<-[:CALLS {kind: 'dynamic'}]-(d) RETURN d.short, count(f) AS handlers"

# Or rebuild it: clone ember, add 4 commits (one breaks TTL), build the graph
./demo/make_demo_repo.sh /tmp/ember-demo
faultline --store demo/ember-demo.rl ingest /tmp/ember-demo
faultline --store demo/ember-demo.rl source /tmp/ember-demo server.cmdTTL
```

On your own project:

```bash
faultline ingest /path/to/your/go/repo     # writes faultline.rl
faultline trace
faultline cypher "MATCH (x:Failure)-[:POINTS_AT]->(f) RETURN x.test, f.short"
```

### The AI agent

`faultline agent` speaks the OpenAI chat-completions protocol with tool calling, so it works with most providers:

```bash
export GEMINI_API_KEY=...             # free key: https://aistudio.google.com/apikey (default model: gemini-flash-lite-latest)
faultline agent /tmp/ember-demo --store demo/ember-demo.rl

# or OPENAI_API_KEY=...; or any compatible endpoint (OpenRouter, a local Ollama):
export FAULTLINE_BASE_URL=http://localhost:11434/v1 FAULTLINE_API_KEY=x FAULTLINE_MODEL=qwen2.5-coder
```

A real run with Gemini is in [`demo/gemini-session.md`](demo/gemini-session.md): in five tool calls, the last one a Cypher query it wrote itself, the model names commit `e3c506d`, the call path, the arithmetic and the fix. The agent loop is also covered by a test against a local fake chat-completions server ([`tests/`](tests/test_faultline.py)), and [`demo/agent-session.md`](demo/agent-session.md) is a longer investigation by a coding agent (Claude) through the CLI, including verifying the fix.

## Graph schema

```
(:Package)-[:CONTAINS]->(:File)-[:DEFINES]->(:Function {id, short, name, file, start, end, test})
(:Function)-[:CALLS {kind: call | ref | dynamic, via}]->(:Function)
(:Function)-[:READS | WRITES]->(:Var)
(:Commit {sha, short, subject, order, root})-[:CHANGED {added, removed, cosmetic, diff}]->(:Function)
(:Commit)-[:TOUCHED]->(:File)
(:Failure {test, summary, output})-[:FAILED_IN]->(:Function)
(:Failure)-[:POINTS_AT {file, line}]->(:Function)
(:Failure)-[:IN_STACK {depth}]->(:Function)
```

`faultline schema` prints the full version.

## Limitations

- Go only, and static analysis: calls through interfaces and function values are covered only when they go through a package-level table (the common handler-registry pattern), not in general. Those table edges over-approximate: any function that reads the table is assumed to call every handler in it (in the demo, `cmdCommand` only counts them).
- Commits older than the last edit of a file are attributed to functions by the nearest `func` line, which is approximate when a hunk spans several functions.
- The ranking is a heuristic. It is right on the demo and in the test suite, but it is a lead to verify, which is what the agent step is for.
- The `.rl` file allows one open connection at a time; use a directory store if several processes must read it at once.

## Development

```bash
pip install -e . pytest
python -m pytest tests      # builds a tiny Go module with a planted bug and checks the trace blames it
```

## Credits and disclosure

Built for the [Relate by Neo4j hackathon](https://relate.devpost.com/) by asthhh, with substantial help from Claude (Anthropic), which wrote most of the code and docs from my direction. The demo target is [ember](https://github.com/asthhh/ember), my Redis-compatible server in Go.

MIT license.
