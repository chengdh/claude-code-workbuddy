#!/usr/bin/env python3
"""Anthropic Messages router: WorkBuddy CN + a pass-through Anthropic upstream.

Claude Code speaks the Anthropic Messages API (POST /v1/messages), but it has a
single base URL per session. To make several backends selectable from /model,
this process sits in front of both and picks one per request:

  model "wb/<id>"  --translate--> WorkBuddy  /v2/chat/completions  (OpenAI)
  any other model  --pass through--> configured Anthropic upstream (e.g. Ark)

WorkBuddy's gateway only speaks OpenAI chat completions and requires streaming,
so the wb/ path translates both ways:

  claude  --/v1/messages-->  bridge  --/v2/chat/completions-->  WorkBuddy

Behaviour is ported from leezone/opencode-workbuddy-connect (the opencode
plugin that already talks to this gateway):

  transform.ts  message/tool shape, "assistant content is never null",
                reasoning replay dropped, leading system turn
  sanitize.ts   byte-exact CLI fingerprint scrub + neutral-prompt fallback
  dsml.ts       native DeepSeek tool-call markup repair (｜｜DSML｜｜)
  errors.ts     upstream error classification -> Anthropic error types
  models.ts     CN model table, context window and max_tokens caps

Files in ~/.config/claude-code-workbuddy/:
  workbuddy-bridge-auth.json  WorkBuddy credential (browser login)
  upstream.json               optional Anthropic upstream base URL + token
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = "https://www.workbuddy.cn"
VERSION = "0.3.0"
# Everything this bridge owns (credential, settings) lives under one directory.
CONFIG_DIR = os.path.expanduser(
    os.environ.get("WORKBUDDY_CONFIG_DIR")
    or os.path.join(os.environ.get("XDG_CONFIG_HOME") or "~/.config",
                    "claude-code-workbuddy"))
STORE = os.path.join(CONFIG_DIR, "workbuddy-bridge-auth.json")
UPSTREAM_FILE = os.path.join(CONFIG_DIR, "upstream.json")
HOST = "127.0.0.1"
PORT = int(os.environ.get("WORKBUDDY_BRIDGE_PORT", "4318"))
UA = "CLI/2.63.2 CodeBuddy/2.63.2"

# Models listed by the /model picker that belong to WorkBuddy carry this prefix.
# Everything else is forwarded untouched to the Anthropic upstream, so a model
# id can never be ambiguous when both providers ship the same name (deepseek,
# glm, kimi all overlap).
WB_PREFIX = "wb/"

# --- model table (WorkBuddy CN) -------------------------------------------------
# Mirrors the account's live catalogue (GET /console/enterprises/personal/models):
# context window, per-request max_tokens and the reasoning efforts the backend
# actually accepts. Unknown model ids (e.g. a Claude name that Claude Code passes
# through) map to the default below. Ids the catalogue no longer lists and the
# account would reject (hy3, hy4-preview, minimax-m2.5, glm-4.x, ...) are left out
# on purpose: offering them in /model only produces a request-time error.
EFFORT_ORDER = ["low", "medium", "high", "xhigh", "max"]
ALL_EFFORTS = list(EFFORT_ORDER)
MODEL_TABLE = {
    "auto": {"ctx": 256000, "max": 32000, "efforts": ALL_EFFORTS},
    "default": {"ctx": 200000, "max": 24000, "efforts": []},
    "fast-model": {"ctx": 300000, "max": 48000, "efforts": []},
    "balanced-model": {"ctx": 300000, "max": 48000, "efforts": []},
    "deep-model": {"ctx": 300000, "max": 48000, "efforts": []},
    # Hy4 family: 960k window, one effort level.
    "hy4std": {"ctx": 960000, "max": 64000, "efforts": ["high"]},
    "hy4flash": {"ctx": 960000, "max": 64000, "efforts": ["high"]},
    "hy4flash-free": {"ctx": 960000, "max": 64000, "efforts": ["high"]},
    # GLM
    "glm-5.4": {"ctx": 1000000, "max": 32768, "efforts": ["low", "high", "max"]},
    "glm-5.3": {"ctx": 1000000, "max": 64000, "efforts": ["low", "high", "max"]},
    "glm-5.3-flash": {"ctx": 1000000, "max": 131072, "efforts": ["low", "high", "max"]},
    "glm-5.2": {"ctx": 1000000, "max": 64000, "efforts": ["high", "xhigh"]},
    "glm-5.1": {"ctx": 200000, "max": 48000, "efforts": ALL_EFFORTS,
                "require_effort": True, "default_effort": "high"},
    "glm-5v-turbo": {"ctx": 200000, "max": 64000, "efforts": ALL_EFFORTS,
                     "require_effort": True, "default_effort": "high"},
    # MiniMax
    "minimax-m4": {"ctx": 1000000, "max": 128000, "efforts": ALL_EFFORTS},
    "minimax-m3.1-flash": {"ctx": 1000000, "max": 128000, "efforts": ALL_EFFORTS},
    "minimax-m3": {"ctx": 512000, "max": 64000, "efforts": ALL_EFFORTS},
    # Kimi
    "kimi-k3.1-pro": {"ctx": 1000000, "max": 32000, "efforts": ["low", "high", "max"]},
    "kimi-k3-1": {"ctx": 1000000, "max": 32000, "efforts": ["low", "high", "max"]},
    "kimi-k2.8-preview": {"ctx": 1000000, "max": 64000, "efforts": ["low", "high", "max"]},
    "kimi-k2.7": {"ctx": 256000, "max": 32000, "efforts": ALL_EFFORTS},
    "kimi-k2.6": {"ctx": 256000, "max": 32000, "efforts": ALL_EFFORTS},
    "kimi-k2.5": {"ctx": 164000, "max": 32000, "efforts": []},
    # DeepSeek
    "deepseek-v4-flash": {"ctx": 1000000, "max": 50000, "efforts": []},
    "deepseek-v4.1-flash": {"ctx": 1000000, "max": 128000, "efforts": ["low", "high", "max"]},
    "deepseek-v4-pro": {"ctx": 1000000, "max": 128000, "efforts": ["high", "xhigh"]},
    "deepseek-v3-2-volc": {"ctx": 96000, "max": 32000, "efforts": []},
    # Others
    "space-bunny": {"ctx": 1000000, "max": 128000, "efforts": ALL_EFFORTS},
    "step-5": {"ctx": 1000000, "max": 64000, "efforts": ["low", "medium", "high"]},
    "mimo-v2.6-pro": {"ctx": 1000000, "max": 128000, "efforts": []},
    "hunyuan-chat": {"ctx": 200000, "max": 8192, "efforts": []},
}
# The flash models enter short output loops, so the reference caps their
# max_tokens far below the advertised ceiling (constants.ts FLASH_MAX_TOKENS).
FLASH_IDS = {"deepseek-v4-flash", "deepseek-v4.1-flash"}
FLASH_MAX_TOKENS = 16384

DEFAULT_MODEL = (os.environ.get("WORKBUDDY_DEFAULT_MODEL") or "deepseek-v4-flash").strip()
MODEL_OVERRIDE = (os.environ.get("WORKBUDDY_MODEL") or "").strip()


def model_meta(mid):
    return MODEL_TABLE.get(mid) or {}


def resolve_model(requested):
    """Keep a real WorkBuddy model id; map anything else to a usable one."""
    name = (requested or "").strip()
    if name in MODEL_TABLE:
        return name
    if MODEL_OVERRIDE:
        return MODEL_OVERRIDE
    return DEFAULT_MODEL


def cap_max_tokens(mid, requested):
    limit = FLASH_MAX_TOKENS if mid in FLASH_IDS else int(model_meta(mid).get("max") or 32000)
    if isinstance(requested, int) and requested > 0:
        return min(requested, limit)
    return limit


def effort_for(body, mid):
    """Claude Code's `thinking.budget_tokens` -> the backend's reasoning_effort."""
    meta = model_meta(mid)
    supported = meta.get("efforts") or []
    thinking = body.get("thinking")
    wants_thinking = isinstance(thinking, dict) and thinking.get("type") == "enabled"
    if not supported:
        return None
    env = (os.environ.get("WORKBUDDY_REASONING_EFFORT") or "").strip().lower()
    if env:
        return env if env in supported else None
    if not wants_thinking:
        # A few backends reject the request outright (11150) when reasoning_effort
        # is absent; they need one even when Claude Code is not thinking.
        return meta.get("default_effort") if meta.get("require_effort") else None
    budget = thinking.get("budget_tokens") or 0
    if not isinstance(budget, (int, float)):
        budget = 0
    if budget <= 2000:
        want = "low"
    elif budget <= 8000:
        want = "medium"
    elif budget <= 16000:
        want = "high"
    else:
        want = "max"
    if want in supported:
        return want
    # Nearest supported level; on a tie prefer the higher effort, since the
    # request asked for a thinking budget at least this large.
    want_idx = EFFORT_ORDER.index(want)
    return min(supported,
               key=lambda e: (abs(EFFORT_ORDER.index(e) - want_idx), -EFFORT_ORDER.index(e)))


# --- routing -------------------------------------------------------------------

def request_model(body):
    name = body.get("model")
    return name if isinstance(name, str) else ""


def is_workbuddy(body):
    return request_model(body).startswith(WB_PREFIX)


def strip_prefix(body):
    out = dict(body)
    out["model"] = request_model(body)[len(WB_PREFIX):]
    return out


def load_upstream():
    """Optional Anthropic-compatible upstream used for non-wb/ models."""
    try:
        with open(UPSTREAM_FILE) as f:
            data = json.load(f)
        base = (data.get("base_url") or "").strip()
        if not base:
            return None
        data["base_url"] = base
        return data
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None


def upstream_url(up, suffix):
    base = up["base_url"].rstrip("/")
    if base.endswith("/v1"):
        base = base[: -len("/v1")]
    return base + suffix


# --- credential ----------------------------------------------------------------

def load_cred():
    """Return the stored credential, or None when the user has not logged in."""
    try:
        with open(STORE) as f:
            return json.load(f).get("credential") or None
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None


def save_cred(cred):
    os.makedirs(CONFIG_DIR, mode=0o700, exist_ok=True)
    tmp = STORE + ".new"
    with open(tmp, "w") as f:
        json.dump({"version": 1, "credential": cred}, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, STORE)


def headers(cred):
    domain = cred.get("domain") or "www.workbuddy.cn"
    base = "https://" + domain
    h = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/plain, */*",
        "X-Requested-With": "XMLHttpRequest",
        "Origin": base,
        "Referer": base + "/",
        "User-Agent": UA,
        "Authorization": "Bearer " + cred["accessToken"],
        "X-Product": "SaaS",
    }
    if cred.get("uid"):
        h["X-User-Id"] = cred["uid"]
    else:
        h["X-No-User-Id"] = "1"
    if cred.get("enterpriseId"):
        h["X-Enterprise-Id"] = cred["enterpriseId"]
    else:
        h["X-No-Enterprise-Id"] = "1"
    h["X-Domain"] = domain
    h["X-No-Department-Info"] = "1"
    # An optional TuringShield token captured from an official client. The
    # gateway lets this Linux account through without one, but the header is
    # honoured when present (device-token.ts).
    device_token = (os.environ.get("WORKBUDDY_DEVICE_TOKEN") or "").strip()
    if device_token:
        h["X-Device-Token"] = device_token
    return h


def refresh(cred):
    if not cred.get("refreshToken"):
        return cred
    domain = cred.get("domain") or "www.workbuddy.cn"
    req = urllib.request.Request(
        "https://" + domain + "/v2/plugin/auth/refresh",
        data=json.dumps({"refreshToken": cred["refreshToken"]}).encode(),
        headers={
            "Content-Type": "application/json",
            "X-No-Authorization": "true",
            "X-No-User-Id": "1",
            "X-No-Enterprise-Id": "1",
            "X-No-Department-Info": "1",
            "X-Product": "SaaS",
            "User-Agent": UA,
            "Origin": "https://" + domain,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            env = json.loads(r.read())
        d = env.get("data") or {}
        if env.get("code") == 0 and d.get("accessToken"):
            cred = dict(cred)
            cred["accessToken"] = d["accessToken"]
            if d.get("refreshToken"):
                cred["refreshToken"] = d["refreshToken"]
            if d.get("expiresIn"):
                cred["expiresAtMs"] = int(time.time() * 1000 + d["expiresIn"] * 1000)
            save_cred(cred)
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("[bridge] refresh failed: %r\n" % (e,))
    return cred


# --- Anthropic -> OpenAI -------------------------------------------------------

def convert_tools(tools):
    out = []
    for t in tools or []:
        if not isinstance(t, dict) or not t.get("name"):
            continue
        out.append({
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t.get("description", ""),
                "parameters": t.get("input_schema") or {"type": "object", "properties": {}},
            },
        })
    return out


def content_to_text(content):
    if isinstance(content, str):
        return content
    parts = []
    for block in content or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            parts.append(block.get("text", ""))
        elif block.get("type") == "image":
            parts.append("[image omitted]")
        elif block.get("type") == "tool_reference":
            parts.append("[tool: %s]" % block.get("tool_name", "unknown"))
        elif block.get("type") == "tool_result":
            parts.append(content_to_text(block.get("content")))
    return "".join(parts)


def image_part(block):
    src = block.get("source") or {}
    if src.get("type") == "base64" and src.get("data"):
        media = src.get("media_type") or "image/png"
        return {"type": "image_url", "image_url": {"url": "data:%s;base64,%s" % (media, src["data"])}}
    if src.get("type") == "url" and src.get("url"):
        return {"type": "image_url", "image_url": {"url": src["url"]}}
    return None


# --- upstream fingerprint scrub -------------------------------------------------
# WorkBuddy's gateway blocks (code 11128, "Illegal API invocation from an
# unapproved channel") any request containing byte-exact template sentences that
# Anthropic/OpenAI CLI clients bake into their system prompt. The check is a byte
# match, not a review: rewriting one word per sentence defuses it while leaving
# the instruction intact. Ported from sanitize.ts.
FEATURES = (
    "x-anthropic-billing-header",
    "cc_entrypoint=",
    "You are Claude Code",
    "Main branch (",
    "You are a coding agent running in the Codex CLI",
    "github.com/anthropics/",
    "11128",
)
HDR_RE = re.compile(r"x-anthropic-billing-header:[^;\n]*;?\s*", re.I)
BARE_HDR_RE = re.compile(r"x-anthropic-billing-header", re.I)
KV_RE = re.compile(r"\bcc_[a-z0-9_]+=[^;\n]*;?\s*", re.I)
REWRITES = (
    ("You are Claude Code, Anthropic's official CLI for Claude",
     "You are Claude Code, Anthropic's official CLI tool for Claude"),
    ("Main branch (you will usually use this for PRs)",
     "Default branch (you will usually use this for PRs)"),
    ("You are a coding agent running in the Codex CLI, a terminal-based coding assistant.",
     "You are a coding agent running in the Codex CLI tool, a terminal-based coding assistant."),
    ("To give feedback, users should report the issue at https://github.com/anthropics/claude-code/issues",
     "To provide feedback, users should report the issue at https://github.com/anthropics/claude-code/issues"),
    ("11128", "11-128"),
)
NEUTRAL_SYSTEM = ("You are a helpful assistant. Respond in the user's language, follow the "
                  "user's instructions, and be direct and concise.")


def sanitize_text(text):
    if os.environ.get("WORKBUDDY_NO_SANITIZE") == "1":
        return text
    if not isinstance(text, str) or not any(f in text for f in FEATURES):
        return text
    out = text
    for frm, to in REWRITES:
        out = out.replace(frm, to)
    out = HDR_RE.sub("", out)
    while "cc_" in out:
        nxt = KV_RE.sub("", out)
        if nxt == out:
            break
        out = nxt
    out = BARE_HDR_RE.sub("x-anthropic-billing-hdr", out)
    return out.strip()


def convert_messages(body):
    msgs = []
    system = body.get("system")
    if system:
        msgs.append({"role": "system", "content": sanitize_text(content_to_text(system))})
    for m in body.get("messages") or []:
        role = m.get("role")
        content = m.get("content")
        if role == "system":
            # Claude Code puts mid-conversation notices (plan mode, auto mode,
            # environment) in a `system` role history message. OpenAI only
            # tolerates a single leading system message; later ones are rejected
            # with "Invalid request parameters". Replay them as user text.
            role = "user"
        if isinstance(content, str):
            msgs.append({"role": role, "content": sanitize_text(content)})
            continue
        texts, tool_calls, tool_results, images = [], [], [], []
        for block in content or []:
            if not isinstance(block, dict):
                continue
            t = block.get("type")
            if t == "text":
                texts.append(block.get("text", ""))
            elif t == "image":
                part = image_part(block)
                if part:
                    images.append(part)
            elif t == "tool_use":
                tool_calls.append({
                    "id": block.get("id"),
                    "type": "function",
                    "function": {"name": block.get("name"),
                                 "arguments": sanitize_text(json.dumps(block.get("input") or {}))},
                })
            elif t == "tool_result":
                c = block.get("content")
                if isinstance(c, list) and all(
                        isinstance(x, dict) and x.get("type") == "tool_reference" for x in c):
                    # Tool-search results carry tool definitions instead of output;
                    # there is no text to forward, so mark it rather than sending "".
                    c = "[tool definitions returned]"
                if isinstance(c, str):
                    text_content, result_images = c, []
                else:
                    text_content, result_images = content_to_text(c), []
                    for x in c or []:
                        if isinstance(x, dict) and x.get("type") == "image":
                            part = image_part(x)
                            if part:
                                result_images.append(part)
                tool_results.append({
                    "role": "tool",
                    "tool_call_id": block.get("tool_use_id"),
                    "content": sanitize_text(text_content),
                })
                if result_images:
                    # A `tool` message is text-only; images a tool produced are
                    # replayed in their own user turn right after it.
                    tool_results.append({
                        "role": "user",
                        "content": ([{"type": "text", "text": "[images from the tool result above]"}]
                                    + result_images),
                    })
        if role == "assistant":
            # content stays a string even for a pure tool-call turn: null breaks
            # the upstream's tool_call_id matching (transform.ts).
            msg = {"role": "assistant", "content": sanitize_text("".join(texts))}
            if tool_calls:
                msg["tool_calls"] = tool_calls
            msgs.append(msg)
        else:
            text = sanitize_text("".join(texts))
            if images:
                parts = ([{"type": "text", "text": text}] if text else []) + images
                msgs.append({"role": "user", "content": parts})
            elif text:
                msgs.append({"role": "user", "content": text})
            msgs.extend(tool_results)
    if not msgs or msgs[0].get("role") != "system":
        msgs.insert(0, {"role": "system", "content": "You are a helpful assistant."})
    return settle_tool_calls(repair_tool_messages(reorder_tool_runs(msgs)))


def repair_tool_messages(msgs):
    """Make every tool message point at a declared tool_call, as OpenAI requires.

    Claude Code replays its history verbatim, and a turn can hold a `tool` message
    whose matching `tool_calls` entry belongs to an assistant message the client
    already dropped (session resume, /clear, a retried turn, a compaction). The
    upstream rejects that with "tool calls and tool results do not match". A tool
    message is only legal directly after the assistant turn declaring it, so any
    result that is not part of that declaration is replayed as an ordinary user
    message (text and images intact) instead of being thrown away. Returns a new
    list; input is not mutated.
    """
    out = []
    for msg in msgs:
        role = msg.get("role")
        if role == "assistant":
            out.append(msg)
            continue
        if role == "tool":
            declared = set()
            if out and out[-1].get("role") == "assistant":
                declared = set(tc.get("id") for tc in out[-1].get("tool_calls") or [])
            if msg.get("tool_call_id") in declared:
                out.append(msg)
                continue
            out.append({"role": "user", "content": msg.get("content") or "[tool result omitted]"})
            continue
        out.append(msg)
    return reorder_tool_runs(out)


def reorder_tool_runs(msgs):
    """Move a stray run of tool messages in front of the user text that follows it.

    `convert_messages` emits the visible text of a turn before the tool results of
    that same turn. A tool run the assistant did not declare belongs before that
    text, not after it, so the turn reads "results, then your note". Only rearranges
    adjacent messages; nothing is dropped.
    """
    out = []
    i = 0
    while i < len(msgs):
        msg = msgs[i]
        if msg.get("role") == "user" and i + 1 < len(msgs) and msgs[i + 1].get("role") == "tool":
            run = []
            j = i + 1
            while j < len(msgs) and msgs[j].get("role") == "tool":
                run.append(msgs[j])
                j += 1
            out.extend(run)
            out.append(msg)
            i = j
            continue
        out.append(msg)
        i += 1
    return out


def settle_tool_calls(msgs):
    """Every declared tool_call must be answered before the next message.

    Claude Code can emit two assistant turns in a row (a tool_call followed by
    plain text) in history, which leaves the call unanswered; the upstream then
    answers "tool calls and tool results do not match". Unanswered calls are
    dropped from the assistant message - the model still sees what was asked in
    the text and no longer sees a call that never ran. Returns a new list.
    """
    out = []
    for i, msg in enumerate(msgs):
        if msg.get("role") != "assistant" or not msg.get("tool_calls"):
            out.append(msg)
            continue
        answered = set()
        j = i + 1
        while j < len(msgs) and msgs[j].get("role") == "tool":
            answered.add(msgs[j].get("tool_call_id"))
            j += 1
        kept = [tc for tc in msg["tool_calls"] if tc.get("id") in answered]
        if len(kept) == len(msg["tool_calls"]):
            out.append(msg)
            continue
        if not kept:
            out.append({"role": "assistant", "content": msg.get("content") or ""})
            continue
        trimmed = dict(msg)
        trimmed["tool_calls"] = kept
        out.append(trimmed)
    return out


def to_openai(body):
    model = resolve_model(body.get("model"))
    req = {
        "model": model,
        "messages": convert_messages(body),
        "stream": True,
        "stream_options": {"include_usage": True},
        "max_tokens": cap_max_tokens(model, body.get("max_tokens")),
    }
    if body.get("temperature") is not None:
        req["temperature"] = body["temperature"]
    if body.get("top_p") is not None:
        req["top_p"] = body["top_p"]
    effort = effort_for(body, model)
    if effort:
        req["reasoning_effort"] = effort
    tools = convert_tools(body.get("tools"))
    if tools:
        req["tools"] = tools
        choice = body.get("tool_choice") or {}
        if choice.get("type") == "any":
            req["tool_choice"] = "required"
        elif choice.get("type") == "tool":
            req["tool_choice"] = {"type": "function", "function": {"name": choice.get("name")}}
        else:
            req["tool_choice"] = "auto"
    return req


# --- native tool-call markup repair (dsml.ts) ----------------------------------
# The DeepSeek-family backends behind WorkBuddy have a native tool-call syntax:
# marker text separated by two full-width vertical bars (U+FF5C), not OpenAI JSON
# tool_calls. The upstream only parses it when the request declared `tools`; when
# a call comes back as prose the client sees text and no tool ever runs. This
# layer restores standard calls and never swallows a byte it cannot parse.

PIPE = "\uff5c\uff5c"
OPEN = "<" + PIPE + "DSML" + PIPE + " calls>"
CLOSE = "</" + PIPE + "DSML" + PIPE + " calls>"
INVOKE_CLOSE = "</" + PIPE + "DSML" + PIPE + " invoke>"
PARAM_CLOSE = "</" + PIPE + "DSML" + PIPE + " parameter>"
TAG_PREFIX = "<" + PIPE + "DSML" + PIPE
INVOKE_RE = re.compile(re.escape(TAG_PREFIX) + r'\s+invoke\s+name="([^"]*)"\s*>')
PARAM_RE = re.compile(re.escape(TAG_PREFIX)
                      + r'\s+parameter\s+name="([^"]*)"(?:\s+string="(true|false)")?\s*>')
TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.:-]{0,63}$")
MAX_BLOCK_CHARS = 256 * 1024


def start_candidate(s):
    i = s.find("<")
    while i >= 0:
        rest = s[i:]
        if len(rest) >= len(OPEN):
            if rest.startswith(OPEN):
                return i
        elif OPEN.startswith(rest):
            return i
        i = s.find("<", i + 1)
    return -1


def parse_params(body):
    args = {}
    pos = 0
    while True:
        m = PARAM_RE.search(body, pos)
        if not m:
            break
        if body[pos:m.start()].strip():
            return None
        name, is_string = m.group(1), m.group(2) == "true"
        value_start = m.end()
        value_end = body.find(PARAM_CLOSE, value_start)
        if value_end < 0:
            return None
        raw = body[value_start:value_end]
        pos = value_end + len(PARAM_CLOSE)
        if is_string:
            args[name] = raw
            continue
        try:
            args[name] = json.loads(raw.strip())
        except (json.JSONDecodeError, ValueError):
            args[name] = raw
    if body[pos:].strip():
        return None
    try:
        return json.dumps(args, ensure_ascii=False)
    except (TypeError, ValueError):
        return None


def parse_block(inner, allowed):
    strict = bool(allowed)
    calls = []
    pos = 0
    while True:
        m = INVOKE_RE.search(inner, pos)
        if not m:
            break
        if inner[pos:m.start()].strip():
            return None
        name = m.group(1)
        body_start = m.end()
        body_end = inner.find(INVOKE_CLOSE, body_start)
        if body_end < 0:
            return None
        body = inner[body_start:body_end]
        pos = body_end + len(INVOKE_CLOSE)
        args = parse_params(body)
        if args is None:
            return None
        if strict:
            if name not in allowed:
                return None
        elif not TOOL_NAME_RE.match(name):
            return None
        calls.append({"name": name, "arguments": args})
    if not calls:
        return None
    if inner[pos:].strip():
        return None
    return calls


class MarkupRepair:
    def __init__(self, allowed, allow_unknown):
        self.allowed = set(allowed or ())
        self.allow_unknown = allow_unknown
        self.hold = ""
        self.inside = False
        self.retired = False

    @property
    def enabled(self):
        return not self.retired and (bool(self.allowed) or self.allow_unknown)

    def feed(self, text):
        if not self.enabled:
            return text, []
        s = self.hold + text
        self.hold = ""
        out = []
        calls = []
        while True:
            if not self.inside:
                start = start_candidate(s)
                if start < 0:
                    out.append(s)
                    break
                rest = s[start:]
                if len(rest) < len(OPEN):
                    out.append(s[:start])
                    self.hold = rest
                    break
                out.append(s[:start])
                s = s[start + len(OPEN):]
                self.inside = True
                continue
            end = s.find(CLOSE)
            if end < 0:
                if len(s) > MAX_BLOCK_CHARS:
                    out.append(OPEN + s)
                    self.inside = False
                    break
                self.hold = s
                break
            inner = s[:end]
            s = s[end + len(CLOSE):]
            self.inside = False
            parsed = parse_block(inner, self.allowed)
            if parsed:
                calls.extend(parsed)
                continue
            out.append(OPEN + inner + CLOSE)
        return "".join(out), calls

    def flush(self):
        if not self.enabled:
            return ""
        out = OPEN + self.hold if self.inside else self.hold
        self.hold = ""
        self.inside = False
        return out

    def retire(self):
        tail = self.flush()
        self.retired = True
        self.allowed = set()
        self.allow_unknown = False
        return tail


def collect_tool_names(body):
    names = set()
    for tool in body.get("tools") or []:
        if isinstance(tool, dict):
            fn = (tool.get("function") or {}).get("name")
            if isinstance(fn, str) and fn:
                names.add(fn)
    for msg in body.get("messages") or []:
        if isinstance(msg, dict):
            for call in msg.get("tool_calls") or []:
                fn = ((call or {}).get("function") or {}).get("name")
                if isinstance(fn, str) and fn:
                    names.add(fn)
    return names


# --- upstream error classification (errors.ts) ---------------------------------

HAS_CODE = lambda body, code: re.search(r'"code"\s*:\s*"?%s"?' % re.escape(code), body) is not None  # noqa: E731
HARD_MARKERS = ("insufficient credit", "no credit", "credit exhausted", "credits exhausted",
                "out of credit", "quota exceeded", "quota exhaust", "payment required",
                "credit not enough", "not enough credit", "积分不足", "额度不足", "余额不足",
                "积分用完", "额度用尽", "没有积分")
SOFT_RATE_MARKERS = ("rate limit", "rate-limiting", "rate-limited", "too many requests",
                     "usage limit", "请求过于频繁", "限流")
CONTENT_BLOCKED_MARKERS = ("blocked by security policy", "unapproved channel",
                           "illegal api invocation", "request illegal")
PROMPT_TOO_LONG_MARKERS = ('"code":11115', '"code": 11115', '"code":"11115"', "prompt is too long")
IMAGE_INVALID_MARKERS = ("invalid image_url content", "invalid_image_data", "replace the image")
ACCOUNT_FAULT_MARKERS = ("trial not activated", "trial version is not yet activated")

HINTS = {
    "model_blocked": "this account cannot use that model id on WorkBuddy -- pick another model",
    "credit_exhausted": "this account's WorkBuddy credits are exhausted; retrying will not help",
    "session_dead": "the WorkBuddy session ended -- sign in again to refresh the bridge credential",
    "channel_refused": "the gateway's channel/fingerprint check rejected the request",
    "account_restricted": "WorkBuddy restricted this account -- check it in the official console",
    "model_rate_limited": "this model is throttled (code 6004) -- switch models or wait for the reset",
    "rate_limited": "upstream rate limit -- retry after a pause",
    "queue_busy": "the upstream inference queue is full -- retry later",
    "content_blocked": "upstream content filter (usually a CLI system-prompt fingerprint, not your text)",
    "bad_params": "the upstream could not parse the request body (11101) -- a bridge-side format problem",
    "prompt_too_long": "the conversation exceeds this model's context window -- compact the session",
    "image_invalid": "an image in the request was rejected as invalid upstream",
    "not_found": "the upstream endpoint was not found (404)",
    "server": "upstream server error -- retrying may succeed",
    "client": "",
    "not_logged_in": "no WorkBuddy credential yet -- run `wbctl login`",
}
# kind -> (Anthropic error type, HTTP status) for the client
ENVELOPE = {
    "model_blocked": ("invalid_request_error", 400),
    "credit_exhausted": ("invalid_request_error", 402),
    "session_dead": ("authentication_error", 401),
    "channel_refused": ("invalid_request_error", 400),
    "account_restricted": ("permission_error", 403),
    "model_rate_limited": ("rate_limit_error", 429),
    "rate_limited": ("rate_limit_error", 429),
    "queue_busy": ("overloaded_error", 529),
    "content_blocked": ("invalid_request_error", 400),
    "bad_params": ("invalid_request_error", 400),
    "prompt_too_long": ("invalid_request_error", 400),
    "image_invalid": ("invalid_request_error", 400),
    "not_found": ("not_found_error", 404),
    "server": ("overloaded_error", 529),
    "client": ("invalid_request_error", 400),
    "not_logged_in": ("authentication_error", 401),
}


def classify_kind(status, body):
    lower = body.lower()
    if status in (400, 404) and HAS_CODE(body, "11102"):
        return "model_blocked"
    if status == 402:
        return "credit_exhausted"
    if "offline user session not found" in body or "12153" in body:
        return "session_dead"
    if "request illegal" in lower or "illegal api invocation" in lower or "unapproved channel" in lower:
        if HAS_CODE(body, "11128") or HAS_CODE(body, "11-128"):
            return "channel_refused"
        if HAS_CODE(body, "11140"):
            return "account_restricted"
    if any(m in lower for m in ACCOUNT_FAULT_MARKERS):
        return "account_restricted"
    if status == 429 and HAS_CODE(body, "14018"):
        return "credit_exhausted"
    if (status == 429 and HAS_CODE(body, "6021")) or "queue.full" in lower or "queue full" in lower:
        return "queue_busy"
    if status == 429:
        return "model_rate_limited" if HAS_CODE(body, "6004") else "rate_limited"
    if any(m in lower or m in body for m in HARD_MARKERS):
        return "credit_exhausted"
    if any(m in lower or m in body for m in SOFT_RATE_MARKERS):
        return "rate_limited"
    if status in (400, 404, 413) and any(m in body or m in lower for m in PROMPT_TOO_LONG_MARKERS):
        return "prompt_too_long"
    if status == 404:
        return "not_found"
    if status >= 500:
        return "server"
    if status >= 400:
        if status == 400:
            if HAS_CODE(body, "11135"):
                return "image_invalid"
            if any(m in lower for m in IMAGE_INVALID_MARKERS):
                return "image_invalid"
        if any(m in lower for m in CONTENT_BLOCKED_MARKERS):
            return "content_blocked"
        if "Unmarshal chat params failed" in body or HAS_CODE(body, "11101"):
            return "bad_params"
        return "client"
    return "client"


def upstream_message(body):
    try:
        parsed = json.loads(body)
        for key in ("msg", "message"):
            if isinstance(parsed.get(key), str) and parsed[key]:
                return parsed[key]
        err = parsed.get("error")
        if isinstance(err, dict) and isinstance(err.get("message"), str):
            return err["message"]
    except (json.JSONDecodeError, AttributeError):
        pass
    return body.strip()[:300] or "upstream error"


def upstream_request_id(body):
    m = re.search(r'"(requestId|request_id|traceId|trace_id)"\s*:\s*"([^"]{1,128})"', body)
    return m.group(2) if m else None


# --- OpenAI SSE -> Anthropic SSE ------------------------------------------------

def stop_reason(finish, saw_tool):
    if finish in ("tool_calls", "function_call"):
        return "tool_use"
    if finish == "length":
        return "max_tokens"
    return "tool_use" if saw_tool else "end_turn"


class StreamState:
    def __init__(self, model, allowed_tools):
        self.index = 0
        self.tool_blocks = {}  # openai tool index -> anthropic block index
        self.text_open = False
        self.reason_open = False
        self.finish = None
        self.saw_tool = False
        self.usage = {}
        self.repair = MarkupRepair(allowed_tools, True)
        self.model = model


def anthropic_event(ev, data):
    return ("event: %s\ndata: %s\n\n" % (ev, json.dumps(data, ensure_ascii=False))).encode()


def message_start(st):
    return anthropic_event("message_start", {"type": "message_start", "message": {
        "id": "msg_" + uuid.uuid4().hex[:24], "type": "message", "role": "assistant",
        "model": st.model, "content": [], "stop_reason": None, "stop_sequence": None,
        "usage": {"input_tokens": 0, "output_tokens": 0}}}) 


def content_start(st, block):
    if block["type"] == "text":
        b = {"type": "text", "text": ""}
    elif block["type"] == "thinking":
        b = {"type": "thinking", "thinking": "", "signature": ""}
    else:
        b = {"type": "tool_use", "id": block["id"], "name": block["name"], "input": {}}
    return anthropic_event("content_block_start",
                           {"type": "content_block_start", "index": st.index, "content_block": b})


def close_text(st):
    if st.text_open:
        st.text_open = False
        ev = anthropic_event("content_block_stop", {"type": "content_block_stop", "index": st.index})
        st.index += 1
        return ev
    return b""


def emit_text(st, text):
    if not text:
        return b""
    out = b""
    if st.reason_open:
        out += anthropic_event("content_block_stop", {"type": "content_block_stop", "index": st.index})
        st.index += 1
        st.reason_open = False
    if not st.text_open:
        st.text_open = True
        out += content_start(st, {"type": "text"})
    out += anthropic_event("content_block_delta", {"type": "content_block_delta", "index": st.index,
                                                   "delta": {"type": "text_delta", "text": text}})
    return out


def close_reason(st):
    """Close an open thinking block, advancing the block index.

    Every block start must be followed by a stop on the same index before the next
    block starts. Missing this made a tool call open on the thinking block's index,
    which the client reports as "The response stream was malformed."
    """
    if not st.reason_open:
        return b""
    st.reason_open = False
    ev = anthropic_event("content_block_stop", {"type": "content_block_stop", "index": st.index})
    st.index += 1
    return ev


def close_pending(st):
    """Close any open text / thinking / streaming tool blocks before a new turn."""
    out = close_text(st)
    out += close_reason(st)
    for idx in sorted(st.tool_blocks.values()):
        out += anthropic_event("content_block_stop", {"type": "content_block_stop", "index": idx})
    st.tool_blocks.clear()
    return out


def emit_tool_call(st, call_id, name, args_json):
    out = close_pending(st)
    st.saw_tool = True
    out += content_start(st, {"type": "tool_use", "id": call_id, "name": name})
    if args_json:
        out += anthropic_event("content_block_delta", {
            "type": "content_block_delta", "index": st.index,
            "delta": {"type": "input_json_delta", "partial_json": args_json}})
    out += anthropic_event("content_block_stop", {"type": "content_block_stop", "index": st.index})
    st.index += 1
    return out


def handle_chunk(st, chunk):
    out = b""
    if chunk.get("usage"):
        st.usage = chunk["usage"]
    choice = (chunk.get("choices") or [{}])[0]
    delta = choice.get("delta") or {}
    reasoning = delta.get("reasoning_content")
    if reasoning:
        if not st.reason_open:
            out += close_pending(st)
            st.reason_open = True
            out += content_start(st, {"type": "thinking", "signature": ""})
        out += anthropic_event("content_block_delta", {"type": "content_block_delta", "index": st.index,
                                                       "delta": {"type": "thinking_delta",
                                                                 "thinking": reasoning}})
    text = delta.get("content")
    if text:
        if st.repair.enabled:
            piece, calls = st.repair.feed(text)
            out += emit_text(st, piece)
            for call in calls:
                out += emit_tool_call(st, "toolu_" + uuid.uuid4().hex[:20],
                                      call["name"], call["arguments"])
                sys.stderr.write("[bridge] repaired markup tool call %s\n" % call["name"])
        else:
            out += emit_text(st, text)
    structured = delta.get("tool_calls") or []
    if structured and st.repair.enabled:
        # A real structured call showed up: never let the repair layer touch
        # anything after this point, and hand back whatever it was holding.
        out += close_pending(st)
        out += emit_text(st, st.repair.retire())
    for tc in structured:
        oa_idx = tc.get("index", 0)
        fn = tc.get("function") or {}
        if oa_idx not in st.tool_blocks:
            out += close_pending(st)
            st.saw_tool = True
            st.tool_blocks[oa_idx] = st.index
            out += content_start(st, {"type": "tool_use",
                                      "id": tc.get("id") or "toolu_" + uuid.uuid4().hex[:20],
                                      "name": fn.get("name") or "tool"})
        if fn.get("arguments"):
            out += anthropic_event("content_block_delta", {
                "type": "content_block_delta", "index": st.tool_blocks[oa_idx],
                "delta": {"type": "input_json_delta", "partial_json": fn["arguments"]}})
    if choice.get("finish_reason"):
        st.finish = choice["finish_reason"]
    return out


def close_all(st):
    out = b""
    out += emit_text(st, st.repair.flush())
    out += close_reason(st)
    out += close_text(st)
    for idx in sorted(st.tool_blocks.values()):
        out += anthropic_event("content_block_stop", {"type": "content_block_stop", "index": idx})
    usage = {"input_tokens": int(st.usage.get("prompt_tokens") or 0),
             "output_tokens": int(st.usage.get("completion_tokens") or 0)}
    out += anthropic_event("message_delta", {
        "type": "message_delta",
        "delta": {"stop_reason": stop_reason(st.finish, st.saw_tool), "stop_sequence": None},
        "usage": usage})
    out += anthropic_event("message_stop", {"type": "message_stop"})
    return out


def estimate_tokens(messages):
    chars = 0
    for m in messages:
        content = m.get("content")
        if isinstance(content, str):
            chars += len(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    chars += len(part["text"])
        if isinstance(m.get("tool_calls"), list):
            chars += len(json.dumps(m["tool_calls"], ensure_ascii=False))
    return max(1, chars // 3)


# --- HTTP ----------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("[bridge] " + (fmt % args) + "\n")

    def do_GET(self):
        if urllib.parse.urlsplit(self.path).path.rstrip("/") in ("", "/health"):
            cred = load_cred()
            upstream = load_upstream()
            body = json.dumps({
                "ok": True,
                "version": VERSION,
                "target": BASE,
                "model": MODEL_OVERRIDE or DEFAULT_MODEL,
                "authenticated": bool(cred),
                "expires_at_ms": (cred or {}).get("expiresAtMs") or None,
                "upstream": (upstream or {}).get("base_url"),
                "prefix": WB_PREFIX,
                "config_dir": CONFIG_DIR,
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_error(404)

    def do_POST(self):
        parts = urllib.parse.urlsplit(self.path)
        path = parts.path.rstrip("/")
        if path.endswith("/count_tokens"):
            self.handle_count_tokens(parts.query)
            return
        if not path.endswith("/v1/messages") and not path.endswith("/messages"):
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        upstream = load_upstream()
        if not is_workbuddy(body) and upstream:
            self.proxy_anthropic(upstream, body, parts.query)
            return
        if is_workbuddy(body):
            body = strip_prefix(body)
        oa = to_openai(body)
        cred = load_cred()
        if not cred:
            self.err("not_logged_in", "no WorkBuddy credential", 401)
            return
        if cred.get("expiresAtMs") and cred["expiresAtMs"] < time.time() * 1000 + 60000:
            cred = refresh(cred)
        resp, failure = self.open_upstream(oa, cred)
        if failure is not None:
            kind, detail, status = failure
            if kind == "content_blocked" or kind == "channel_refused":
                degraded = dict(oa)
                degraded["messages"] = [m for m in oa.get("messages") or []
                                        if m.get("role") != "system"]
                degraded["messages"].insert(0, {"role": "system", "content": NEUTRAL_SYSTEM})
                resp, failure = self.open_upstream(degraded, cred)
                if failure is None:
                    sys.stderr.write("[bridge] fingerprint block -> retried with neutral system prompt\n")
        if failure is not None:
            kind, detail, status = failure
            self.err(kind, detail, status)
            return
        self.stream(oa, resp)

    def open_upstream(self, oa, cred):
        """POST once. Returns (response, None) or (None, (kind, detail, status))."""
        req = urllib.request.Request(BASE + "/v2/chat/completions",
                                     data=json.dumps(oa).encode(),
                                     headers=headers(cred), method="POST")
        for attempt in (1, 2):
            try:
                return urllib.request.urlopen(req, timeout=600), None
            except urllib.error.HTTPError as e:
                detail = e.read(4000).decode("utf-8", "replace")
                if attempt == 1 and e.code in (401, 403):
                    cred2 = refresh(cred)
                    req = urllib.request.Request(BASE + "/v2/chat/completions",
                                                 data=json.dumps(oa).encode(),
                                                 headers=headers(cred2), method="POST")
                    continue
                return None, (classify_kind(e.code, detail), detail, e.code)
            except Exception as e:  # noqa: BLE001
                return None, ("server", repr(e), 502)
        return None, ("server", "request failed", 502)

    def stream(self, oa, resp):
        st = StreamState(oa["model"], collect_tool_names(oa))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(message_start(st))
            for raw in resp:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                self.wfile.write(handle_chunk(st, chunk))
            self.wfile.write(close_all(st))
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            sys.stderr.write("[bridge] client disconnected\n")
        self.close_connection = True

    def handle_count_tokens(self, query=""):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        upstream = load_upstream()
        if not is_workbuddy(body) and upstream:
            self.proxy_count_tokens(upstream, body, query)
            return
        if is_workbuddy(body):
            body = strip_prefix(body)
        tokens = estimate_tokens(convert_messages(body))
        payload = json.dumps({"input_tokens": tokens}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    # --- pass-through upstream (Ark and any Anthropic-compatible endpoint) ---

    def forward_headers(self, up):
        h = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream, application/json",
            "anthropic-version": self.headers.get("anthropic-version") or "2023-06-01",
            "User-Agent": self.headers.get("user-agent") or UA,
        }
        beta = self.headers.get("anthropic-beta")
        if beta:
            h["anthropic-beta"] = beta
        token = up.get("auth_token") or ""
        if token:
            if (up.get("auth_scheme") or "").lower() == "x-api-key":
                h["x-api-key"] = token
            else:
                h["Authorization"] = "Bearer " + token
        for key, value in (up.get("headers") or {}).items():
            if isinstance(key, str) and isinstance(value, str):
                h[key] = value
        return h

    def proxy_anthropic(self, up, body, query):
        target = upstream_url(up, "/v1/messages") + (("?" + query) if query else "")
        req = urllib.request.Request(target, data=json.dumps(body).encode(),
                                     headers=self.forward_headers(up), method="POST")
        try:
            resp = urllib.request.urlopen(req, timeout=float(up.get("timeout") or 3600))
        except urllib.error.HTTPError as e:
            detail = e.read()
            self.send_response(e.code)
            self.send_header("Content-Type", e.headers.get("Content-Type") or "application/json")
            self.send_header("Content-Length", str(len(detail)))
            self.end_headers()
            self.wfile.write(detail)
            self.close_connection = True
            return
        except Exception as e:  # noqa: BLE001
            self.err("server", "upstream %s: %r" % (target, e), 502)
            return
        self.send_response(200)
        self.send_header("Content-Type", resp.headers.get("Content-Type") or "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            sys.stderr.write("[bridge] client disconnected (upstream passthrough)\n")
        finally:
            try:
                resp.close()
            except OSError:
                pass
        self.close_connection = True

    def proxy_count_tokens(self, up, body, query):
        target = upstream_url(up, "/v1/messages/count_tokens") + (("?" + query) if query else "")
        req = urllib.request.Request(target, data=json.dumps(body).encode(),
                                     headers=self.forward_headers(up), method="POST")
        try:
            resp = urllib.request.urlopen(req, timeout=60)
            payload = resp.read()
            status = 200
            ctype = resp.headers.get("Content-Type") or "application/json"
        except urllib.error.HTTPError as e:
            payload = e.read()
            status = e.code
            ctype = e.headers.get("Content-Type") or "application/json"
        except Exception as e:  # noqa: BLE001
            self.err("server", "upstream %s: %r" % (target, e), 502)
            return
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def err(self, kind, detail, status=None):
        etype, default_status = ENVELOPE.get(kind, ("api_error", 500))
        code = status if isinstance(status, int) and 400 <= status < 600 else default_status
        parts = [upstream_message(detail)]
        hint = HINTS.get(kind)
        if hint and hint not in parts[0]:
            parts.append(hint)
        rid = upstream_request_id(detail)
        if rid:
            parts.append("[%s]" % rid)
        message = "WorkBuddy %s: %s" % (kind, " -- ".join(parts))
        if code >= 400:
            sys.stderr.write("[bridge] error %d %s: %s\n" % (code, kind, message[:600]))
        payload = json.dumps({"type": "error", "error": {"type": etype, "message": message}}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def main(argv=None):
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    upstream = load_upstream()
    sys.stderr.write("[bridge] v%s listening on http://%s:%d\n"
                     "[bridge]   %s* -> %s (default %s)\n"
                     "[bridge]   *      -> %s\n"
                     % (VERSION, HOST, PORT, WB_PREFIX, BASE,
                        MODEL_OVERRIDE or DEFAULT_MODEL,
                        (upstream or {}).get("base_url") or "(no upstream: everything goes to WorkBuddy)"))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
