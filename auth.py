import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import sqlite3
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv
from itsdangerous import BadSignature, URLSafeTimedSerializer
import stripe

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env", override=False)

DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR)))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "episodeflow.db"

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

USE_POSTGRES = DATABASE_URL.startswith("postgresql://")
print(f"[AUTH DB CONFIG] USE_POSTGRES={USE_POSTGRES} | HAS_DB_URL={bool(DATABASE_URL)}")
if USE_POSTGRES:
    import psycopg
    from psycopg.rows import dict_row

stripe.api_key = os.getenv("STRIPE_SECRET_KEY", "").strip()
SECRET_KEY = os.getenv("APP_SECRET_KEY", "dev-secret-change-me-in-prod").strip()
serializer = URLSafeTimedSerializer(SECRET_KEY)


def _get_pg_conn():
    url = DATABASE_URL.replace("postgres://", "postgresql://", 1)
    return psycopg.connect(url, row_factory=dict_row)


def _get_sqlite_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    if USE_POSTGRES:
        with _get_pg_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS users (
                        id SERIAL PRIMARY KEY,
                        email TEXT UNIQUE NOT NULL,
                        password_hash TEXT NOT NULL,
                        is_pro BOOLEAN NOT NULL DEFAULT FALSE,
                        stripe_customer_id TEXT,
                        stripe_subscription_id TEXT,
                        created_at TIMESTAMPTZ DEFAULT NOW()
                    )
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS episodes (
                        id SERIAL PRIMARY KEY,
                        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        title TEXT NOT NULL,
                        newsletter_drafts_json TEXT NOT NULL,
                        youtube_chapters_json TEXT NOT NULL,
                        social_quotes_json TEXT NOT NULL,
                        video_clips_json TEXT NOT NULL,
                        segments_json TEXT NOT NULL DEFAULT '[]',
                        source_video_path TEXT,
                        is_truncated_free BOOLEAN NOT NULL DEFAULT FALSE,
                        created_at TIMESTAMPTZ DEFAULT NOW()
                    )
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS feedback (
                        id SERIAL PRIMARY KEY,
                        user_id INTEGER,
                        email TEXT NOT NULL,
                        category TEXT NOT NULL,
                        message TEXT NOT NULL,
                        created_at TIMESTAMPTZ DEFAULT NOW()
                    )
                    """
                )
            conn.commit()
    else:
        with _get_sqlite_conn() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    email TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL,
                    is_pro INTEGER NOT NULL DEFAULT 0,
                    stripe_customer_id TEXT,
                    stripe_subscription_id TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS episodes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    newsletter_drafts_json TEXT NOT NULL,
                    youtube_chapters_json TEXT NOT NULL,
                    social_quotes_json TEXT NOT NULL,
                    video_clips_json TEXT NOT NULL,
                    segments_json TEXT NOT NULL DEFAULT '[]',
                    source_video_path TEXT,
                    is_truncated_free INTEGER NOT NULL DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (user_id) REFERENCES users(id)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS feedback (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER,
                    email TEXT NOT NULL,
                    category TEXT NOT NULL,
                    message TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            cols = [row[1] for row in conn.execute("PRAGMA table_info(episodes)").fetchall()]
            if "segments_json" not in cols:
                conn.execute("ALTER TABLE episodes ADD COLUMN segments_json TEXT NOT NULL DEFAULT '[]'")
            conn.commit()


def _hash_password(password: str, salt: Optional[str] = None) -> str:
    salt_hex = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), 200_000)
    return f"{salt_hex}${dk.hex()}"


def _verify_password(password: str, stored_hash: str) -> bool:
    try:
        salt_hex, _ = stored_hash.split("$", 1)
        expected = _hash_password(password, salt=salt_hex)
        return hmac.compare_digest(expected, stored_hash)
    except Exception:
        return False


def create_session_token(user_id: int) -> str:
    return serializer.dumps({"user_id": user_id})


def decode_session_token(token: str) -> Optional[int]:
    if not token:
        return None
    try:
        data = serializer.loads(token, max_age=60 * 60 * 24 * 30)
        return int(data["user_id"])
    except (BadSignature, KeyError, ValueError):
        return None


def register_user(email: str, password: str) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
    clean_email = email.strip().lower()
    if not clean_email or "@" not in clean_email:
        return None, "Please enter a valid email address."
    if len(password) < 6:
        return None, "Password must be at least 6 characters."

    pw_hash = _hash_password(password)
    try:
        if USE_POSTGRES:
            with _get_pg_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO users (email, password_hash, is_pro) VALUES (%s, %s, FALSE) RETURNING id",
                        (clean_email, pw_hash),
                    )
                    user_id = cur.fetchone()["id"]
                conn.commit()
        else:
            with _get_sqlite_conn() as conn:
                cur = conn.execute(
                    "INSERT INTO users (email, password_hash, is_pro) VALUES (?, ?, 0)",
                    (clean_email, pw_hash),
                )
                conn.commit()
                user_id = cur.lastrowid
    except Exception as e:
        if "unique" in str(e).lower() or "integrity" in str(e).lower():
            return None, "An account with that email already exists. Log in instead."
        raise

    sync_user_stripe_status(user_id, clean_email)
    return get_user_by_id(user_id), None


def authenticate_user(email: str, password: str) -> Optional[Dict[str, Any]]:
    clean_email = email.strip().lower()
    if USE_POSTGRES:
        with _get_pg_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM users WHERE email = %s", (clean_email,))
                row = cur.fetchone()
    else:
        with _get_sqlite_conn() as conn:
            row = conn.execute("SELECT * FROM users WHERE email = ?", (clean_email,)).fetchone()

    if not row or not _verify_password(password, row["password_hash"]):
        return None
    sync_user_stripe_status(row["id"], clean_email)
    return get_user_by_id(row["id"])


def get_user_by_id(user_id: int) -> Optional[Dict[str, Any]]:
    if USE_POSTGRES:
        with _get_pg_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, email, is_pro, stripe_customer_id, stripe_subscription_id FROM users WHERE id = %s",
                    (user_id,),
                )
                row = cur.fetchone()
    else:
        with _get_sqlite_conn() as conn:
            row = conn.execute(
                "SELECT id, email, is_pro, stripe_customer_id, stripe_subscription_id FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()

    if not row:
        return None
    return {
        "id": row["id"],
        "email": row["email"],
        "is_pro": bool(row["is_pro"]),
        "stripe_customer_id": row["stripe_customer_id"],
        "stripe_subscription_id": row["stripe_subscription_id"],
    }


def set_user_pro(
    user_id: int,
    is_pro: bool = True,
    customer_id: Optional[str] = None,
    subscription_id: Optional[str] = None,
) -> None:
    if USE_POSTGRES:
        with _get_pg_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE users
                    SET is_pro = %s,
                        stripe_customer_id = COALESCE(%s, stripe_customer_id),
                        stripe_subscription_id = COALESCE(%s, stripe_subscription_id)
                    WHERE id = %s
                    """,
                    (bool(is_pro), customer_id, subscription_id, user_id),
                )
            conn.commit()
    else:
        with _get_sqlite_conn() as conn:
            conn.execute(
                """
                UPDATE users
                SET is_pro = ?,
                    stripe_customer_id = COALESCE(?, stripe_customer_id),
                    stripe_subscription_id = COALESCE(?, stripe_subscription_id)
                WHERE id = ?
                """,
                (1 if is_pro else 0, customer_id, subscription_id, user_id),
            )
            conn.commit()


