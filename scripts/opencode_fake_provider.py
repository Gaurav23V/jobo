"""A fake OpenAI-compatible model provider on 127.0.0.1, for tests of the OpenCode runner.

One scenario function per model id:
scenario(ctx) -> ("tools", [(name, args_dict), ...]) | ("text", str) | ("slow", seconds then text)
                 | ("quota", None)          a subscription-style limit (opencode: provider.quota)
                 | ("go-limit", seconds)    OpenCode Go's limit with its retry-after header (provider.go-limit)
ctx: dict(model, turn (assistant msgs so far), tool_results (list[str] since last assistant), body, tools_offered)
Every request body is dumped to <logdir>/req_<n>_<model>.json. patch_config() adds the provider to the config the
driver builds (opencode_driver.build_config), leaving everything else of it as the driver wrote it."""
import json
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


class Fake:
    def __init__(self, scenarios, logdir, port=0):
        self.scenarios, self.logdir = scenarios, Path(logdir)
        self.logdir.mkdir(parents=True, exist_ok=True)
        self.n = 0
        self.lock = threading.Lock()
        self.requests = []  # (n, model, turn, decision)
        fake = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                b = json.dumps({"data": [{"id": m} for m in fake.scenarios]}).encode()
                self.send_response(200); self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(b))); self.end_headers(); self.wfile.write(b)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}")
                with fake.lock:
                    fake.n += 1
                    n = fake.n
                model = body.get("model")
                msgs = body.get("messages", [])
                last_assistant = max([i for i, m in enumerate(msgs) if m.get("role") == "assistant"], default=-1)
                results = []
                for m in msgs[last_assistant + 1:]:
                    if m.get("role") == "tool":
                        c = m.get("content")
                        results.append(c if isinstance(c, str) else json.dumps(c))
                turn = sum(1 for m in msgs if m.get("role") == "assistant")
                tools = [t.get("function", {}).get("name") for t in body.get("tools", [])]
                (fake.logdir / f"req_{n:03d}_{model}.json").write_text(json.dumps(body, indent=1))
                ctx = dict(model=model, turn=turn, tool_results=results, body=body, tools_offered=tools)
                decision = fake.scenarios[model](ctx)
                fake.requests.append((n, model, turn, decision[0] if decision else None))
                kind = decision[0]
                if kind == "quota":
                    e = json.dumps({"error": {"message": "You exceeded your current quota: usage limit reached",
                                              "type": "insufficient_quota", "code": "insufficient_quota"}}).encode()
                    self.send_response(429); self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(e))); self.end_headers(); self.wfile.write(e)
                    return
                if kind == "go-limit":
                    e = json.dumps({"type": "error", "status": 429, "code": "GoUsageLimitError",
                                    "message": "OpenCode Go usage limit reached (5-hour, resets in 39m).",
                                    "error": {"type": "GoUsageLimitError", "message": "usage limit reached"},
                                    "metadata": {"limitName": "5 hour"}}).encode()
                    self.send_response(429); self.send_header("content-type", "application/json")
                    self.send_header("retry-after", str(decision[1]))
                    self.send_header("content-length", str(len(e))); self.end_headers(); self.wfile.write(e)
                    return
                if kind == "slow":
                    time.sleep(decision[1])
                    kind, decision = "text", ("text", "slow done")
                self.send_response(200)
                self.send_header("content-type", "text/event-stream"); self.send_header("cache-control", "no-cache")
                self.send_header("connection", "close"); self.end_headers()
                cid = "chatcmpl-" + uuid.uuid4().hex[:8]

                def chunk(delta, finish=None, usage=None):
                    d = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()), "model": model,
                         "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
                    if usage:
                        d["usage"] = usage
                    self.wfile.write(b"data: " + json.dumps(d).encode() + b"\n\n"); self.wfile.flush()

                chunk({"role": "assistant", "content": ""})
                if kind == "tools":
                    for i, (name, args) in enumerate(decision[1]):
                        chunk({"tool_calls": [{"index": i, "id": f"call_{n}_{i}", "type": "function",
                                               "function": {"name": name, "arguments": json.dumps(args)}}]})
                    chunk({}, "tool_calls")
                else:
                    chunk({"content": decision[1]}); chunk({}, "stop")
                self.wfile.write(b"data: " + json.dumps({"id": cid, "object": "chat.completion.chunk", "model": model,
                    "choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}).encode() + b"\n\n")
                self.wfile.write(b"data: [DONE]\n\n"); self.wfile.flush()

        self.server = ThreadingHTTPServer(("127.0.0.1", port), H)
        self.server.daemon_threads = True
        self.port = self.server.server_port
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def provider_block(self):
        """The v2 top-level `providers` block for the fake models. Every model carries the
        `high` / `max` thinking variants so `-m fake/primary#high` resolves; the request body
        keeps the base model id, so scenarios still key on `primary` / `fallback`."""
        models = {}
        for m in self.scenarios:
            models[m] = {
                "name": m,
                "tool_call": True,
                "capabilities": {"tools": True, "input": ["text"], "output": ["text"],
                                 "reasoning": {"supported": True, "effort": ["high", "max"]}},
                "variants": [
                    {"id": "high", "settings": {"reasoningEffort": "high"}},
                    {"id": "max", "settings": {"reasoningEffort": "max"}},
                ],
            }
        return {"providers": {"fake": {
            "name": "Fake",
            "package": "@opencode/ai/providers/openai-compatible",
            "settings": {"baseURL": f"http://127.0.0.1:{self.port}/v1", "apiKey": "x"},
            "models": models,
        }}}

    def close(self):
        self.server.shutdown(); self.server.server_close()


def patch_config(fake):
    """Wrap the REAL opencode_driver.build_config, merging only the fake provider into the
    existing `providers` block (the OpenKodo provider stays)."""
    from module4 import opencode_driver as od
    real = od.build_config

    def build(**kw):
        cfg = real(**kw)
        providers = dict(cfg.get("providers") or {})
        providers.update(fake.provider_block()["providers"])
        cfg["providers"] = providers
        return cfg
    od.build_config = build
    return real
