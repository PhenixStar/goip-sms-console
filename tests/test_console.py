"""Parser, push-listener and console tests. They need no device: the settings pages are small samples."""
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path

from goip_console.background_workers import Poller, PushListener, entry_time, parse_push
from goip_console.ai_assistant import Assistant
from goip_console.config_editor import ConfigEditor, describe_form
from goip_console.config_setup import write_first_config
from goip_console.device_client import DeviceError, parse_inbox
from goip_console.form_parser import parse_forms
from goip_console import settings as settings_module
from goip_console.store import Store
from goip_console.web_server import App, Handler, verify_password
from tests.sample_pages import calling_page, preference_page, sms_page


class FormParserTests(unittest.TestCase):
    def test_preference_values_and_kinds(self):
        form = parse_forms(preference_page())["config_form"]
        self.assertEqual(form.fields["time_zone"].value, "GMT+8")
        self.assertEqual(form.fields["auto_reboot"].kind, "radio")
        self.assertEqual(form.fields["auto_reboot"].value, "on")
        self.assertTrue(form.fields["smpp_key"].secret)
        self.assertEqual(form.fields["reboot_time"].label, "Reboot Time")
        self.assertEqual(form.fields["lang"].value, "en")

    def test_serialise_changes_only_the_override(self):
        form = parse_forms(preference_page())["config_form"]
        before = dict(form.serialise())
        after = dict(form.serialise({"reboot_time": "03:30"}))
        self.assertEqual({k for k in after if before.get(k) != after[k]}, {"reboot_time"})
        self.assertNotIn("remote_enable", before)  # an unticked checkbox is not submitted
        with self.assertRaises(KeyError):
            form.serialise({"no_such_field": "1"})

    def test_validation_rejects_values_outside_the_options(self):
        form = parse_forms(preference_page())["config_form"]
        self.assertIsNone(form.validate("auto_reboot", "off"))
        self.assertIsNotNone(form.validate("auto_reboot", "maybe"))
        self.assertIsNotNone(form.validate("nope", "1"))

    def test_per_line_fields_become_one_table_with_masked_secrets(self):
        described = describe_form(parse_forms(sms_page())["config_form"])
        table = described["tables"][0]
        self.assertEqual(len(table["rows"]), 32)
        self.assertIn("sms_server", table["columns"])
        secret = table["rows"][0]["cells"]["sms_cli_passwd"]
        self.assertTrue(secret["secret"])
        self.assertIn(secret["value"], ("", "••••••"))

    def test_calling_page_has_four_separate_forms(self):
        self.assertEqual(len(parse_forms(calling_page())), 4)


class InboxAndPushTests(unittest.TestCase):
    def test_inbox_entry_with_commas_and_quotes(self):
        js = 'sms= ["12-09 10:01:02,+15550100200,1,Hi, \\"you\\" 你好",""];\nsms_row_insert(l7_sms_store, sms, pos, 7);'
        self.assertEqual(parse_inbox(js), [{"line": 7, "device_time": "12-09 10:01:02", "sender": "+15550100200",
                                            "card": "B", "text": 'Hi, "you" 你好'}])

    def test_keepalive_and_received_message(self):
        keep = parse_push("req:5;id:line32;pass:pw;num:;signal:31;gsm_status:LOGIN;")
        self.assertEqual((keep["_kind"], keep["_seq"], keep["id"], keep["pass"]), ("req", "5", "line32", "pw"))
        got = parse_push("RECEIVE:1796;id:line31;password:pw;srcnum:+63917;msg:code; is 1234")
        self.assertEqual((got["srcnum"], got["msg"]), ("+63917", "code; is 1234"))

    def test_listener_replies_and_stores_once(self):
        class FakeStore:
            def __init__(self): self.sms, self.rows = [], set()
            def add_push_raw(self, *a): pass
            def add_sms(self, source, line, card, sender, when, text):
                self.rows.add((line, sender, text, when))  # same uniqueness rule as the real table
                self.sms = sorted((l, s, t) for l, s, t, _ in self.rows)
        store = FakeStore()
        listener = PushListener(store, "127.0.0.1", 0, "pw")
        self.assertEqual(listener.handle("req:5;id:line32;pass:pw;num:;", ("192.0.2.10", 1)), "reg:5;status:200;")
        self.assertEqual(listener.handle("req:6;id:line32;pass:bad;num:;", ("192.0.2.10", 1)), "req:6;status:403;")
        packet = "RECEIVE:99;id:line31;password:pw;srcnum:+63917;msg:hello"
        self.assertEqual(listener.handle(packet, ("192.0.2.10", 1)), "RECEIVE 99 OK\n")
        listener.handle(packet, ("192.0.2.10", 1))  # the device repeats until acknowledged
        self.assertEqual(store.sms, [(31, "+63917", "hello")])
        listener.handle(packet.replace("RECEIVE:99", "RECEIVE:100"), ("192.0.2.10", 1))  # same text sent again
        self.assertEqual(len(store.rows), 2)
        self.assertIsNone(listener.handle("RECEIVE:99;id:line31;password:no;srcnum:+1;msg:x", ("192.0.2.10", 1)))


