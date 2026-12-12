"""Start the console:      python3 -m goip_console [config file]
   First config file:      python3 -m goip_console init-config <device url> [config file]
   Hash a console login:   python3 -m goip_console hash-password   (reads the password from stdin)
   Copy the database:      python3 -m goip_console backup <new file> [config file]   (safe while it runs)"""
import getpass
import logging
import os
import sqlite3
import sys
from pathlib import Path

from . import settings, web_server
from .config_setup import hash_password, write_first_config


def main() -> None:
    args = sys.argv[1:]
    if args[:1] == ["hash-password"]:
        password = sys.stdin.readline().rstrip("\n") if not sys.stdin.isatty() else getpass.getpass("Password: ")
        print(hash_password(password))
        return
    if args[:1] == ["init-config"]:
        if len(args) < 2:
            sys.exit("usage: python3 -m goip_console init-config <device url> [config file]")
        path = Path(args[2]) if len(args) > 2 else settings.DEFAULT_PATH
        try:
            console_password, push_password = write_first_config(path, args[1])
        except FileExistsError as exc:
            sys.exit(str(exc))
        print(f"written: {path}\nconsole password (shown once): {console_password}\n"
              f"push password for the device's SMS Server settings: {push_password}\n"
              "The device login in the file is the factory admin/admin; edit it if yours differs.")
        return
    os.umask(0o077)  # the database holds SMS texts and copies of settings: owner-only files
    if args[:1] == ["backup"]:
        if len(args) < 2:
            sys.exit("usage: python3 -m goip_console backup <new file> [config file]")
        target = Path(args[1])
        if target.exists():
            sys.exit(f"{target} already exists; choose a new file name")
        source = settings.load(args[2] if len(args) > 2 else None).db_path
        if not Path(source).is_file():
            sys.exit(f"no database at {source}")
        # sqlite's own backup gives a consistent copy while the console writes; a plain file copy may not.
        src, dst = sqlite3.connect(source), sqlite3.connect(target)
        try:
            src.backup(dst)
            ok = dst.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            src.close()
            dst.close()
        print(f"written: {target} (integrity check: {ok})")
        return
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    web_server.serve(settings.load(args[0] if args else None))


if __name__ == "__main__":
    main()