def sync_user_stripe_status(user_id: int, email: str) -> bool:
    api_key = os.getenv("STRIPE_SECRET_KEY", "").strip()
    if not api_key:
        return False
    stripe.api_key = api_key
    try:
        customers = stripe.Customer.list(email=email.strip().lower(), limit=5)
        for cust in customers.data:
            subs = stripe.Subscription.list(customer=cust.id, status="all", limit=5)
            for sub in subs.data:
                if sub.status in {"active", "trialing"}:
                    set_user_pro(user_id, True, cust.id, sub.id)
                    return True
    except Exception:
        pass
    return False


def verify_checkout_and_upgrade(
    session_id: str, fallback_user_id: Optional[int] = None
) -> Optional[Dict[str, Any]]:
    api_key = os.getenv("STRIPE_SECRET_KEY", "").strip()
    if not api_key or not session_id:
        return None
    stripe.api_key = api_key
    try:
        session = stripe.checkout.Session.retrieve(session_id)
        pay_status = getattr(session, "payment_status", None)
        sess_status = getattr(session, "status", None)
        ref_id = getattr(session, "client_reference_id", None)
        cust_id = getattr(session, "customer", None)
        sub_id = getattr(session, "subscription", None)

        details = getattr(session, "customer_details", None)
        checkout_email = ""
        if details:
            checkout_email = (
                getattr(details, "email", None)
                or (details.get("email") if isinstance(details, dict) else "")
                or ""
            ).strip().lower()
        if not checkout_email:
            checkout_email = (getattr(session, "customer_email", None) or "").strip().lower()

        if pay_status not in {"paid", "no_payment_required"} and sess_status != "complete":
            return None

        target_user_id = int(ref_id) if ref_id and str(ref_id).isdigit() else fallback_user_id

        if not target_user_id and checkout_email:
            if USE_POSTGRES:
                with _get_pg_conn() as conn:
                    with conn.cursor() as cur:
                        cur.execute("SELECT id FROM users WHERE email = %s", (checkout_email,))
                        row = cur.fetchone()
                        if row:
                            target_user_id = row["id"]
                        else:
                            temp_pw = _hash_password(secrets.token_hex(12))
                            cur.execute(
                                "INSERT INTO users (email, password_hash, is_pro) VALUES (%s, %s, TRUE) RETURNING id",
                                (checkout_email, temp_pw),
                            )
                            target_user_id = cur.fetchone()["id"]
                    conn.commit()
            else:
                with _get_sqlite_conn() as conn:
                    row = conn.execute("SELECT id FROM users WHERE email = ?", (checkout_email,)).fetchone()
                    if row:
                        target_user_id = row["id"]
                    else:
                        temp_pw = _hash_password(secrets.token_hex(12))
                        cur = conn.execute(
                            "INSERT INTO users (email, password_hash, is_pro) VALUES (?, ?, 1)",
                            (checkout_email, temp_pw),
                        )
                        conn.commit()
                        target_user_id = cur.lastrowid

        if target_user_id:
            set_user_pro(
                user_id=target_user_id,
                is_pro=True,
                customer_id=str(cust_id) if cust_id else None,
                subscription_id=str(sub_id) if sub_id else None,
            )
            return get_user_by_id(target_user_id)
    except Exception as e:
        print(f"[STRIPE VERIFY ERROR] {type(e).__name__}: {e}")
        return None
    return None


