from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Form, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.auth import (
    check_verification_submission,
    choose_verification_problem,
    create_session,
    delete_session,
    get_user_by_session,
    hash_password,
    is_admin_user,
    issue_new_verification_challenge,
    verification_problem_label,
    verification_problem_url,
    verify_password,
    VERIFY_WINDOW_MINUTES,
)
from app.cf_client import CodeforcesAPIError, CodeforcesClient
from app.config import Settings, get_settings
from app.db import db_session, get_connection, init_db
from app.problems import parse_problem_input
from app.scoring import (
    DEFAULT_UNRATED_RATING,
    compute_solve_points,
    get_lab_scores,
    problem_key_from_cf,
)
from app.sync_worker import run_sync_loop, sync_single_user
from app.time_utils import (
    format_cairo_short,
    get_recent_weeks,
    get_week_start_info,
    now_cairo_display,
    utc_now,
    utc_now_iso,
)

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"


def _get_weekly_standings(db_path: str, week_start: str) -> list[dict[str, Any]]:
    conn = get_connection(db_path)
    try:
        rows = conn.execute(
            """
            SELECT
                u.id,
                u.name,
                u.lab,
                u.cf_handle,
                COALESCE((
                    SELECT SUM(s.points)
                    FROM solves s
                    WHERE s.user_id = u.id AND s.week_start = ?
                ), 0) AS solve_points,
                COALESCE((
                    SELECT SUM(hr.points)
                    FROM help_rewards hr
                    WHERE hr.helper_id = u.id AND hr.week_start = ?
                ), 0) AS help_points
            FROM users u
            WHERE u.is_verified = 1
            ORDER BY u.name ASC
            """,
            (week_start, week_start),
        ).fetchall()
        result = []
        for r in rows:
            sp = int(r["solve_points"])
            hp = int(r["help_points"])
            result.append(
                {
                    "id": r["id"],
                    "name": r["name"],
                    "lab": r["lab"],
                    "cf_handle": r["cf_handle"],
                    "solve_points": sp,
                    "help_points": hp,
                    "total_points": sp + hp,
                }
            )
        result.sort(key=lambda item: (-item["total_points"], str(item["name"])))
        return result
    finally:
        conn.close()


def _verify_context(user_row: Any) -> dict[str, Any]:
    contest_id = int(user_row["verify_contest_id"] or 4)
    index = str(user_row["verify_problem_index"] or "A")
    expires_raw = user_row["verify_expires_at"]
    remaining_seconds = 0
    if expires_raw:
        exp_dt = datetime.fromisoformat(str(expires_raw))
        if exp_dt.tzinfo is None:
            exp_dt = exp_dt.replace(tzinfo=timezone.utc)
        remaining_seconds = max(0, int((exp_dt - utc_now()).total_seconds()))
    mins, secs = divmod(remaining_seconds, 60)
    return {
        "problem_url": verification_problem_url(contest_id, index),
        "problem_label": verification_problem_label(contest_id, index),
        "remaining_seconds": remaining_seconds,
        "remaining_text": f"{mins}m {secs:02d}s",
    }


def _cf_problem_url(contest_id: int, problem_index: str, problem_key: str) -> str:
    if contest_id >= 100000:
        return f"https://codeforces.com/gym/{contest_id}/problem/{problem_index}"
    if contest_id > 0:
        return f"https://codeforces.com/problemset/problem/{contest_id}/{problem_index}"
    return f"https://codeforces.com/problemsets/acmsguru/problem/99999/{problem_index}"


