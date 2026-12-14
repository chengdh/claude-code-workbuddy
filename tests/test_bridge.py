#!/usr/bin/env python3
"""Unit tests for the bridge translation layer (no network, no credentials)."""
import importlib.util
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("wb_bridge", os.path.join(ROOT, "src", "wb_bridge.py"))
b = importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)

failures = []
def check(label, got, want):
    if got != want:
        failures.append(label)
        print("FAIL %s\n     got  %r\n     want %r" % (label, got, want))
    else:
        print("PASS %s" % label)


# --- model resolution -----------------------------------------------------------
check("resolve real id", b.resolve_model("glm-5.3"), "glm-5.3")
check("resolve unknown id", b.resolve_model("claude-opus-5-5"), b.DEFAULT_MODEL)
check("resolve empty", b.resolve_model(""), b.DEFAULT_MODEL)
check("resolve auto", b.resolve_model("auto"), "auto")

# --- max_tokens caps ------------------------------------------------------------
check("flash cap", b.cap_max_tokens("deepseek-v4-flash", 64000), b.FLASH_MAX_TOKENS)
check("pro cap", b.cap_max_tokens("deepseek-v4-pro", 200000), 128000)
check("small request", b.cap_max_tokens("glm-5.3", 4096), 4096)
check("no request", b.cap_max_tokens("hunyuan-chat", None), 8192)

# --- thinking budget -> reasoning_effort ----------------------------------------
def effort(budget, model="glm-5.3"):
    return b.effort_for({"thinking": {"type": "enabled", "budget_tokens": budget}}, model)

check("budget 1000", effort(1000), "low")
check("budget 6000", effort(6000), "high")
check("budget 31999", effort(31999), "max")
check("thinking disabled", b.effort_for({"thinking": {"type": "disabled"}}, "glm-5.3"), None)
check("model without efforts", effort(9000, "hunyuan-chat"), None)
check("narrow effort table", effort(1000, "kimi-k3-1"), "low")

# --- native markup repair -------------------------------------------------------
P = b.PIPE
block = (f"<{P}DSML{P} calls><{P}DSML{P} invoke name=\"Bash\">"
         f"<{P}DSML{P} parameter name=\"command\" string=\"true\">ls -la</{P}DSML{P} parameter>"
         f"</{P}DSML{P} invoke></{P}DSML{P} calls>")

r = b.MarkupRepair({"Bash"}, True)
text, calls = r.feed("before " + block + " after")
check("markup text", text, "before  after")
check("markup call", calls, [{"name": "Bash", "arguments": json.dumps({"command": "ls -la"})}])

r = b.MarkupRepair({"Bash"}, True)
t1, c1 = r.feed("x<" + P)
t2, c2 = r.feed("DSML" + P + " calls>" + block[len(f"<{P}DSML{P} calls>"):])
check("straddling text", t1 + t2, "x")
check("straddling calls", len(c1) + len(c2), 1)

r = b.MarkupRepair(set(), True)
src = f"talking about <{P}DSML{P} calls> syntax"
text, calls = r.feed(src)
check("prose passthrough", text + r.flush(), src)
check("prose no calls", calls, [])

r = b.MarkupRepair({"Bash"}, True)
r.feed("<" + P + "DS")
check("retire returns tail", r.retire(), "<" + P + "DS")
check("retire disables repair", r.enabled, False)

# --- upstream error classification ----------------------------------------------
check("11128", b.classify_kind(400, '{"code":11128,"msg":"Illegal API invocation"}'), "channel_refused")
check("11140", b.classify_kind(400, '{"code":11140,"msg":"Illegal API invocation"}'), "account_restricted")
check("11102", b.classify_kind(400, '{"code":11102,"msg":"model not found"}'), "model_blocked")
check("6004", b.classify_kind(429, '{"code":6004,"msg":"limit"}'), "model_rate_limited")
check("queue full", b.classify_kind(429, '{"code":6021,"msg":"queue.full"}'), "queue_busy")
check("11115", b.classify_kind(400, '{"code":11115,"msg":"prompt is too long"}'), "prompt_too_long")
check("11101", b.classify_kind(400, '{"code":11101,"msg":"Unmarshal chat params failed"}'), "bad_params")
check("server", b.classify_kind(500, "oops"), "server")
check("402", b.classify_kind(402, '{"code":14018}'), "credit_exhausted")