def save_episode_pack(
    user_id: int,
    title: str,
    newsletter_drafts: List[dict],
    youtube_chapters: List[dict],
    social_quotes: List[str],
    video_clips: List[dict],
    segments: Optional[List[dict]] = None,
    source_video_path: Optional[str] = None,
    is_truncated_free: bool = False,
) -> int:
    if USE_POSTGRES:
        with _get_pg_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO episodes (
                        user_id, title, newsletter_drafts_json,
                        youtube_chapters_json, social_quotes_json, video_clips_json,
                        segments_json, source_video_path, is_truncated_free
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        user_id,
                        title[:120],
                        json.dumps(newsletter_drafts),
                        json.dumps(youtube_chapters),
                        json.dumps(social_quotes),
                        json.dumps(video_clips),
                        json.dumps(segments or []),
                        source_video_path,
                        bool(is_truncated_free),
                    ),
                )
                ep_id = cur.fetchone()["id"]
            conn.commit()
            return ep_id
    else:
        with _get_sqlite_conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO episodes (
                    user_id, title, newsletter_drafts_json,
                    youtube_chapters_json, social_quotes_json, video_clips_json,
                    segments_json, source_video_path, is_truncated_free
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    title[:120],
                    json.dumps(newsletter_drafts),
                    json.dumps(youtube_chapters),
                    json.dumps(social_quotes),
                    json.dumps(video_clips),
                    json.dumps(segments or []),
                    source_video_path,
                    1 if is_truncated_free else 0,
                ),
            )
            conn.commit()
            return cur.lastrowid


