"""Local-model assistant: turns a plain-language request into *proposed* setting changes.

Safety rules built in here:
- the model only ever sees setting names, labels, options and non-secret values, plus line status;
  it never sees SMS texts (untrusted input) and never sees passwords or keys;
- it can only answer with (group, form, field, value) rows; the server checks every row against the
  live form and drops what does not fit;
- nothing is applied here. A person reviews the before/after and clicks Apply in the web page.
"""
from __future__ import annotations

import json
import re
import time
import urllib.request

from .config_editor import GROUP_TITLES, ConfigEditor, ConfigError
from .device_client import CONFIG_GROUPS, DeviceError
from .form_parser import FormField, ParsedForm

_WORD = re.compile(r"[a-z0-9]+")
_STOP = {"the", "a", "an", "to", "of", "and", "or", "for", "on", "in", "is", "it", "i", "my", "me",
         "want", "please", "set", "make", "change", "device", "all", "every", "at", "with", "be"}
_SYSTEM = """You help configure a GoIP32-X4 4G SMS gateway (32 lines, 4 SIM slots A-D per line).
You are given the request, the line status, and a list of candidate settings with their current values.
Answer with JSON only, in this shape:
{"answer": "<short plain-language reply>",
 "changes": [{"group": "...", "form": "...", "field": "...", "value": "...", "reason": "..."}]}
Rules:
- Use only groups, forms and field names from the candidate list. Never invent a field.
- A field name containing {N} is per line: replace {N} with the line number (1-32), one row per line.
- For fields with options, the value must be one of the listed options.
- If the request needs no change, or you are not sure, return "changes": [] and explain in "answer".
- Keep values exactly as the device expects them (for example times as HH:MM).
- You only propose. Nothing is changed until a person approves, so never say a change "has been" made."""


def _tokens(text: str) -> set[str]:
    return {w for w in _WORD.findall(text.lower()) if w not in _STOP and len(w) > 1}


class Assistant:
    def __init__(self, editor: ConfigEditor, ollama_url: str, model: str, timeout: float = 180.0) -> None:
        self.editor = editor
        self.url = ollama_url.rstrip("/") + "/api/chat"
        self.model = model
        self.timeout = timeout
        self._forms: dict[str, dict[str, ParsedForm]] = {}
        self._forms_at = 0.0

    # ---- candidate settings ----------------------------------------------------------------
    def forms(self, max_age_s: float = 300.0) -> dict[str, dict[str, ParsedForm]]:
        """All settings forms of the device, cached briefly (13 page reads)."""
        if not self._forms or time.time() - self._forms_at > max_age_s:
            self._forms = {g: self.editor.device.config_forms(g) for g in CONFIG_GROUPS}
            self._forms_at = time.time()
        return self._forms

    def invalidate(self) -> None:
        self._forms = {}

    def _candidates(self, question: str, limit: int = 45) -> list[dict]:
        """Rank settings by word overlap with the question; per-line fields collapse to one row."""
        wanted = _tokens(question)
        lines = [int(n) for n in re.findall(r"\b(?:line|lines|l)\s*#?(\d{1,2})\b", question.lower())] or [1]
        scored: dict[tuple, tuple[float, dict]] = {}
        for group, forms in self.forms().items():
            group_words = _tokens(GROUP_TITLES.get(group, group))
            for form_id, form in forms.items():
                for f in form.fields.values():
                    if f.secret or f.kind == "hidden":
                        continue
                    name, suffix = f.name, f.name
                    if f.index:
                        prefix, number, suffix = f.index
                        if number != lines[0]:
                            continue
                        name = f"{prefix}{{N}}_{suffix}"
                    words = _tokens(f.label) | _tokens(suffix.replace("_", " "))
                    score = 2.0 * len(wanted & words) + 0.5 * len(wanted & group_words)
                    if score <= 0:
                        continue
                    row = self._row(group, form_id, name, f)
                    scored[(group, form_id, name)] = (score, row)
        ranked = sorted(scored.values(), key=lambda item: -item[0])[:limit]
        return [row for _, row in ranked]

    @staticmethod
    def _row(group: str, form_id: str, name: str, f: FormField) -> dict:
        row = {"group": group, "form": form_id, "field": name, "label": f.label, "current": f.value}
        if f.kind in ("radio", "select"):
            row["options"] = [v for v, _ in f.options][:40]
        elif f.kind == "checkbox":
            row["options"] = ["", f.checked_value]
        return row

    # ---- the model call --------------------------------------------------------------------
    def _chat(self, messages: list[dict]) -> str:
        body = json.dumps({"model": self.model, "stream": False, "format": "json",
                           "options": {"temperature": 0}, "messages": messages}).encode()
        req = urllib.request.Request(self.url, data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.load(resp)["message"]["content"]

    def ask(self, question: str, status: dict) -> dict:
        """Returns {'answer', 'changes': [validated rows with before/after], 'dropped': [...]}."""
        try:
            candidates = self._candidates(question)
        except DeviceError as exc:
            return {"answer": f"The device could not be read: {exc}", "changes": [], "dropped": []}
        active = [{"line": ln["line"], "operator": ln.get("gsm_cur_oper", ""), "signal": ln.get("gsm_signal", ""),
                   "state": ln.get("line_state", ""), "sim": ln.get("gsm_sim", "")}
                  for ln in status.get("lines", []) if ln.get("gsm_cur_oper")]
        user = json.dumps({"request": question, "firmware": status.get("version", ""),
                           "lines_with_service": active, "candidate_settings": candidates},
                          ensure_ascii=False)
        try:
            raw = self._chat([{"role": "system", "content": _SYSTEM}, {"role": "user", "content": user}])
            reply = json.loads(raw)
        except (OSError, ValueError, KeyError) as exc:
            return {"answer": f"The local model did not give a usable reply ({exc}).", "changes": [], "dropped": []}
        return self._validate(reply)

    def _validate(self, reply: dict) -> dict:
        """Keep only rows that fit a real field of the live form; compute their before/after."""
        changes, dropped = [], []
        rows = reply.get("changes") if isinstance(reply.get("changes"), list) else []
        for row in rows[:64]:
            try:
                group, form_id = str(row["group"]), str(row["form"])
                field, value = str(row["field"]), str(row.get("value", ""))
                form = self.forms().get(group, {}).get(form_id)
                if form is None:
                    raise ConfigError(f"no form {group}/{form_id}")
                diff = self.editor._diff(form, {field: value}, allow_secrets=False)
            except (KeyError, TypeError, ConfigError) as exc:
                dropped.append({"row": row, "why": str(exc)})
                continue
            if diff:
                changes.append({"group": group, "form": form_id, "field": field, "value": value,
                                "label": diff[0]["label"], "before": diff[0]["before"],
                                "risky": diff[0]["risky"],
                                "reason": str(row.get("reason", ""))[:300]})
        return {"answer": str(reply.get("answer", ""))[:2000], "changes": changes, "dropped": dropped}
