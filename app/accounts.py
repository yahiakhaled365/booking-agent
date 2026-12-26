"""Individual logins: salted scrypt hashes, a short lockout and an access record."""

import argparse
import getpass
import hashlib
import re
import secrets
import sys

from psycopg import Connection

from app.db import connect

MAX_FAILURES = 5
USERNAME = r"^[a-z0-9._-]{3,40}$"


def derive(password: str, salt: bytes) -> str:
    """Use a memory-hard derivation from the standard library."""
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=5).hex()


def hash_password(password: str) -> str:
    """Store a random salt next to the derived key."""
    salt = secrets.token_bytes(16)
    return f"{salt.hex()}${derive(password, salt)}"


# Checked for unknown names so that response time does not reveal which accounts exist.
UNKNOWN = hash_password(secrets.token_hex())


def record(db: Connection, username: str, event: str) -> None:
    """Append to the access log in the caller's transaction."""
    db.execute("INSERT INTO access_log(username,event) VALUES (%s,%s)", (username, event))


def authenticate(db: Connection, username: str, password: str, staff: bool) -> tuple[str, int | None]:
    """Return ok, denied or locked, plus the patient ID. The caller must commit every outcome."""
    # Serialize guesses for one name so parallel requests cannot outrun the limit.
    db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (username,))
    row = db.execute("SELECT password_hash,patient_id FROM accounts WHERE username=%s AND staff=%s",
                     (username, staff)).fetchone()
    failures, = db.execute("""
        SELECT count(*) FROM access_log WHERE username=%s AND event='login_failed'
        AND ts > now()-interval '15 minutes' AND ts > coalesce(
            (SELECT max(ts) FROM access_log WHERE username=%s AND event IN ('login','account_set')), '-infinity')
    """, (username, username)).fetchone()
    if row and failures >= MAX_FAILURES:
        return "locked", None
    salt, expected = (row[0] if row else UNKNOWN).split("$")
    valid = secrets.compare_digest(derive(password, bytes.fromhex(salt)), expected)
    # A mistyped name could be a password, so unknown names are never stored.
    record(db, username if row else "unknown", "login" if row and valid else "login_failed")
    return ("ok", row[1]) if row and valid else ("denied", None)


def replace(db: Connection, username: str, password: str, patient: int | None) -> None:
    """Create or reset one account. Its old sessions end with the deleted row."""
    if not re.fullmatch(USERNAME, username) or len(password) < 12:
        raise ValueError("Use a lowercase username of 3-40 characters and a password of 12 or more")
    db.execute("DELETE FROM accounts WHERE username=%s", (username,))
    db.execute("INSERT INTO accounts(username,password_hash,staff,patient_id) VALUES (%s,%s,%s,%s)",
               (username, hash_password(password), patient is None, patient))
    record(db, username, "account_set")


def main() -> None:
    """Manage accounts as the database owner. Passwords never appear in arguments."""
    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("username")
    kind = parser.add_mutually_exclusive_group(required=True)
    kind.add_argument("--staff", action="store_true")
    kind.add_argument("--patient", type=int, metavar="ID")
    kind.add_argument("--remove", action="store_true")
    args = parser.parse_args()
    with connect() as db:
        if args.remove:
            if not db.execute("DELETE FROM accounts WHERE username=%s", (args.username,)).rowcount:
                raise SystemExit("No such account")
            record(db, args.username, "account_removed")
        else:
            password = getpass.getpass() if sys.stdin.isatty() else sys.stdin.readline().rstrip("\r\n")
            replace(db, args.username, password, args.patient)
    print("Done")


if __name__ == "__main__":
    main()
