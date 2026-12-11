from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from app.cf_client import CodeforcesAPIError, CodeforcesClient
from app.config import Settings
from app.db import db_session, get_connection
from app.scoring import is_team_submission
from app.time_utils import utc_now, utc_now_iso

VERIFICATION_PROBLEMS: list[tuple[int, str, str]] = [
    (4, "A", "Watermelon"),
    (71, "A", "Way Too Long Words"),
    (231, "A", "Team"),
    (158, "A", "Next Round"),
    (282, "A", "Bit++"),
    (50, "A", "Domino piling"),
]

VERIFY_WINDOW_MINUTES = 10


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000)
    return f"pbkdf2_sha256${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        scheme, salt_hex, digest_hex = stored_hash.split("$", 2)
    except ValueError:
        return False
    if scheme != "pbkdf2_sha256":
        return False
    salt = bytes.fromhex(salt_hex)
    expected = bytes.fromhex(digest_hex)
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000)
    return hmac.compare_digest(actual, expected)


def choose_verification_problem() -> tuple[int, str]:
    contest_id, index, _name = secrets.choice(VERIFICATION_PROBLEMS)
    return contest_id, index


def verification_problem_url(contest_id: int, index: str) -> str:
    return f"https://codeforces.com/problemset/problem/{contest_id}/{index}"


def verification_problem_label(contest_id: int, index: str) -> str:
    for cid, idx, name in VERIFICATION_PROBLEMS:
        if cid == contest_id and idx == index:
            return f"{cid}{idx} — {name}"
    return f"{contest_id}{index}"


def is_admin_user(user: sqlite3.Row | dict[str, Any] | None, settings: Settings) -> bool:
    if not user or not user["is_verified"]:
        return False
    return str(user["cf_handle"]).strip().lower() == settings.admin_handle.strip().lower()


def create_session(db_path: str, user_id: int, ttl_days: int = 30) -> str:
    token = secrets.token_urlsafe(32)
    now = utc_now()
    expires = now + timedelta(days=ttl_days)
    with db_session(db_path) as conn:
        conn.execute(
            """
            INSERT INTO sessions (token, user_id, created_at, expires_at)
            VALUES (?, ?, ?, ?)
            """,
            (token, user_id, now.isoformat(), expires.isoformat()),
        )
    return token


def get_user_by_session(db_path: str, token: str | None) -> sqlite3.Row | None:
    if not token:
        return None
    now_iso = utc_now_iso()
    conn = get_connection(db_path)
    try:
        row = conn.execute(
            """
            SELECT u.*
            FROM sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.token = ? AND s.expires_at > ?
            """,
            (token, now_iso),
        ).fetchone()
        return row
    finally:
        conn.close()


def delete_session(db_path: str, token: str | None) -> None:
    if not token:
        return
    with db_session(db_path) as conn:
        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))


def issue_new_verification_challenge(db_path: str, user_id: int) -> tuple[int, str, str]:
    contest_id, index = choose_verification_problem()
    expires_at = (utc_now() + timedelta(minutes=VERIFY_WINDOW_MINUTES)).isoformat()
    with db_session(db_path) as conn:
        conn.execute(
            """
            UPDATE users
            SET verify_contest_id = ?,
                verify_problem_index = ?,
                verify_expires_at = ?
            WHERE id = ?
            """,
            (contest_id, index, expires_at, user_id),
        )
    return contest_id, index, expires_at


async def check_verification_submission(
    db_path: str,
    cf_client: CodeforcesClient,
    user_id: int,
) -> tuple[bool, str]:
    """Check CF user.status for a COMPILATION_ERROR to the assigned problem within 10 minutes."""
    conn = get_connection(db_path)
    try:
        user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    finally:
        conn.close()

    if not user:
        return False, "Account not found."
    if user["is_verified"]:
        return True, "Account is already verified."

    contest_id = user["verify_contest_id"]
    problem_index = user["verify_problem_index"]
    expires_at_str = user["verify_expires_at"]
    if contest_id is None or not problem_index or not expires_at_str:
        return False, "No active verification challenge. Generate a new one."

    expires_dt = datetime.fromisoformat(str(expires_at_str))
    if expires_dt.tzinfo is None:
        expires_dt = expires_dt.replace(tzinfo=timezone.utc)
    now_dt = utc_now()
    if now_dt > expires_dt:
        return False, "Verification window expired (10 minutes). Request a new problem below."

    elapsed_seconds = max(
        0.0,
        (now_dt - (expires_dt - timedelta(minutes=VERIFY_WINDOW_MINUTES))).total_seconds(),
    )

    try:
        submissions = await cf_client.get_user_status(str(user["cf_handle"]), from_index=1, count=20)
    except CodeforcesAPIError as exc:
        return False, f"Could not reach Codeforces API: {exc}"

    cf_now_ts = cf_client.server_now_ts()
    window_start_ts = int(cf_now_ts - elapsed_seconds) - 60
    window_end_ts = cf_now_ts + 60

    matched = False
    for sub in submissions:
        if is_team_submission(sub):
            continue
        if sub.get("verdict") != "COMPILATION_ERROR":
            continue
        problem = sub.get("problem") or {}
        if problem.get("contestId") != int(contest_id):
            continue
        if str(problem.get("index")) != str(problem_index):
            continue
        created_ts = int(sub.get("creationTimeSeconds", 0))
        if window_start_ts <= created_ts <= window_end_ts:
            matched = True
            break

    if not matched:
        return (
            False,
            f"No COMPILATION_ERROR found yet for problem {contest_id}{problem_index} "
            "within the 10-minute window. Submit and try again.",
        )

    with db_session(db_path) as conn:
        conn.execute(
            """
            UPDATE users
            SET is_verified = 1,
                verify_contest_id = NULL,
                verify_problem_index = NULL,
                verify_expires_at = NULL
            WHERE id = ?
            """,
            (user_id,),
        )
    return True, "Codeforces handle verified!"
