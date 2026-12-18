import hashlib
import hmac
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

ITERATIONS = 600_000
SESSION_SECONDS = 12 * 3600


def hash_password(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac('sha256', password.encode(), bytes.fromhex(salt), ITERATIONS).hex()
    return f'{salt}:{digest}'


def verify_password(password, stored):
    salt, _ = stored.split(':', 1)
    return hmac.compare_digest(hash_password(password, salt), stored)


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


class AuthStore:
    def __init__(self, filename):
        self.filename = Path(filename)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.filename, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def init(self):
        self.filename.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.connect() as db:
            os.chmod(self.filename, 0o600)
            db.executescript('''
                CREATE TABLE IF NOT EXISTS users (username TEXT PRIMARY KEY, password TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS sessions (token TEXT PRIMARY KEY, username TEXT NOT NULL, expires INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS login_attempts (scope TEXT PRIMARY KEY, count INTEGER NOT NULL, until INTEGER NOT NULL);
            ''')
            if not db.execute('SELECT 1 FROM users LIMIT 1').fetchone():
                password = os.getenv('CBU_ADMIN_PASSWORD', '')
                if not 12 <= len(password) <= 256:
                    raise RuntimeError('First startup requires CBU_ADMIN_PASSWORD (12–256 characters).')
                db.execute('INSERT INTO users VALUES (?,?)', ('admin', hash_password(password)))

    def login(self, username, password, ip):
        now = int(time.time())
        scopes = ('global', 'ip:' + ip)
        # Serialize rate-limit reservations; count attempts before expensive verification.
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('DELETE FROM login_attempts WHERE until <= ?', (now,))
            for scope, limit in zip(scopes, (40, 8)):
                row = db.execute('SELECT count FROM login_attempts WHERE scope=?', (scope,)).fetchone()
                if row and row['count'] >= limit:
                    return 'limited', None
            for scope in scopes:
                db.execute('INSERT INTO login_attempts VALUES (?,1,?) ON CONFLICT(scope) DO UPDATE SET count=count+1', (scope, now+300))
            user = db.execute('SELECT * FROM users WHERE username=?', (username,)).fetchone()
        # Use a fixed dummy salt for unknown accounts, to avoid a fast username oracle.
        stored = user['password'] if user else '0'*32 + ':' + '0'*64
        if not verify_password(password, stored) or not user:
            return 'invalid', None
        token = secrets.token_urlsafe(32)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            current = db.execute('SELECT password FROM users WHERE username=?', (username,)).fetchone()
            if not current or current['password'] != stored:
                return 'invalid', None
            db.execute('DELETE FROM login_attempts WHERE scope=?', (scopes[1],))
            db.execute('DELETE FROM sessions WHERE expires <= ?', (now,))
            db.execute('INSERT INTO sessions VALUES (?,?,?)', (token_hash(token), username, now+SESSION_SECONDS))
        return 'ok', token

    def user(self, token):
        if not token or len(token) > 128:
            return None
        with self.connect() as db:
            row = db.execute('SELECT username FROM sessions WHERE token=? AND expires>?', (token_hash(token), int(time.time()))).fetchone()
        return row['username'] if row else None

    def logout(self, token):
        if token:
            with self.connect() as db:
                db.execute('DELETE FROM sessions WHERE token=?', (token_hash(token),))

    def change_password(self, username, old, new):
        with self.connect() as db:
            row = db.execute('SELECT password FROM users WHERE username=?', (username,)).fetchone()
            if not row or not verify_password(old, row['password']):
                return False
            result = db.execute('UPDATE users SET password=? WHERE username=? AND password=?', (hash_password(new), username, row['password']))
            if result.rowcount != 1:
                return False
            db.execute('DELETE FROM sessions WHERE username=?', (username,))
        return True
