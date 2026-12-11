"""Parse the GoIP device's HTML configuration forms and serialise them the way a browser would.

The device has no configuration API: every settings page is one (or several) HTML forms, and a save is
a POST of the *whole* form. So changing one field safely means: read the form, keep every other field
exactly as the device rendered it, change the one value, post everything back.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser

# Buttons and uploads are never part of a settings save.
_SKIPPED_INPUT_TYPES = {"submit", "button", "reset", "file", "image"}
# Field names whose values must never be shown to a person or to the AI model.
_SECRET_NAME = re.compile(r"(passw|_pwd|_key$|^key$|auth_id|secret|rc4)", re.I)
# "l12_sms_fw_num", "line12_out_interval", "sip_group3_auth_id" -> per-line / per-group fields.
_INDEXED_NAME = re.compile(r"^(l|line|sip_group|group|sim)(\d+)_(.+)$")


@dataclass
class FormField:
    name: str
    kind: str  # text | password | hidden | radio | checkbox | select | textarea
    value: str = ""  # current value (for radio/select: the chosen option; checkbox: "" when unchecked)
    options: list[tuple[str, str]] = field(default_factory=list)  # (value, label) for radio/select
    checked_value: str = "on"  # what a ticked checkbox submits
    label: str = ""
    disabled: bool = False

    @property
    def secret(self) -> bool:
        return self.kind == "password" or bool(_SECRET_NAME.search(self.name))

    @property
    def index(self) -> tuple[str, int, str] | None:
        """('l', 12, 'sms_fw_num') for per-line fields, None for device-wide ones."""
        m = _INDEXED_NAME.match(self.name)
        return (m.group(1), int(m.group(2)), m.group(3)) if m else None


@dataclass
class ParsedForm:
    form_id: str
    action: str
    fields: dict[str, FormField] = field(default_factory=dict)  # insertion order = page order

    def serialise(self, overrides: dict[str, str] | None = None) -> list[tuple[str, str]]:
        """Name/value pairs exactly as a browser submits them, with `overrides` applied."""
        overrides = overrides or {}
        unknown = set(overrides) - set(self.fields)
        if unknown:
            raise KeyError(f"not fields of form {self.form_id}: {sorted(unknown)}")
        pairs: list[tuple[str, str]] = []
        for f in self.fields.values():
            value = overrides.get(f.name, f.value)
            if f.disabled and f.name not in overrides:
                continue  # browsers do not submit disabled controls
            if f.kind == "checkbox":
                if value:  # unchecked boxes are simply absent from the request
                    pairs.append((f.name, f.checked_value))
            elif f.kind == "radio":
                if value != "":
                    pairs.append((f.name, value))
            else:
                pairs.append((f.name, value))
        return pairs

    def validate(self, name: str, value: str) -> str | None:
        """Return an error text if `value` cannot be a value of field `name`, else None."""
        f = self.fields.get(name)
        if f is None:
            return f"unknown field {name}"
        if f.kind in ("radio", "select"):
            allowed = [v for v, _ in f.options]
            if value not in allowed:
                return f"{name} must be one of {allowed}"
        if f.kind == "checkbox" and value not in ("", f.checked_value):
            return f"{name} must be '' or '{f.checked_value}'"
        if "\n" in value and f.kind != "textarea":
            return f"{name} cannot contain a line break"
        return None


class _FormCollector(HTMLParser):
    """Collects every form that has an id; remembers nearby cell text as a human label."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: dict[str, ParsedForm] = {}
        self._form: ParsedForm | None = None
        self._select: FormField | None = None
        self._option: list | None = None  # [value, label_text, selected]
        self._textarea: FormField | None = None
        self._row_text: list[str] = []  # text seen in the current table row, used as the label

    def _label(self) -> str:
        text = " ".join(t for t in self._row_text if t).strip(" :：\xa0")
        return re.sub(r"\s+", " ", text)[:80]

    def _add(self, f: FormField) -> None:
        assert self._form is not None
        f.label = f.label or self._label()
        self._form.fields[f.name] = f

    def handle_starttag(self, tag: str, attrs: list) -> None:
        a = {k: (v if v is not None else "") for k, v in attrs}
        if tag == "form" and a.get("id"):
            self._form = ParsedForm(form_id=a["id"], action=a.get("action", ""))
            self.forms[a["id"]] = self._form
            return
        if tag == "tr":
            self._row_text = []
        if self._form is None:
            return
        disabled = "disabled" in a
        name = a.get("name", "")
        if tag == "input" and name:
            kind = (a.get("type") or "text").lower()
            if kind in _SKIPPED_INPUT_TYPES:
                return
            if kind == "radio":
                f = self._form.fields.get(name)
                if f is None:
                    f = FormField(name=name, kind="radio", disabled=disabled)
                    self._add(f)
                f.options.append((a.get("value", "on"), a.get("value", "on")))
                if "checked" in a:
                    f.value = a.get("value", "on")
                    f.disabled = disabled
            elif kind == "checkbox":
                cv = a.get("value", "on") or "on"
                self._add(FormField(name=name, kind="checkbox", checked_value=cv,
                                    value=cv if "checked" in a else "", disabled=disabled))
            else:
                kind = kind if kind in ("password", "hidden") else "text"
                self._add(FormField(name=name, kind=kind, value=a.get("value", ""), disabled=disabled))
        elif tag == "select" and name:
            self._select = FormField(name=name, kind="select", disabled=disabled, label=self._label())
        elif tag == "option" and self._select is not None:
            self._option = [a.get("value"), "", "selected" in a]
        elif tag == "textarea" and name:
            self._textarea = FormField(name=name, kind="textarea", disabled=disabled, label=self._label())

    def handle_data(self, data: str) -> None:
        if self._textarea is not None:
            self._textarea.value += data
        elif self._option is not None:
            self._option[1] += data
        elif self._select is None:
            self._row_text.append(data.strip())

    def _close_option(self) -> None:
        if self._option is None or self._select is None:
            return
        value, label, selected = self._option
        label = label.strip()
        value = label if value is None else value
        self._select.options.append((value, label or value))
        if selected:
            self._select.value = value
        self._option = None

    def handle_endtag(self, tag: str) -> None:
        if tag in ("option", "select"):
            self._close_option()
        if tag == "select" and self._select is not None:
            if self._form is not None:
                chosen = [v for v, _ in self._select.options]
                if self._select.value == "" and chosen and "" not in chosen:
                    self._select.value = chosen[0]  # browsers submit the first option by default
                self._add(self._select)
            self._select = None
        elif tag == "textarea" and self._textarea is not None:
            if self._form is not None:
                self._add(self._textarea)
            self._textarea = None
        elif tag == "form":
            self._form = None


def parse_forms(page_html: str) -> dict[str, ParsedForm]:
    """All forms on a device page that carry an id, keyed by that id."""
    collector = _FormCollector()
    collector.feed(page_html)
    collector.close()
    return collector.forms