class _SilentDevice:
    """A device that fails `fail` times, then answers."""
    def __init__(self, fail=0, inbox=(), clock=""): self.fail, self.messages, self.clock = fail, list(inbox), clock
    def status(self):
        if self.fail:
            self.fail -= 1
            raise DeviceError("status.xml: timed out")
        return {"lines": [], "device_time": self.clock}
    def inbox(self): return self.messages


class ConsoleTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.config = Path(self.dir.name) / "config.toml"
        self.password, _ = write_first_config(self.config, "http://192.0.2.10")
        text = self.config.read_text().replace("~/.local/share/goip-sms-console/console.db", f"{self.dir.name}/console.db")
        self.config.write_text(text)
        self.app = App(settings_module.load(str(self.config)))

    def test_first_config_is_private_and_its_password_works(self):
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        self.assertTrue(verify_password(self.app.settings.password_hash, self.password))
        with self.assertRaises(FileExistsError):
            write_first_config(self.config, "http://192.0.2.10")

    def test_sign_out_ends_the_session(self):
        token = self.app.login(self.password)
        self.assertTrue(self.app.session_ok(token))
        self.app.logout(token)
        self.assertFalse(self.app.session_ok(token))
        self.assertIsNone(self.app.login("wrong"))

    def test_export_quotes_cells_a_spreadsheet_would_run(self):
        self.app.store.add_sms("poll", 3, "A", "=cmd()", "12-09 10:00:00", "plain, with a comma")
        text = self.app.inbox_csv().decode("utf-8-sig")
        self.assertIn("received,line,sim_slot,from,message,via", text)
        self.assertIn(",3,A,'=cmd(),\"plain, with a comma\",poll", text)

    def test_an_outage_is_recorded_once_and_cleared(self):
        poller = Poller(_SilentDevice(fail=3), self.app.store, 30)
        for _ in range(3):
            poller.poll_once()
        self.assertTrue(poller.down_since and poller.error)
        poller.poll_once()
        self.assertEqual((poller.down_since, poller.error), (0.0, ""))
        actions = [row["action"] for row in self.app.store.list_audit()]
        self.assertEqual((actions.count("device-silent"), actions.count("device-back")), (1, 1))
        self.assertEqual(self.app.store.latest_sms_id(), 0)

    def test_entry_time_uses_the_device_clock_and_handles_new_year(self):
        now = time.strptime("2027-01-01 00:05:00", "%Y-%m-%d %H:%M:%S")
        self.assertEqual(entry_time("12-31 23:55:00", now, 1000.0), 400.0)
        self.assertEqual(entry_time("01-01 00:04:00", now, 1000.0), 940.0)
        self.assertIsNone(entry_time("garbage", now, 1000.0))
        self.assertIsNone(entry_time("12-31 23:55:00", None, 1000.0))

    def test_a_pushed_message_is_not_stored_again_by_a_later_poll(self):
        store = self.app.store
        stamp = time.strftime("%m-%d %H:%M:%S", time.localtime(time.time() - 3 * 86400))
        entry = {"line": 5, "card": "A", "sender": "+100200300", "device_time": stamp, "text": "code 1234"}
        store.add_sms("push", 5, "", "+100200300", "push 77", "code 1234")
        # The push row was stored three days ago, when the message arrived.
        store._run("UPDATE sms SET first_seen=? WHERE source='push'", (time.time() - 3 * 86400,))
        device = _SilentDevice(inbox=[entry], clock=time.strftime("%Y-%m-%d %H:%M:%S"))
        Poller(device, store, 30).poll_once()
        self.assertEqual(len(store.list_sms()), 1)
        # The same text arriving again an hour later is a new message.
        again = dict(entry, device_time=time.strftime("%m-%d %H:%M:%S", time.localtime(time.time() - 3 * 86400 + 3600)))
        device.messages.append(again)
        Poller(device, store, 30).poll_once()
        self.assertEqual(len(store.list_sms()), 2)

    def test_wrong_tries_lock_out_only_the_address_that_made_them(self):
        for _ in range(8):
            self.assertIsNone(self.app.login("wrong", "192.0.2.50"))
        self.assertIsNone(self.app.login(self.password, "192.0.2.50"))
        self.assertTrue(self.app.login(self.password, "192.0.2.51"))
        audit = [(row["action"], row["detail"]) for row in self.app.store.list_audit()]
        self.assertIn(("login-failed", '{"from": "192.0.2.50"}'), audit)
        self.assertIn(("login", '{"from": "192.0.2.51"}'), audit)

    def test_a_request_with_a_negative_length_is_refused_at_once(self):
        handler = type("TestHandler", (Handler,), {"app": self.app})
        from http.server import ThreadingHTTPServer
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        with socket.create_connection(server.server_address, timeout=5) as conn:
            conn.sendall(b"POST /api/login HTTP/1.1\r\nHost: x\r\nX-Requested-With: goip-console\r\n"
                         b"Content-Length: -1\r\n\r\n")
            self.assertIn(b" 400 ", conn.recv(200))  # before the fix this waited until the client hung up

    def test_a_poll_interval_that_would_hammer_the_device_is_refused(self):
        self.config.write_text(self.config.read_text().replace("poll_interval_s = 30", "poll_interval_s = 0"))
        with self.assertRaisesRegex(ValueError, "poll_interval_s"):
            settings_module.load(str(self.config))

    def test_instant_delivery_stays_off_without_a_password(self):
        text = self.config.read_text()
        start = text.index("[push]")
        blank = text[:start] + "\n".join('password = ""' if line.startswith("password") else line
                                         for line in text[start:].splitlines()) + "\n"
        self.config.write_text(blank)
        self.assertIsNone(App(settings_module.load(str(self.config))).push)

    def test_a_second_refresh_during_a_poll_does_not_read_the_device_again(self):
        class SlowDevice(_SilentDevice):
            calls, gate = 0, threading.Event()
            def status(self):
                SlowDevice.calls += 1
                SlowDevice.gate.wait(5)
                return super().status()
        poller = Poller(SlowDevice(), self.app.store, 30)
        threads = [threading.Thread(target=poller.poll_once) for _ in range(3)]
        for t in threads:
            t.start()
        time.sleep(0.2)
        SlowDevice.gate.set()
        for t in threads:
            t.join(5)
        self.assertEqual(SlowDevice.calls, 1)

    def test_listener_refuses_bad_senders_and_hides_a_trailing_password(self):
        store = self.app.store
        listener = PushListener(store, "127.0.0.1", 0, "pw")
        self.assertEqual(listener._line_of("line311"), None)
        self.assertEqual(listener._line_of("line40"), None)
        self.assertEqual(listener._line_of("line7"), 7)
        listener.handle("STATE:3;id:line5;state:IDLE;password:pw", ("192.0.2.10", 1))
        self.assertNotIn("pw", store.list_push_raw()[0]["data"].split("password:")[1])
        packet = "RECEIVE:7;id:gateway;password:pw;srcnum:+15550100200;msg:no line in the id"
        listener.handle(packet, ("192.0.2.10", 1))
        listener.handle(packet, ("192.0.2.10", 1))  # the device repeats until acknowledged
        self.assertEqual(len(store.list_sms()), 1)
        for n in range(50):  # a sender with a wrong password cannot fill the stored samples
            listener.handle(f"RECEIVE:{n};id:line1;password:no;srcnum:+1;msg:x", ("192.0.2.99", 1))
        self.assertLessEqual(sum("192.0.2.99" in row["addr"] for row in store.list_push_raw(200)), 20)
        self.assertEqual(len(store.list_sms()), 1)
        open_listener = PushListener(store, "127.0.0.1", 0, "")
        self.assertEqual(open_listener.handle("req:1;id:line1;pass:;num:;", ("192.0.2.10", 1)), "req:1;status:403;")

    def test_a_network_setting_proposed_by_the_model_keeps_its_warning(self):
        page = preference_page().replace('name="ntp_server" id="ntp_server"', 'name="http_port" id="http_port"')
        class PageDevice:
            def config_forms(self, group): return parse_forms(page)
        assistant = Assistant(ConfigEditor(PageDevice(), self.app.store), "http://127.0.0.1:1", "none")
        reply = assistant._validate({"answer": "", "changes": [
            {"group": "preference", "form": "config_form", "field": "http_port", "value": "8080"},
            {"group": "preference", "form": "config_form", "field": "reboot_time", "value": "05:00"}]})
        self.assertEqual([c["risky"] for c in reply["changes"]], [True, False])

    def test_a_sign_in_survives_a_restart_and_the_database_holds_no_usable_token(self):
        token = self.app.login(self.password)
        restarted = App(settings_module.load(str(self.config)))
        self.assertTrue(restarted.session_ok(token))
        stored = restarted.store._rows("SELECT token_hash, expires FROM sessions")
        self.assertEqual(len(stored), 1)
        self.assertNotEqual(stored[0]["token_hash"], token)
        self.assertFalse(restarted.session_ok(stored[0]["token_hash"]))  # the stored value is not a session
        restarted.store._run("UPDATE sessions SET expires=?", (time.time() - 1,))
        self.assertFalse(restarted.session_ok(token))
        restarted.logout(token)
        self.assertEqual(restarted.store._rows("SELECT 1 FROM sessions"), [])

    def test_inbox_search_and_paging_reach_messages_beyond_the_first_page(self):
        from goip_console.api_routes import route
        for n in range(1, 8):
            self.app.store.add_sms("poll", n % 2 + 1, "A", f"+1555010000{n}", f"t{n}", "100%_off" if n == 2 else f"hello {n}")
        first = route(self.app, "GET", "/api/inbox", {"limit": "3"})
        self.assertEqual([m["text"] for m in first["messages"]], ["hello 7", "hello 6", "hello 5"])
        self.assertTrue(first["more"])
        self.assertEqual(first["lines"], [1, 2])
        older = route(self.app, "GET", "/api/inbox", {"limit": "5", "before": str(first["messages"][-1]["id"])})
        self.assertEqual([m["text"] for m in older["messages"]], ["hello 4", "hello 3", "100%_off", "hello 1"])
        self.assertFalse(older["more"])
        found = route(self.app, "GET", "/api/inbox", {"q": "%_o"})  # typed characters, not wildcards
        self.assertEqual([m["text"] for m in found["messages"]], ["100%_off"])
        self.assertEqual(route(self.app, "GET", "/api/inbox", {"q": "h_llo"})["messages"], [])
        by_sender = route(self.app, "GET", "/api/inbox", {"q": "100005", "line": "2"})
        self.assertEqual([m["text"] for m in by_sender["messages"]], ["hello 5"])

    def test_the_health_address_needs_no_login_and_gives_nothing_private(self):
        import json
        import urllib.error
        import urllib.request
        from http.server import ThreadingHTTPServer
        self.app.store.add_sms("poll", 1, "A", "+15550100001", "t", "private text")
        self.app.poller.device = _SilentDevice(clock="2026-01-01 00:00:00")
        self.app.poller.poll_once()
        self.app.poller.status = {"lines": [{"line": 1, "gsm_cur_oper": "Net", "gsm_num": "+15550100002"},
                                            {"line": 2, "gsm_cur_oper": ""}]}
        Handler.app = self.app
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(f"{base}/api/health", timeout=5) as reply:
            raw = reply.read().decode()
        health = json.loads(raw)
        self.assertEqual(set(health), {"device_ok", "last_answer_age_s", "silent_for_s", "lines",
                                       "lines_in_service", "instant_delivery"})
        self.assertEqual((health["device_ok"], health["lines"], health["lines_in_service"]), (True, 2, 1))
        self.assertNotIn("1555", raw)
        self.assertNotIn("private", raw)
        with self.assertRaises(urllib.error.HTTPError) as inbox:  # everything else still needs the login
            urllib.request.urlopen(f"{base}/api/inbox", timeout=5)
        self.assertEqual(inbox.exception.code, 401)
        self.app.poller.error = "status.xml: timed out"
        with self.assertRaises(urllib.error.HTTPError) as down:
            urllib.request.urlopen(f"{base}/api/health", timeout=5)
        self.assertEqual(down.exception.code, 503)

    def test_a_sign_in_through_a_local_proxy_is_counted_against_the_real_client(self):
        import json
        import urllib.error
        import urllib.request
        from http.server import ThreadingHTTPServer
        Handler.app = self.app
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)

        def sign_in(forwarded):
            request = urllib.request.Request(
                f"http://127.0.0.1:{server.server_address[1]}/api/login", data=json.dumps({"password": "wrong"}).encode(),
                headers={"X-Requested-With": "goip-console", "Content-Type": "application/json", **forwarded})
            with self.assertRaises(urllib.error.HTTPError):
                urllib.request.urlopen(request, timeout=5)

        sign_in({"X-Forwarded-For": "198.51.100.9, 192.0.2.77"})  # the proxy appends the client it saw last
        sign_in({"X-Forwarded-For": "<b>not an address</b>"})
        sign_in({})
        self.assertEqual(sorted(self.app.failed_logins), ["127.0.0.1", "192.0.2.77"])
        self.assertEqual(len(self.app.failed_logins["127.0.0.1"]), 2)

    def test_the_home_screen_install_files_are_served_and_match_the_page(self):
        import json
        import struct
        import urllib.request
        from http.server import ThreadingHTTPServer
        Handler.app = self.app
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"

        def get(path):
            with urllib.request.urlopen(base + path, timeout=5) as reply:  # no login: a phone fetches these first
                return reply.headers.get_content_type(), reply.read()

        page = get("/")[1].decode()
        self.assertIn('rel="manifest" href="/static/app.webmanifest"', page)
        self.assertIn("viewport-fit=cover", page)
        kind, raw = get("/static/app.webmanifest")
        self.assertEqual(kind, "application/manifest+json")
        manifest = json.loads(raw)
        self.assertEqual((manifest["start_url"], manifest["scope"], manifest["display"]), ("/", "/", "standalone"))
        self.assertIn("maskable", {icon["purpose"] for icon in manifest["icons"]})
        for icon in manifest["icons"]:  # every icon exists, is a PNG and has the size the manifest states
            kind, png = get(icon["src"])
            self.assertEqual(kind, "image/png")
            width, height = struct.unpack(">II", png[16:24])
            self.assertEqual(f"{width}x{height}", icon["sizes"])
        self.assertEqual(get("/static/icon-apple-180.png")[0], "image/png")

        import sqlite3
        import subprocess
        import sys
        self.app.store.add_sms("poll", 1, "A", "+15550100001", "t", "kept")
        target = Path(self.dir.name) / "copy.db"
        run = lambda: subprocess.run([sys.executable, "-B", "-m", "goip_console", "backup", str(target), str(self.config)],
                                     capture_output=True, text=True, cwd=Path(__file__).resolve().parent.parent)
        done = run()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("integrity check: ok", done.stdout)
        self.assertEqual(sqlite3.connect(target).execute("SELECT text FROM sms").fetchall(), [("kept",)])
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        self.assertNotEqual(run().returncode, 0)  # never overwrites


if __name__ == "__main__":
    unittest.main()
