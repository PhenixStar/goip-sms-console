"""The console's web server: a login, a JSON API and one static page. Standard library only."""
from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import logging
import mimetypes
import re
import secrets
import threading
import time
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .ai_assistant import Assistant
from .background_workers import Poller, PushListener
from .config_editor import ConfigEditor, ConfigError
from .device_client import DeviceClient, DeviceError
from .settings import Settings
from .store import Store

log = logging.getLogger("goip.web")
STATIC = Path(__file__).resolve().parent.parent / "static"
SESSION_TTL_S = 5 * 24 * 3600  # five days: short enough to limit a lost phone, long enough for a home-screen app
_NUMBER = re.compile(r"^\+?[0-9]{3,20}$")
_USSD = re.compile(r"^[0-9*#]{1,40}$")


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def verify_password(stored: str, given: str) -> bool:
    try:
        scheme, iterations, salt, digest = stored.split("$")
        assert scheme == "pbkdf2_sha256"
        calc = hashlib.pbkdf2_hmac("sha256", given.encode(), bytes.fromhex(salt), int(iterations))
        return hmac.compare_digest(calc.hex(), digest)
    except (ValueError, AssertionError):
        return False


class App:
    """Everything the request handlers need, built once at start."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.store = Store(settings.db_path)
        self.device = DeviceClient(settings.device_url, settings.device_user, settings.device_password)
        self.editor = ConfigEditor(self.device, self.store)
        self.assistant = Assistant(self.editor, settings.ollama_url, settings.ollama_model)
        self.poller = Poller(self.device, self.store, settings.poll_interval_s)
        self.push = (PushListener(self.store, settings.push_host, settings.push_port, settings.push_password)
                     if settings.push_port and settings.push_password else None)
        if settings.push_port and not settings.push_password:
            log.warning("instant delivery is off: [push] has a port but no password, and without one"
                        " any host could add messages to the inbox")
        self.failed_logins: dict[str, list[float]] = {}  # client address -> times of wrong tries
        self.lock = threading.Lock()

    def start_workers(self) -> None:
        self.poller.start()
        if self.push:
            self.push.start()

    # ---- login -----------------------------------------------------------------------------
    def login(self, password: str, addr: str = "") -> str | None:
        """A session token, or None for a wrong password or an address with too many wrong tries."""
        now = time.time()
        with self.lock:
            # One address with wrong tries must not lock the other operators out.
            self.failed_logins = {a: recent for a, times in self.failed_logins.items()
                                  if (recent := [t for t in times if now - t < 300])}
            if len(self.failed_logins.get(addr, [])) >= 8:
                return None  # too many wrong tries from this address in five minutes
        if not verify_password(self.settings.password_hash, password):
            with self.lock:
                self.failed_logins.setdefault(addr, []).append(now)
            self.store.audit("login-failed", {"from": addr})
            return None
        token = secrets.token_urlsafe(32)
        self.store.add_session(_token_hash(token), now + SESSION_TTL_S)
        self.store.audit("login", {"from": addr})
        return token

    def session_ok(self, token: str | None) -> bool:
        return bool(token) and self.store.session_expiry(_token_hash(token)) > time.time()

    def logout(self, token: str | None) -> None:
        if token:
            self.store.delete_session(_token_hash(token))

    def health(self) -> dict:
        """For a monitoring check without a login: whether the device answers, and nothing an
        outsider could use (no numbers, no message text, no settings)."""
        poller, now = self.poller, time.time()
        lines = poller.status.get("lines") or []
        return {"device_ok": not poller.error,
                "last_answer_age_s": round(now - poller.status_at) if poller.status_at else None,
                "silent_for_s": round(now - poller.down_since) if poller.down_since else 0,
                "lines": len(lines), "lines_in_service": sum(1 for l in lines if l.get("gsm_cur_oper")),
                "instant_delivery": bool(self.push)}

    def inbox_csv(self) -> bytes:
        """The whole stored inbox as CSV. Cells that a spreadsheet would run as a formula are quoted."""
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["received", "line", "sim_slot", "from", "message", "via"])
        for m in self.store.list_sms(100_000):
            cells = [time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(m["first_seen"])),
                     "" if m["line"] is None else m["line"], m["card"] or "", m["sender"], m["text"], m["source"]]
            writer.writerow(["'" + c if isinstance(c, str) and c and c[0] in "=+-@\t\r" else c for c in cells])
        return out.getvalue().encode("utf-8-sig")

    # ---- actions ---------------------------------------------------------------------------
    def send(self, kind: str, line: int, number: str, text: str) -> dict:
        if not 1 <= line <= 32:
            raise ConfigError("line must be 1 to 32")
        if kind == "sms":
            if not _NUMBER.match(number):
                raise ConfigError("the number may only contain digits and a leading +")
            if not text.strip() or len(text) > 600:
                raise ConfigError("the message must be 1 to 600 characters")
            result = self.device.send_sms(line, number, text)
        else:
            if not _USSD.match(number):
                raise ConfigError("a USSD code may only contain digits, * and #")
            result = self.device.send_ussd(line, number)
        row = self.store.add_outbox(kind, line, number, text, result["smskey"])
        self.store.audit(f"send-{kind}", {"line": line, "number": number, "chars": len(text)})
        return {"id": row, **result}

    def send_status(self, row_id: int, line: int) -> dict:
        row = self.store.get_outbox(row_id)
        if row is None or row["line"] != line:
            raise ConfigError("unknown sent item")
        status = self.device.send_status(line)
        # An idle line shows the previous result; only a result carrying this send's key counts.
        if status["smskey"].lower() != (row["smskey"] or "").lower():
            return {"status": "", "error": "", "pending": True}
        self.store.update_outbox(row_id, status["status"], status["error"])
        return status

    def apply_changes(self, changes: list[dict], reason: str) -> list[dict]:
        """Apply rows of {group, form, field, value}, one guarded save per form."""
        grouped: dict[tuple[str, str], dict[str, str]] = {}
        for c in changes:
            grouped.setdefault((c["group"], c["form"]), {})[c["field"]] = str(c["value"])
        results = []
        for (group, form_id), fields in grouped.items():
            results.append({"group": group, "form": form_id,
                            **self.editor.apply(group, form_id, fields, reason)})
        self.assistant.invalidate()
        return results


class Handler(BaseHTTPRequestHandler):
    app: App  # set by serve()
    server_version = "goip-console"
    timeout = 30  # seconds a client may stall while sending its request; frees the thread afterwards

    def log_message(self, fmt: str, *args) -> None:
        log.info("%s %s", self.address_string(), fmt % args)

    # ---- helpers ---------------------------------------------------------------------------
    def _json(self, data, status: int = 200, cookie: str | None = None) -> None:
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def _token(self) -> str | None:
        jar = SimpleCookie(self.headers.get("Cookie", ""))
        return jar["goip_session"].value if "goip_session" in jar else None

    def _client(self) -> str:
        """The address a sign-in is counted against. A proxy on this computer (one that adds HTTPS, say)
        connects from loopback and names the real client in X-Forwarded-For; without that every proxied
        client would share one lockout. The header is believed only from loopback: anyone else can forge it."""
        peer = self.client_address[0]
        if peer in ("127.0.0.1", "::1"):
            forwarded = self.headers.get("X-Forwarded-For", "").rsplit(",", 1)[-1].strip()
            if re.fullmatch(r"[0-9A-Fa-f:.]{2,45}", forwarded):
                return forwarded
        return peer

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if not 0 <= length <= 200_000:
            raise ConfigError("the request length is missing, negative or too large")
        data = json.loads(self.rfile.read(length) or b"{}")
        if not isinstance(data, dict):
            raise ConfigError("a JSON object is expected")
        return data

    def _static(self, name: str) -> None:
        file = (STATIC / name).resolve()
        if STATIC not in file.parents or not file.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        body = file.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", (mimetypes.guess_type(file.name)[0] or "application/octet-stream")
                         + ("; charset=utf-8" if file.suffix in (".html", ".js", ".css") else ""))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'self'")
        self.end_headers()
        self.wfile.write(body)

    # ---- routing ---------------------------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802 (name fixed by http.server)
        url = urlparse(self.path)
        if url.path == "/":
            return self._static("index.html")
        if url.path.startswith("/static/"):
            return self._static(url.path[len("/static/"):])
        if url.path == "/favicon.ico":
            return self._static("favicon.svg")
        if not url.path.startswith("/api/"):
            return self.send_error(HTTPStatus.NOT_FOUND)
        if url.path == "/api/health":  # the one address that needs no login; a failing device answers 503
            health = self.app.health()
            return self._json(health, 200 if health["device_ok"] else 503)
        if not self.app.session_ok(self._token()):
            return self._json({"error": "login required"}, 401)
        if url.path == "/api/inbox.csv":
            body = self.app.inbox_csv()
            self.app.store.audit("inbox-export", {"bytes": len(body)})
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="sms-inbox.csv"')
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        self._dispatch("GET", url.path, {k: v[0] for k, v in parse_qs(url.query).items()})

    def do_POST(self) -> None:  # noqa: N802
        url = urlparse(self.path)
        # Browsers cannot add this header across sites, so a foreign page cannot post on the owner's behalf.
        if self.headers.get("X-Requested-With") != "goip-console":
            return self._json({"error": "bad request"}, 400)
        try:
            body = self._body()
        except (ValueError, ConfigError) as exc:
            return self._json({"error": str(exc)}, 400)
        if url.path == "/api/login":
            token = self.app.login(str(body.get("password", "")), self._client())
            if not token:
                time.sleep(1.0)
                return self._json({"error": "wrong password, or too many tries (wait five minutes)"}, 403)
            cookie = f"goip_session={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={SESSION_TTL_S}"
            return self._json({"ok": True}, cookie=cookie)
        if url.path == "/api/logout":
            self.app.logout(self._token())
            return self._json({"ok": True}, cookie="goip_session=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0")
        if not self.app.session_ok(self._token()):
            return self._json({"error": "login required"}, 401)
        self._dispatch("POST", url.path, body)

    def _dispatch(self, method: str, path: str, data: dict) -> None:
        from .api_routes import route  # imported late: api_routes needs App and Handler types

        try:
            result = route(self.app, method, path, data)
        except (ConfigError, KeyError, TypeError, ValueError) as exc:
            return self._json({"error": str(exc) or exc.__class__.__name__}, 400)
        except DeviceError as exc:
            return self._json({"error": f"the SMS device did not answer: {exc}"}, 502)
        if result is None:
            return self._json({"error": "not found"}, 404)
        self._json(result)


def serve(settings: Settings) -> None:
    app = App(settings)
    app.start_workers()
    Handler.app = app
    server = ThreadingHTTPServer((settings.listen_host, settings.listen_port), Handler)
    server.daemon_threads = True
    log.info("console on http://%s:%s", settings.listen_host, settings.listen_port)
    server.serve_forever()
