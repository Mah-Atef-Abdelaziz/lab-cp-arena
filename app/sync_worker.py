from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from typing import Any

from app.cf_client import CodeforcesAPIError, CodeforcesClient
from app.db import db_session, get_connection
from app.scoring import (
    compute_solve_points,
    is_team_submission,
    problem_key_from_cf,
    rating_at_timestamp,
)
from app.time_utils import get_week_start_info, ts_to_utc_iso, utc_now_iso

logger = logging.getLogger(__name__)


def _upsert_problem(conn: sqlite3.Connection, problem: dict[str, Any], now_iso: str) -> str:
    problem_key, contest_id, problem_index = problem_key_from_cf(problem)
    name = str(problem.get("name") or problem_key)
    raw_rating = problem.get("rating")
    rating = int(raw_rating) if raw_rating is not None else None
    tags_json = json.dumps(problem.get("tags") or [])
    conn.execute(
        """
        INSERT INTO problems (problem_key, contest_id, problem_index, name, rating, tags, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(problem_key) DO UPDATE SET
            name = excluded.name,
            rating = COALESCE(excluded.rating, problems.rating),
            tags = excluded.tags,
            updated_at = excluded.updated_at
        """,
        (problem_key, contest_id, problem_index, name, rating, tags_json, now_iso),
    )
    return problem_key


def _split_finalized_submissions(
    submissions: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int | None]:
    """Return finalized submissions (strictly older than any TESTING submission) and max finalized id."""
    testing_ids = [
        int(sub["id"])
        for sub in submissions
        if sub.get("verdict") in (None, "TESTING")
    ]
    if testing_ids:
        cutoff = min(testing_ids)
        finalized = [sub for sub in submissions if int(sub["id"]) < cutoff]
    else:
        finalized = list(submissions)
    max_id = max((int(sub["id"]) for sub in finalized), default=None)
    return finalized, max_id


async def _fetch_full_history(cf_client: CodeforcesClient, handle: str) -> list[dict[str, Any]]:
    page_size = 1000
    from_index = 1
    all_subs: list[dict[str, Any]] = []
    while True:
        batch = await cf_client.get_user_status(handle, from_index=from_index, count=page_size)
        if not batch:
            break
        all_subs.extend(batch)
        if len(batch) < page_size:
            break
        from_index += len(batch)
    return all_subs


async def _fetch_incremental_submissions(
    cf_client: CodeforcesClient,
    handle: str,
    last_submission_id: int | None,
) -> list[dict[str, Any]]:
    page_size = 100
    from_index = 1
    newer: list[dict[str, Any]] = []
    while True:
        batch = await cf_client.get_user_status(handle, from_index=from_index, count=page_size)
        if not batch:
            break
        reached_cursor = False
        for sub in batch:
            sub_id = int(sub["id"])
            if last_submission_id is not None and sub_id <= last_submission_id:
                reached_cursor = True
                break
            newer.append(sub)
        if reached_cursor or len(batch) < page_size:
            break
        from_index += len(batch)
    return newer


