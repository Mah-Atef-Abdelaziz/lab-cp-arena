from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from app.cf_client import CodeforcesClient
from app.db import db_session, get_connection, init_db
from app.scoring import compute_solve_points, get_lab_scores, is_team_submission, rating_at_timestamp
from app.sync_worker import sync_single_user
from app.time_utils import get_week_start_info

CAIRO = ZoneInfo("Africa/Cairo")


def _make_sub(
    sub_id: int,
    contest_id: int,
    index: str,
    verdict: str,
    creation_ts: int,
    rating: int | None = 1200,
    members: list[str] | None = None,
    team_id: int | None = None,
    name: str | None = None,
) -> dict:
    author_members = [{"handle": h} for h in (members or ["alice"])]
    author: dict = {
        "contestId": contest_id,
        "members": author_members,
        "participantType": "PRACTICE",
    }
    if team_id is not None:
        author["teamId"] = team_id
        author["teamName"] = "Team X"
    problem: dict = {
        "contestId": contest_id,
        "index": index,
        "name": name or f"Problem {contest_id}{index}",
        "tags": ["implementation"],
    }
    if rating is not None:
        problem["rating"] = rating
    return {
        "id": sub_id,
        "contestId": contest_id,
        "creationTimeSeconds": creation_ts,
        "problem": problem,
        "author": author,
        "verdict": verdict,
    }


