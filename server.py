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
import os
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
MODELS = {"haiku", "sonnet", "opus"}

# Deployment. Locally these defaults are the old behaviour exactly; in a
# container the platform supplies PORT and the bind address has to be 0.0.0.0.
PORT = int(os.environ.get("PORT", "8010"))
HOST = os.environ.get("HOST", "127.0.0.1")

# READ-ONLY MODE -- the whole public-deployment story in one flag.
#
# A public endpoint that launches an agent is an unmetered spend endpoint: about
# 20 cents and 100 seconds per click, on my key, with no ceiling. So the deployed
# demo serves the trace UI over runs that already happened and refuses to start
# new ones. Nothing is lost by this, because the interesting part of an agent is
# the trace, not the ability to press go -- and the event log means a finished
# run can be replayed at its original pace (`?pace=`), which reads as live.
#
# It also means the container needs no `claude` binary and no API key at all.
# The safest credential is the one that isn't there.
READONLY = os.environ.get("ITINERARY_CC_READONLY", "") not in ("", "0", "false")

# How much faster than real time a replay runs. 1 = exactly as it happened.
# 8 is measured, not guessed: run 17 really took 221s, and at 8x its 163 events
# replay in 27s -- long enough to read the trace unfold, short enough that a
# visitor stays. At 1x nobody waits; at 40x it is a wall of text.
REPLAY_SPEED = float(os.environ.get("ITINERARY_CC_REPLAY_SPEED", "8"))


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

        # The UI asks what kind of server it is talking to, instead of being
        # built twice. One page, two deployments.
        if parts == ["api", "config"]:
            return self._json({"readonly": READONLY,
                               "replay_speed": REPLAY_SPEED,
                               "models": sorted(MODELS)})

        if parts == ["api", "runs"]:
            return self._json(db.list_runs_json())

        if len(parts) == 3 and parts[:2] == ["api", "runs"]:
            run = db.run_summary(int(parts[2]))
            return self._json(run) if run else self._json({"error": "no such run"}, 404)

        if len(parts) == 4 and parts[:2] == ["api", "runs"] and parts[3] == "stream":
            q = parse_qs(url.query)
            after = int(q.get("after", ["-1"])[0])
            # `pace=1` asks for the run to be re-streamed at its original
            # rhythm rather than dumped. Only ever a replay of a finished run;
            # db.follow ignores it for one that is still going.
            pace = REPLAY_SPEED if q.get("pace", ["0"])[0] not in ("0", "") else 0.0
            return self._stream(int(parts[2]), after, pace)

        self._json({"error": "not found"}, 404)

    # ------------------------------------------------------------------ POST
    def do_POST(self) -> None:
        if urlparse(self.path).path != "/api/runs":
            return self._json({"error": "not found"}, 404)

        # The deployment's one real rule. Checked here, in the handler, rather
        # than by leaving the route unregistered -- so the refusal is explicit
        # and says why, instead of looking like a 404 bug.
        if READONLY:
            return self._json({
                "error": "This deployment is read-only: it replays runs that "
                         "already happened and will not start new ones. "
                         "Clone the repo to run the agent yourself.",
            }, 403)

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
    def _stream(self, run_id: int, after: int, pace: float = 0.0) -> None:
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
            for ev in db.follow(run_id, after_seq=after, pace=pace):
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
    mode = "read-only (replay)" if READONLY else "live (can start runs)"
    print(f"itinerary-cc  http://{HOST}:{PORT}   [{mode}]")
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