async def sync_single_user(
    db_path: str,
    cf_client: CodeforcesClient,
    user_id: int,
) -> int:
    """Sync one verified user's submissions. Returns count of newly recorded solves."""
    conn = get_connection(db_path)
    try:
        user = conn.execute(
            """
            SELECT id, cf_handle, is_verified, initial_sync_done, last_submission_id
            FROM users
            WHERE id = ?
            """,
            (user_id,),
        ).fetchone()
    finally:
        conn.close()

    if not user or not user["is_verified"]:
        return 0

    handle = str(user["cf_handle"])
    initial_sync_done = bool(user["initial_sync_done"])
    last_submission_id = (
        int(user["last_submission_id"]) if user["last_submission_id"] is not None else None
    )

    if not initial_sync_done:
        raw_subs = await _fetch_full_history(cf_client, handle)
        finalized, max_final_id = _split_finalized_submissions(raw_subs)
        finalized.sort(key=lambda s: int(s["id"]))

        now_iso = utc_now_iso()
        inserted = 0
        with db_session(db_path) as tx:
            for sub in finalized:
                if sub.get("verdict") != "OK" or is_team_submission(sub):
                    continue
                problem = sub.get("problem") or {}
                problem_key = _upsert_problem(tx, problem, now_iso)
                created_ts = int(sub["creationTimeSeconds"])
                week_start, _ = get_week_start_info(created_ts)
                cur = tx.execute(
                    """
                    INSERT INTO solves (
                        user_id, problem_key, cf_submission_id, solved_at, week_start, points, is_baseline
                    ) VALUES (?, ?, ?, ?, ?, 0, 1)
                    ON CONFLICT DO NOTHING
                    """,
                    (
                        user_id,
                        problem_key,
                        int(sub["id"]),
                        ts_to_utc_iso(created_ts),
                        week_start,
                    ),
                )
                inserted += cur.rowcount

            tx.execute(
                """
                UPDATE users
                SET initial_sync_done = 1,
                    last_submission_id = COALESCE(?, last_submission_id),
                    last_synced_at = ?
                WHERE id = ?
                """,
                (max_final_id, now_iso, user_id),
            )
        return inserted

    # Incremental sync
    raw_subs = await _fetch_incremental_submissions(cf_client, handle, last_submission_id)
    finalized, max_final_id = _split_finalized_submissions(raw_subs)
    finalized.sort(key=lambda s: int(s["id"]))

    accepted_subs = [
        sub
        for sub in finalized
        if sub.get("verdict") == "OK" and not is_team_submission(sub)
    ]

    # Determine which week_start ratings need lookup
    needed_weeks: dict[str, int] = {}
    for sub in accepted_subs:
        w_str, w_ts = get_week_start_info(int(sub["creationTimeSeconds"]))
        needed_weeks[w_str] = w_ts

    cached_ratings: dict[str, int] = {}
    if needed_weeks:
        conn = get_connection(db_path)
        try:
            rows = conn.execute(
                "SELECT week_start, rating FROM weekly_user_ratings WHERE user_id = ?",
                (user_id,),
            ).fetchall()
            cached_ratings = {str(r["week_start"]): int(r["rating"]) for r in rows}
        finally:
            conn.close()

    missing_weeks = {w: ts for w, ts in needed_weeks.items() if w not in cached_ratings}
    newly_resolved_ratings: dict[str, int] = {}
    if missing_weeks:
        rating_history = await cf_client.get_user_rating(handle)
        for w_str, w_ts in missing_weeks.items():
            resolved = rating_at_timestamp(rating_history, w_ts)
            cached_ratings[w_str] = resolved
            newly_resolved_ratings[w_str] = resolved

    now_iso = utc_now_iso()
    inserted = 0
    with db_session(db_path) as tx:
        for w_str, rating in newly_resolved_ratings.items():
            tx.execute(
                """
                INSERT INTO weekly_user_ratings (user_id, week_start, rating)
                VALUES (?, ?, ?)
                ON CONFLICT DO NOTHING
                """,
                (user_id, w_str, rating),
            )

        for sub in accepted_subs:
            problem = sub.get("problem") or {}
            problem_key = _upsert_problem(tx, problem, now_iso)
            created_ts = int(sub["creationTimeSeconds"])
            week_start, _ = get_week_start_info(created_ts)
            user_rating = cached_ratings[week_start]
            raw_prob_rating = problem.get("rating")
            prob_rating = int(raw_prob_rating) if raw_prob_rating is not None else None
            points = compute_solve_points(prob_rating, user_rating)

            cur = tx.execute(
                """
                INSERT INTO solves (
                    user_id, problem_key, cf_submission_id, solved_at, week_start, points, is_baseline
                ) VALUES (?, ?, ?, ?, ?, ?, 0)
                ON CONFLICT DO NOTHING
                """,
                (
                    user_id,
                    problem_key,
                    int(sub["id"]),
                    ts_to_utc_iso(created_ts),
                    week_start,
                    points,
                ),
            )
            inserted += cur.rowcount

        next_cursor = max_final_id if max_final_id is not None else last_submission_id
        tx.execute(
            """
            UPDATE users
            SET last_submission_id = ?,
                last_synced_at = ?
            WHERE id = ?
            """,
            (next_cursor, now_iso, user_id),
        )
    return inserted


async def sync_all_verified_users(db_path: str, cf_client: CodeforcesClient) -> dict[int, int]:
    """Sync all verified users sequentially through the rate-limited CF client."""
    conn = get_connection(db_path)
    try:
        rows = conn.execute(
            "SELECT id FROM users WHERE is_verified = 1 ORDER BY id ASC"
        ).fetchall()
    finally:
        conn.close()

    summary: dict[int, int] = {}
    for row in rows:
        uid = int(row["id"])
        try:
            summary[uid] = await sync_single_user(db_path, cf_client, uid)
        except CodeforcesAPIError as exc:
            logger.warning("CF sync failed for user %s: %s", uid, exc)
        except Exception:
            logger.exception("Unexpected error syncing user %s", uid)
    return summary


async def run_sync_loop(
    db_path: str,
    cf_client: CodeforcesClient,
    interval_seconds: float,
    stop_event: asyncio.Event,
) -> None:
    """Background worker loop that syncs all verified users periodically."""
    while not stop_event.is_set():
        await sync_all_verified_users(db_path, cf_client)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
        except asyncio.TimeoutError:
            continue
