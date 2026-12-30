"""Authenticated loopback API and a single serialized queue worker."""
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import threading
import time
import traceback

from core import Remote, Store
from worker import Units, Worker


def credentials():
    return json.loads((Path(os.environ["CREDENTIALS_DIRECTORY"]) / "library.json").read_text())


def handler(store, token):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return  # Keep request credentials and library metadata out of the journal.

        def reply(self, code, obj):
            data = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def authorized(self):
            if not hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + token):
                self.reply(401, {"error": "Unauthorized"})
                return False
            return True

        def do_GET(self):
            if self.path == "/updates.json":
                self.reply(200, {"addons": {"paper-autotranslate@superjackche.github.io": {"updates": []}}})
                return
            if self.authorized():
                if self.path == "/status":
                    self.reply(200, store.status())
                else:
                    self.reply(404, {"error": "Not found"})

        def do_POST(self):
            if not self.authorized():
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 1 <= length <= 32768:
                    raise ValueError("Invalid request size")
                data = json.loads(self.rfile.read(length))
                if self.path == "/enqueue":
                    store.enqueue(data["keys"])
                elif self.path == "/pause":
                    if type(data["paused"]) is not bool:
                        raise ValueError("Expected boolean paused")
                    store.set_meta("paused", data["paused"])
                elif self.path == "/retry":
                    if not store.retry(data["source"]):
                        raise ValueError("Only stopped requests can be retried")
                    store.request(source, state="waiting", error="", next_at=0, retry_requested=1,
                                  remote_attempts=0, redo_generation=0, replaces_job="")
                else:
                    self.reply(404, {"error": "Not found"})
                    return
                self.reply(200, {"ok": True})
            except (ValueError, KeyError, TypeError) as exc:
                self.reply(400, {"error": str(exc)})
    return Handler


def main(path):
    cfg = json.loads(Path(path).read_text())
    root = Path(cfg["state_dir"])
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    import fcntl
    lock = (root / "worker.lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    secret = credentials()
    store = Store(root / "queue.sqlite")
    if store.meta("schema", 1) != 1:
        raise RuntimeError("Unsupported queue schema")
    store.set_meta("schema", 1)
    remote = Remote(cfg, secret)
    worker = Worker(cfg, remote, store, Units(cfg))
    stopped = threading.Event()

    def loop():
        while not stopped.is_set():
            try:
                worker.step()
                store.set_meta("worker_error", "")
            except Exception as exc:
                store.set_meta("worker_error", type(exc).__name__ + ": " + str(exc))
                traceback.print_exc()
            stopped.wait(5)

    server = ThreadingHTTPServer((cfg["listen"], cfg["port"]), handler(store, secret["backend_token"]))
    thread = threading.Thread(target=loop)
    thread.start()
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown).start())
    try:
        server.serve_forever()
    finally:
        stopped.set()
        thread.join(timeout=cfg["request_timeout"] + 5)
        server.server_close()
        remote.client.close()


if __name__ == "__main__":
    import sys
    main(sys.argv[1])
