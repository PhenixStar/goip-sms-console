"""Background threads: the device poller and the UDP listener for the device's own SMS push.

Polling is the source of truth (it works with no device configuration at all). The UDP push is the
fast path: when a line has "SMS Server" enabled, the device sends keep-alives and each received SMS
straight to this listener, so a message is stored even if the device restarts before the next poll.
"""
from __future__ import annotations

import hmac

import logging
import re
import socket
import threading
import time

from .device_client import DeviceClient, DeviceError
from .store import Store

log = logging.getLogger("goip.workers")
_FIELD = re.compile(r"(\w+):([^;]*);")


def _clock(text: str) -> time.struct_time | None:
    try:
        return time.strptime(text, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def entry_time(stamp: str, device_now: time.struct_time | None, host_now: float) -> float | None:
    """Host time at which an inbox entry stamped 'MM-DD HH:MM:SS' by the device was received.

    The stamp has no year and is in the device's own clock, so it is placed relative to the device's
    current clock, which was read at host time `host_now`. None when either clock cannot be read.
    """
    if device_now is None:
        return None
    for year in (device_now.tm_year, device_now.tm_year - 1):  # a December entry read in January
        try:
            entry = time.strptime(f"{year}-{stamp}", "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue  # unreadable stamp, or 29 February in the wrong year
        age = time.mktime(device_now) - time.mktime(entry)
        if age >= -86400:
            return host_now - age
    return None


class Poller(threading.Thread):
    def __init__(self, device: DeviceClient, store: Store, interval_s: float) -> None:
        super().__init__(daemon=True, name="poller")
        self.device, self.store, self.interval = device, store, interval_s
        self.status: dict = {}
        self.status_at = 0.0
        self.error = "not polled yet"
        self.down_since = 0.0  # when the device stopped answering; 0 while it answers
        self._polling = threading.Lock()

    def poll_once(self) -> None:
        """Read the device once. A call that arrives during a poll waits for that poll and adds none."""
        if not self._polling.acquire(blocking=False):
            with self._polling:
                return
        try:
            self._poll()
        finally:
            self._polling.release()

    def _poll(self) -> None:
        try:
            self.status = self.device.status()
            self.status_at = time.time()
            device_now = _clock(self.status.get("device_time", ""))
            for m in self.device.inbox():
                # Do not store a message a second time when the push already delivered it.
                received = entry_time(m["device_time"], device_now, self.status_at)
                if self.store.has_push_near(m["line"], m["sender"], m["text"], received):
                    continue
                self.store.add_sms("poll", m["line"], m["card"], m["sender"], m["device_time"], m["text"])
            self.error = ""
            if self.down_since:
                log.info("device answers again after %d s", time.time() - self.down_since)
                self.store.audit("device-back", {"silent_s": round(time.time() - self.down_since)})
                self.down_since = 0.0
        except DeviceError as exc:
            self.error = str(exc)
            if not self.down_since:  # a nightly restart is one outage, not a log line every poll
                self.down_since = time.time()
                log.warning("device stopped answering: %s", exc)
                self.store.audit("device-silent", str(exc)[:200])
        except Exception as exc:  # a parsing surprise must never end the polling thread
            self.error = f"unexpected: {exc}"
            log.exception("poll failed unexpectedly")

    def run(self) -> None:
        while True:
            self.poll_once()
            time.sleep(self.interval)


def parse_push(text: str) -> dict:
    """'req:12;id:line31;pass:x;num:;signal:31;' -> {'_kind': 'req', '_seq': '12', 'id': 'line31', ...}"""
    head, _, rest = text.partition(";")
    kind, _, seq = head.partition(":")
    out = {"_kind": kind.strip(), "_seq": seq.strip()}
    if kind.strip().upper() == "RECEIVE":
        # The message body comes last and may itself contain ';', so cut it off first.
        before, sep, msg = rest.partition("msg:")
        out.update({k: v for k, v in _FIELD.findall(before)})
        out["msg"] = msg if sep else ""
    else:
        out.update({k: v for k, v in _FIELD.findall(rest + ";")})
    return out


class PushListener(threading.Thread):
    """Speaks the small part of the GoIP 'SMS Server' UDP protocol needed to receive messages."""

    def __init__(self, store: Store, host: str, port: int, client_password: str) -> None:
        super().__init__(daemon=True, name="push-listener")
        self.store, self.host, self.port, self.password = store, host, port, client_password
        self.last_seen: dict[str, float] = {}  # client id -> time of the last datagram
        self._logged_kinds: dict[str, int] = {}

    def _line_of(self, client_id: str) -> int | None:
        """'line31' -> 31. Anything that is not a line number of this device gives None."""
        m = re.search(r"(?<!\d)(\d{1,2})$", client_id)
        return int(m.group(1)) if m and 1 <= int(m.group(1)) <= 32 else None

    def handle(self, text: str, addr: tuple) -> str | None:
        msg = parse_push(text)
        kind = msg["_kind"]
        client = msg.get("id", "")
        given = msg.get("pass", msg.get("password", ""))
        allowed = bool(self.password) and hmac.compare_digest(given.encode(), self.password.encode())
        # Keep a sample of every kind of datagram, but not thousands of identical keep-alives, and only
        # a few from senders with a wrong password so that they cannot crowd out the real ones.
        sample = kind.lower() if allowed else "(refused)"
        seen = self._logged_kinds.get(sample, 0)
        if seen < 20 or (allowed and kind.lower() != "req"):
            self.store.add_push_raw(f"{addr[0]}:{addr[1]}", re.sub(r"(pass(?:word)?):[^;]*(;|$)", r"\1:***\2", text))
            self._logged_kinds[sample] = seen + 1
        if not allowed:
            return f"{kind}:{msg['_seq']};status:403;" if kind.lower() == "req" else None
        if client:
            self.last_seen[client] = time.time()
        if kind.lower() == "req":
            return f"reg:{msg['_seq']};status:200;"
        if kind.upper() == "RECEIVE":
            line = self._line_of(client)
            sender, body = msg.get("srcnum", ""), msg.get("msg", "")
            # The device repeats a RECEIVE until acknowledged; its id makes the repeats collapse to one row.
            self.store.add_sms("push", line, "", sender, f"push {msg['_seq']}", body)
            return f"RECEIVE {msg['_seq']} OK\n"
        if kind.upper() in ("DELIVER", "STATE", "RECORD", "HANGUP", "EXPIRY", "REMAIN"):
            return f"{kind} {msg['_seq']} OK\n"
        return None

    def run(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind((self.host, self.port))
        log.info("push listener on udp %s:%s", self.host, self.port)
        while True:
            try:
                data, addr = sock.recvfrom(4096)
                reply = self.handle(data.decode("utf-8", "replace"), addr)
                if reply:
                    sock.sendto(reply.encode(), addr)
            except Exception:  # one bad datagram must never stop the listener
                log.exception("push datagram failed")