def _get_board_context(db_path: str) -> dict[str, Any]:
    week_start, _ = get_week_start_info()
    conn = get_connection(db_path)
    try:
        lab_scores = get_lab_scores(conn, week_start)
        solve_rows = conn.execute(
            """
            SELECT
                s.problem_key,
                s.points,
                s.solved_at,
                u.name AS user_name,
                u.lab,
                p.contest_id,
                p.problem_index,
                p.name AS problem_name,
                p.rating
            FROM solves s
            JOIN users u ON u.id = s.user_id
            JOIN problems p ON p.problem_key = s.problem_key
            WHERE s.is_baseline = 0 AND u.is_verified = 1
            ORDER BY s.solved_at DESC, s.id DESC
            LIMIT 20
            """
        ).fetchall()
        recent_solves = [
            {
                "problem_key": r["problem_key"],
                "problem_name": r["problem_name"],
                "problem_url": _cf_problem_url(
                    int(r["contest_id"]), str(r["problem_index"]), str(r["problem_key"])
                ),
                "rating": r["rating"],
                "points": int(r["points"]),
                "user_name": r["user_name"],
                "lab": r["lab"],
                "solved_display": format_cairo_short(str(r["solved_at"])),
            }
            for r in solve_rows
        ]

        help_rows = conn.execute(
            """
            SELECT
                hr.id,
                hr.problem_key,
                hr.problem_url,
                hr.problem_name,
                hr.note,
                hr.created_at,
                u.name AS asker_name,
                u.lab AS asker_lab,
                (SELECT COUNT(*) FROM help_offers ho WHERE ho.request_id = hr.id) AS offer_count
            FROM help_requests hr
            JOIN users u ON u.id = hr.asker_id
            WHERE hr.status = 'open'
            ORDER BY hr.created_at DESC, hr.id DESC
            """
        ).fetchall()
        open_helps = [
            {
                "id": r["id"],
                "problem_key": r["problem_key"],
                "problem_url": r["problem_url"],
                "problem_name": r["problem_name"],
                "note": r["note"],
                "asker_name": r["asker_name"],
                "asker_lab": r["asker_lab"],
                "offer_count": int(r["offer_count"]),
                "created_display": format_cairo_short(str(r["created_at"])),
            }
            for r in help_rows
        ]
    finally:
        conn.close()

    return {
        "week_start": week_start,
        "lab_scores": lab_scores,
        "recent_solves": recent_solves,
        "open_helps": open_helps,
        "updated_at": now_cairo_display(),
    }


def _get_help_feed_context(db_path: str, viewer_user: Any) -> dict[str, Any]:
    viewer_id = int(viewer_user["id"]) if viewer_user else None
    conn = get_connection(db_path)
    try:
        solved_keys: set[str] = set()
        if viewer_id is not None:
            solved_rows = conn.execute(
                "SELECT problem_key FROM solves WHERE user_id = ?", (viewer_id,)
            ).fetchall()
            solved_keys = {str(r["problem_key"]) for r in solved_rows}

        open_rows = conn.execute(
            """
            SELECT hr.*, u.name AS asker_name, u.lab AS asker_lab
            FROM help_requests hr
            JOIN users u ON u.id = hr.asker_id
            WHERE hr.status = 'open'
            ORDER BY hr.created_at DESC, hr.id DESC
            """
        ).fetchall()

        offer_rows = conn.execute(
            """
            SELECT ho.*, u.name AS helper_name, u.lab AS helper_lab
            FROM help_offers ho
            JOIN users u ON u.id = ho.helper_id
            ORDER BY ho.created_at ASC, ho.id ASC
            """
        ).fetchall()

        offers_by_req: dict[int, list[dict[str, Any]]] = {}
        for o in offer_rows:
            rid = int(o["request_id"])
            offers_by_req.setdefault(rid, []).append(
                {
                    "id": int(o["id"]),
                    "helper_id": int(o["helper_id"]),
                    "helper_name": o["helper_name"],
                    "helper_lab": o["helper_lab"],
                    "message": o["message"],
                    "status": o["status"],
                }
            )

        open_requests = []
        for r in open_rows:
            rid = int(r["id"])
            req_offers = offers_by_req.get(rid, [])
            already_offered = any(
                viewer_id is not None and o["helper_id"] == viewer_id for o in req_offers
            )
            open_requests.append(
                {
                    "id": rid,
                    "asker_id": int(r["asker_id"]),
                    "asker_name": r["asker_name"],
                    "asker_lab": r["asker_lab"],
                    "problem_key": r["problem_key"],
                    "problem_url": r["problem_url"],
                    "problem_name": r["problem_name"],
                    "note": r["note"],
                    "created_display": format_cairo_short(str(r["created_at"])),
                    "offers": req_offers,
                    "user_has_solved": str(r["problem_key"]) in solved_keys,
                    "user_already_offered": already_offered,
                }
            )

        resolved_rows = conn.execute(
            """
            SELECT
                hr.*,
                u.name AS asker_name,
                u.lab AS asker_lab,
                (
                    SELECT hu.name
                    FROM help_offers ho
                    JOIN users hu ON hu.id = ho.helper_id
                    WHERE ho.request_id = hr.id AND ho.status = 'confirmed'
                    LIMIT 1
                ) AS confirmed_helper_name
            FROM help_requests hr
            JOIN users u ON u.id = hr.asker_id
            WHERE hr.status IN ('resolved', 'closed')
            ORDER BY COALESCE(hr.resolved_at, hr.created_at) DESC, hr.id DESC
            LIMIT 15
            """
        ).fetchall()
        resolved_requests = [dict(r) for r in resolved_rows]
    finally:
        conn.close()

    return {
        "open_requests": open_requests,
        "resolved_requests": resolved_requests,
    }


