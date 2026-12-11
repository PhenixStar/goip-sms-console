"""Start the console:      python3 -m goip_console [config file]
   First config file:      python3 -m goip_console init-config <device url> [config file]
   Hash a console login:   python3 -m goip_console hash-password   (reads the password from stdin)"""
import getpass
import logging
import os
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
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    web_server.serve(settings.load(args[0] if args else None))


if __name__ == "__main__":
    main()
