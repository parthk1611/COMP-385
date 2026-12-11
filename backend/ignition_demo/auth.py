"""Local Atlas accounts, roles, and browser sessions."""

from contextlib import closing
import hashlib
import os
from pathlib import Path
import re
import secrets
import sqlite3
from threading import BoundedSemaphore
import time
from urllib.parse import urlsplit


TOKEN = re.compile(r"[A-Za-z0-9_-]{43}", re.ASCII)
EMAIL = re.compile(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+", re.ASCII)
ANALYST_ROLE = "analyst"
TECHNICAL_ADMINISTRATOR_ROLE = "technical_administrator"
OUTLOOK_VIEWER_ROLE = "outlook_viewer"
UNASSIGNED_ROLE = "unassigned"
USER_ROLES = (ANALYST_ROLE, TECHNICAL_ADMINISTRATOR_ROLE, OUTLOOK_VIEWER_ROLE, UNASSIGNED_ROLE)
ANALYST_PATHS = frozenset({"/", "/outlook", "/satellite-replay", "/architecture"})
DASHBOARD_PATHS = ANALYST_PATHS | {"/access-pending", "/manage-users", "/outlook-view"}
ROLE_COLUMN = f"role TEXT NOT NULL DEFAULT '{UNASSIGNED_ROLE}' CHECK (role IN {USER_ROLES!r})"
ACCOUNT_COLUMNS = "id INTEGER PRIMARY KEY, email TEXT NOT NULL UNIQUE"

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS users ({ACCOUNT_COLUMNS}, password_hash TEXT NOT NULL, {ROLE_COLUMN});
CREATE TABLE IF NOT EXISTS sessions (
    token_digest TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS auth_attempts (
    bucket TEXT PRIMARY KEY,
    attempts INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);
"""


class AuthError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def safe_next(path):
    """Restrict authentication redirects to Atlas pages on this origin."""
    if not isinstance(path, str) or len(path) > 1024 or re.search(r"[\x00-\x20\x7f\\]", path):
        return "/"
    try:
        parsed = urlsplit(path)
    except ValueError:
        return "/"
    if parsed.netloc or parsed.scheme or parsed.fragment or parsed.path not in DASHBOARD_PATHS:
        return "/"
    return parsed.path + ("?" + parsed.query if parsed.query else "")


def landing_path(role, next_path="/"):
    if role == TECHNICAL_ADMINISTRATOR_ROLE:
        return "/manage-users"
    if role == OUTLOOK_VIEWER_ROLE:
        return "/outlook-view"
    if role != ANALYST_ROLE:
        return "/access-pending"
    destination = safe_next(next_path)
    return destination if urlsplit(destination).path in ANALYST_PATHS else "/"


def _normalize_origin(origin):
    if not isinstance(origin, str) or re.search(r"[\x00-\x20\x7f\\]", origin):
        raise ValueError("The authentication origin must be a valid HTTP(S) origin.")
    parsed = urlsplit(origin)
    host, port = parsed.hostname, parsed.port
    if (
        parsed.scheme not in ("https", "http")
        or not host
        or not re.fullmatch(r"[a-z0-9.-]+|::1", host, re.ASCII)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or port == 0
    ):
        raise ValueError("The authentication origin must be a valid HTTP(S) origin.")
    if parsed.scheme == "http" and host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("An HTTP authentication origin must be a loopback address.")
    authority = f"[{host}]" if host == "::1" else host
    default_port = 443 if parsed.scheme == "https" else 80
    if port is not None and port != default_port:
        authority += f":{port}"
    return f"{parsed.scheme}://{authority}"


def _digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _token_valid(value):
    return isinstance(value, str) and TOKEN.fullmatch(value) is not None


def _email(value):
    if not isinstance(value, str):
        raise AuthError(400, "Enter a valid email address.")
    value = value.strip().casefold()
    if len(value) > 254 or len(value.partition("@")[0]) > 64 or not EMAIL.fullmatch(value):
        raise AuthError(400, "Enter a valid email address.")
    return value


def _migrate_user_roles(db):
    schema = db.execute("SELECT sql FROM sqlite_schema WHERE name = 'users' AND type = 'table'").fetchone()
    if schema and ROLE_COLUMN in schema[0]:
        return

    columns = {column[1] for column in db.execute("PRAGMA table_xinfo(users)")}
    required = {"id", "email", "password_hash"}
    if not required <= columns or columns - required - {"role", "google_subject"}:
        raise ValueError("The Atlas users table has an unsupported layout.")
    if db.execute("SELECT 1 FROM sqlite_schema WHERE tbl_name = 'users' AND type IN ('index', 'trigger') "
                  "AND sql IS NOT NULL").fetchone():
        raise ValueError("The Atlas users table has an unsupported index or trigger.")

    # Retain reserved provider accounts while rebuilding the legacy role constraint.
    account_columns = "id, email, password_hash"
    password_column = "password_hash TEXT NOT NULL"
    provider_column = ""
    if "google_subject" in columns:
        account_columns += ", google_subject"
        password_column = "password_hash TEXT"
        provider_column = ", google_subject TEXT UNIQUE, CHECK ((password_hash IS NULL) <> (google_subject IS NULL))"
    db.execute(f"CREATE TABLE users_migrated ({ACCOUNT_COLUMNS}, {password_column}, {ROLE_COLUMN}{provider_column})")
    role_expression = "?"
    parameters = (UNASSIGNED_ROLE,)
    if "role" in columns:
        role_expression = "CASE role WHEN 'firefighter' THEN ? WHEN 'admin' THEN ? WHEN 'community' THEN ? ELSE role END"
        parameters = (ANALYST_ROLE, TECHNICAL_ADMINISTRATOR_ROLE, UNASSIGNED_ROLE)
    try:
        db.execute(
            f"INSERT INTO users_migrated ({account_columns}, role) "
            f"SELECT {account_columns}, {role_expression} FROM users",
            parameters,
        )
    except sqlite3.IntegrityError as error:
        raise ValueError("Atlas accounts contain values unsupported by the new account schema.") from error

    db.execute("DROP TABLE users")
    db.execute("ALTER TABLE users_migrated RENAME TO users")
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ValueError("Atlas account migration could not preserve its database references.")


class AuthStore:
    """SQLite persistence for password accounts and revocable sessions."""

    session_ttl = 8 * 60 * 60

    def __init__(self, db_path, origin):
        self.origin = _normalize_origin(origin)

        try:
            from argon2 import PasswordHasher
            from argon2.exceptions import VerifyMismatchError
        except ImportError as error:
            raise ValueError("Install backend/requirements-auth.txt to enable Atlas sign-in.") from error
        self._hasher = PasswordHasher(time_cost=3, memory_cost=32768, parallelism=1)
        self._verify_mismatch = VerifyMismatchError
        self._work_slots = BoundedSemaphore(2)
        self._dummy_hash = self._hasher.hash(secrets.token_urlsafe(32))

        self._path = Path(db_path).expanduser().absolute()
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self._path.is_symlink() or (self._path.exists() and not self._path.is_file()):
            raise ValueError("The authentication database must be a regular local file.")
        self._path.touch(mode=0o600, exist_ok=True)
        if os.name == "posix":
            self._path.chmod(0o600)
        with closing(self._connect()) as db, db:
            # A table rebuild must not cascade deletes to sessions or other references.
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
            _migrate_user_roles(db)

    def _connect(self):
        db = sqlite3.connect(self._path)
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def _limit(self, scope, identifier, maximum, ttl):
        now = int(time.time())
        bucket = _digest(scope + ":" + identifier)
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM auth_attempts WHERE expires_at <= ?", (now,))
            result = db.execute(
                """
                INSERT INTO auth_attempts (bucket, attempts, expires_at) VALUES (?, 1, ?)
                ON CONFLICT(bucket) DO UPDATE SET attempts = attempts + 1 WHERE attempts < ?
                RETURNING attempts
                """,
                (bucket, now + ttl, maximum),
            ).fetchone()
        if result is None:
            raise AuthError(429, "Too many attempts. Try again in a few minutes.")

    def limit_attempt(self, client_address, action):
        limit = 8 if action.rsplit("/", 1)[-1] == "register" else 30
        self._limit("client:" + action, client_address, limit, 60)

    def _password_operation(self, operation, *args):
        if not self._work_slots.acquire(blocking=False):
            raise AuthError(429, "Sign-in is busy. Try again shortly.")
        try:
            return operation(*args)
        finally:
            self._work_slots.release()

    def register(self, email, password):
        email = _email(email)
        if not isinstance(password, str) or not 15 <= len(password) <= 128:
            raise AuthError(400, "Use a password with 15 to 128 characters.")
        try:
            password.encode("utf-8")
        except UnicodeError as error:
            raise AuthError(400, "Enter a valid password.") from error
        self._limit("register", email, 6, 300)
        digest = self._password_operation(self._hasher.hash, password)
        try:
            with closing(self._connect()) as db, db:
                row = db.execute(
                    "INSERT INTO users (email, password_hash) VALUES (?, ?) RETURNING id",
                    (email, digest),
                ).fetchone()
        except sqlite3.IntegrityError as error:
            raise AuthError(409, "This email is already registered.") from error
        return row[0]

    def login(self, email, password):
        email = _email(email)
        invalid = AuthError(401, "The email or password is incorrect.")
        if not isinstance(password, str) or not 1 <= len(password) <= 128:
            raise invalid
        try:
            password.encode("utf-8")
        except UnicodeError as error:
            raise invalid from error
        self._limit("login", email, 12, 300)
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT id, password_hash FROM users WHERE email = ? AND password_hash IS NOT NULL",
                (email,),
            ).fetchone()
        digest = row[1] if row else self._dummy_hash
        try:
            self._password_operation(self._hasher.verify, digest, password)
        except self._verify_mismatch as error:
            raise invalid from error
        if row is None:
            raise invalid
        return row[0]

    def new_session(self, user_id):
        now = int(time.time())
        token = secrets.token_urlsafe(32)
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
            active = db.execute(
                "INSERT INTO sessions (token_digest, user_id, expires_at) "
                "SELECT ?, id, ? FROM users WHERE id = ? AND password_hash IS NOT NULL",
                (_digest(token), now + self.session_ttl, user_id),
            )
            if not active.rowcount:
                raise AuthError(404, "Atlas account not found.")
        return token

    @staticmethod
    def _session_user(db, token):
        if not _token_valid(token):
            return None
        return db.execute(
            "SELECT users.id, users.role, users.email FROM sessions "
            "JOIN users ON users.id = sessions.user_id "
            "WHERE sessions.token_digest = ? AND sessions.expires_at > ? AND users.password_hash IS NOT NULL",
            (_digest(token), int(time.time())),
        ).fetchone()

    def user_for_session(self, token):
        with closing(self._connect()) as db:
            row = self._session_user(db, token)
        return row[0] if row else None

    def role_for_session(self, token):
        with closing(self._connect()) as db:
            row = self._session_user(db, token)
        return row[1] if row else None

    def role_for_user(self, user_id):
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT role FROM users WHERE id = ? AND password_hash IS NOT NULL", (user_id,)
            ).fetchone()
        if row is None:
            raise AuthError(404, "Atlas account not found.")
        return row[0]

    def _require_admin(self, db, token):
        user = self._session_user(db, token)
        if user is None:
            raise AuthError(401, "Sign in to manage Atlas accounts.")
        _, role, email = user
        if role != TECHNICAL_ADMINISTRATOR_ROLE:
            raise AuthError(403, "Only an Atlas Technical Administrator can manage accounts.")
        return email

    def list_users(self, token):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN")
            current_email = self._require_admin(db, token)
            users = db.execute(
                "SELECT email, role FROM users WHERE password_hash IS NOT NULL ORDER BY email"
            ).fetchall()
        return {
            "currentEmail": current_email,
            "users": [{"email": email, "role": role} for email, role in users],
        }

    @staticmethod
    def _assign_role(db, email, role, current_email=None):
        email = _email(email)
        if role not in USER_ROLES:
            raise AuthError(400, "Choose a valid Atlas role.")
        user = db.execute(
            "SELECT id, role FROM users WHERE email = ? AND password_hash IS NOT NULL", (email,)
        ).fetchone()
        if user is None:
            raise AuthError(404, "Atlas account not found.")
        user_id, current_role = user
        if role == current_role:
            return False
        if email == current_email:
            raise AuthError(409, "Ask another Atlas Technical Administrator to change your role.")
        db.execute("UPDATE users SET role = ? WHERE id = ?", (role, user_id))
        db.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        return True

    def assign_role(self, email, role):
        """Assign a role from the local administration command."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return self._assign_role(db, email, role)

    def assign_role_as_admin(self, token, email, role):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            current_email = self._require_admin(db, token)
            return self._assign_role(db, email, role, current_email)

    def revoke_session(self, token):
        if _token_valid(token):
            with closing(self._connect()) as db, db:
                db.execute("DELETE FROM sessions WHERE token_digest = ?", (_digest(token),))
