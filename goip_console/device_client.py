"""HTTP client for one GoIP32-X4 SMS gateway: status, inbox, send SMS / USSD, configuration pages.

Everything goes through the device's own web pages (HTTP Basic auth). Nothing here talks to the
internet; the device lives on an isolated network segment.
"""
from __future__ import annotations

import base64
import html
import http.client
import re
import urllib.parse
import urllib.request

from .form_parser import ParsedForm, parse_forms

# The configuration groups the device offers under config.html?type=<group>.
CONFIG_GROUPS = [
    "preference", "network", "sms", "sim", "apn", "imei", "media", "calling",
    "advance_calling", "ata_setting", "ata_in_setting", "gsm_bst_setting", "running_rule",
]
_LINE_TAG = re.compile(r"<l(\d+)_([a-z0-9_]+)>([^<]*)</l\d+_[a-z0-9_]+>")
_INBOX_ARRAY = re.compile(r"sms=\s*\[(.*?)\];\s*sms_row_insert\(l(\d+)_sms_store", re.S)
_JS_STRING = re.compile(r'"((?:[^"\\]|\\.)*)"')
_TAGS = re.compile(r"<[^>]+>")
_CARD_NAMES = {"0": "A", "1": "B", "2": "C", "3": "D"}


class DeviceError(RuntimeError):
    pass


class DeviceClient:
    def __init__(self, base_url: str, user: str, password: str, timeout: float = 15.0) -> None:
        self.base = base_url.rstrip("/") + "/default/en_US/"
        token = base64.b64encode(f"{user}:{password}".encode()).decode()
        self._headers = {"Authorization": f"Basic {token}"}
        self.timeout = timeout

    # ---- transport -------------------------------------------------------------------------
    def _request(self, path: str, fields: list[tuple[str, str]] | None = None) -> str:
        data = urllib.parse.urlencode(fields).encode() if fields is not None else None
        req = urllib.request.Request(self.base + path, data=data, headers=self._headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except (OSError, http.client.HTTPException) as exc:  # includes a reply cut off by a device restart
            raise DeviceError(f"{path}: {exc}") from exc
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw.decode("gb2312", "replace")  # status.xml declares gb2312

    def get(self, path: str) -> str:
        return self._request(path)

    def post(self, path: str, fields: list[tuple[str, str]]) -> str:
        return self._request(path, fields)

    # ---- status ----------------------------------------------------------------------------
    def status(self) -> dict:
        """Per-line state from status.xml plus firmware version, uptime and clock."""
        xml = self.get("status.xml")
        lines: dict[int, dict[str, str]] = {}
        for num, key, value in _LINE_TAG.findall(xml):
            text = _TAGS.sub("", html.unescape(value)).strip()
            lines.setdefault(int(num), {})[key] = text
        page = self.get("status.html")
        uptime = re.search(r'uptime_s="(\d+)"', page)
        # The page shows several timestamps (last login, current time); the newest is the clock.
        clocks = re.findall(r"20\d\d-\d\d-\d\d \d\d:\d\d:\d\d", page)
        upgrade = self.get("upgrade_status.xml")
        version = re.search(r"<version>\s*([^<\s]+)", upgrade)
        return {
            "version": version.group(1) if version else "",
            "uptime_s": int(uptime.group(1)) if uptime else None,
            "device_time": max(clocks) if clocks else "",
            "lines": [dict(line=n, **lines[n]) for n in sorted(lines)],
        }

    # ---- inbox -----------------------------------------------------------------------------
    def inbox(self) -> list[dict]:
        """Messages currently held by the device. It keeps at most 20 per line."""
        page = self.get("tools.html?type=sms_inbox")
        return parse_inbox(page)

    # ---- sending ---------------------------------------------------------------------------
    def _send_key(self, tool: str) -> str:
        page = self.get(f"tools.html?type={tool}")
        key = re.search(r'name="smskey"\s+value="([0-9a-fA-F]+)"', page)
        if not key:
            raise DeviceError(f"no send key on the {tool} page")
        return key.group(1)

    def send_sms(self, line: int, number: str, text: str) -> dict:
        """Send one SMS from one line. This sends a real, billable message."""
        key = self._send_key("sms")
        self.post("sms_info.html?type=sms", [
            (f"line{line}", "1"), ("smskey", key), ("action", "SMS"),
            ("telnum", number), ("smscontent", text), ("send", "Send"),
        ])
        return {"smskey": key}

    def send_status(self, line: int) -> dict:
        xml = self.get("send_sms_status.xml")
        out = {}
        for tag in ("smskey", "status", "error"):
            m = re.search(rf"<{tag}{line}>([^<]*)</{tag}{line}>", xml)
            out[tag] = html.unescape(m.group(1)).strip() if m else ""
        return out

    def send_ussd(self, line: int, code: str) -> dict:
        """Send one USSD code (for example a balance check) from one line."""
        key = self._send_key("ussd")
        self.post("ussd_info.html?type=ussd", [
            (f"line{line}", "1"), ("smskey", key), ("action", "USSD"),
            ("telnum", code), ("send", "Send"),
        ])
        return {"smskey": key}

    # ---- configuration ---------------------------------------------------------------------
    def config_forms(self, group: str) -> dict[str, ParsedForm]:
        if group not in CONFIG_GROUPS:
            raise DeviceError(f"unknown configuration group {group}")
        return parse_forms(self.get(f"config.html?type={group}"))

    def config_page(self, group: str) -> str:
        if group not in CONFIG_GROUPS:
            raise DeviceError(f"unknown configuration group {group}")
        return self.get(f"config.html?type={group}")

    def save_config(self, group: str, pairs: list[tuple[str, str]]) -> None:
        self.post(f"config.html?type={group}", pairs)


def parse_inbox(page: str) -> list[dict]:
    """Each stored entry is 'time,sender,card,message' inside a per-line JavaScript array."""
    messages = []
    for body, line in _INBOX_ARRAY.findall(page):
        for raw in _JS_STRING.findall(body):
            if not raw:
                continue
            entry = re.sub(r"\\(.)", lambda m: {"n": "\n", "r": "", "t": "\t"}.get(m.group(1), m.group(1)), raw)
            parts = entry.split(",", 3)
            if len(parts) < 4:
                continue
            when, sender, card, text = parts
            messages.append({
                "line": int(line), "device_time": when.strip(), "sender": sender.strip(),
                "card": _CARD_NAMES.get(card.strip(), card.strip()), "text": text,
            })
    return messages
