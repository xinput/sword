"""Single-admin login: scrypt password hashes, hashed session and API tokens, first-start setup code."""

import argparse
import base64
import getpass
import hashlib
import hmac
import os
import secrets
import string
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import delete, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from sword.db import Admin, AuthSession, init_db
from sword.settings import Settings

SESSION_DAYS = 30
REFRESH_AFTER = timedelta(hours=1)
MIN_PASSWORD = 12
MAX_PASSWORD = 256
COOKIE = "sword_session"
SETUP_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

_N, _R, _P = 2**15, 8, 1
_SALT_BYTES, _KEY_BYTES = 16, 32
_MAXMEM = 64 * 2**20
# each scrypt call takes 32 MiB and ~0.1 s of CPU: bound how many run at once, whatever the number of requests
_SCRYPT_SLOTS = threading.BoundedSemaphore(2)


class PasswordError(ValueError):
    pass


def _now() -> datetime:
    """Naive UTC, like the DateTime columns of the auth tables. Tests patch this."""
    return datetime.now(UTC).replace(tzinfo=None)


def check_password_rules(pw: str) -> None:
    if not MIN_PASSWORD <= len(pw) <= MAX_PASSWORD:
        raise PasswordError(f"Password must be {MIN_PASSWORD} to {MAX_PASSWORD} characters")


def _scrypt(pw: str, salt: bytes, n: int, r: int, p: int, dklen: int) -> bytes:
    with _SCRYPT_SLOTS:
        return hashlib.scrypt(pw.encode(), salt=salt, n=n, r=r, p=p, maxmem=_MAXMEM, dklen=dklen)


def hash_password(pw: str) -> str:
    check_password_rules(pw)
    salt = secrets.token_bytes(_SALT_BYTES)
    key = _scrypt(pw, salt, _N, _R, _P, _KEY_BYTES)
    return "$".join(
        ["scrypt", str(_N), str(_R), str(_P), base64.b64encode(salt).decode(), base64.b64encode(key).decode()]
    )


def _parse(stored: str) -> tuple[int, int, int, bytes, bytes] | None:
    try:
        scheme, n, r, p, salt, key = stored.split("$")
        if scheme != "scrypt":
            return None
        return int(n), int(r), int(p), base64.b64decode(salt, validate=True), base64.b64decode(key, validate=True)
    except ValueError:
        return None


def verify_password(pw: str, stored: str) -> bool:
    parsed = _parse(stored)
    if parsed is None or len(pw) > MAX_PASSWORD:
        return False
    n, r, p, salt, key = parsed
    try:
        got = _scrypt(pw, salt, n, r, p, len(key))
    except (ValueError, MemoryError):
        return False
    return hmac.compare_digest(got, key)


def needs_rehash(stored: str) -> bool:
    parsed = _parse(stored)
    return parsed is None or parsed[:3] != (_N, _R, _P) or len(parsed[4]) != _KEY_BYTES


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


_DUMMY_HASH = hash_password("dummy password for timing")


class AuthStore:
    def __init__(self, sessions: sessionmaker[Session]) -> None:
        self._sessions = sessions

    def admin(self) -> Admin | None:
        with self._sessions() as s:
            return s.get(Admin, 1)

    def claimed(self) -> bool:
        return self.admin() is not None

    def create_admin(self, username: str, password: str) -> bool:
        check_password_rules(password)
        password_hash = hash_password(password)
        with self._sessions() as s:
            # sessions from an earlier admin (a reset install) must not outlive it: same transaction as the insert
            s.execute(delete(AuthSession))
            s.add(Admin(id=1, username=username, password_hash=password_hash))
            try:
                s.commit()
            except IntegrityError:
                s.rollback()
                return False
        return True

    def check_login(self, username: str, password: str) -> bool:
        admin = self.admin()
        user_ok = admin is not None and hmac.compare_digest(username.encode(), admin.username.encode())
        stored = admin.password_hash if admin is not None and user_ok else _DUMMY_HASH
        pw_ok = verify_password(password, stored)
        if not (user_ok and pw_ok):
            return False
        if needs_rehash(stored):
            with self._sessions() as s:
                # only if the hash is still the one just checked: a password change in between must not be undone
                s.execute(
                    update(Admin)
                    .where(Admin.id == 1, Admin.password_hash == stored)
                    .values(password_hash=hash_password(password))
                )
                s.commit()
        return True

    def set_password(self, password: str, *, keep_session: str | None = None) -> None:
        check_password_rules(password)
        new_hash = hash_password(password)
        with self._sessions() as s:
            s.execute(update(Admin).where(Admin.id == 1).values(password_hash=new_hash, password_changed_at=_now()))
            s.commit()
        self.end_sessions(except_token=keep_session)

    def new_session(self, user_agent: str, ip: str) -> str:
        token = secrets.token_urlsafe(32)
        now = _now()
        with self._sessions() as s:
            s.add(
                AuthSession(
                    token_hash=token_hash(token),
                    created_at=now,
                    last_seen=now,
                    expires_at=now + timedelta(days=SESSION_DAYS),
                    user_agent=user_agent[:200],
                    ip=ip,
                )
            )
            s.commit()
        return token

    def session_valid(self, token: str) -> bool:
        now = _now()
        with self._sessions() as s:
            row = s.get(AuthSession, token_hash(token))
            if row is None or row.expires_at <= now:
                return False
            if now - row.last_seen >= REFRESH_AFTER:
                row.last_seen = now
                row.expires_at = now + timedelta(days=SESSION_DAYS)
                s.commit()
            return True

    def end_session(self, token: str) -> None:
        with self._sessions() as s:
            s.execute(delete(AuthSession).where(AuthSession.token_hash == token_hash(token)))
            s.commit()

    def end_sessions(self, except_token: str | None = None) -> int:
        stmt = delete(AuthSession)
        if except_token is not None:
            stmt = stmt.where(AuthSession.token_hash != token_hash(except_token))
        with self._sessions() as s:
            res = s.execute(stmt)
            s.commit()
            return res.rowcount

    def new_api_token(self) -> str:
        token = secrets.token_urlsafe(32)
        with self._sessions() as s:
            s.execute(update(Admin).where(Admin.id == 1).values(api_token_hash=token_hash(token)))
            s.commit()
        return token

    def revoke_api_token(self) -> None:
        with self._sessions() as s:
            s.execute(update(Admin).where(Admin.id == 1).values(api_token_hash=None))
            s.commit()

    def api_token_valid(self, token: str) -> bool:
        admin = self.admin()
        if admin is None or admin.api_token_hash is None:
            return False
        return hmac.compare_digest(token_hash(token), admin.api_token_hash)


