from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from app.auth import VERIFICATION_PROBLEMS
from app.cf_client import CodeforcesClient
from app.config import Settings
from app.db import db_session, get_connection
from app.main import create_app


def test_signup_verify_and_login_flow(tmp_path: Path, monkeypatch) -> None:
    db_path = str(tmp_path / "signup.db")

    async def no_sleep(_s: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)

    state = {"subs": []}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/user.info"):
            handles = request.url.params.get("handles", "").split(";")
            if handles[0].lower() == "ghost_user":
                return httpx.Response(400, json={"status": "FAILED", "comment": "handles: User not found"})
            return httpx.Response(200, json={"status": "OK", "result": [{"handle": "Alice_CF"}]})
        if path.endswith("/user.status"):
            from_idx = int(request.url.params.get("from", "1"))
            count = int(request.url.params.get("count", "100"))
            page = state["subs"][from_idx - 1 : from_idx - 1 + count]
            return httpx.Response(200, json={"status": "OK", "result": page})
        return httpx.Response(200, json={"status": "OK", "result": []})

    cf_client = CodeforcesClient(
        min_interval_seconds=2.0,
        transport=httpx.MockTransport(handler),
    )
    settings = Settings(
        db_path=db_path,
        admin_handle="alice_cf",
        enable_background_sync=False,
    )
    app = create_app(settings=settings, cf_client=cf_client)

    with TestClient(app) as client:
        # 1) Unknown CF handle is rejected
        bad_resp = client.post(
            "/signup",
            data={
                "name": "Ghost",
                "lab": "A",
                "cf_handle": "ghost_user",
                "password": "secret123",
            },
        )
        assert bad_resp.status_code == 400
        assert "not found" in bad_resp.text.lower()

        # 2) Valid signup redirects to /verify
        resp = client.post(
            "/signup",
            data={
                "name": "Alice",
                "lab": "A",
                "cf_handle": "alice_cf",
                "password": "secret123",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/verify"

        verify_page = client.get("/verify")
        assert verify_page.status_code == 200
        assert "Alice_CF" in verify_page.text
        assert "https://codeforces.com/problemset/problem/" in verify_page.text

        conn = get_connection(db_path)
        try:
            u = conn.execute("SELECT * FROM users WHERE cf_handle = 'Alice_CF'").fetchone()
            assert u["is_verified"] == 0
            cid = int(u["verify_contest_id"])
            idx = str(u["verify_problem_index"])
            assert any(c == cid and i == idx for c, i, _ in VERIFICATION_PROBLEMS)
        finally:
            conn.close()

        # 3) Check before submitting CE -> fails
        fail_htmx = client.post("/verify", headers={"HX-Request": "true"})
        assert fail_htmx.status_code == 200
        assert "No COMPILATION_ERROR found yet" in fail_htmx.text

        # 4) Wrong verdict (OK) or too old CE -> still fails
        now_ts = int(datetime.now(timezone.utc).timestamp())
        state["subs"] = [
            {
                "id": 9001,
                "creationTimeSeconds": now_ts - 900,  # 15 min ago -> outside 10-min window
                "problem": {"contestId": cid, "index": idx, "name": "Verify Prob"},
                "author": {"members": [{"handle": "Alice_CF"}]},
                "verdict": "COMPILATION_ERROR",
            },
            {
                "id": 9000,
                "creationTimeSeconds": now_ts + 2,
                "problem": {"contestId": cid, "index": idx, "name": "Verify Prob"},
                "author": {"members": [{"handle": "Alice_CF"}]},
                "verdict": "OK",
            },
        ]
        fail_htmx2 = client.post("/verify", headers={"HX-Request": "true"})
        assert "No COMPILATION_ERROR found yet" in fail_htmx2.text

        # 5) Valid CE within 10-min window + historical solve -> verifies & baseline syncs at 0 pts
        state["subs"].insert(
            0,
            {
                "id": 9002,
                "creationTimeSeconds": now_ts + 5,
                "problem": {"contestId": cid, "index": idx, "name": "Verify Prob"},
                "author": {"members": [{"handle": "Alice_CF"}]},
                "verdict": "COMPILATION_ERROR",
            },
        )
        ok_htmx = client.post("/verify", headers={"HX-Request": "true"})
        assert ok_htmx.status_code == 200
        assert ok_htmx.headers.get("HX-Redirect") == "/"

        conn = get_connection(db_path)
        try:
            u = conn.execute("SELECT * FROM users WHERE cf_handle = 'Alice_CF'").fetchone()
            assert u["is_verified"] == 1
            assert u["initial_sync_done"] == 1
            solves = conn.execute("SELECT * FROM solves WHERE user_id = ?", (u["id"],)).fetchall()
            assert len(solves) == 1
            assert solves[0]["points"] == 0
            assert solves[0]["is_baseline"] == 1
        finally:
            conn.close()

        # 6) Duplicate verified handle signup is rejected
        dup_resp = client.post(
            "/signup",
            data={
                "name": "Imposter",
                "lab": "B",
                "cf_handle": "ALICE_CF",
                "password": "password999",
            },
        )
        assert dup_resp.status_code == 400
        assert "already registered" in dup_resp.text.lower()

        # 7) Logout and login
        client.post("/logout")
        login_resp = client.post(
            "/login",
            data={"cf_handle": "alice_cf", "password": "secret123"},
            follow_redirects=False,
        )
        assert login_resp.status_code == 303
        assert login_resp.headers["location"] == "/"

        home = client.get("/")
        assert home.status_code == 200
        assert "Lab A" in home.text
        assert "Alice" in home.text


def test_verify_expired_window_rejected(tmp_path: Path, monkeypatch) -> None:
    db_path = str(tmp_path / "expired.db")

    async def no_sleep(_s: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/user.info"):
            return httpx.Response(200, json={"status": "OK", "result": [{"handle": "Bob"}]})
        return httpx.Response(200, json={"status": "OK", "result": []})

    cf_client = CodeforcesClient(min_interval_seconds=2.0, transport=httpx.MockTransport(handler))
    settings = Settings(db_path=db_path, enable_background_sync=False)
    app = create_app(settings=settings, cf_client=cf_client)

    with TestClient(app) as client:
        client.post(
            "/signup",
            data={"name": "Bob", "lab": "B", "cf_handle": "Bob", "password": "password1"},
        )
        past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        with db_session(db_path) as conn:
            conn.execute("UPDATE users SET verify_expires_at = ? WHERE cf_handle = 'Bob'", (past,))

        resp = client.post("/verify", headers={"HX-Request": "true"})
        assert "expired" in resp.text.lower()

        # Refresh resets the 10-minute window
        refresh = client.post("/verify/refresh", follow_redirects=False)
        assert refresh.status_code == 303
        page = client.get("/verify")
        assert "Time remaining:" in page.text


def test_verify_handles_host_clock_skew_using_cf_date_header(tmp_path: Path, monkeypatch) -> None:
    db_path = str(tmp_path / "skew.db")

    async def no_sleep(_s: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)

    # Simulate CF server clock being 12 hours ahead of host machine clock
    cf_server_now = datetime.now(timezone.utc) + timedelta(hours=12)
    cf_date_str = format_datetime(cf_server_now, usegmt=True)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/user.info"):
            return httpx.Response(
                200,
                headers={"Date": cf_date_str},
                json={"status": "OK", "result": [{"handle": "SkewUser"}]},
            )
        if request.url.path.endswith("/user.status"):
            conn = get_connection(db_path)
            try:
                u = conn.execute(
                    "SELECT verify_contest_id, verify_problem_index FROM users WHERE cf_handle = 'SkewUser'"
                ).fetchone()
                if u["verify_contest_id"] is None:
                    return httpx.Response(200, headers={"Date": cf_date_str}, json={"status": "OK", "result": []})
                cid = int(u["verify_contest_id"])
                idx = str(u["verify_problem_index"])
            finally:
                conn.close()
            sub_ts = int(cf_server_now.timestamp()) - 5
            return httpx.Response(
                200,
                headers={"Date": cf_date_str},
                json={
                    "status": "OK",
                    "result": [
                        {
                            "id": 401852345,
                            "creationTimeSeconds": sub_ts,
                            "problem": {"contestId": cid, "index": idx, "name": "Task"},
                            "author": {"members": [{"handle": "SkewUser"}]},
                            "verdict": "COMPILATION_ERROR",
                        }
                    ],
                },
            )
        return httpx.Response(200, headers={"Date": cf_date_str}, json={"status": "OK", "result": []})

    cf_client = CodeforcesClient(min_interval_seconds=2.0, transport=httpx.MockTransport(handler))
    settings = Settings(db_path=db_path, enable_background_sync=False)
    app = create_app(settings=settings, cf_client=cf_client)

    with TestClient(app) as client:
        client.post(
            "/signup",
            data={"name": "Skew User", "lab": "A", "cf_handle": "SkewUser", "password": "password1"},
        )
        ok_resp = client.post("/verify", headers={"HX-Request": "true"})
        assert ok_resp.status_code == 200
        assert ok_resp.headers.get("HX-Redirect") == "/"
