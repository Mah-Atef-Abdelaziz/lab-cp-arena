from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.db import db_session, init_db
from app.main import create_app
from app.time_utils import get_week_start_info


def test_board_shows_scores_last_20_solves_and_open_helps(tmp_path: Path) -> None:
    db_path = str(tmp_path / "board.db")
    init_db(db_path)
    week_start, _ = get_week_start_info()
    base_time = datetime.now(timezone.utc)

    with db_session(db_path) as conn:
        conn.execute(
            "INSERT INTO users (name, lab, cf_handle, password_hash, is_verified, created_at) "
            "VALUES ('Alice', 'A', 'alice', 'h', 1, '2026-01-01T00:00:00Z')"
        )
        alice_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO users (name, lab, cf_handle, password_hash, is_verified, created_at) "
            "VALUES ('Bob', 'B', 'bob', 'h', 1, '2026-01-01T00:00:00Z')"
        )
        bob_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

        # Insert 1 baseline solve (must NOT appear in last 20 solves)
        conn.execute(
            "INSERT INTO problems (problem_key, contest_id, problem_index, name, rating, tags, updated_at) "
            "VALUES ('10-A', 10, 'A', 'Old Baseline Problem', 800, '[]', '2026-01-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO solves (user_id, problem_key, cf_submission_id, solved_at, week_start, points, is_baseline) "
            "VALUES (?, '10-A', 1, ?, ?, 0, 1)",
            (alice_id, base_time.isoformat(), week_start),
        )

        # Insert 25 scored solves; only newest 20 (indices 6..25) should show
        for i in range(1, 26):
            pkey = f"{100 + i}-A"
            conn.execute(
                "INSERT INTO problems (problem_key, contest_id, problem_index, name, rating, tags, updated_at) "
                "VALUES (?, ?, 'A', ?, 1200, '[]', '2026-01-01T00:00:00Z')",
                (pkey, 100 + i, f"Scored Prob {i:02d}"),
            )
            uid = alice_id if i % 2 == 1 else bob_id
            solved_at = (base_time + timedelta(minutes=i)).isoformat()
            conn.execute(
                "INSERT INTO solves (user_id, problem_key, cf_submission_id, solved_at, week_start, points, is_baseline) "
                "VALUES (?, ?, ?, ?, ?, 2, 0)",
                (uid, pkey, 100 + i, solved_at, week_start),
            )

        # Open vs resolved help requests
        conn.execute(
            "INSERT INTO help_requests (asker_id, problem_key, problem_url, problem_name, note, status, created_at) "
            "VALUES (?, '500-B', 'https://codeforces.com/problemset/problem/500/B', '500B — Stuck Task', 'WA on test 4', 'open', ?)",
            (bob_id, base_time.isoformat()),
        )
        conn.execute(
            "INSERT INTO help_requests (asker_id, problem_key, problem_url, problem_name, note, status, created_at) "
            "VALUES (?, '501-C', 'https://codeforces.com/problemset/problem/501/C', '501C — Resolved Task', 'Done', 'resolved', ?)",
            (alice_id, base_time.isoformat()),
        )

    app = create_app(settings=Settings(db_path=db_path, enable_background_sync=False))
    with TestClient(app) as client:
        resp = client.get("/board")
        assert resp.status_code == 200
        assert 'hx-get="/board/partial"' in resp.text
        assert "Lab A" in resp.text
        assert "Lab B" in resp.text
        assert "26.00" in resp.text  # 13 solves * 2 = 26 pts / 1 member
        assert "24.00" in resp.text  # 12 solves * 2 = 24 pts / 1 member
        assert "Old Baseline Problem" not in resp.text
        assert "Scored Prob 25" in resp.text
        assert "Scored Prob 06" in resp.text
        assert "Scored Prob 05" not in resp.text
        assert "500B — Stuck Task" in resp.text
        assert "WA on test 4" in resp.text
        assert "501C — Resolved Task" not in resp.text

        partial = client.get("/board/partial")
        assert partial.status_code == 200
        assert "Scored Prob 25" in partial.text

        health = client.get("/healthz")
        assert health.status_code == 200
        assert health.json() == {"status": "ok"}
