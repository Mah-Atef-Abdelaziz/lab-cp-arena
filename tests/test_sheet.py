from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from app.auth import hash_password
from app.cf_client import CodeforcesClient
from app.config import Settings
from app.db import db_session, init_db
from app.main import create_app
from app.time_utils import get_week_start_info


def _seed_user(db_path: str, name: str, lab: str, handle: str, password: str = "pass123") -> int:
    with db_session(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO users (name, lab, cf_handle, password_hash, is_verified, created_at)
            VALUES (?, ?, ?, ?, 1, '2026-01-01T00:00:00Z')
            """,
            (name, lab, handle, hash_password(password)),
        )
        return int(cur.lastrowid)


def test_weekly_sheet_admin_management_and_user_progress(tmp_path: Path, monkeypatch) -> None:
    db_path = str(tmp_path / "sheet.db")
    init_db(db_path)
    week_start, _ = get_week_start_info()

    async def no_sleep(_s: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)

    _seed_user(db_path, "Admin", "A", "coach_admin")
    member_id = _seed_user(db_path, "Member", "B", "student1")

    with db_session(db_path) as conn:
        conn.execute(
            "INSERT INTO weekly_user_ratings (user_id, week_start, rating) VALUES (?, ?, 1000)",
            (member_id, week_start),
        )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/problemset.problems"):
            return httpx.Response(
                200,
                json={
                    "status": "OK",
                    "result": {
                        "problems": [
                            {
                                "contestId": 4,
                                "index": "A",
                                "name": "Watermelon",
                                "rating": 800,
                                "tags": ["brute force", "math"],
                            },
                            {
                                "contestId": 1500,
                                "index": "B",
                                "name": "Two Chandeliers",
                                "rating": 2200,
                                "tags": ["math", "number theory"],
                            },
                        ],
                        "problemStatistics": [],
                    },
                },
            )
        return httpx.Response(404, json={"status": "FAILED", "comment": "unknown"})

    cf_client = CodeforcesClient(min_interval_seconds=2.0, transport=httpx.MockTransport(handler))
    settings = Settings(
        db_path=db_path,
        admin_handle="coach_admin",
        enable_background_sync=False,
    )
    app = create_app(settings=settings, cf_client=cf_client)

    with TestClient(app) as client:
        # Non-admin cannot add problems
        client.post("/login", data={"cf_handle": "student1", "password": "pass123"})
        forbidden = client.post(
            "/sheet/add",
            data={"problem_input": "4A", "week": week_start},
            headers={"HX-Request": "true"},
        )
        assert forbidden.status_code == 403

        # Admin logs in, searches public problemset, and adds 4A and 1500B
        client.post("/logout")
        client.post("/login", data={"cf_handle": "coach_admin", "password": "pass123"})

        search_resp = client.get("/sheet/search", params={"q": "Watermelon", "week": week_start})
        assert search_resp.status_code == 200
        assert "4-A" in search_resp.text
        assert "Watermelon" in search_resp.text

        add1 = client.post(
            "/sheet/add",
            data={"problem_input": "https://codeforces.com/problemset/problem/4/A", "week": week_start},
            headers={"HX-Request": "true"},
        )
        assert add1.status_code == 200
        assert "Watermelon" in add1.text

        add2 = client.post(
            "/sheet/add",
            data={"problem_input": "1500B", "week": week_start},
            headers={"HX-Request": "true"},
        )
        assert add2.status_code == 200
        assert "Two Chandeliers" in add2.text

        # Non-existent problem rejected
        missing = client.post(
            "/sheet/add",
            data={"problem_input": "9999Z", "week": week_start},
            headers={"HX-Request": "true"},
        )
        assert missing.status_code == 404

        # Record student1 solving 4-A
        with db_session(db_path) as conn:
            conn.execute(
                "INSERT INTO solves (user_id, problem_key, cf_submission_id, solved_at, week_start, points, is_baseline) "
                "VALUES (?, '4-A', 555, '2026-12-06T12:00:00Z', ?, 1, 0)",
                (member_id, week_start),
            )

        # Student sees 1 / 2 solved (50%) and +3 pts expected for 1500B (2200 vs 1000)
        client.post("/logout")
        client.post("/login", data={"cf_handle": "student1", "password": "pass123"})
        sheet_resp = client.get("/sheet", params={"week": week_start})
        assert sheet_resp.status_code == 200
        assert "1 / 2" in sheet_resp.text
        assert "50%" in sheet_resp.text
        assert "Solved" in sheet_resp.text
        assert "+3 pts" in sheet_resp.text
        assert "Admin: Manage Sheet" not in sheet_resp.text

        # Admin can remove 1500-B
        client.post("/logout")
        client.post("/login", data={"cf_handle": "coach_admin", "password": "pass123"})
        rem = client.post(
            "/sheet/remove",
            data={"problem_key": "1500-B", "week": week_start},
            headers={"HX-Request": "true"},
        )
        assert rem.status_code == 200
        assert "Two Chandeliers" not in rem.text
