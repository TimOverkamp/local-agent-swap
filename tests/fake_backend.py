"""Tiny OpenAI-ish backend for tests (stdlib only).

Request body knobs: "stream" (SSE), "chunks", "delay" (seconds between chunks).
"""

import argparse
import json
import os
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

p = argparse.ArgumentParser()
p.add_argument("--port", type=int, required=True)
p.add_argument("--name", default="fake")
p.add_argument("--start-log")  # appends one line per start
p.add_argument("--child-pid-file")  # spawn a grandchild and record its pid
p.add_argument("--startup-delay", type=float, default=0)
p.add_argument("--exit-code", type=int)  # exit immediately (startup crash)
args = p.parse_args()

if args.exit_code is not None:
    sys.exit(args.exit_code)
if args.start_log:
    with open(args.start_log, "a") as f:
        f.write(f"{os.getpid()}\n")
if args.child_pid_file:
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    with open(args.child_pid_file, "w") as f:
        f.write(str(child.pid))
time.sleep(args.startup_delay)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj, status=200):
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/health":
            self._json({"status": "ok"})
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        info = {"backend": args.name, "model": body.get("model"), "path": self.path}
        if not body.get("stream"):
            return self._json(info)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        try:
            for i in range(body.get("chunks", 3)):
                self.wfile.write(f"data: {json.dumps({**info, 'i': i})}\n\n".encode())
                time.sleep(body.get("delay", 0))
            self.wfile.write(b"data: [DONE]\n\n")
        except (BrokenPipeError, ConnectionResetError):
            pass


ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()
