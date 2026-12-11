"""Safe editing of the device's settings.

A save on this device posts a whole form, so every change follows the same guarded path:
read the live form, validate the wanted values against it, take a snapshot, post, read again and
check that exactly the intended fields changed.
"""
from __future__ import annotations

import re

from .device_client import CONFIG_GROUPS, DeviceClient
from .form_parser import FormField, ParsedForm
from .store import Store

GROUP_TITLES = {
    "preference": "Preferences (time, restart, remote servers)", "network": "Network",
    "sms": "SMS (per-line server, forwarding, email)", "sim": "SIM cards and slots",
    "apn": "Mobile data (APN)", "imei": "IMEI", "media": "Media", "calling": "Calling (SIP)",
    "advance_calling": "Advanced calling", "ata_setting": "Outgoing call rules",
    "ata_in_setting": "Incoming call rules", "gsm_bst_setting": "Base station locking",
    "running_rule": "Running rules",
}
_MASK = "••••••"
# Changing these can cut the console (or everyone) off from the device before a restore is possible.
_RISKY = re.compile(r"^(http_|wan_|lan_port|pppoe|vlan_|eth\d|primary_dns|secondary_dns|pc_port|dhcp|admin|user_passw|.*_mode$)")


class ConfigError(ValueError):
    pass


def _public_field(f: FormField) -> dict:
    """What the browser (and the AI) may see of a field: secrets are never sent out."""
    return {
        "name": f.name, "kind": f.kind, "label": f.label, "secret": f.secret,
        "value": (_MASK if f.value else "") if f.secret else f.value,
        "options": [list(o) for o in f.options], "checked_value": f.checked_value,
    }


def describe_form(form: ParsedForm) -> dict:
    """Split a form into device-wide fields and per-line tables, so 500 fields stay readable."""
    general: list[dict] = []
    tables: dict[str, dict] = {}  # prefix -> {columns: {suffix: label}, rows: {index: {suffix: field}}}
    for f in form.fields.values():
        if f.index is None:
            general.append(_public_field(f))
            continue
        prefix, number, suffix = f.index
        # 'l' and 'line' both number the 32 SIM lines; show them as one table.
        key = "line" if prefix in ("l", "line") else prefix
        table = tables.setdefault(key, {"columns": {}, "rows": {}})
        table["columns"].setdefault(suffix, f.label or suffix)
        table["rows"].setdefault(number, {})[suffix] = _public_field(f)
    return {
        "form_id": form.form_id, "general": general,
        "tables": [{"prefix": k, "columns": t["columns"],
                    "rows": [{"index": n, "cells": t["rows"][n]} for n in sorted(t["rows"])]}
                   for k, t in tables.items()],
    }


class ConfigEditor:
    def __init__(self, device: DeviceClient, store: Store) -> None:
        self.device = device
        self.store = store

    def groups(self) -> list[dict]:
        return [{"group": g, "title": GROUP_TITLES.get(g, g)} for g in CONFIG_GROUPS]

    def describe(self, group: str) -> dict:
        forms = self.device.config_forms(group)
        return {"group": group, "title": GROUP_TITLES.get(group, group),
                "forms": [describe_form(f) for f in forms.values()]}

    def _form(self, group: str, form_id: str) -> ParsedForm:
        forms = self.device.config_forms(group)
        if form_id not in forms:
            raise ConfigError(f"form {form_id} not found in {group}")
        return forms[form_id]

    def preview(self, group: str, form_id: str, changes: dict[str, str],
                allow_secrets: bool = True) -> list[dict]:
        """Validate `changes` against the live form; return the before/after of real differences."""
        form = self._form(group, form_id)
        return self._diff(form, changes, allow_secrets)

    @staticmethod
    def _diff(form: ParsedForm, changes: dict[str, str], allow_secrets: bool) -> list[dict]:
        out = []
        for name, value in changes.items():
            value = "" if value is None else str(value)
            error = form.validate(name, value)
            if error:
                raise ConfigError(error)
            f = form.fields[name]
            if f.secret and not allow_secrets:
                raise ConfigError(f"{name} is a secret field and can only be set by a person")
            if f.value == value:
                continue
            out.append({"name": name, "label": f.label, "secret": f.secret, "risky": bool(_RISKY.match(name)),
                        "before": (_MASK if f.value else "") if f.secret else f.value,
                        "after": _MASK if f.secret else value})
        return out

    def apply(self, group: str, form_id: str, changes: dict[str, str], reason: str) -> dict:
        """Snapshot, save, re-read and verify. Returns what changed and anything unexpected."""
        form = self._form(group, form_id)
        diff = self._diff(form, changes, allow_secrets=True)
        if not diff:
            return {"ok": True, "changed": [], "unexpected": [], "snapshot_id": None}
        wanted = {d["name"]: str(changes[d["name"]]) for d in diff}
        before = {n: f.value for n, f in form.fields.items()}
        snapshot_id = self.store.add_snapshot(group, form_id, reason, before)
        self.device.save_config(group, form.serialise(wanted))
        after_form = self._form(group, form_id)
        after = {n: f.value for n, f in after_form.fields.items()}
        missed = [n for n, v in wanted.items() if after.get(n) != v]
        unexpected = [n for n in set(before) | set(after)
                      if n not in wanted and before.get(n) != after.get(n)]
        result = {"ok": not missed and not unexpected, "changed": [d for d in diff if d["name"] not in missed],
                  "not_saved": missed, "unexpected": sorted(unexpected), "snapshot_id": snapshot_id}
        self.store.audit("config-apply", {"group": group, "form": form_id, "reason": reason,
                                          "fields": sorted(wanted), "not_saved": missed,
                                          "unexpected": sorted(unexpected), "snapshot": snapshot_id})
        return result

    def restore_changes(self, snapshot_id: int) -> tuple[dict, dict[str, str]]:
        """The changes that would bring the live form back to a snapshot."""
        snap = self.store.get_snapshot(snapshot_id)
        if snap is None:
            raise ConfigError("snapshot not found")
        form = self._form(snap["grp"], snap["form_id"])
        changes = {n: v for n, v in snap["fields"].items()
                   if n in form.fields and form.fields[n].value != v}
        return snap, changes
