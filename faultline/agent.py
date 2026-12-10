"""An LLM agent that investigates a failing test through the Relate graph.

It speaks the OpenAI chat-completions protocol with tool calling, which most
providers offer: Gemini (free tier), OpenAI, OpenRouter, a local Ollama...
"""
import json
import os
import time
import urllib.error
import urllib.request

from . import tools
from .graph import SCHEMA

SYSTEM = f"""You are faultline, a debugging agent. A Go test failed. Find the change that most likely broke it.
You have a code graph of the repository in Relate (an embedded graph database queried with Cypher).

Graph schema:
{SCHEMA}
Cypher tips: SHORTEST 1 finds a call path, e.g.
  MATCH p = SHORTEST 1 (t:Function {{test: true, name: 'TestX'}})-[:CALLS]->+(f:Function {{name: 'foo'}})
  RETURN [n IN nodes(p) | n.short] AS path

How to work:
1. Read the failure: MATCH (x:Failure) RETURN x.id, x.summary, x.output
2. Call suggest_suspects for a ranked starting point. It is a heuristic, not proof.
3. Verify the best suspects: read their code, look at the commit diff, confirm with Cypher that the test reaches them.
4. Answer in this shape:
   Cause: <commit short sha> "<subject>" changed <function>
   Path: <call path from the test to the function>
   Why: <how the changed line produces the failure, quoting the diff>
   Fix: <the smallest fix>
   Confidence: high / medium / low, and why.
Keep tool use focused: at most a dozen calls.
"""


def provider():
    """Pick an endpoint from the environment."""
    if os.environ.get("FAULTLINE_BASE_URL"):
        return (os.environ["FAULTLINE_BASE_URL"], os.environ.get("FAULTLINE_API_KEY", ""),
                os.environ.get("FAULTLINE_MODEL", "gpt-4o-mini"))
    if os.environ.get("GEMINI_API_KEY"):
        return ("https://generativelanguage.googleapis.com/v1beta/openai", os.environ["GEMINI_API_KEY"],
                os.environ.get("FAULTLINE_MODEL", "gemini-flash-lite-latest"))  # an alias that follows new releases
    if os.environ.get("OPENAI_API_KEY"):
        return ("https://api.openai.com/v1", os.environ["OPENAI_API_KEY"],
                os.environ.get("FAULTLINE_MODEL", "gpt-4o-mini"))
    raise SystemExit("set GEMINI_API_KEY (free at aistudio.google.com), OPENAI_API_KEY, "
                     "or FAULTLINE_BASE_URL + FAULTLINE_API_KEY + FAULTLINE_MODEL")


def chat(base_url, key, model, messages):
    body = json.dumps({
        "model": model,
        "messages": messages,
        "tools": [{"type": "function", "function": s} for s in tools.SPECS],
        "temperature": 0,
    }).encode()
    req = urllib.request.Request(base_url.rstrip("/") + "/chat/completions", data=body,
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")
            if e.code in (429, 500, 502, 503) and attempt < 4:  # overloaded or rate limited: wait and retry
                time.sleep(2 ** attempt * 3)
                continue
            raise SystemExit(f"LLM request failed: HTTP {e.code} from {base_url}\n{detail[:600]}\n"
                             "Try another model with FAULTLINE_MODEL=...") from None
        except (TimeoutError, urllib.error.URLError) as e:
            if attempt < 4:
                time.sleep(2 ** attempt * 3)
                continue
            raise SystemExit(f"LLM request failed: {e}. Try again, or another model with FAULTLINE_MODEL=...") from None


def run(db, repo, failure_id, base_url, key, model, max_steps=14, log=print):
    messages = [{"role": "system", "content": SYSTEM},
                {"role": "user", "content": f"The failing test is {failure_id}. Find what broke it."}]
    for _ in range(max_steps):
        msg = chat(base_url, key, model, messages)["choices"][0]["message"]
        calls = msg.get("tool_calls") or []
        messages.append({"role": "assistant", "content": msg.get("content") or "", **({"tool_calls": calls} if calls else {})})
        if not calls:
            return msg.get("content") or ""
        for tc in calls:
            name = tc["function"]["name"]
            try:
                args = json.loads(tc["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            shown = ", ".join(f"{k}={v!r}" for k, v in args.items())
            log(f"  ↳ {name}({shown[:160]})")
            result = tools.call(name, args, db, repo)
            messages.append({"role": "tool", "tool_call_id": tc.get("id", name), "content": result})
    return "Stopped: step limit reached before a conclusion."
