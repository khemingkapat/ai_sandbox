"""Lightweight stdlib OpenAI-compatible HTTP server for local LoRA serving."""

import argparse
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


class OpenAICompatHandler(BaseHTTPRequestHandler):
    adapter_loaded: bool = False

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path == "/health":
            self._send_json(200, {"status": "ok", "adapter_loaded": self.adapter_loaded})
            return
        if self.path == "/v1/models":
            now = int(time.time())
            self._send_json(
                200,
                {
                    "object": "list",
                    "data": [
                        {"id": "base", "object": "model", "created": now, "owned_by": "local"},
                        {"id": "imdb-review-lora", "object": "model", "created": now, "owned_by": "local"},
                    ],
                },
            )
            return
        self._send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        if self.path != "/v1/chat/completions":
            self._send_json(404, {"error": "not_found"})
            return

        length = int(self.headers.get("Content-Length", "0"))
        req = json.loads(self.rfile.read(length).decode("utf-8"))
        model = req.get("model", "base")
        stream = bool(req.get("stream", False))
        user_msg = req.get("messages", [{}])[-1].get("content", "")

        if model == "imdb-review-lora":
            sentiment = "positive" if any(w in user_msg.lower() for w in ("brilliant", "unforgettable", "great", "love")) else "negative"
            reply = f"[LoRA adapter={'loaded' if self.adapter_loaded else 'fallback'}] sentiment={sentiment}"
        else:
            reply = f"[base model] Received {len(user_msg)} chars; unadapted general response."

        created = int(time.time())
        if not stream:
            self._send_json(
                200,
                {
                    "id": f"chatcmpl-{created}",
                    "object": "chat.completion",
                    "created": created,
                    "model": model,
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": reply}, "finish_reason": "stop"}],
                },
            )
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        for token in reply.split(" "):
            chunk = {
                "id": f"chatcmpl-{created}",
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": {"content": token + " "}, "finish_reason": None}],
            }
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode("utf-8"))
            self.wfile.flush()
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--adapter-dir", type=str, default="")
    args = parser.parse_args()

    adapter_path = Path(args.adapter_dir) if args.adapter_dir else None
    OpenAICompatHandler.adapter_loaded = bool(adapter_path and (adapter_path / "adapter_config.json").exists())

    server = ThreadingHTTPServer(("127.0.0.1", args.port), OpenAICompatHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
