"""
Web trace UI. Checkpoint 3.

    .venv/bin/python server.py          # then open http://127.0.0.1:8010

Deliberately `http.server` from the standard library rather than FastAPI: in a
project about understanding what is actually happening, a framework would hide
the two things worth seeing -- how an SSE response is written byte by byte, and
that each streaming client occupies a thread.

Four endpoints:

    GET  /                          the page
    GET  /api/runs                  recent runs, from Postgres
    POST /api/runs                  start a run; returns its id immediately
    GET  /api/runs/<id>/stream      replay from `after`, then tail live

The important one is the last. It never touches the subprocess -- it only reads
rows and waits on Postgres LISTEN. Which is why a browser can follow a run it
did not start, and why a refresh mid-run loses nothing.
"""
import json
import queue
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

import db
import runner

HERE = Path(__file__).parent
STATIC = HERE / "static"
WORKSPACE = HERE / "workspace"
PORT = 8010
MODELS = {"haiku", "sonnet", "opus"}


def start_run_in_background(task: str, model: str, isolated: bool) -> int:
    """
    Launch the agent on a worker thread and return its run id straight away.

    The worker *drains* the stream and throws the events away, because it is
    not the one rendering them -- `db.record` has already written each event to
    Postgres, and every browser reads from there. Producing and consuming are
    now completely decoupled: that is what the database bought us.
    """
    got_id: queue.Queue = queue.Queue(maxsize=1)

    def worker() -> None:
        events = db.record(
            runner.run(task, WORKSPACE, model=model, isolated=isolated),
            task=task, model=model, isolated=isolated, cwd=str(WORKSPACE),
        )
        try:
            for ev in events:
                if ev["type"] == "run":
                    got_id.put(ev["run_id"])
        except Exception as exc:          # already recorded by db.record's finally
            print(f"run failed: {type(exc).__name__}: {exc}")
            got_id.put(-1)                # unblock the request if it is still waiting

    threading.Thread(target=worker, daemon=True).start()
    return got_id.get(timeout=20)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # ---------------------------------------------------------------- helpers
    def _json(self, obj, status: int = 200) -> None:
        body = json.dumps(obj, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _file(self, path: Path, ctype: str) -> None:
        if not path.is_file():
            self._json({"error": "not found"}, 404)
            return
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):      # quieter than the default
        if "/stream" not in (args[0] if args else ""):
            super().log_message(fmt, *args)

    # ------------------------------------------------------------------- GET
    def do_GET(self) -> None:
        url = urlparse(self.path)
        parts = [p for p in url.path.split("/") if p]

        if url.path in ("/", "/index.html"):
            return self._file(STATIC / "index.html", "text/html; charset=utf-8")

        if parts == ["api", "runs"]:
            return self._json(db.list_runs_json())

        if len(parts) == 3 and parts[:2] == ["api", "runs"]:
            run = db.run_summary(int(parts[2]))
            return self._json(run) if run else self._json({"error": "no such run"}, 404)

        if len(parts) == 4 and parts[:2] == ["api", "runs"] and parts[3] == "stream":
            after = int(parse_qs(url.query).get("after", ["-1"])[0])
            return self._stream(int(parts[2]), after)

        self._json({"error": "not found"}, 404)

    # ------------------------------------------------------------------ POST
    def do_POST(self) -> None:
        if urlparse(self.path).path != "/api/runs":
            return self._json({"error": "not found"}, 404)

        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return self._json({"error": "bad json"}, 400)

        task = (body.get("task") or "").strip()
        if not task:
            return self._json({"error": "task is required"}, 400)

        model = body.get("model") or runner.DEFAULT_MODEL
        if model not in MODELS:
            return self._json({"error": f"model must be one of {sorted(MODELS)}"}, 400)

        run_id = start_run_in_background(task, model, bool(body.get("isolated", True)))
        if run_id < 0:
            return self._json({"error": "run failed to start"}, 500)
        return self._json({"run_id": run_id}, 201)

    # -------------------------------------------------------------------- SSE
    def _stream(self, run_id: int, after: int) -> None:
        """
        Server-Sent Events: a long-lived response whose body we keep appending
        to. `text/event-stream` plus `data: <json>\\n\\n` per message is the
        entire protocol -- the browser's EventSource handles the rest, including
        reconnecting on its own.
        """
        # `Connection: close` matters. Under HTTP/1.1 keep-alive a response with
        # no Content-Length has no way to say "that was all", so the client sits
        # there waiting -- curl hangs and the browser never fires its handler.
        # Closing the socket is what ends the stream.
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()      # no Content-Length: the body has no end yet

        try:
            for ev in db.follow(run_id, after_seq=after):
                if ev["type"] == "_heartbeat":
                    self.wfile.write(b": ping\n\n")   # a comment; keeps proxies awake
                else:
                    payload = json.dumps(ev, default=str)
                    self.wfile.write(f"data: {payload}\n\n".encode())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass    # the tab was closed. Normal, and nothing is lost: it's in Postgres.


def main() -> None:
    db.init()
    STATIC.mkdir(exist_ok=True)
    WORKSPACE.mkdir(exist_ok=True)
    print(f"itinerary-cc  http://127.0.0.1:{PORT}   (db: {db.DSN})")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