def setup_code_path(data_dir: Path) -> Path:
    return data_dir / "setup-code"


def new_setup_code(data_dir: Path) -> str:
    code = "".join(secrets.choice(SETUP_ALPHABET) for _ in range(10))
    path = setup_code_path(data_dir)
    path.unlink(missing_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(code + "\n")
    return code


def setup_code_valid(data_dir: Path, code: str) -> bool:
    try:
        stored = setup_code_path(data_dir).read_text().strip()
    except OSError:
        return False
    if not stored or not code:  # an empty (truncated) file must not accept an empty code
        return False
    return hmac.compare_digest(stored.encode(), code.encode())


def clear_setup_code(data_dir: Path) -> None:
    setup_code_path(data_dir).unlink(missing_ok=True)


RANDOM_PASSWORD_LENGTH = 20


def _fail(message: str) -> int:
    print(f"error: {message}", file=sys.stderr)
    return 1


def _read_password(random: bool) -> tuple[str, bool]:
    """The new password and whether it was generated (and so has to be shown)."""
    if random:
        alphabet = string.ascii_letters + string.digits
        return "".join(secrets.choice(alphabet) for _ in range(RANDOM_PASSWORD_LENGTH)), True
    first = getpass.getpass("New password: ")
    if getpass.getpass("Repeat password: ") != first:
        raise PasswordError("Passwords do not match")
    return first, False


def _set_password(store: AuthStore, data_dir: Path, args: argparse.Namespace) -> int:
    password, generated = _read_password(args.random)
    check_password_rules(password)
    if store.claimed():
        store.set_password(password)
        action = "Password changed"
    else:
        username = (args.username or input("Username [admin]: ")).strip() or "admin"
        if not store.create_admin(username, password):
            return _fail("an admin was created concurrently; run the command again")
        clear_setup_code(data_dir)
        action = f"Admin '{username}' created"
    store.end_sessions()
    store.revoke_api_token()
    print(f"{action}. All sessions ended and the API token revoked.")
    if generated:
        print(f"Password: {password}")
    return 0


def _logout_all(store: AuthStore) -> int:
    if not store.claimed():
        return _fail("no admin exists yet")
    count = store.end_sessions()
    store.revoke_api_token()
    print(f"Ended {count} session(s) and revoked the API token. The password is unchanged.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m sword.auth", description="Sword admin recovery")
    sub = parser.add_subparsers(dest="command", required=True)
    sp = sub.add_parser("set-password", help="set the admin password (creates the admin if none exists)")
    sp.add_argument("--username", help="admin name when creating it (default: prompt, else 'admin')")
    sp.add_argument("--random", action="store_true", help="generate and print a 20-character password")
    sub.add_parser("logout-all", help="end every session and revoke the API token")
    args = parser.parse_args(argv)

    settings = Settings()
    sm = init_db(settings.db_path)
    try:
        store = AuthStore(sm)
        if args.command == "set-password":
            return _set_password(store, settings.data_dir, args)
        return _logout_all(store)
    except PasswordError as exc:
        return _fail(str(exc))
    finally:
        sm.kw["bind"].dispose()


if __name__ == "__main__":
    sys.exit(main())