# --- request building -----------------------------------------------------------
oa = b.to_openai({
    "model": "claude-sonnet-5", "max_tokens": 64000,
    "system": [{"type": "text", "text": "x-anthropic-billing-header: cc_version=1; cc_entrypoint=cli;"}],
    "messages": [{"role": "user", "content": "hi"}],
    "thinking": {"type": "enabled", "budget_tokens": 10000},
})
check("model mapped", oa["model"], b.DEFAULT_MODEL)
check("max_tokens capped", oa["max_tokens"], b.FLASH_MAX_TOKENS)
check("fingerprint scrubbed", "x-anthropic-billing-header" in oa["messages"][0]["content"], False)
check("streaming forced", oa["stream"], True)

# effort is only sent to models the catalogue says accept it
oa = b.to_openai({"model": "glm-5.3", "max_tokens": 1000,
                  "messages": [{"role": "user", "content": "hi"}],
                  "thinking": {"type": "enabled", "budget_tokens": 10000}})
check("effort forwarded", oa["reasoning_effort"], "high")
oa = b.to_openai({"model": "deepseek-v4-flash", "max_tokens": 1000,
                  "messages": [{"role": "user", "content": "hi"}],
                  "thinking": {"type": "enabled", "budget_tokens": 10000}})
check("no effort where unsupported", oa.get("reasoning_effort"), None)
oa = b.to_openai({"model": "glm-5.1", "max_tokens": 1000,
                  "messages": [{"role": "user", "content": "hi"}]})
check("effort required defaults", oa.get("reasoning_effort"), "high")

oa = b.to_openai({"model": "glm-5.3", "messages": [
    {"role": "assistant", "content": [
        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}]},
    {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]},
]})
check("assistant content is a string", oa["messages"][1]["content"], "")
check("tool_calls preserved", oa["messages"][1]["tool_calls"][0]["function"]["name"], "Bash")
check("tool result role", oa["messages"][2]["role"], "tool")

# A tool result whose tool_use is not in the preceding assistant turn (session resume,
# /clear, compaction) must not reach the upstream as an orphan tool message.
oa = b.to_openai({"model": "glm-5.3", "messages": [
    {"role": "user", "content": "hi"},
    {"role": "user", "content": [
        {"type": "text", "text": "继续"},
        {"type": "tool_result", "tool_use_id": "orphan-1", "content": "stale output"}]},
]})
check("orphan tool result replayed as user", [m["role"] for m in oa["messages"][1:]],
      ["user", "user", "user"])
check("orphan tool result keeps text", oa["messages"][2]["content"], "stale output")
check("no orphan tool ids", [m for m in oa["messages"] if m["role"] == "tool"], [])

# A tool result whose assistant tool_call was never answered (two assistant turns
# in a row) is dropped, so the call never reaches the upstream unanswered.
oa = b.to_openai({"model": "glm-5.3", "messages": [
    {"role": "user", "content": "go"},
    {"role": "assistant", "content": [
        {"type": "tool_use", "id": "lost", "name": "Bash", "input": {}}]},
    {"role": "assistant", "content": [{"type": "text", "text": "thinking louder"}]},
    {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "lost", "content": "ran late"}]},
]})
check("unanswered call dropped", oa["messages"][2].get("tool_calls"), None)
check("late result becomes user", oa["messages"][-1], {"role": "user", "content": "ran late"})

# A legal pair still round-trips.
oa = b.to_openai({"model": "glm-5.3", "messages": [
    {"role": "user", "content": "go"},
    {"role": "assistant", "content": [
        {"type": "tool_use", "id": "t2", "name": "Bash", "input": {}}]},
    {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t2", "content": "done"}]},
]})
check("legal pair preserved", [m["role"] for m in oa["messages"][1:]],
      ["user", "assistant", "tool"])
check("legal pair id", oa["messages"][-1]["tool_call_id"], "t2")

# --- stream block structure -------------------------------------------------------
# Claude Code reports "The response stream was malformed" when two blocks share an
# index or a block is opened twice without a stop. Walk every sequence here.
def stream_events(chunks):
    st = b.StreamState("deepseek-v4.1-flash", set())
    raw = b.message_start(st) + b"".join(b.handle_chunk(st, c) for c in chunks) + b.close_all(st)
    events = []
    for frame in raw.decode().split("\n\n"):
        if not frame.startswith("event:"):
            continue
        head, _, data = frame.partition("\ndata: ")
        events.append((head[6:].strip(), json.loads(data)))
    return events


def well_formed(events):
    opened, stopped = set(), set()
    for name, d in events:
        idx = d.get("index")
        if name == "content_block_start":
            if idx in opened:
                return "index %s opened twice" % idx
            opened.add(idx)
        elif name == "content_block_stop":
            if idx not in opened or idx in stopped:
                return "stop without a live start at %s" % idx
            stopped.add(idx)
    for idx in opened - stopped:
        return "index %s never stopped" % idx
    return None


chunks = [
    {"choices": [{"delta": {"reasoning_content": "think"}}]},
    {"choices": [{"delta": {"reasoning_content": "ing"}}]},
    {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1",
                                            "function": {"name": "Bash",
                                                         "arguments": "{\"command\":\"ls\"}"}}]}}]},
    {"choices": [{"delta": {}, "finish_reason": "tool_use"}]},
]
events = stream_events(chunks)
check("thinking then tool keeps its own index", well_formed(events), None)
starts = [d["content_block"]["type"] for n, d in events if n == "content_block_start"]
check("thinking and tool both started", starts, ["thinking", "tool_use"])
check("tool uses a later index",
      [d["index"] for n, d in events if n == "content_block_start"], [0, 1])

