"""Small hand-written pages shaped like the device's settings pages (same tags and field names,
invented values). They let the parser tests run anywhere, with no capture from a real device."""


def _row(label: str, control: str) -> str:
    return f'<tr><td class="title1">&nbsp;&nbsp;&nbsp;{label}</td><td class="text">{control}</td></tr>\n'


def _radio(name: str, on: bool) -> str:
    return (f'<input type="radio" name="{name}" value="on" id="{name}_enable" {"checked" if on else ""}><span>Enable</span>'
            f'<input type="radio" name="{name}" value="off" id="{name}_disable" {"" if on else "checked"}><span>Disable</span>')


def _text(name: str, value: str, kind: str = "text") -> str:
    return f'<input type="{kind}" name="{name}" id="{name}" value="{value}" class="edit">'


def preference_page() -> str:
    rows = (
        _row("Time Zone", _text("time_zone", "GMT+8"))
        + _row("Time Server", _text("ntp_server", "192.0.2.1"))
        + _row("", '<input type="checkbox" name="remote_enable" id="remote_enable" ><span>Remote Control</span>')
        + _row("Auto Reboot", _radio("auto_reboot", True))
        + _row("Reboot Time", _text("reboot_time", "04:00"))
        + _row("Password", _text("smpp_key", "example"))
        + _row("Language", '<select name="lang"><option value="en" selected>English</option><option value="zh">Chinese</option></select>')
    )
    return f'<html><body><form id="config_form" method="post" action="config.html?type=preference"><table>{rows}</table><input type="submit" name="save" value="Save"></form></body></html>'


def sms_page(lines: int = 32) -> str:
    rows = ""
    for n in range(1, lines + 1):
        rows += (_row("SMS Server", _radio(f"line{n}_sms_sender", False)) + _row("Server", _text(f"line{n}_sms_server", ""))
                 + _row("Port", _text(f"line{n}_sms_port", "44444")) + _row("ID", _text(f"line{n}_sms_cli_id", f"line{n}"))
                 + _row("Password", _text(f"line{n}_sms_cli_passwd", "example", "password")))
    return f'<html><body><form id="config_form" method="post" action="config.html?type=sms"><table>{rows}</table></form></body></html>'


def calling_page() -> str:
    forms = "".join(f'<form id="{name}" method="post" action="config.html?type=calling"><table>{_row("Mode", _text(name + "_value", "1"))}</table></form>'
                    for name in ("single_form", "line_form", "group_form", "gateway_form"))
    return f"<html><body>{forms}</body></html>"
