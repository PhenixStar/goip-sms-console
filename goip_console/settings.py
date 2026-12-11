"""Load the console's settings from a TOML file kept outside the code (it holds the device login)."""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

DEFAULT_PATH = Path.home() / ".config" / "goip-sms-console" / "config.toml"


@dataclass(frozen=True)
class Settings:
    device_url: str
    device_user: str
    device_password: str
    listen_host: str
    listen_port: int
    password_hash: str  # "pbkdf2_sha256$<iterations>$<salt hex>$<hash hex>" of the console login
    db_path: str
    poll_interval_s: float
    ollama_url: str
    ollama_model: str
    push_host: str
    push_port: int  # 0 disables the UDP listener
    push_password: str


def load(path: str | None = None) -> Settings:
    file = Path(path or os.environ.get("GOIP_CONSOLE_CONFIG") or DEFAULT_PATH)
    with open(file, "rb") as fh:
        raw = tomllib.load(fh)
    device, web, ai, push = raw["device"], raw["web"], raw.get("ai", {}), raw.get("push", {})
    poll_interval_s = float(raw.get("poll_interval_s", 30))
    if poll_interval_s < 5:
        raise ValueError(f"{file}: poll_interval_s must be 5 or more (seconds between reads of the device)")
    return Settings(
        device_url=device["url"], device_user=device["user"], device_password=device["password"],
        listen_host=web.get("host", "0.0.0.0"), listen_port=int(web.get("port", 8770)),
        password_hash=web["password_hash"],
        db_path=os.path.expanduser(raw.get("db_path", "~/.local/share/goip-sms-console/console.db")),
        poll_interval_s=poll_interval_s,
        ollama_url=ai.get("ollama_url", "http://127.0.0.1:11434"),
        ollama_model=ai.get("model", "gemma4:latest"),
        push_host=push.get("host", "0.0.0.0"), push_port=int(push.get("port", 0)),
        push_password=push.get("password", ""),
    )