# Text, then reasoning, then text: every block closes before the next opens.
events = stream_events([
    {"choices": [{"delta": {"content": "hello"}}]},
    {"choices": [{"delta": {"reasoning_content": "hmm"}}]},
    {"choices": [{"delta": {"content": " world"}}]},
    {"choices": [{"delta": {}, "finish_reason": "stop"}]},
])
check("text/thinking/text is well formed", well_formed(events), None)
check("text/thinking/text starts",
      [d["content_block"]["type"] for n, d in events if n == "content_block_start"],
      ["text", "thinking", "text"])

# Markup-repaired calls must also not collide with an open thinking block.
events = stream_events([
    {"choices": [{"delta": {"reasoning_content": "planning"}}]},
    {"choices": [{"delta": {"content": "<\uff5c\uff5cDSML\uff5c\uff5c calls>"
                                       "<\uff5c\uff5cDSML\uff5c\uff5c invoke name=\"Bash\">"
                                       "<\uff5c\uff5cDSML\uff5c\uff5c parameter name=\"command\" "
                                       "string=\"true\">ls</\uff5c\uff5cDSML\uff5c\uff5c parameter>"
                                       "</\uff5c\uff5cDSML\uff5c\uff5c invoke>"
                                       "</\uff5c\uff5cDSML\uff5c\uff5c calls>"}}]},
    {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
])
check("repaired call is well formed", well_formed(events), None)

# Tool-search references have no text; they should not become an empty tool body.
oa = b.to_openai({"model": "glm-5.3", "messages": [
    {"role": "assistant", "content": [
        {"type": "tool_use", "id": "t3", "name": "ToolSearch", "input": {}}]},
    {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t3",
         "content": [{"type": "tool_reference", "tool_name": "WebSearch"}]}]},
]})
check("tool reference is not empty", oa["messages"][2]["content"],
      "[tool definitions returned]")

oa = b.to_openai({"model": "glm-5.3", "messages": [{"role": "user", "content": [
    {"type": "text", "text": "look"},
    {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}},
]}]})
check("image passthrough", oa["messages"][1]["content"][1],
      {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}})

check("token estimate", b.estimate_tokens([{"role": "user", "content": "x" * 30}]), 10)

# --- routing --------------------------------------------------------------------
check("wb request", b.is_workbuddy({"model": "wb/glm-5.3"}), True)
check("plain request", b.is_workbuddy({"model": "glm-5.3"}), False)
check("missing model", b.is_workbuddy({}), False)
check("strip prefix", b.strip_prefix({"model": "wb/glm-5.3"})["model"], "glm-5.3")
check("upstream url", b.upstream_url({"base_url": "https://ark.example/api/plan"}, "/v1/messages"),
      "https://ark.example/api/plan/v1/messages")
check("upstream url keeps /v1", b.upstream_url({"base_url": "https://x/api/v1"}, "/v1/messages"),
      "https://x/api/v1/messages")
_before = b.UPSTREAM_FILE
b.UPSTREAM_FILE = "/tmp/opencode/does-not-exist.json"
check("no upstream file", b.load_upstream(), None)
b.UPSTREAM_FILE = _before

print()
if failures:
    print("%d failure(s): %s" % (len(failures), ", ".join(failures)))
    sys.exit(1)
print("all checks passed")