def get_user_episodes(user_id: int, limit: int = 20) -> List[Dict[str, Any]]:
    if USE_POSTGRES:
        with _get_pg_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, title, TO_CHAR(created_at, 'YYYY-MM-DD HH24:MI') AS created_at, source_video_path
                    FROM episodes
                    WHERE user_id = %s
                    ORDER BY id DESC
                    LIMIT %s
                    """,
                    (user_id, limit),
                )
                rows = cur.fetchall()
        return [dict(r) for r in rows]
    else:
        with _get_sqlite_conn() as conn:
            rows = conn.execute(
                """
                SELECT id, title, created_at, source_video_path
                FROM episodes
                WHERE user_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (user_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]


def get_episode_by_id(episode_id: int, user_id: int) -> Optional[Dict[str, Any]]:
    if USE_POSTGRES:
        with _get_pg_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM episodes WHERE id = %s AND user_id = %s",
                    (episode_id, user_id),
                )
                row = cur.fetchone()
    else:
        with _get_sqlite_conn() as conn:
            row = conn.execute(
                "SELECT * FROM episodes WHERE id = ? AND user_id = ?",
                (episode_id, user_id),
            ).fetchone()

    if not row:
        return None
    return {
        "id": row["id"],
        "title": row["title"],
        "newsletter_drafts": json.loads(row["newsletter_drafts_json"]),
        "youtube_chapters": json.loads(row["youtube_chapters_json"]),
        "social_quotes": json.loads(row["social_quotes_json"]),
        "video_clips": json.loads(row["video_clips_json"]),
        "segments": json.loads(row["segments_json"] or "[]"),
        "source_video_path": row["source_video_path"],
        "is_truncated_free": bool(row["is_truncated_free"]),
        "created_at": str(row["created_at"]),
    }


def append_custom_clip_to_episode(episode_id: int, user_id: int, new_clip: dict) -> bool:
    ep = get_episode_by_id(episode_id, user_id)
    if not ep:
        return False
    clips = ep["video_clips"]
    clips.insert(0, new_clip)
    if USE_POSTGRES:
        with _get_pg_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE episodes SET video_clips_json = %s WHERE id = %s AND user_id = %s",
                    (json.dumps(clips), episode_id, user_id),
                )
            conn.commit()
    else:
        with _get_sqlite_conn() as conn:
            conn.execute(
                "UPDATE episodes SET video_clips_json = ? WHERE id = ? AND user_id = ?",
                (json.dumps(clips), episode_id, user_id),
            )
            conn.commit()
    return True


def save_feedback(
    email: str,
    category: str,
    message: str,
    user_id: Optional[int] = None,
) -> int:
    if USE_POSTGRES:
        with _get_pg_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO feedback (user_id, email, category, message) VALUES (%s, %s, %s, %s) RETURNING id",
                    (user_id, email.strip().lower(), category.strip(), message.strip()),
                )
                fb_id = cur.fetchone()["id"]
            conn.commit()
            return fb_id
    else:
        with _get_sqlite_conn() as conn:
            cur = conn.execute(
                "INSERT INTO feedback (user_id, email, category, message) VALUES (?, ?, ?, ?)",
                (user_id, email.strip().lower(), category.strip(), message.strip()),
            )
            conn.commit()
            return cur.lastrowid