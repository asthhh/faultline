# Prompt: investigate a failing Go test with faultline + Relate

Give this prompt to a coding agent (Claude Code, Cursor, Codex, Gemini CLI...)
that can run shell commands in the repository. It is the same procedure the
built-in `faultline agent` follows; there the tools are function calls instead
of shell commands.

---

A Go test is failing. Find the change that most likely broke it, using
faultline's code graph in Relate. Do not guess from file names: every claim
must come from the graph, the source, or a diff.

Setup (once):

    faultline --store faultline.rl ingest .        # functions, calls, commits, failing tests
    faultline schema                               # what is in the graph

Tools:

    faultline --store faultline.rl cypher "<read-only Cypher>"
    faultline --store faultline.rl source . <function>     # e.g. server.cmdTTL, (*store.DB).Get
    faultline --store faultline.rl trace                   # heuristic ranking: a starting point, not proof
    git show <sha>

Procedure:

1. Read the failure:
   `MATCH (x:Failure)-[:FAILED_IN]->(t) RETURN x.test, x.summary, x.output`
2. Get the ranked suspects with `trace`.
3. For the top suspects, verify instead of trusting the score:
   - the test really reaches the function, and how (prefer the runtime path):
     `MATCH p = SHORTEST 1 (t:Function {name: 'TestX'})-[:CALLS]->+(f:Function {name: 'foo'}) RETURN [n IN nodes(p) | n.short]`
   - which *other* tests reach the same function and still pass: a bug that
     breaks only one of them tells you which inputs trigger it;
   - the diff of the commit (`CHANGED.diff` or `git show`) and the current source.
4. If you can, apply the smallest fix in a scratch copy and rerun the test.
5. Answer:

       Cause:      <short sha> "<subject>" changed <function>
       Path:       <call path from the test>
       Why:        <how the changed line produces the failure, quoting it>
       Fix:        <smallest fix>
       Verified:   <what you ran, and the result>
       Confidence: high / medium / low, and why
