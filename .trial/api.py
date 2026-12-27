"""A mock Messages API: hands Claude Code one Bash command after another, logs the results."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CMDS = json.load(open(".trial/cmds.json"))


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def do_GET(self): self.send_response(404); self.end_headers()

    def do_POST(self):
        b = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}")
        if "messages" not in b or "count_tokens" in self.path:
            self.send_response(200); self.send_header("content-type", "application/json"); self.end_headers()
            self.wfile.write(b'{"input_tokens":1}'); return
        done = [c for m in b["messages"] if isinstance(m["content"], list) for c in m["content"] if c.get("type") == "tool_result"]
        n = len(done)
        if n and b.get("tools"):
            t = done[-1]["content"]; t = t if isinstance(t, str) else "".join(x.get("text", "") for x in t)
            print(f"--- {CMDS[n - 1]}\nerror={done[-1].get('is_error')}\n{t[-1200:]}", flush=True)
        self.send_response(200); self.send_header("content-type", "text/event-stream"); self.end_headers()
        def ev(t, d): self.wfile.write(f"event: {t}\ndata: {json.dumps({'type': t, **d})}\n\n".encode())
        ev("message_start", {"message": {"id": f"msg_{n}", "type": "message", "role": "assistant", "model": b.get("model"), "content": [], "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}})
        if b.get("tools") and n < len(CMDS):
            ev("content_block_start", {"index": 0, "content_block": {"type": "tool_use", "id": f"toolu_{n}", "name": "Bash", "input": {}}})
            ev("content_block_delta", {"index": 0, "delta": {"type": "input_json_delta", "partial_json": json.dumps({"command": CMDS[n], "description": "x", "timeout": 300000})}})
            stop = "tool_use"
        else:
            ev("content_block_start", {"index": 0, "content_block": {"type": "text", "text": ""}})
            ev("content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": "done"}}); stop = "end_turn"
        ev("content_block_stop", {"index": 0}); ev("message_delta", {"delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 1}}); ev("message_stop", {})


ThreadingHTTPServer(("127.0.0.1", 8099), H).serve_forever()
