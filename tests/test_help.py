from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.auth import hash_password
from app.config import Settings
from app.db import db_session, get_connection, init_db
from app.main import create_app
from app.problems import parse_problem_input
from app.time_utils import get_week_start_info


def test_parse_problem_input() -> None:
    assert parse_problem_input("https://codeforces.com/problemset/problem/1234/A") == (
        "1234-A",
        1234,
        "A",
        "https://codeforces.com/problemset/problem/1234/A",
    )
    assert parse_problem_input("https://codeforces.com/contest/1900/problem/c?locale=en") == (
        "1900-C",
        1900,
        "C",
        "https://codeforces.com/problemset/problem/1900/C",
    )
    assert parse_problem_input("https://codeforces.com/gym/102951/problem/B") == (
        "102951-B",
        102951,
        "B",
        "https://codeforces.com/gym/102951/problem/B",
    )
    assert parse_problem_input("https://codeforces.com/group/MWSDmqGsZm/contest/219158/problem/A") == (
        "219158-A",
        219158,
        "A",
        "https://codeforces.com/group/MWSDmqGsZm/contest/219158/problem/A",
    )
    assert parse_problem_input("1234b") == (
        "1234-B",
        1234,
        "B",
        "https://codeforces.com/problemset/problem/1234/B",
    )
    assert parse_problem_input("https://example.com/problem/1/A") is None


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


def test_help_workflow_rules_and_single_reward(tmp_path: Path) -> None:
    db_path = str(tmp_path / "help.db")
    init_db(db_path)
    week_start, _ = get_week_start_info()

    asker_id = _seed_user(db_path, "Asker", "A", "asker")
    solver_id = _seed_user(db_path, "Solver", "B", "solver")
    unsolved_id = _seed_user(db_path, "Unsolved", "B", "unsolved")

    with db_session(db_path) as conn:
        conn.execute(
            "INSERT INTO problems (problem_key, contest_id, problem_index, name, rating, tags, updated_at) "
            "VALUES ('1500-A', 1500, 'A', 'Cool Task', 1200, '[]', '2026-01-01T00:00:00Z')"
        )
        # Solver solved 1500-A (baseline solve counts for eligibility to help!)
        conn.execute(
            "INSERT INTO solves (user_id, problem_key, cf_submission_id, solved_at, week_start, points, is_baseline) "
            "VALUES (?, '1500-A', 10, '2026-01-02T00:00:00Z', ?, 0, 1)",
            (solver_id, week_start),
        )
        # Asker also solved 1500-A in a hypothetical self-help check? No, even if they didn't, self-help is blocked.

    app = create_app(settings=Settings(db_path=db_path, enable_background_sync=False))

    with TestClient(app) as client:
        # Log in as asker
        client.post("/login", data={"cf_handle": "asker", "password": "pass123"})

        # Invalid link rejected
        bad = client.post(
            "/help",
            data={"problem_url": "https://notcodeforces.com/1/A", "note": "help"},
        )
        assert bad.status_code == 400

        # Valid request created
        ok = client.post(
            "/help",
            data={
                "problem_url": "https://codeforces.com/problemset/problem/1500/A",
                "note": "Stuck on edge case",
            },
            follow_redirects=False,
        )
        assert ok.status_code == 303

        conn = get_connection(db_path)
        try:
            req_id = conn.execute("SELECT id FROM help_requests ORDER BY id DESC LIMIT 1").fetchone()[0]
        finally:
            conn.close()

        # Self-help is rejected
        self_offer = client.post(
            f"/help/{req_id}/offer",
            data={"message": "myself"},
            headers={"HX-Request": "true"},
        )
        assert self_offer.status_code == 400

        # Unsolved member cannot offer help
        client.post("/logout")
        client.post("/login", data={"cf_handle": "unsolved", "password": "pass123"})
        unsolved_offer = client.post(
            f"/help/{req_id}/offer",
            data={"message": "I guess"},
            headers={"HX-Request": "true"},
        )
        assert unsolved_offer.status_code == 403

        # Solver CAN offer help
        client.post("/logout")
        client.post("/login", data={"cf_handle": "solver", "password": "pass123"})
        solver_offer = client.post(
            f"/help/{req_id}/offer",
            data={"message": "Try binary search"},
            headers={"HX-Request": "true"},
        )
        assert solver_offer.status_code == 200
        assert "Help offer posted" in solver_offer.text

        conn = get_connection(db_path)
        try:
            offer_id = conn.execute(
                "SELECT id FROM help_offers WHERE request_id = ? AND helper_id = ?",
                (req_id, solver_id),
            ).fetchone()[0]
        finally:
            conn.close()

        # Non-asker (solver) cannot confirm their own offer
        bad_confirm = client.post(
            f"/help/{req_id}/offers/{offer_id}/confirm",
            headers={"HX-Request": "true"},
        )
        assert bad_confirm.status_code == 403

        # Asker confirms offer -> solver gets +2 pts
        client.post("/logout")
        client.post("/login", data={"cf_handle": "asker", "password": "pass123"})
        good_confirm = client.post(
            f"/help/{req_id}/offers/{offer_id}/confirm",
            headers={"HX-Request": "true"},
        )
        assert good_confirm.status_code == 200
        assert "+2 pts awarded" in good_confirm.text

        # Asker opens a second help request on the SAME problem and confirms the SAME helper again ->
        # must NOT award a second 2-point reward!
        client.post(
            "/help",
            data={"problem_url": "https://codeforces.com/contest/1500/problem/A", "note": "Again"},
        )
        conn = get_connection(db_path)
        try:
            req2_id = conn.execute("SELECT id FROM help_requests ORDER BY id DESC LIMIT 1").fetchone()[0]
        finally:
            conn.close()

        client.post("/logout")
        client.post("/login", data={"cf_handle": "solver", "password": "pass123"})
        client.post(f"/help/{req2_id}/offer", data={"message": "Again"})
        conn = get_connection(db_path)
        try:
            offer2_id = conn.execute(
                "SELECT id FROM help_offers WHERE request_id = ? AND helper_id = ?",
                (req2_id, solver_id),
            ).fetchone()[0]
        finally:
            conn.close()

        client.post("/logout")
        client.post("/login", data={"cf_handle": "asker", "password": "pass123"})
        dup_confirm = client.post(
            f"/help/{req2_id}/offers/{offer2_id}/confirm",
            headers={"HX-Request": "true"},
        )
        assert dup_confirm.status_code == 200
        assert "already rewarded" in dup_confirm.text.lower()

        conn = get_connection(db_path)
        try:
            total_help_pts = conn.execute(
                "SELECT COALESCE(SUM(points), 0) FROM help_rewards WHERE helper_id = ?",
                (solver_id,),
            ).fetchone()[0]
            assert total_help_pts == 2
        finally:
            conn.close()