async def _sync_public_problemset(db_target: str, cf_client: CodeforcesClient) -> int:
    problems, _stats = await cf_client.get_problemset_problems()
    now_iso = utc_now_iso()
    rows = []
    for prob in problems:
        pkey, cid, idx = problem_key_from_cf(prob)
        name = str(prob.get("name") or pkey)
        raw_rating = prob.get("rating")
        rating = int(raw_rating) if raw_rating is not None else None
        tags_json = json.dumps(prob.get("tags") or [])
        rows.append((pkey, cid, idx, name, rating, tags_json, now_iso))

    with db_session(db_target) as tx:
        tx.executemany(
            """
            INSERT INTO problems (problem_key, contest_id, problem_index, name, rating, tags, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(problem_key) DO UPDATE SET
                name = excluded.name,
                rating = COALESCE(excluded.rating, problems.rating),
                tags = excluded.tags,
                updated_at = excluded.updated_at
            """,
            rows,
        )
    return len(problems)


def _get_sheet_context(db_path: str, selected_week: str, viewer_user: Any) -> dict[str, Any]:
    conn = get_connection(db_path)
    try:
        week_rows = conn.execute(
            "SELECT DISTINCT week_start FROM sheet_problems ORDER BY week_start DESC"
        ).fetchall()
        available_weeks = get_recent_weeks(8)
        for r in week_rows:
            w = str(r["week_start"])
            if w not in available_weeks:
                available_weeks.append(w)
        if selected_week not in available_weeks:
            available_weeks.insert(0, selected_week)
        available_weeks.sort(reverse=True)

        user_solved: set[str] = set()
        user_week_rating = DEFAULT_UNRATED_RATING
        if viewer_user and viewer_user["is_verified"]:
            uid = int(viewer_user["id"])
            s_rows = conn.execute(
                "SELECT problem_key FROM solves WHERE user_id = ?", (uid,)
            ).fetchall()
            user_solved = {str(r["problem_key"]) for r in s_rows}
            r_row = conn.execute(
                "SELECT rating FROM weekly_user_ratings WHERE user_id = ? AND week_start = ?",
                (uid, selected_week),
            ).fetchone()
            if r_row:
                user_week_rating = int(r_row["rating"])

        rows = conn.execute(
            """
            SELECT
                sp.problem_key,
                sp.sort_order,
                p.contest_id,
                p.problem_index,
                p.name,
                p.rating,
                (
                    SELECT COUNT(*)
                    FROM solves s
                    JOIN users u ON u.id = s.user_id
                    WHERE s.problem_key = sp.problem_key AND u.is_verified = 1
                ) AS member_solves
            FROM sheet_problems sp
            JOIN problems p ON p.problem_key = sp.problem_key
            WHERE sp.week_start = ?
            ORDER BY sp.sort_order ASC, sp.id ASC
            """,
            (selected_week,),
        ).fetchall()

        problems = []
        solved_count = 0
        for r in rows:
            pkey = str(r["problem_key"])
            is_solved = pkey in user_solved
            if is_solved:
                solved_count += 1
            prob_rating = int(r["rating"]) if r["rating"] is not None else None
            problems.append(
                {
                    "problem_key": pkey,
                    "name": r["name"],
                    "rating": prob_rating,
                    "problem_url": _cf_problem_url(
                        int(r["contest_id"]), str(r["problem_index"]), pkey
                    ),
                    "member_solves": int(r["member_solves"]),
                    "user_solved": is_solved,
                    "expected_points": compute_solve_points(prob_rating, user_week_rating),
                }
            )
    finally:
        conn.close()

    return {
        "selected_week": selected_week,
        "available_weeks": available_weeks,
        "problems": problems,
        "solved_count": solved_count,
    }


