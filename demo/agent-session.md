# Agent session: why does `TestKeysAndTTL` fail?

This is a real investigation, run on the demo repository built by
[`make_demo_repo.sh`](make_demo_repo.sh) (ember, a Redis-compatible server in
Go, plus four new commits). The agent was **Claude (Anthropic), working as a
coding agent** with the procedure in [`prompts/investigate.md`](../prompts/investigate.md)
and nothing but faultline's tools: Cypher queries on the Relate graph, the
`source` command and `git`. Commands and outputs are copied as they ran;
long outputs are trimmed where marked.

The store it queried is committed next to this file: [`ember-demo.rl`](ember-demo.rl).

---

### 1. What failed?

```
$ faultline --store demo/ember-demo.rl cypher "MATCH (x:Failure)-[:FAILED_IN]->(t) RETURN x.test AS test, x.summary AS summary, t.file AS file"
[{"test": "TestKeysAndTTL", "summary": "server_test.go:147: TTL post:1: got (integer) 99, want (integer) 100", "file": "internal/server/server_test.go"}]
```

> The test sets `EXPIRE post:1 100` and immediately asks for `TTL`. The server
> answers 99 instead of 100. So the bug is in how a TTL is reported, not in
> whether keys expire.

### 2. Heuristic suspects

```
$ faultline --store demo/ember-demo.rl trace
  1. server.cmdTTL   in e3c506d "TTL: round down so a key never outlives the TTL we report"   score 0.5556
  2. server.quoteArgs   in 223e7a2 "Show longer argument previews in unknown-command errors"   score 0.4444
  3. server.cmdInfo   in e1c9974 "INFO: also report uptime in days"   score 0.1481
  ...(trimmed)
```

> The newest commit (223e7a2) changed `quoteArgs`, which only formats error
> messages. The test gets no error, so it is a weak suspect despite being
> newest. `cmdTTL` (one commit older) is the function that produces the
> wrong number. Verify before concluding.

### 3. Does the test really reach `cmdTTL`, and how at runtime?

```
$ faultline --store demo/ember-demo.rl cypher "MATCH p = SHORTEST 1 (t:Function {name: 'TestKeysAndTTL'})-[:CALLS]->+(h:Function {name: 'handle'}) MATCH q = SHORTEST 1 (h)-[:CALLS]->+(f:Function {name: 'cmdTTL'}) RETURN [n IN nodes(p) | n.short] + tail([n IN nodes(q) | n.short]) AS runtime_path, [r IN relationships(q) | r.kind] AS kinds"
[{"runtime_path": ["server.TestKeysAndTTL", "server.startServer", "(*server.Server).Serve", "(*server.Server).handle", "(*server.Server).dispatch", "server.cmdTTL"], "kinds": ["call", "dynamic"]}]
```

> Yes: the test starts a server, every connection goes through `handle` ->
> `dispatch`, and `dispatch` reaches `cmdTTL` through the command table (the
> `dynamic` edge). A plain call graph would have stopped at `dispatch`.

### 4. Which other tests reach `cmdTTL`?

```
$ faultline --store demo/ember-demo.rl cypher "MATCH (t:Function {test: true}) MATCH p = SHORTEST 1 (t)-[:CALLS]->+(f:Function {name: 'cmdTTL'}) RETURN t.name AS test, length(p) AS hops ORDER BY test"
[{"test": "TestAOFCorruptionIsReported", "hops": 4}, {"test": "TestAOFRestoresData", "hops": 5}, ...(trimmed: 17 tests in total)]
```

> 17 tests can reach `cmdTTL`, and only one fails. `TestAOFRestoresData` also
> calls `TTL`, but it accepts anything between 990 and 1000, so 999 passes.
> `TestKeysAndTTL` demands exactly 100 right after `EXPIRE 100`. That is the
> signature of an off-by-one in rounding.

### 5. What changed in `cmdTTL`?

```
$ faultline --store demo/ember-demo.rl cypher "MATCH (c:Commit)-[ch:CHANGED]->(f:Function {name: 'cmdTTL'}) RETURN c.short AS commit, c.subject AS subject, ch.cosmetic AS cosmetic, ch.diff AS diff ORDER BY c.order"
[{"commit": "e3c506d", "subject": "TTL: round down so a key never outlives the TTL we report", "cosmetic": false,
  "diff": "-\t\tc.w.Int((ms + 500) / 1000)\n+\t\tc.w.Int((ms - 1) / 1000) // never report more time than is left"}, ...(trimmed: the initial import)]

$ faultline --store demo/ember-demo.rl source /tmp/ember-demo server.cmdTTL
  439  	ms := max(at-s.db.Now(), 0)
  440  	if strings.EqualFold(args[0], "ttl") {
  441  		c.w.Int((ms - 1) / 1000) // never report more time than is left
```

> Right after `EXPIRE 100`, `ms` is 100000 (or a hair less). `(100000 - 1) / 1000`
> is 99 in integer division; the old `(ms + 500) / 1000` rounded to 100.

### 6. Verify the fix

```
$ sed -i 's|c.w.Int((ms - 1) / 1000) // never report more time than is left|c.w.Int((ms + 500) / 1000)|' internal/server/commands.go
$ go test -count=1 ./...
ok  	github.com/asthhh/ember/internal/aof	0.006s
ok  	github.com/asthhh/ember/internal/glob	0.005s
ok  	github.com/asthhh/ember/internal/resp	0.002s
ok  	github.com/asthhh/ember/internal/server	0.191s
ok  	github.com/asthhh/ember/internal/store	0.003s
```

### Answer

    Cause:      e3c506d "TTL: round down so a key never outlives the TTL we report" changed server.cmdTTL
    Path:       TestKeysAndTTL → startServer → (*Server).Serve → (*Server).handle → (*Server).dispatch ⇢ cmdTTL
    Why:        (ms - 1) / 1000 turns a fresh 100 s TTL (ms = 100000) into 99; the test expects 100
    Fix:        restore c.w.Int((ms + 500) / 1000)  (round to the nearest second, as Redis does)
    Verified:   with the fix, go test ./... passes
    Confidence: high: the test reaches cmdTTL, the failing value is exactly what the new line computes,
                and the 16 other tests that reach cmdTTL pass because they do not check an exact fresh TTL
