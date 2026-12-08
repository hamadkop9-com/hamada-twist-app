import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from cryptography.fernet import Fernet

DB_PATH = Path(__file__).resolve().parent / "hamada_twist.db"


@contextmanager
def connect():
    """Open a short-lived SQLite connection and always close it.

    sqlite3.Connection's built-in context manager commits/rolls back but does
    not close the connection. Wrapping it here prevents one leaked connection
    per database operation.
    """
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def _get_fernet():
    from dotenv import dotenv_values

    env_path = Path(__file__).resolve().parents[2] / ".env"
    key = os.getenv("TWIST_ENCRYPTION_KEY") or dotenv_values(env_path).get(
        "TWIST_ENCRYPTION_KEY"
    )

    if not key:
        raise RuntimeError("TWIST_ENCRYPTION_KEY is missing")

    return Fernet(key.encode())


def init_db():
    with connect() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            points INTEGER DEFAULT 0,
            is_admin INTEGER DEFAULT 0,
            referred_by INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS twist_accounts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            telegram_id INTEGER NOT NULL,
            phone TEXT,
            account_name TEXT,
            external_user_id TEXT,
            status TEXT DEFAULT 'pending',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (telegram_id) REFERENCES users(user_id)
                ON DELETE CASCADE,
            UNIQUE(telegram_id, external_user_id)
        );

        CREATE TABLE IF NOT EXISTS twist_sessions (
            account_id INTEGER PRIMARY KEY,
            encrypted_session BLOB NOT NULL,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (account_id) REFERENCES twist_accounts(id)
                ON DELETE CASCADE
        );
        """)


def register_user(user_id, username=None, first_name=None):
    with connect() as db:
        db.execute("""
            INSERT INTO users (user_id, username, first_name)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                first_name = excluded.first_name
        """, (user_id, username, first_name))


def register_user_with_ref(user_id, username=None,
                           first_name=None, referrer_id=None):
    with connect() as db:
        existing = db.execute(
            "SELECT user_id FROM users WHERE user_id = ?",
            (user_id,)
        ).fetchone()

        if existing:
            db.execute(
                "UPDATE users SET username=?, first_name=? WHERE user_id=?",
                (username, first_name, user_id)
            )
            return False

        valid_ref = None
        if referrer_id and referrer_id != user_id:
            ref = db.execute(
                "SELECT user_id FROM users WHERE user_id=?",
                (referrer_id,)
            ).fetchone()
            if ref:
                valid_ref = referrer_id

        db.execute("""
            INSERT INTO users (user_id, username, first_name, referred_by)
            VALUES (?, ?, ?, ?)
        """, (user_id, username, first_name, valid_ref))

        return valid_ref is not None


def get_user(user_id):
    with connect() as db:
        return db.execute(
            "SELECT * FROM users WHERE user_id=?",
            (user_id,)
        ).fetchone()


def add_twist_account(telegram_id, account_name=None,
                      external_user_id=None, phone=None):
    with connect() as db:
        existing = None

        if external_user_id:
            existing = db.execute("""
                SELECT id FROM twist_accounts
                WHERE telegram_id=? AND external_user_id=?
            """, (telegram_id, str(external_user_id))).fetchone()

        if existing:
            db.execute("""
                UPDATE twist_accounts
                SET account_name=?, phone=?, status='pending'
                WHERE id=? AND telegram_id=?
            """, (account_name, phone, existing["id"], telegram_id))
            return existing["id"]

        cur = db.execute("""
            INSERT INTO twist_accounts
            (telegram_id, account_name, external_user_id, phone)
            VALUES (?, ?, ?, ?)
        """, (telegram_id, account_name, external_user_id, phone))

        return cur.lastrowid


def get_twist_account(telegram_id):
    with connect() as db:
        return db.execute("""
            SELECT id, telegram_id, account_name, external_user_id,
                   phone, status, created_at
            FROM twist_accounts
            WHERE telegram_id=?
            ORDER BY CASE WHEN status='active' THEN 0 ELSE 1 END,
                     id DESC
            LIMIT 1
        """, (telegram_id,)).fetchone()


def save_twist_session(telegram_id, account_id, session_data):
    if not isinstance(session_data, dict):
        raise ValueError("Session data must be a dictionary")

    encrypted = _get_fernet().encrypt(
        json.dumps(session_data).encode("utf-8")
    )

    with connect() as db:
        db.execute("BEGIN IMMEDIATE")

        account = db.execute("""
            SELECT id FROM twist_accounts
            WHERE id=? AND telegram_id=?
        """, (account_id, telegram_id)).fetchone()

        if not account:
            return False

        db.execute("""
            UPDATE twist_accounts
            SET status='inactive'
            WHERE telegram_id=? AND id!=?
        """, (telegram_id, account_id))

        db.execute("""
            INSERT INTO twist_sessions (account_id, encrypted_session)
            VALUES (?, ?)
            ON CONFLICT(account_id) DO UPDATE SET
                encrypted_session=excluded.encrypted_session,
                updated_at=CURRENT_TIMESTAMP
        """, (account_id, encrypted))

        db.execute("""
            UPDATE twist_accounts SET status='active'
            WHERE id=? AND telegram_id=?
        """, (account_id, telegram_id))

    return True


def get_twist_session(telegram_id, account_id):
    with connect() as db:
        row = db.execute("""
            SELECT s.encrypted_session
            FROM twist_sessions s
            JOIN twist_accounts a ON a.id=s.account_id
            WHERE a.id=? AND a.telegram_id=?
        """, (account_id, telegram_id)).fetchone()

    if not row:
        return None

    decrypted = _get_fernet().decrypt(row["encrypted_session"])
    return json.loads(decrypted.decode("utf-8"))


def delete_twist_session(telegram_id, account_id):
    with connect() as db:
        cur = db.execute("""
            DELETE FROM twist_sessions
            WHERE account_id=?
            AND EXISTS (
                SELECT 1 FROM twist_accounts
                WHERE id=? AND telegram_id=?
            )
        """, (account_id, account_id, telegram_id))

        return cur.rowcount > 0


def logout_twist_account(telegram_id):
    with connect() as db:
        acc = db.execute("""
            SELECT id FROM twist_accounts
            WHERE telegram_id=? AND status='active'
            ORDER BY id DESC LIMIT 1
        """, (telegram_id,)).fetchone()

        if acc:
            db.execute(
                "DELETE FROM twist_sessions WHERE account_id=?",
                (acc["id"],)
            )
            db.execute(
                "UPDATE twist_accounts SET status='logged_out' WHERE id=?",
                (acc["id"],)
            )


def get_all_twist_accounts(telegram_id):
    with connect() as db:
        return db.execute("""
            SELECT id, telegram_id, account_name, external_user_id,
                   phone, status, created_at
            FROM twist_accounts
            WHERE telegram_id=? AND status='active'
            ORDER BY id DESC
        """, (telegram_id,)).fetchall()


def switch_twist_account(telegram_id, account_id):
    with connect() as db:
        acc = db.execute("""
            SELECT id FROM twist_accounts
            WHERE id=? AND telegram_id=? AND status='active'
        """, (account_id, telegram_id)).fetchone()

        if not acc:
            return False

        session = db.execute("""
            SELECT encrypted_session FROM twist_sessions
            WHERE account_id=?
        """, (account_id,)).fetchone()

        if not session:
            return False

        db.execute("""
            UPDATE twist_accounts
            SET status='logged_out'
            WHERE telegram_id=? AND status='active'
        """, (telegram_id,))

        db.execute("""
            UPDATE twist_accounts SET status='active'
            WHERE id=? AND telegram_id=?
        """, (account_id, telegram_id))

        return True


def get_referral_count(user_id):
    with connect() as db:
        row = db.execute(
            "SELECT COUNT(*) FROM users WHERE referred_by=?",
            (user_id,)
        ).fetchone()
        return int(row[0])


def get_top_referrers(limit=10):
    with connect() as db:
        return db.execute("""
            SELECT u.user_id, u.first_name, u.username,
                   COUNT(r.user_id) AS ref_count
            FROM users u
            JOIN users r ON r.referred_by=u.user_id
            GROUP BY u.user_id
            ORDER BY ref_count DESC
            LIMIT ?
        """, (limit,)).fetchall()


def logout_user_accounts(telegram_id):
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute(
            "SELECT id FROM twist_accounts WHERE telegram_id=? AND status='active'",
            (telegram_id,),
        ).fetchall()
        if not rows:
            return False
        for r in rows:
            db.execute("DELETE FROM twist_sessions WHERE account_id=?", (r["id"],))
        db.execute(
            "UPDATE twist_accounts SET status='logged_out' WHERE telegram_id=? AND status='active'",
            (telegram_id,),
        )
        return True


def get_admin_stats():
    with connect() as db:
        total_users = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        active_accs = db.execute("SELECT COUNT(*) FROM twist_accounts WHERE status='active'").fetchone()[0]
        total_accs = db.execute("SELECT COUNT(*) FROM twist_accounts").fetchone()[0]
        return {
            "total_users": int(total_users),
            "active_accs": int(active_accs),
            "total_accs": int(total_accs),
        }


def get_all_user_ids():
    with connect() as db:
        rows = db.execute("SELECT user_id FROM users").fetchall()
        return [int(r[0]) for r in rows]


def get_recent_users(limit=15):
    with connect() as db:
        return db.execute("""
            SELECT u.user_id, u.first_name, u.username,
                   (SELECT phone FROM twist_accounts a WHERE a.telegram_id=u.user_id AND a.status='active' LIMIT 1) AS active_phone
            FROM users u
            ORDER BY u.rowid DESC
            LIMIT ?
        """, (limit,)).fetchall()


def get_admin_accounts(status=None, limit=20):
    """Read account records for the admin panel without modifying data."""
    limit = max(1, min(int(limit), 50))
    with connect() as db:
        if status:
            return db.execute("""
                SELECT a.id, a.telegram_id, u.first_name, u.username,
                       a.account_name, a.external_user_id, a.phone,
                       a.status, a.created_at
                FROM twist_accounts a
                LEFT JOIN users u ON u.user_id = a.telegram_id
                WHERE a.status = ?
                ORDER BY a.id DESC
                LIMIT ?
            """, (status, limit)).fetchall()

        return db.execute("""
            SELECT a.id, a.telegram_id, u.first_name, u.username,
                   a.account_name, a.external_user_id, a.phone,
                   a.status, a.created_at
            FROM twist_accounts a
            LEFT JOIN users u ON u.user_id = a.telegram_id
            ORDER BY a.id DESC
            LIMIT ?
        """, (limit,)).fetchall()


def cleanup_inactive_accounts():
    with connect() as db:
        cur = db.execute("DELETE FROM twist_accounts WHERE status!='active'")
        return cur.rowcount
