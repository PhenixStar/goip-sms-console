"""Write a first config file: random console and push passwords, owner-only file mode."""
from __future__ import annotations

import hashlib
import secrets
from pathlib import Path


def hash_password(password: str, iterations: int = 310_000) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${digest.hex()}"


def write_first_config(path: Path, device_url: str, device_user: str = "admin",
                       device_password: str = "admin") -> tuple[str, str]:
    """Create `path` and return (console password, push password). Never overwrites a file."""
    if path.exists():
        raise FileExistsError(f"refusing to overwrite {path}")
    console_password = secrets.token_urlsafe(15)
    push_password = secrets.token_hex(8)
    quote = lambda text: '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'  # noqa: E731
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=0o600)
    path.write_text(f'''# GoIP SMS console settings. Holds the device login: keep this file private (mode 600).
poll_interval_s = 30
db_path = "~/.local/share/goip-sms-console/console.db"

[device]
url = {quote(device_url)}
user = {quote(device_user)}
password = {quote(device_password)}

[web]
host = "0.0.0.0"
port = 8770
password_hash = "{hash_password(console_password)}"

[ai]
ollama_url = "http://127.0.0.1:11434"
model = "gemma4:latest"

[push]
host = "0.0.0.0"
port = 44444
password = "{push_password}"
''')
    path.chmod(0o600)
    return console_password, push_password
