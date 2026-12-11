"""Set a new password for the settings account.

    python -m app.reset_password [username] [-p NEW_PASSWORD]

Omit the password to be prompted. Signs out every device.
"""

import argparse
import getpass
import os
import sqlite3
from pathlib import Path

from .auth import hash_password


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("username", nargs="?", help="account to update (default: the only one)")
    parser.add_argument("-p", "--password", help="new password (omit to be prompted)")
    args = parser.parse_args(argv)

    db = sqlite3.connect(Path(os.environ.get("DATA_DIR", "./data")) / "reports.db")
    try:
        users = [r[0] for r in db.execute("SELECT username FROM users")]
    except sqlite3.OperationalError:
        users = []
    if not users:
        raise SystemExit("No account yet — create one at /login in the web UI.")
    username = args.username or (users[0] if len(users) == 1 else None)
    if not username:
        raise SystemExit(f"Several accounts ({', '.join(users)}); pass one.")
    if username not in users:
        raise SystemExit(f"No such account: {username} (have: {', '.join(users)}).")

    password = args.password or getpass.getpass("New password: ")
    if not password:
        raise SystemExit("Empty password; nothing changed.")
    db.execute(
        "UPDATE users SET password_hash = ? WHERE username = ?",
        (hash_password(password), username),
    )
    db.execute("DELETE FROM sessions")
    db.commit()
    print(f"Password updated for {username}; all sessions signed out.")


if __name__ == "__main__":
    main()
