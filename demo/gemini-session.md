# Real run: `faultline agent` with Gemini

This is the built-in agent running against Google's Gemini API (model alias
`gemini-flash-lite-latest`) on the demo store, on 10 December 2026. Output is
copied verbatim. The lines starting with `↳` are the tool calls the model
chose itself; the last one is a Cypher query it wrote to confirm the call path.

```
$ export GEMINI_API_KEY=...        # free key from https://aistudio.google.com/apikey
$ faultline --store demo/ember-demo.rl agent /tmp/ember-demo
faultline agent (gemini-flash-lite-latest) investigating TestKeysAndTTL
  ↳ run_cypher(query='MATCH (f:Failure) RETURN f.id, f.summary, f.output')
  ↳ suggest_suspects(failure_id='github.com/asthhh/ember/internal/server.TestKeysAndTTL')
  ↳ git_show(commit='e3c506d6c8a725d4ba13c69d95f1ca83da8848b4')
  ↳ read_function(function='server.cmdTTL')
  ↳ run_cypher(query="MATCH p = SHORTEST 1 (t:Function {test: true, name: 'TestKeysAndTTL'})-[:CALLS]->+(f:Function {name: 'cmdTTL'})\nRETURN [n IN nodes(p) | n.short] AS path)
Cause: e3c506d "TTL: round down so a key never outlives the TTL we report" changed server.cmdTTL
Path: TestKeysAndTTL -> startServer -> New -> loadAOF -> dispatch -> cmdTTL
Why: The commit changed the TTL rounding logic from `(ms + 500) / 1000` to `(ms - 1) / 1000`. When `ms` is exactly 100,000 milliseconds (100 seconds), `(100000 - 1) / 1000 = 99999 / 1000 = 99`, whereas `(100000 + 500) / 1000 = 100`. The test expects 100 for a key set with a 100-second TTL (`TTL post:1: got (integer) 99, want (integer) 100`).
Fix: Revert the rounding change in `cmdTTL` back to `(ms + 500) / 1000` (or `math.Round` equivalent), or adjust how `ms` / tests handle rounding.
Confidence: high
```

The answer matches the investigation in [`agent-session.md`](agent-session.md):
the culprit is `e3c506d`, not the newest commit, and restoring
`(ms + 500) / 1000` makes every test pass.

In another run (model `gemini-3.5-flash-lite`) the agent reached the same cause
in the same five steps, but its fix also offered `ms / 1000` as an alternative,
which is wrong: integer division truncates, so it can still report 99. The
first suggestion, `(ms + 500) / 1000`, was right in both runs. Treat the
agent's answer as a well-supported lead and verify the fix with the tests, as
the procedure says.
