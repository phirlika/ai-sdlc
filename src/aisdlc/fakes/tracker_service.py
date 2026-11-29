"""The fake tracker (contracts/ports.md "Fake tracker"): a separate local HTTP process that
stores comments on disk, so they survive worker kills. It serves the protocol set out in
`outbox/tracker_comment.py`.

Faults, which may be combined and last as long as the process does:

    --down            answer every request with 503 and change nothing
    --slow [SECONDS]  wait before serving each request; a write still lands if the
                      client has given up
    --drop-reply      apply each write, then close the connection without a reply

[Simplify] A stand-in for a real tracker: no credential, no pages, plain HTTP on this
machine only, any item name is accepted, and one process per store file.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

HOST = "127.0.0.1"
PORT = 8765  # as in .env.host.example
STORE = Path(".state") / "fake-tracker.json"
SLOW_SECONDS = 30.0  # past the dispatcher's 10 s limit
# A step's line is at most 1 MiB, and JSON escapes can make its text longer.
MAX_REQUEST_BYTES = 8 << 20


class StoreError(Exception):
    pass


class Store:
    """Comments by item, in one file. Each write is on disk before it is confirmed."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            text = self.path.read_text()
        except FileNotFoundError:
            self._state = {"next": 1, "items": {}}
        else:
            self._state = _parse(text)

    def list(self, item: str) -> list[dict]:
        with self._lock:
            return [dict(c) for c in self._state["items"].get(item, [])]

    def add(self, item: str, body: str) -> dict:
        with self._lock:
            number = self._state["next"]
            made = {"id": f"c{number}", "body": body}
            comments = [*self._state["items"].get(item, []), made]
            self._save(number + 1, item, comments)
            return dict(made)

    def change(self, item: str, comment_id: str, body: str) -> dict | None:
        with self._lock:
            comments = [dict(c) for c in self._state["items"].get(item, [])]
            found = next((c for c in comments if c["id"] == comment_id), None)
            if found is None:
                return None
            found["body"] = body
            self._save(self._state["next"], item, comments)
            return dict(found)

    def _save(self, number: int, item: str, comments: list[dict]) -> None:
        """Memory changes only after the file has, so both always agree."""
        state = {"next": number, "items": self._state["items"] | {item: comments}}
        temporary = self.path.with_name(f".{self.path.name}.tmp")
        with temporary.open("w") as out:
            json.dump(state, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, self.path)
        directory = os.open(self.path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        self._state = state


def _parse(text: str) -> dict:
    try:
        state = json.loads(text)
        valid = type(state["next"]) is int and all(
            isinstance(c["id"], str) and isinstance(c["body"], str)
            for comments in state["items"].values() for c in comments)
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        valid = False
    if not valid:
        raise StoreError("the store file is not one this service wrote")
    return state


class TrackerServer(ThreadingHTTPServer):
    daemon_threads = True  # a slow request must not delay the end of the process

    def __init__(self, port: int, store: Store, *, down: bool = False,
                 slow: float | None = None, drop_reply: bool = False) -> None:
        self.store, self.down, self.slow, self.drop_reply = store, down, slow, drop_reply
        super().__init__((HOST, port), _Handler)


class _Handler(BaseHTTPRequestHandler):
    server: TrackerServer

    def do_GET(self) -> None:
        self._serve()

    def do_POST(self) -> None:
        self._serve()

    def do_PUT(self) -> None:
        self._serve()

    def _serve(self) -> None:
        length = self.headers.get("Content-Length", "0")
        if not (length.isascii() and length.isdigit()):
            return self._answer(400, {"error": "bad length"})
        if int(length) > MAX_REQUEST_BYTES:
            return self._answer(413, {"error": "too long"})
        raw = self.rfile.read(int(length))
        if self.server.slow is not None:
            time.sleep(self.server.slow)
        if self.server.down:
            return self._answer(503, {"error": "down"})
        try:
            status, reply = self._handle(raw)
        except OSError as error:
            self.log_error("the store was not written: %s", type(error).__name__)
            return self._answer(500, {"error": "not saved"})
        if self.server.drop_reply and self.command != "GET" and status < 300:
            self.close_connection = True
            return None
        return self._answer(status, reply)

    def _handle(self, raw: bytes) -> tuple[int, dict]:
        # Split before decoding: an item's name may hold an encoded "/".
        parts = self.path.split("/")
        shape = len(parts) == (5 if self.command == "PUT" else 4)
        if not (shape and parts[:2] == ["", "items"] and parts[2] and parts[3] == "comments"):
            return 404, {"error": "not found"}
        item = unquote(parts[2])
        if self.command == "GET":
            return 200, {"comments": self.server.store.list(item)}
        try:
            sent = json.loads(raw)
        except (ValueError, RecursionError):
            sent = None
        body = sent.get("body") if isinstance(sent, dict) else None
        if not (isinstance(body, str) and body):
            return 400, {"error": "a write needs a text body"}
        if self.command == "POST":
            return 201, self.server.store.add(item, body)
        changed = self.server.store.change(item, unquote(parts[4]), body)
        return (404, {"error": "not found"}) if changed is None else (200, changed)

    def _answer(self, status: int, reply: dict) -> None:
        data = json.dumps(reply).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except ConnectionError:
            self.close_connection = True  # the client gave up


def _seconds(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        value = math.nan
    if not (math.isfinite(value) and value > 0):
        raise argparse.ArgumentTypeError("must be a number of seconds above zero")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fake-tracker", description="The fake tracker")
    parser.add_argument("--port", type=int, default=PORT, help="0 picks a free port")
    parser.add_argument("--store", type=Path, default=STORE, help="the file of comments")
    parser.add_argument("--down", action="store_true", help="answer every request with 503")
    parser.add_argument("--slow", type=_seconds, nargs="?", const=SLOW_SECONDS,
                        metavar="SECONDS", help="wait before serving each request")
    parser.add_argument("--drop-reply", action="store_true",
                        help="apply each write, then send no reply")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        store = Store(args.store)
    except (StoreError, OSError, UnicodeDecodeError) as error:
        print(f"error: cannot use the store {args.store}: {error}", file=sys.stderr)
        return 1
    try:
        server = TrackerServer(args.port, store, down=args.down, slow=args.slow,
                               drop_reply=args.drop_reply)
    except (OSError, OverflowError) as error:
        print(f"error: cannot listen on {HOST}:{args.port}: {error}", file=sys.stderr)
        return 1
    with server:
        try:
            print(f"fake tracker listening on http://{HOST}:{server.server_address[1]}",
                  flush=True)
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