def create_app(
    settings: Settings | None = None,
    cf_client: CodeforcesClient | None = None,
) -> FastAPI:
    cfg = settings or get_settings()
    db_target = cfg.db_target
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        init_db(db_target)
        owns_client = cf_client is None
        client = cf_client or CodeforcesClient(
            base_url=cfg.cf_api_base,
            min_interval_seconds=cfg.cf_min_interval_seconds,
        )
        app.state.settings = cfg
        app.state.cf_client = client

        stop_event = asyncio.Event()
        worker_task: asyncio.Task[None] | None = None
        if cfg.enable_background_sync:
            worker_task = asyncio.create_task(
                run_sync_loop(db_target, client, cfg.sync_interval_seconds, stop_event)
            )
        try:
            yield
        finally:
            stop_event.set()
            if worker_task is not None:
                worker_task.cancel()
                try:
                    await worker_task
                except asyncio.CancelledError:
                    pass
            if owns_client:
                await client.aclose()

    app = FastAPI(title="Lab CP Arena", lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/healthz")
    async def healthz():
        conn = get_connection(db_target)
        try:
            conn.execute("SELECT 1").fetchone()
        finally:
            conn.close()
        return {"status": "ok"}

    def current_user(request: Request):
        token = request.cookies.get("session_token")
        return get_user_by_session(db_target, token)

    def render(request: Request, template_name: str, context: dict[str, Any], status_code: int = 200):
        user = current_user(request)
        base_ctx = {
            "request": request,
            "current_user": user,
            "is_admin": is_admin_user(user, cfg),
            **context,
        }
        return templates.TemplateResponse(request, template_name, base_ctx, status_code=status_code)

    @app.get("/", response_class=HTMLResponse)
    async def home(request: Request):
        week_start, _ = get_week_start_info()
        conn = get_connection(db_target)
        try:
            lab_scores = get_lab_scores(conn, week_start)
        finally:
            conn.close()
        standings = _get_weekly_standings(db_target, week_start)
        return render(
            request,
            "home.html",
            {
                "week_start": week_start,
                "lab_scores": lab_scores,
                "standings": standings,
            },
        )

    @app.get("/signup", response_class=HTMLResponse)
    async def signup_page(request: Request):
        user = current_user(request)
        if user and user["is_verified"]:
            return RedirectResponse("/", status_code=303)
        return render(request, "signup.html", {"error": None, "form": {"lab": "A"}})

    @app.post("/signup", response_class=HTMLResponse)
    async def signup_submit(
        request: Request,
        name: str = Form(...),
        lab: str = Form(...),
        cf_handle: str = Form(...),
        password: str = Form(...),
    ):
        clean_name = name.strip()
        clean_lab = lab.strip().upper()
        clean_handle = cf_handle.strip()
        form_data = {"name": clean_name, "lab": clean_lab, "cf_handle": clean_handle}

        if not clean_name:
            return render(request, "signup.html", {"error": "Name is required.", "form": form_data}, 400)
        if clean_lab not in ("A", "B"):
            return render(request, "signup.html", {"error": "Lab must be A or B.", "form": form_data}, 400)
        if not clean_handle or " " in clean_handle:
            return render(
                request,
                "signup.html",
                {"error": "Enter a valid Codeforces handle.", "form": form_data},
                400,
            )
        if len(password) < 6:
            return render(
                request,
                "signup.html",
                {"error": "Password must be at least 6 characters.", "form": form_data},
                400,
            )

        # Check existing handle
        conn = get_connection(db_target)
        try:
            existing = conn.execute(
                "SELECT id, is_verified FROM users WHERE LOWER(cf_handle) = LOWER(?)",
                (clean_handle,),
            ).fetchone()
        finally:
            conn.close()

        if existing and existing["is_verified"]:
            return render(
                request,
                "signup.html",
                {"error": "This Codeforces handle is already registered. Please log in.", "form": form_data},
                400,
            )

        # Confirm handle exists on Codeforces and get canonical casing
        client: CodeforcesClient = request.app.state.cf_client
        try:
            info = await client.get_user_info([clean_handle])
            if not info:
                return render(
                    request,
                    "signup.html",
                    {"error": f"Codeforces handle '{clean_handle}' was not found.", "form": form_data},
                    400,
                )
            canonical_handle = str(info[0]["handle"])
        except CodeforcesAPIError as exc:
            return render(
                request,
                "signup.html",
                {"error": f"Could not verify handle on Codeforces: {exc}", "form": form_data},
                400,
            )

        pw_hash = hash_password(password)
        contest_id, index = choose_verification_problem()
        now = utc_now()
        from datetime import timedelta

        expires_at = (now + timedelta(minutes=VERIFY_WINDOW_MINUTES)).isoformat()

        with db_session(db_target) as tx:
            if existing:
                user_id = int(existing["id"])
                tx.execute(
                    """
                    UPDATE users
                    SET name = ?,
                        lab = ?,
                        cf_handle = ?,
                        password_hash = ?,
                        verify_contest_id = ?,
                        verify_problem_index = ?,
                        verify_expires_at = ?
                    WHERE id = ?
                    """,
                    (clean_name, clean_lab, canonical_handle, pw_hash, contest_id, index, expires_at, user_id),
                )
            else:
                id_row = tx.execute(
                    """
                    INSERT INTO users (
                        name, lab, cf_handle, password_hash, is_verified,
                        verify_contest_id, verify_problem_index, verify_expires_at, created_at
                    ) VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?)
                    RETURNING id
                    """,
                    (
                        clean_name,
                        clean_lab,
                        canonical_handle,
                        pw_hash,
                        contest_id,
                        index,
                        expires_at,
                        now.isoformat(),
                    ),
                ).fetchone()
                user_id = int(id_row["id"])

        token = create_session(db_target, user_id, cfg.session_ttl_days)
        response = RedirectResponse("/verify", status_code=303)
        response.set_cookie(
            key="session_token",
            value=token,
            httponly=True,
            samesite="lax",
            max_age=cfg.session_ttl_days * 86400,
        )
        return response

    @app.get("/verify", response_class=HTMLResponse)
    async def verify_page(request: Request):
        user = current_user(request)
        if not user:
            return RedirectResponse("/signup", status_code=303)
        if user["is_verified"]:
            return RedirectResponse("/", status_code=303)
        ctx = _verify_context(user)
        ctx.update({"ok": False, "message": None})
        return render(request, "verify.html", ctx)

    @app.post("/verify", response_class=HTMLResponse)
    async def verify_check(request: Request):
        user = current_user(request)
        if not user:
            return RedirectResponse("/login", status_code=303)
        if user["is_verified"]:
            if request.headers.get("HX-Request"):
                return Response(status_code=200, headers={"HX-Redirect": "/"})
            return RedirectResponse("/", status_code=303)

        client: CodeforcesClient = request.app.state.cf_client
        ok, message = await check_verification_submission(db_target, client, int(user["id"]))
        if ok:
            try:
                await sync_single_user(db_target, client, int(user["id"]))
            except CodeforcesAPIError as exc:
                logger.warning("Initial sync after verification deferred for %s: %s", user["cf_handle"], exc)

            if request.headers.get("HX-Request"):
                return Response(status_code=200, headers={"HX-Redirect": "/"})
            return RedirectResponse("/", status_code=303)

        if request.headers.get("HX-Request"):
            return templates.TemplateResponse(
                request,
                "partials/verify_status.html",
                {"request": request, "ok": False, "message": message},
            )

        refreshed_user = current_user(request)
        ctx = _verify_context(refreshed_user)
        ctx.update({"ok": False, "message": message})
        return render(request, "verify.html", ctx)

    @app.post("/verify/refresh")
    async def verify_refresh(request: Request):
        user = current_user(request)
        if not user:
            return RedirectResponse("/login", status_code=303)
        if not user["is_verified"]:
            issue_new_verification_challenge(db_target, int(user["id"]))
        return RedirectResponse("/verify", status_code=303)

    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request):
        user = current_user(request)
        if user:
            return RedirectResponse("/" if user["is_verified"] else "/verify", status_code=303)
        return render(request, "login.html", {"error": None, "cf_handle": ""})

    @app.post("/login", response_class=HTMLResponse)
    async def login_submit(
        request: Request,
        cf_handle: str = Form(...),
        password: str = Form(...),
    ):
        clean_handle = cf_handle.strip()
        conn = get_connection(db_target)
        try:
            user = conn.execute(
                "SELECT * FROM users WHERE LOWER(cf_handle) = LOWER(?)",
                (clean_handle,),
            ).fetchone()
        finally:
            conn.close()

        if not user or not verify_password(password, str(user["password_hash"])):
            return render(
                request,
                "login.html",
                {"error": "Invalid Codeforces handle or password.", "cf_handle": clean_handle},
                400,
            )

        token = create_session(db_target, int(user["id"]), cfg.session_ttl_days)
        target = "/" if user["is_verified"] else "/verify"
        response = RedirectResponse(target, status_code=303)
        response.set_cookie(
            key="session_token",
            value=token,
            httponly=True,
            samesite="lax",
            max_age=cfg.session_ttl_days * 86400,
        )
        return response

    @app.post("/logout")
    async def logout(request: Request):
        token = request.cookies.get("session_token")
        delete_session(db_target, token)
        response = RedirectResponse("/", status_code=303)
        response.delete_cookie("session_token")
        return response

    @app.get("/board", response_class=HTMLResponse)
    async def board_page(request: Request):
        ctx = _get_board_context(db_target)
        return templates.TemplateResponse(request, "board.html", {"request": request, **ctx})

    @app.get("/board/partial", response_class=HTMLResponse)
    async def board_partial(request: Request):
        ctx = _get_board_context(db_target)
        return templates.TemplateResponse(
            request, "partials/board_content.html", {"request": request, **ctx}
        )

    def _render_help_response(
        request: Request,
        user: Any,
        flash_error: str | None = None,
        flash_success: str | None = None,
        status_code: int = 200,
    ):
        ctx = _get_help_feed_context(db_target, user)
        ctx.update(
            {
                "flash_error": flash_error,
                "flash_success": flash_success,
                "form_error": None,
                "form_problem_url": "",
                "form_note": "",
            }
        )
        if request.headers.get("HX-Request"):
            return render(request, "partials/help_list.html", ctx, status_code=status_code)
        if status_code == 200 and not flash_error:
            return RedirectResponse("/help", status_code=303)
        return render(request, "help.html", ctx, status_code=status_code)

    @app.get("/help", response_class=HTMLResponse)
    async def help_page(request: Request):
        user = current_user(request)
        ctx = _get_help_feed_context(db_target, user)
        ctx.update(
            {
                "flash_error": None,
                "flash_success": None,
                "form_error": None,
                "form_problem_url": "",
                "form_note": "",
            }
        )
        return render(request, "help.html", ctx)

    @app.post("/help", response_class=HTMLResponse)
    async def help_create(
        request: Request,
        problem_url: str = Form(...),
        note: str = Form(""),
    ):
        user = current_user(request)
        if not user or not user["is_verified"]:
            return RedirectResponse("/login", status_code=303)

        parsed = parse_problem_input(problem_url)
        clean_note = note.strip() or None
        if not parsed:
            ctx = _get_help_feed_context(db_target, user)
            ctx.update(
                {
                    "flash_error": None,
                    "flash_success": None,
                    "form_error": "Enter a valid Codeforces problem link (e.g. https://codeforces.com/problemset/problem/1234/A).",
                    "form_problem_url": problem_url,
                    "form_note": note,
                }
            )
            return render(request, "help.html", ctx, status_code=400)

        problem_key, contest_id, problem_index, canonical_url = parsed
        conn = get_connection(db_target)
        try:
            prob = conn.execute(
                "SELECT name FROM problems WHERE problem_key = ?", (problem_key,)
            ).fetchone()
        finally:
            conn.close()

        problem_name = (
            f"{contest_id}{problem_index} — {prob['name']}"
            if prob and prob["name"]
            else (f"{contest_id}{problem_index}" if contest_id > 0 else problem_key)
        )
        with db_session(db_target) as tx:
            tx.execute(
                """
                INSERT INTO help_requests (asker_id, problem_key, problem_url, problem_name, note, status, created_at)
                VALUES (?, ?, ?, ?, ?, 'open', ?)
                """,
                (int(user["id"]), problem_key, canonical_url, problem_name, clean_note, utc_now_iso()),
            )
        return RedirectResponse("/help", status_code=303)

    @app.post("/help/{request_id}/offer", response_class=HTMLResponse)
    async def help_offer(
        request: Request,
        request_id: int,
        message: str = Form(""),
    ):
        user = current_user(request)
        if not user or not user["is_verified"]:
            return RedirectResponse("/login", status_code=303)
        helper_id = int(user["id"])

        conn = get_connection(db_target)
        try:
            hr = conn.execute("SELECT * FROM help_requests WHERE id = ?", (request_id,)).fetchone()
            if not hr or hr["status"] != "open":
                return _render_help_response(
                    request, user, flash_error="This help request is not open.", status_code=400
                )
            if int(hr["asker_id"]) == helper_id:
                return _render_help_response(
                    request, user, flash_error="You cannot offer help on your own request.", status_code=400
                )
            solved = conn.execute(
                "SELECT 1 FROM solves WHERE user_id = ? AND problem_key = ?",
                (helper_id, hr["problem_key"]),
            ).fetchone()
            if not solved:
                return _render_help_response(
                    request,
                    user,
                    flash_error="Only members who solved this problem can offer help.",
                    status_code=403,
                )
        finally:
            conn.close()

        clean_msg = message.strip() or None
        with db_session(db_target) as tx:
            tx.execute(
                """
                INSERT INTO help_offers (request_id, helper_id, message, status, created_at)
                VALUES (?, ?, ?, 'pending', ?)
                ON CONFLICT DO NOTHING
                """,
                (request_id, helper_id, clean_msg, utc_now_iso()),
            )
        return _render_help_response(request, user, flash_success="Help offer posted!")

    @app.post("/help/{request_id}/offers/{offer_id}/confirm", response_class=HTMLResponse)
    async def help_confirm(request: Request, request_id: int, offer_id: int):
        user = current_user(request)
        if not user or not user["is_verified"]:
            return RedirectResponse("/login", status_code=303)
        asker_id = int(user["id"])

        conn = get_connection(db_target)
        try:
            hr = conn.execute("SELECT * FROM help_requests WHERE id = ?", (request_id,)).fetchone()
            offer = conn.execute(
                "SELECT * FROM help_offers WHERE id = ? AND request_id = ?",
                (offer_id, request_id),
            ).fetchone()
        finally:
            conn.close()

        if not hr or not offer:
            return _render_help_response(
                request, user, flash_error="Help request or offer not found.", status_code=404
            )
        if int(hr["asker_id"]) != asker_id:
            return _render_help_response(
                request, user, flash_error="Only the asker can confirm a helper.", status_code=403
            )
        if hr["status"] != "open":
            return _render_help_response(
                request, user, flash_error="This help request is already closed.", status_code=400
            )
        helper_id = int(offer["helper_id"])
        if helper_id == asker_id:
            return _render_help_response(
                request, user, flash_error="Self-help cannot be rewarded.", status_code=400
            )

        now_iso = utc_now_iso()
        week_start, _ = get_week_start_info()
        rewarded = False
        with db_session(db_target) as tx:
            cur = tx.execute(
                """
                INSERT INTO help_rewards (
                    helper_id, asker_id, problem_key, offer_id, points, week_start, awarded_at
                ) VALUES (?, ?, ?, ?, 2, ?, ?)
                ON CONFLICT DO NOTHING
                """,
                (helper_id, asker_id, hr["problem_key"], offer_id, week_start, now_iso),
            )
            rewarded = cur.rowcount > 0
            tx.execute(
                "UPDATE help_offers SET status = 'confirmed', confirmed_at = ? WHERE id = ?",
                (now_iso, offer_id),
            )
            tx.execute(
                "UPDATE help_requests SET status = 'resolved', resolved_at = ? WHERE id = ?",
                (now_iso, request_id),
            )

        msg = (
            "Helper confirmed (+2 pts awarded)!"
            if rewarded
            else "Confirmed! (This helper was already rewarded for helping you on this problem.)"
        )
        return _render_help_response(request, user, flash_success=msg)

    @app.post("/help/{request_id}/close", response_class=HTMLResponse)
    async def help_close(request: Request, request_id: int):
        user = current_user(request)
        if not user or not user["is_verified"]:
            return RedirectResponse("/login", status_code=303)
        conn = get_connection(db_target)
        try:
            hr = conn.execute("SELECT * FROM help_requests WHERE id = ?", (request_id,)).fetchone()
        finally:
            conn.close()
        if not hr:
            return _render_help_response(request, user, flash_error="Request not found.", status_code=404)
        if int(hr["asker_id"]) != int(user["id"]):
            return _render_help_response(
                request, user, flash_error="Only the asker can close this request.", status_code=403
            )
        with db_session(db_target) as tx:
            tx.execute(
                "UPDATE help_requests SET status = 'closed', resolved_at = ? WHERE id = ? AND status = 'open'",
                (utc_now_iso(), request_id),
            )
        return _render_help_response(request, user, flash_success="Help request closed.")

    def _render_sheet_container(
        request: Request,
        user: Any,
        selected_week: str,
        flash_error: str | None = None,
        flash_success: str | None = None,
        status_code: int = 200,
    ):
        ctx = _get_sheet_context(db_target, selected_week, user)
        ctx.update({"flash_error": flash_error, "flash_success": flash_success})
        if request.headers.get("HX-Request"):
            return render(request, "partials/sheet_list.html", ctx, status_code=status_code)
        if status_code == 200 and not flash_error:
            return RedirectResponse(f"/sheet?week={selected_week}", status_code=303)
        return render(request, "sheet.html", ctx, status_code=status_code)

    @app.get("/sheet", response_class=HTMLResponse)
    async def sheet_page(request: Request, week: str | None = None):
        current_week, _ = get_week_start_info()
        selected_week = (week or current_week).strip()
        user = current_user(request)
        ctx = _get_sheet_context(db_target, selected_week, user)
        ctx.update({"flash_error": None, "flash_success": None})
        return render(request, "sheet.html", ctx)

    @app.post("/sheet/refresh-problemset", response_class=HTMLResponse)
    async def sheet_refresh_problemset(request: Request):
        user = current_user(request)
        if not is_admin_user(user, cfg):
            return HTMLResponse('<div class="alert alert-error">Admin access required.</div>', status_code=403)
        client: CodeforcesClient = request.app.state.cf_client
        try:
            count = await _sync_public_problemset(db_target, client)
        except CodeforcesAPIError as exc:
            return HTMLResponse(
                f'<div class="alert alert-error">Could not sync problemset: {exc}</div>',
                status_code=502,
            )
        if request.headers.get("HX-Request"):
            return HTMLResponse(
                f'<div class="alert alert-success">Synced {count} public problems from Codeforces.</div>'
            )
        return RedirectResponse("/sheet", status_code=303)

    @app.get("/sheet/search", response_class=HTMLResponse)
    async def sheet_search(request: Request, q: str = "", week: str | None = None):
        user = current_user(request)
        if not is_admin_user(user, cfg):
            return HTMLResponse('<div class="alert alert-error">Admin access required.</div>', status_code=403)
        current_week, _ = get_week_start_info()
        selected_week = (week or current_week).strip()
        query = q.strip()

        conn = get_connection(db_target)
        try:
            total_cached = conn.execute("SELECT COUNT(*) FROM problems").fetchone()[0]
        finally:
            conn.close()

        if total_cached == 0:
            client: CodeforcesClient = request.app.state.cf_client
            try:
                await _sync_public_problemset(db_target, client)
            except CodeforcesAPIError as exc:
                return templates.TemplateResponse(
                    request,
                    "partials/problemset_search.html",
                    {"request": request, "error": f"Failed to fetch public problemset: {exc}", "results": []},
                )

        like = f"%{query}%"
        conn = get_connection(db_target)
        try:
            rows = conn.execute(
                """
                SELECT problem_key, contest_id, problem_index, name, rating
                FROM problems
                WHERE contest_id > 0 AND contest_id < 100000
                  AND (
                    LOWER(problem_key) LIKE LOWER(?)
                    OR LOWER(REPLACE(problem_key, '-', '')) LIKE LOWER(?)
                    OR LOWER(name) LIKE LOWER(?)
                    OR LOWER(tags) LIKE LOWER(?)
                    OR CAST(rating AS TEXT) = ?
                  )
                ORDER BY contest_id DESC, problem_index ASC
                LIMIT 20
                """,
                (like, like, like, like, query),
            ).fetchall()
        finally:
            conn.close()

        results = [
            {
                "problem_key": r["problem_key"],
                "name": r["name"],
                "rating": r["rating"],
                "problem_url": _cf_problem_url(
                    int(r["contest_id"]), str(r["problem_index"]), str(r["problem_key"])
                ),
            }
            for r in rows
        ]
        return templates.TemplateResponse(
            request,
            "partials/problemset_search.html",
            {"request": request, "error": None, "results": results, "selected_week": selected_week},
        )

    @app.post("/sheet/add", response_class=HTMLResponse)
    async def sheet_add(
        request: Request,
        problem_input: str = Form(...),
        week: str = Form(""),
    ):
        current_week, _ = get_week_start_info()
        selected_week = week.strip() or current_week
        user = current_user(request)
        if not is_admin_user(user, cfg):
            return _render_sheet_container(
                request, user, selected_week, flash_error="Admin access required.", status_code=403
            )

        parsed = parse_problem_input(problem_input)
        if not parsed:
            return _render_sheet_container(
                request,
                user,
                selected_week,
                flash_error="Invalid problem link or code (use e.g. 4A or a Codeforces problem URL).",
                status_code=400,
            )

        problem_key, _cid, _idx, _url = parsed
        conn = get_connection(db_target)
        try:
            prob = conn.execute(
                "SELECT problem_key FROM problems WHERE problem_key = ?", (problem_key,)
            ).fetchone()
        finally:
            conn.close()

        if not prob:
            client: CodeforcesClient = request.app.state.cf_client
            try:
                await _sync_public_problemset(db_target, client)
            except CodeforcesAPIError as exc:
                return _render_sheet_container(
                    request,
                    user,
                    selected_week,
                    flash_error=f"Could not fetch public problemset: {exc}",
                    status_code=502,
                )
            conn = get_connection(db_target)
            try:
                prob = conn.execute(
                    "SELECT problem_key FROM problems WHERE problem_key = ?", (problem_key,)
                ).fetchone()
            finally:
                conn.close()

        if not prob:
            return _render_sheet_container(
                request,
                user,
                selected_week,
                flash_error=f"Problem {problem_key} was not found in the public problemset.",
                status_code=404,
            )

        with db_session(db_target) as tx:
            max_order = tx.execute(
                "SELECT COALESCE(MAX(sort_order), 0) FROM sheet_problems WHERE week_start = ?",
                (selected_week,),
            ).fetchone()[0]
            tx.execute(
                """
                INSERT INTO sheet_problems (week_start, problem_key, sort_order, added_by, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT DO NOTHING
                """,
                (selected_week, problem_key, int(max_order) + 1, int(user["id"]), utc_now_iso()),
            )
        return _render_sheet_container(
            request, user, selected_week, flash_success=f"Added {problem_key} to week {selected_week}."
        )

    @app.post("/sheet/remove", response_class=HTMLResponse)
    async def sheet_remove(
        request: Request,
        problem_key: str = Form(...),
        week: str = Form(""),
    ):
        current_week, _ = get_week_start_info()
        selected_week = week.strip() or current_week
        user = current_user(request)
        if not is_admin_user(user, cfg):
            return _render_sheet_container(
                request, user, selected_week, flash_error="Admin access required.", status_code=403
            )

        with db_session(db_target) as tx:
            tx.execute(
                "DELETE FROM sheet_problems WHERE week_start = ? AND problem_key = ?",
                (selected_week, problem_key.strip()),
            )
        return _render_sheet_container(
            request, user, selected_week, flash_success=f"Removed {problem_key} from sheet."
        )

    return app


app = create_app()
