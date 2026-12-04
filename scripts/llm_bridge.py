#!/usr/bin/env python3
"""Anthropic Messages API -> any OpenAI-compatible chat completions API.

Claude Code speaks Anthropic's Messages format, and the free tiers that read
screenshots (Google Gemini, Groq, GitHub Models, Mistral, Zhipu...) speak
OpenAI's chat completions. This is the small adapter in between: it takes
POST /v1/messages, translates it (text, images, tools, tool results), asks the
upstream once without streaming, and replays the answer as the Anthropic
server-sent events Claude Code expects.

Standard library only: no pip install on the runner, nothing to keep in sync.

Environment:
  BRIDGE_UPSTREAM   base URL, e.g. https://generativelanguage.googleapis.com/v1beta/openai
  BRIDGE_PATH       the endpoint under it, default /chat/completions (Pollinations
                    serves its whole API on /openai, so set it to /openai there)
  BRIDGE_KEY        the provider's API key
  BRIDGE_MODEL      the provider's model name for every request
  BRIDGE_MASTER     optional: the token Claude Code must send (any value if unset)
  BRIDGE_PORT       default 4000
  BRIDGE_MAX_OUTPUT the largest max_tokens the provider takes, default 8192
                    (Claude Code asks for more when it talks to Claude)
  BRIDGE_VERBOSE    log each request and its outcome
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM = os.environ.get("BRIDGE_UPSTREAM", "").rstrip("/")
PATH = os.environ.get("BRIDGE_PATH", "/chat/completions")
KEY = os.environ.get("BRIDGE_KEY", "")
MODEL = os.environ.get("BRIDGE_MODEL", "")
MASTER = os.environ.get("BRIDGE_MASTER", "")
PORT = int(os.environ.get("BRIDGE_PORT", "4000"))
VERBOSE = os.environ.get("BRIDGE_VERBOSE", "") not in ("", "0")


def log(*a, always=False):
    # An error the agent only sees as "500" is worth printing even when the
    # per-request logging is off: pass always=True for every failure path.
    if VERBOSE or always:
        print(*a, file=sys.stderr, flush=True)


def _text_of(content):
    """Flatten a string or a list of Anthropic blocks into plain text."""
    if isinstance(content, str):
        return content
    out = []
    for b in content or []:
        if isinstance(b, str):
            out.append(b)
        elif b.get("type") == "text":
            out.append(b.get("text", ""))
    return "\n".join(x for x in out if x)


def _image_part(block):
    src = block.get("source") or {}
    if src.get("type") == "base64":
        url = "data:%s;base64,%s" % (src.get("media_type", "image/png"), src.get("data", ""))
    elif src.get("type") == "url":
        url = src.get("url", "")
    else:
        return None
    return {"type": "image_url", "image_url": {"url": url}}


def to_openai(body):
    """Anthropic Messages request -> OpenAI chat completions request."""
    msgs = []

    system = body.get("system")
    if system:
        msgs.append({"role": "system", "content": _text_of(system)})

    for m in body.get("messages", []):
        role, content = m.get("role"), m.get("content")
        if isinstance(content, str):
            msgs.append({"role": role, "content": content})
            continue

        blocks = content or []
        # tool_result blocks are separate "tool" messages, and must come first
        for b in blocks:
            if b.get("type") == "tool_result":
                inner = b.get("content")
                if isinstance(inner, list):
                    inner = "\n".join(
                        x.get("text", "") for x in inner if isinstance(x, dict) and x.get("type") == "text"
                    )
                msgs.append({"role": "tool", "tool_call_id": b.get("tool_use_id", ""), "content": inner or ""})

        parts, texts, calls = [], [], []
        for b in blocks:
            t = b.get("type")
            if t == "text":
                texts.append(b.get("text", ""))
                parts.append({"type": "text", "text": b.get("text", "")})
            elif t == "image":
                p = _image_part(b)
                if p:
                    parts.append(p)
            elif t == "tool_use":
                calls.append({
                    "id": b.get("id") or "call_" + uuid.uuid4().hex[:24],
                    "type": "function",
                    "function": {"name": b.get("name", ""), "arguments": json.dumps(b.get("input") or {})},
                })

        if role == "assistant":
            msg = {"role": "assistant", "content": "\n".join(texts) or None}
            if calls:
                msg["tool_calls"] = calls
            if msg["content"] or msg["tool_calls"]:
                msgs.append(msg)
        else:
            has_image = any(p.get("type") == "image_url" for p in parts)
            if has_image:
                msgs.append({"role": "user", "content": parts})
            elif parts or calls:
                msgs.append({"role": "user", "content": "\n".join(texts)})

    want = int(body.get("max_tokens") or 4096)
    cap = int(os.environ.get("BRIDGE_MAX_OUTPUT", "8192"))
    req = {"model": MODEL, "messages": msgs, "max_tokens": max(1, min(want, cap))}
    if body.get("temperature") is not None:
        req["temperature"] = body["temperature"]
    if body.get("stop_sequences"):
        req["stop"] = body["stop_sequences"]

    tools = body.get("tools") or []
    if tools:
        req["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": t.get("name", ""),
                    "description": t.get("description", ""),
                    "parameters": t.get("input_schema") or {"type": "object", "properties": {}},
                },
            }
            for t in tools
        ]
        tc = body.get("tool_choice") or {}
        kind = tc.get("type") if isinstance(tc, dict) else None
        if kind == "any":
            req["tool_choice"] = "required"
        elif kind == "tool" and tc.get("name"):
            req["tool_choice"] = {"type": "function", "function": {"name": tc["name"]}}
        elif kind == "auto":
            req["tool_choice"] = "auto"
        elif kind == "none":
            req["tool_choice"] = "none"
    return req


def from_openai(data, model):
    """OpenAI chat completion -> (Anthropic content blocks, stop_reason, usage)."""
    choice = (data.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    blocks = []

    text = msg.get("content")
    if isinstance(text, list):
        text = _text_of(text)
    if text:
        blocks.append({"type": "text", "text": text})

    for c in msg.get("tool_calls") or []:
        fn = c.get("function") or {}
        raw = fn.get("arguments")
        if isinstance(raw, str):
            try:
                args = json.loads(raw) if raw.strip() else {}
            except ValueError:
                args = {}
        else:
            args = raw or {}
        blocks.append({
            "type": "tool_use",
            "id": c.get("id") or "call_" + uuid.uuid4().hex[:24],
            "name": fn.get("name", ""),
            "input": args,
        })
    if not blocks:
        blocks.append({"type": "text", "text": ""})

    finish = choice.get("finish_reason")
    if any(b["type"] == "tool_use" for b in blocks):
        stop = "tool_use"
    elif finish == "length":
        stop = "max_tokens"
    elif finish == "content_filter":
        stop = "refusal"
    else:
        stop = "end_turn"

    usage = data.get("usage") or {}
    return blocks, stop, {
        "input_tokens": usage.get("prompt_tokens") or 0,
        "output_tokens": usage.get("completion_tokens") or 0,
    }


def call_upstream(req):
    url = UPSTREAM + ("" if UPSTREAM.endswith(PATH) else PATH)
    r = urllib.request.Request(
        url,
        data=json.dumps(req).encode(),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + KEY},
        method="POST",
    )
    with urllib.request.urlopen(r, timeout=600) as resp:
        raw = resp.read()
        status = resp.status
        ctype = resp.headers.get("Content-Type") or "?"
    # A 2xx is not proof of a chat completion: a gateway can answer with an empty
    # body, an HTML error page or an SSE stream. Name which one it was, so the
    # error does not read as a model failure at "line 1 column 1".
    if raw.lstrip().startswith(b"data:"):
        raise RuntimeError("upstream answered %d %s with an SSE stream: %r" % (status, ctype, raw[:200]))
    if not raw.strip():
        raise RuntimeError("upstream answered %d %s with an empty body" % (status, ctype))
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        raise RuntimeError("upstream answered %d %s with a body that is not JSON: %r" % (status, ctype, raw[:300]))


def probe():
    """One tiny request before the agents start: a wrong key, model name or path
    fails here, in the job log, instead of inside the agent's first turn."""
    try:
        data = call_upstream({"model": MODEL, "messages": [{"role": "user", "content": "ping"}], "max_tokens": 8})
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:400]
        log("probe FAILED: HTTP %d %s" % (e.code, detail), always=True)
        return 1
    except Exception as e:  # noqa: BLE001 - the run must say why it cannot start
        log("probe FAILED:", repr(e), always=True)
        return 1
    choice = (data.get("choices") or [{}])[0]
    log("probe ok: %s answered, finish_reason=%s" % (UPSTREAM, choice.get("finish_reason")), always=True)
    return 0


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _json(self, code, obj):
        raw = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _event(self, name, obj):
        chunk = ("event: %s\ndata: %s\n\n" % (name, json.dumps(obj))).encode()
        self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
        self.wfile.flush()

    def do_GET(self):
        if self.path.rstrip("/").endswith("/models"):
            return self._json(200, {"data": [{"id": MODEL, "type": "model", "display_name": MODEL}]})
        return self._json(404, {"type": "error", "error": {"type": "not_found_error", "message": self.path}})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self._json(400, {"type": "error", "error": {"type": "invalid_request_error", "message": "bad JSON"}})

        if MASTER:
            auth = self.headers.get("Authorization") or self.headers.get("x-api-key") or ""
            if auth.replace("Bearer ", "").strip() != MASTER:
                return self._json(401, {"type": "error", "error": {"type": "authentication_error", "message": "bad token"}})

        path = self.path.split("?")[0].rstrip("/")
        if path.endswith("/count_tokens"):
            text = json.dumps(body.get("messages") or []) + json.dumps(body.get("system") or "")
            return self._json(200, {"input_tokens": max(1, len(text) // 4)})
        if not path.endswith("/messages"):
            return self._json(404, {"type": "error", "error": {"type": "not_found_error", "message": self.path}})

        started = time.time()
        try:
            data = call_upstream(to_openai(body))
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:600]
            log("upstream HTTP", e.code, detail, always=True)
            kind = {401: "authentication_error", 403: "permission_error", 404: "not_found_error",
                    429: "rate_limit_error"}.get(e.code, "api_error")
            return self._json(e.code if e.code in (401, 403, 404, 429) else 500,
                              {"type": "error", "error": {"type": kind, "message": detail}})
        except Exception as e:  # noqa: BLE001 - the agent must see every failure
            log("upstream failed", repr(e), always=True)
            return self._json(500, {"type": "error", "error": {"type": "api_error", "message": repr(e)[:300]}})

        blocks, stop, usage = from_openai(data, MODEL)
        msg_id = "msg_" + uuid.uuid4().hex[:24]
        log("ok %.1fs %d blocks stop=%s" % (time.time() - started, len(blocks), stop))

        if not body.get("stream"):
            return self._json(200, {
                "id": msg_id, "type": "message", "role": "assistant", "model": MODEL,
                "content": blocks, "stop_reason": stop, "stop_sequence": None, "usage": usage,
            })

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        self._event("message_start", {"type": "message_start", "message": {
            "id": msg_id, "type": "message", "role": "assistant", "model": MODEL,
            "content": [], "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": usage["input_tokens"], "output_tokens": 0}}})
        for i, b in enumerate(blocks):
            if b["type"] == "text":
                self._event("content_block_start", {"type": "content_block_start", "index": i,
                                                    "content_block": {"type": "text", "text": ""}})
                if b["text"]:
                    self._event("content_block_delta", {"type": "content_block_delta", "index": i,
                                                        "delta": {"type": "text_delta", "text": b["text"]}})
            else:
                self._event("content_block_start", {"type": "content_block_start", "index": i,
                                                    "content_block": {"type": "tool_use", "id": b["id"],
                                                                      "name": b["name"], "input": {}}})
                self._event("content_block_delta", {"type": "content_block_delta", "index": i,
                                                    "delta": {"type": "input_json_delta",
                                                              "partial_json": json.dumps(b["input"])}})
            self._event("content_block_stop", {"type": "content_block_stop", "index": i})

        self._event("message_delta", {"type": "message_delta",
                                      "delta": {"stop_reason": stop, "stop_sequence": None},
                                      "usage": {"output_tokens": usage["output_tokens"]}})
        self._event("message_stop", {"type": "message_stop"})
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()


def main():
    if not UPSTREAM or not KEY or not MODEL:
        sys.exit("BRIDGE_UPSTREAM, BRIDGE_KEY and BRIDGE_MODEL are required")
    log("bridging :%d -> %s (%s)" % (PORT, UPSTREAM, MODEL))
    if os.environ.get("BRIDGE_PROBE"):
        if probe():
            sys.exit("the model bridge cannot reach %s: the job log above says why" % UPSTREAM)
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