def _create_user(
    db_path: str,
    name: str,
    lab: str,
    handle: str,
    is_verified: int = 1,
) -> int:
    with db_session(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO users (name, lab, cf_handle, password_hash, is_verified, created_at)
            VALUES (?, ?, ?, 'hash', ?, '2026-01-01T00:00:00+00:00')
            """,
            (name, lab, handle, is_verified),
        )
        return int(cur.lastrowid)


def test_compute_solve_points_boundaries() -> None:
    # Unrated user = 800
    assert compute_solve_points(600, 800) == 1
    assert compute_solve_points(699, 800) == 1
    assert compute_solve_points(700, 800) == 2
    assert compute_solve_points(800, 800) == 2
    assert compute_solve_points(900, 800) == 2
    assert compute_solve_points(901, 800) == 3
    assert compute_solve_points(1200, 800) == 3
    assert compute_solve_points(None, 800) == 1

    # Rated user = 1500
    assert compute_solve_points(1300, 1500) == 1
    assert compute_solve_points(1400, 1500) == 2
    assert compute_solve_points(1500, 1500) == 2
    assert compute_solve_points(1600, 1500) == 2
    assert compute_solve_points(1700, 1500) == 3
    assert compute_solve_points(None, 1500) == 1


def test_week_start_saturday_cairo_winter_and_summer() -> None:
    # Winter (UTC+2): Friday 2026-12-11 23:59:59 Cairo -> week started Saturday 2026-12-05
    fri_late = int(datetime(2026, 12, 11, 23, 59, 59, tzinfo=CAIRO).timestamp())
    w_str, w_ts = get_week_start_info(fri_late)
    assert w_str == "2026-12-05"
    assert w_ts == int(datetime(2026, 12, 5, 0, 0, 0, tzinfo=CAIRO).timestamp())

    # Saturday 2026-12-12 00:00:00 Cairo -> new week 2026-12-12
    sat_midnight = int(datetime(2026, 12, 12, 0, 0, 0, tzinfo=CAIRO).timestamp())
    w_str2, _ = get_week_start_info(sat_midnight)
    assert w_str2 == "2026-12-12"

    # Summer DST in Egypt (UTC+3): Friday 2026-07-10 23:59:59 Cairo -> week 2026-07-04
    jul_fri = int(datetime(2026, 7, 10, 23, 59, 59, tzinfo=CAIRO).timestamp())
    w_jul, w_jul_ts = get_week_start_info(jul_fri)
    assert w_jul == "2026-07-04"
    # Verify 00:00 Cairo in July is 21:00 UTC previous day (UTC+3)
    assert datetime.fromtimestamp(w_jul_ts, tz=timezone.utc).isoformat() == "2026-07-03T21:00:00+00:00"


def test_rating_at_timestamp_uses_latest_before_week_start() -> None:
    week_start_ts = int(datetime(2026, 12, 5, 0, 0, 0, tzinfo=CAIRO).timestamp())
    changes = [
        {"ratingUpdateTimeSeconds": week_start_ts - 86400 * 10, "newRating": 1100},
        {"ratingUpdateTimeSeconds": week_start_ts - 3600, "newRating": 1350},
        # Mid-week rating jump must NOT affect this week's scoring
        {"ratingUpdateTimeSeconds": week_start_ts + 7200, "newRating": 1600},
    ]
    assert rating_at_timestamp(changes, week_start_ts) == 1350
    assert rating_at_timestamp([], week_start_ts) == 800


def test_team_submission_detection() -> None:
    solo = _make_sub(1, 100, "A", "OK", 1000, members=["alice"])
    multi_member = _make_sub(2, 100, "B", "OK", 1000, members=["alice", "bob"])
    team_id_sub = _make_sub(3, 100, "C", "OK", 1000, members=["alice"], team_id=99)

    assert not is_team_submission(solo)
    assert is_team_submission(multi_member)
    assert is_team_submission(team_id_sub)


def test_sync_first_history_and_incremental_scoring(tmp_path: Path, monkeypatch) -> None:
    db_path = str(tmp_path / "test.db")
    init_db(db_path)
    uid = _create_user(db_path, "Alice", "A", "alice")

    # Avoid real 2s sleeps during mocked tests while keeping rate limit logic intact
    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)

    week_start_ts = int(datetime(2026, 12, 5, 0, 0, 0, tzinfo=CAIRO).timestamp())
    old_ts = week_start_ts - 86400 * 3
    this_week_ts = week_start_ts + 3600

    # First sync has 1005 historical submissions (tests pagination > 1000) + a team solve + WA
    history_subs = [
        _make_sub(1000 + i, 500 + i, "A", "OK", old_ts + i, rating=1200)
        for i in range(1005, 0, -1)
    ]
    # Add a historical team submission for a problem Alice did NOT solve solo
    history_subs.append(
        _make_sub(200, 9999, "A", "OK", old_ts, rating=1200, members=["alice", "bob"])
    )
    # Reverse chronological like CF API
    history_subs.sort(key=lambda s: s["id"], reverse=True)

    phase = {"step": 1}
    rating_calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/user.status"):
            from_idx = int(request.url.params["from"])
            count = int(request.url.params["count"])
            source = history_subs if phase["step"] == 1 else phase["subs"]
            page = source[from_idx - 1 : from_idx - 1 + count]
            return httpx.Response(200, json={"status": "OK", "result": page})
        if path.endswith("/user.rating"):
            rating_calls["count"] += 1
            return httpx.Response(
                200,
                json={
                    "status": "OK",
                    "result": [
                        {"ratingUpdateTimeSeconds": week_start_ts - 1000, "newRating": 1400},
                        {"ratingUpdateTimeSeconds": week_start_ts + 1800, "newRating": 1800},
                    ],
                },
            )
        return httpx.Response(404, json={"status": "FAILED", "comment": "unknown"})

    async def run() -> None:
        client = CodeforcesClient(
            base_url="https://codeforces.com/api",
            min_interval_seconds=2.0,
            transport=httpx.MockTransport(handler),
        )
        try:
            # 1) First sync: loads full history (1005 solo solves) at 0 points, ignores team solve 9999-A
            baseline_added = await sync_single_user(db_path, client, uid)
            assert baseline_added == 1005

            conn = get_connection(db_path)
            try:
                user_row = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
                assert user_row["initial_sync_done"] == 1
                assert user_row["last_submission_id"] == 2005
                total_pts = conn.execute(
                    "SELECT COALESCE(SUM(points), 0) FROM solves WHERE user_id = ?", (uid,)
                ).fetchone()[0]
                assert total_pts == 0
                team_prob = conn.execute(
                    "SELECT 1 FROM solves WHERE user_id = ? AND problem_key = '9999-A'", (uid,)
                ).fetchone()
                assert team_prob is None
            finally:
                conn.close()

            # 2) Incremental sync:
            # - sub 2010: re-solve of 501-A (already in baseline) -> must NOT score
            # - sub 2011: WA on 2000-A -> must NOT score
            # - sub 2012: OK on 2000-A (rating 1200 vs user 1400 -> >100 below -> 1 pt)
            # - sub 2013: OK on 2000-A again -> duplicate, must NOT score
            # - sub 2014: OK on 2000-B (rating 1450 vs user 1400 -> within 100 -> 2 pts)
            # - sub 2015: OK on 2000-C (rating 1600 vs user 1400 -> >100 above -> 3 pts)
            # - sub 2016: OK on 2000-D (unrated -> 1 pt)
            # - sub 2017: team OK on 2000-E -> ignored
            # - sub 2018: TESTING on 2000-F -> cursor stays at 2017
            phase["step"] = 2
            phase["subs"] = [
                _make_sub(2018, 2000, "F", "TESTING", this_week_ts + 80, rating=1500),
                _make_sub(2017, 2000, "E", "OK", this_week_ts + 70, rating=1500, team_id=55),
                _make_sub(2016, 2000, "D", "OK", this_week_ts + 60, rating=None),
                _make_sub(2015, 2000, "C", "OK", this_week_ts + 50, rating=1600),
                _make_sub(2014, 2000, "B", "OK", this_week_ts + 40, rating=1450),
                _make_sub(2013, 2000, "A", "OK", this_week_ts + 30, rating=1200),
                _make_sub(2012, 2000, "A", "OK", this_week_ts + 20, rating=1200),
                _make_sub(2011, 2000, "A", "WRONG_ANSWER", this_week_ts + 10, rating=1200),
                _make_sub(2010, 501, "A", "OK", this_week_ts + 5, rating=1200),
                *history_subs[:5],
            ]

            new_solves = await sync_single_user(db_path, client, uid)
            assert new_solves == 4
            assert rating_calls["count"] == 1

            conn = get_connection(db_path)
            try:
                user_row = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
                # Held below TESTING sub 2018
                assert user_row["last_submission_id"] == 2017
                rows = conn.execute(
                    "SELECT problem_key, points FROM solves WHERE user_id = ? AND is_baseline = 0 ORDER BY id",
                    (uid,),
                ).fetchall()
                assert [(r["problem_key"], r["points"]) for r in rows] == [
                    ("2000-A", 1),
                    ("2000-B", 2),
                    ("2000-C", 3),
                    ("2000-D", 1),
                ]
            finally:
                conn.close()

            # 3) Next sync: sub 2018 finishes as OK -> gets scored; user.rating NOT called again (cached)
            phase["subs"][0] = _make_sub(2018, 2000, "F", "OK", this_week_ts + 80, rating=1500)
            new_solves_2 = await sync_single_user(db_path, client, uid)
            assert new_solves_2 == 1
            assert rating_calls["count"] == 1

            conn = get_connection(db_path)
            try:
                user_row = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
                assert user_row["last_submission_id"] == 2018
                f_row = conn.execute(
                    "SELECT points FROM solves WHERE user_id = ? AND problem_key = '2000-F'",
                    (uid,),
                ).fetchone()
                assert f_row["points"] == 2
            finally:
                conn.close()
        finally:
            await client.aclose()

    asyncio.run(run())


def test_rate_limiter_enforces_at_least_two_seconds(monkeypatch) -> None:
    recorded_sleeps: list[float] = []
    fake_clock = {"t": 100.0}

    async def fake_sleep(secs: float) -> None:
        recorded_sleeps.append(secs)
        fake_clock["t"] += secs

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setattr("app.cf_client.time.monotonic", lambda: fake_clock["t"])

    def handler(_request: httpx.Request) -> httpx.Response:
        fake_clock["t"] += 0.1
        return httpx.Response(200, json={"status": "OK", "result": []})

    async def run() -> None:
        # Even if caller passes 0.5, client clamps to >= 2.0s per apiHelp
        client = CodeforcesClient(
            min_interval_seconds=0.5,
            transport=httpx.MockTransport(handler),
        )
        assert client.min_interval_seconds >= 2.0
        try:
            await client.get_user_status("alice")
            await client.get_user_status("bob")
            await client.get_user_status("charlie")
        finally:
            await client.aclose()

    asyncio.run(run())
    assert len(recorded_sleeps) == 2
    assert all(s >= 1.99 for s in recorded_sleeps)


def test_lab_scores_include_solves_and_help_rewards(tmp_path: Path) -> None:
    db_path = str(tmp_path / "lab.db")
    init_db(db_path)

    a1 = _create_user(db_path, "A1", "A", "a1", is_verified=1)
    a2 = _create_user(db_path, "A2", "A", "a2", is_verified=1)
    _create_user(db_path, "A_unverified", "A", "a_unv", is_verified=0)
    b1 = _create_user(db_path, "B1", "B", "b1", is_verified=1)

    with db_session(db_path) as conn:
        conn.execute(
            "INSERT INTO problems (problem_key, contest_id, problem_index, name, rating, tags, updated_at) "
            "VALUES ('1-A', 1, 'A', 'Watermelon', 800, '[]', '2026-12-11T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO solves (user_id, problem_key, cf_submission_id, solved_at, week_start, points, is_baseline) "
            "VALUES (?, '1-A', 10, '2026-12-06T12:00:00Z', '2026-12-05', 3, 0)",
            (a1,),
        )
        conn.execute(
            "INSERT INTO solves (user_id, problem_key, cf_submission_id, solved_at, week_start, points, is_baseline) "
            "VALUES (?, '1-A', 11, '2026-12-06T13:00:00Z', '2026-12-05', 2, 0)",
            (b1,),
        )
        # Help reward for a2 helping b1
        conn.execute(
            "INSERT INTO help_requests (asker_id, problem_key, problem_url, status, created_at) "
            "VALUES (?, '1-A', 'https://codeforces.com/problemset/problem/1/A', 'resolved', '2026-12-06T10:00:00Z')",
            (b1,),
        )
        req_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO help_offers (request_id, helper_id, status, created_at) "
            "VALUES (?, ?, 'confirmed', '2026-12-06T11:00:00Z')",
            (req_id, a2),
        )
        offer_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO help_rewards (helper_id, asker_id, problem_key, offer_id, points, week_start, awarded_at) "
            "VALUES (?, ?, '1-A', ?, 2, '2026-12-05', '2026-12-06T11:30:00Z')",
            (a2, b1, offer_id),
        )

    conn = get_connection(db_path)
    try:
        scores = get_lab_scores(conn, "2026-12-05")
        # Lab A: 2 verified members (unverified excluded), 3 solve + 2 help = 5 pts -> 2.5
        assert scores["A"]["members"] == 2
        assert scores["A"]["total_points"] == 5
        assert scores["A"]["score"] == 2.5
        # Lab B: 1 verified member, 2 solve + 0 help = 2 pts -> 2.0
        assert scores["B"]["members"] == 1
        assert scores["B"]["total_points"] == 2
        assert scores["B"]["score"] == 2.0
    finally:
        conn.close()
