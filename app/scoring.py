from __future__ import annotations

import sqlite3
from typing import Any

DEFAULT_UNRATED_RATING = 800


def compute_solve_points(
    problem_rating: int | None,
    user_week_start_rating: int,
) -> int:
    """Score a first accepted solve against the user's start-of-week rating."""
    if problem_rating is None:
        return 1
    if problem_rating < user_week_start_rating - 100:
        return 1
    if problem_rating <= user_week_start_rating + 100:
        return 2
    return 3


def rating_at_timestamp(rating_changes: list[dict[str, Any]], target_ts: int) -> int:
    """Return user's rating at target_ts from CF user.rating history, or 800 if unrated."""
    ordered = sorted(rating_changes, key=lambda c: int(c.get("ratingUpdateTimeSeconds", 0)))
    rating = DEFAULT_UNRATED_RATING
    for change in ordered:
        update_ts = int(change.get("ratingUpdateTimeSeconds", 0))
        if update_ts <= target_ts:
            rating = int(change["newRating"])
        else:
            break
    return rating


def problem_key_from_cf(problem: dict[str, Any]) -> tuple[str, int, str]:
    """Return (problem_key, contest_id, problem_index) from a CF Problem object."""
    index = str(problem["index"])
    contest_id = problem.get("contestId")
    if contest_id is not None:
        cid = int(contest_id)
        return f"{cid}-{index}", cid, index
    pset = str(problem.get("problemsetName") or "misc")
    return f"{pset}-{index}", 0, index


def is_team_submission(submission: dict[str, Any]) -> bool:
    """Return True if a CF Submission belongs to a team rather than a single user."""
    author = submission.get("author") or {}
    if author.get("teamId") is not None or author.get("teamName") is not None:
        return True
    members = author.get("members") or []
    return len(members) != 1


def get_lab_scores(conn: sqlite3.Connection, week_start: str) -> dict[str, dict[str, Any]]:
    """Compute weekly score (total points / member count) for Labs A and B."""
    results: dict[str, dict[str, Any]] = {}
    for lab in ("A", "B"):
        member_row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM users WHERE lab = ? AND is_verified = 1",
            (lab,),
        ).fetchone()
        member_count = int(member_row["cnt"]) if member_row else 0

        solve_row = conn.execute(
            """
            SELECT COALESCE(SUM(s.points), 0) AS pts
            FROM solves s
            JOIN users u ON u.id = s.user_id
            WHERE u.lab = ? AND u.is_verified = 1 AND s.week_start = ?
            """,
            (lab, week_start),
        ).fetchone()
        solve_points = int(solve_row["pts"]) if solve_row else 0

        help_row = conn.execute(
            """
            SELECT COALESCE(SUM(hr.points), 0) AS pts
            FROM help_rewards hr
            JOIN users u ON u.id = hr.helper_id
            WHERE u.lab = ? AND u.is_verified = 1 AND hr.week_start = ?
            """,
            (lab, week_start),
        ).fetchone()
        help_points = int(help_row["pts"]) if help_row else 0

        total_points = solve_points + help_points
        score = round(total_points / member_count, 2) if member_count > 0 else 0.0
        results[lab] = {
            "lab": lab,
            "members": member_count,
            "solve_points": solve_points,
            "help_points": help_points,
            "total_points": total_points,
            "score": score,
        }
    return results
