"""Comments on tracker items, for step comments and notice comments (contracts/ports.md
"Action handler").

Each comment starts with a hidden marker built from run, work item and comment slot, so a
later action for the same slot updates that comment. Only the first line counts: a body
that a step wrote cannot claim another slot's comment.

What this asks of the tracker (the fake one is T030). Bodies are JSON:

    GET  /items/{item}/comments        200  {"comments": [{"id": "..", "body": ".."}]}
    POST /items/{item}/comments        201  {"id": ".."}        sent: {"body": ".."}
    PUT  /items/{item}/comments/{id}   200  {"id": ".."}        sent: {"body": ".."}

[Simplify] The list has no pages, there is no credential, and the connection is plain
HTTP, which suits only a tracker on this machine.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import socket
import threading
import time
from urllib.parse import quote, urlsplit

from aisdlc.core.config import Limits
from aisdlc.notices.service import COMMENT_KIND as NOTICE_COMMENT_KIND
from aisdlc.outbox.handler import (
    ITEM_TARGET,
    STEP_COMMENT_KIND,
    Action,
    DeliveryError,
    ExternalObject,
)

KINDS = (STEP_COMMENT_KIND, NOTICE_COMMENT_KIND)
# Notice slots get this prefix, so no step slot can name a notice's comment.
_NOTICE_SLOTS = "notice/"
MAX_REPLY_BYTES = 2 << 20


class TrackerComments:
    def __init__(self, url: str, *, timeout: float = Limits.delivery_timeout_seconds) -> None:
        """`timeout` bounds each request as a whole."""
        parts = urlsplit(url)
        if parts.scheme != "http" or not parts.hostname:
            raise ValueError("the tracker address must be http://host:port")
        self._host, self._port = parts.hostname, parts.port
        self.timeout = timeout

    def slot(self, action: Action) -> str:
        return _comment(action)[0]  # the marker is what names the comment

    def find(self, action: Action) -> ExternalObject | None:
        marker, _ = _comment(action)
        if _broken("skip_find_comment"):
            return None
        listed = self._request("GET", _path(action), expect=200).get("comments")
        if not isinstance(listed, list):
            raise DeliveryError("the tracker's list has no comments")
        found = None
        for item in listed:
            if not (isinstance(item, dict) and isinstance(item.get("body"), str)):
                raise DeliveryError("the tracker listed a comment without a body")
            ref = _id(item)
            if found is None and item["body"].startswith(marker + "\n"):
                found = ExternalObject(ref, item["body"])
        return found

    def apply(self, action: Action, existing: ExternalObject | None) -> str:
        marker, body = _comment(action)
        wanted = f"{marker}\n{body}"
        if existing is None:
            return _id(self._request("POST", _path(action), {"body": wanted}, expect=201))
        if existing.content == wanted:
            return existing.ref
        path = f"{_path(action)}/{quote(existing.ref, safe='')}"
        return _id(self._request("PUT", path, {"body": wanted}, expect=200))

    def _request(self, method: str, path: str, sent: dict | None = None, *,
                 expect: int) -> dict:
        deadline = time.monotonic() + self.timeout
        connection = http.client.HTTPConnection(self._host, self._port, timeout=self.timeout)
        timer = None
        try:
            connection.connect()
            # A socket timeout limits one read at a time, so a slow trickle would pass it.
            timer = threading.Timer(max(0.0, deadline - time.monotonic()), _cut,
                                    (connection.sock,))
            timer.start()
            connection.request(method, path,
                               None if sent is None else json.dumps(sent).encode(),
                               {"Content-Type": "application/json"})
            response = connection.getresponse()
            if response.status != expect:
                raise DeliveryError(f"the tracker answered {method} with {response.status}")
            raw = response.read(MAX_REPLY_BYTES + 1)
        except (OSError, http.client.HTTPException) as error:
            # The type only: some of these messages quote the reply.
            raise DeliveryError(f"{method} failed: {type(error).__name__}") from None
        finally:
            if timer is not None:
                timer.cancel()
            connection.close()
        if len(raw) > MAX_REPLY_BYTES:
            raise DeliveryError("the tracker's reply is too long")
        try:
            reply = json.loads(raw)
        except (ValueError, RecursionError):
            raise DeliveryError(f"the tracker's reply to {method} is not JSON") from None
        if not isinstance(reply, dict):
            raise DeliveryError(f"the tracker's reply to {method} is not an object")
        return reply


def _cut(sock: socket.socket) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass  # already closed


def _comment(action: Action) -> tuple[str, str]:
    """The comment's marker and body. Raises before anything is sent."""
    if action.kind not in KINDS:
        raise DeliveryError("not a comment kind")
    # Refused, not redirected: nothing but the run's own item may be commented on.
    if action.target not in (ITEM_TARGET, action.tracker_item_id):
        raise DeliveryError("the target is not the run's tracker item")
    slot, body = action.content.get("slot"), action.content.get("body")
    if not (isinstance(slot, str) and slot and isinstance(body, str) and body):
        raise DeliveryError("the content needs a slot and a body")
    if action.kind == NOTICE_COMMENT_KIND:
        slot = _NOTICE_SLOTS + slot
    elif slot.startswith(_NOTICE_SLOTS):
        raise DeliveryError("the content names a slot kept for notices")
    # JSON keeps the three values apart, and the digest keeps their text out of the marker.
    key = json.dumps([action.run_id, action.work_item_id, slot]).encode()
    return f"<!-- aisdlc:{hashlib.sha256(key).hexdigest()} -->", body


def _path(action: Action) -> str:
    return f"/items/{quote(action.tracker_item_id, safe='')}/comments"


def _id(item: dict) -> str:
    ref = item.get("id")
    if not (isinstance(ref, str) and ref):
        raise DeliveryError("the tracker gave no comment id")
    return ref


def _broken(safeguard: str) -> bool:
    """For the break exercise (quickstart.md). Inert unless AISDLC_TEST_MODE is "1"."""
    return (os.environ.get("AISDLC_TEST_MODE") == "1"
            and os.environ.get("AISDLC_BREAK") == safeguard)
