from __future__ import annotations

import re
from urllib.parse import urlparse

_CONTEST_RE = re.compile(r"^/(?:contest|problemset/problem|gym)/(\d+)(?:/problem)?/([A-Za-z0-9]+)/?$")
_PROBLEMSET_RE = re.compile(r"^/problemset/problem/(\d+)/([A-Za-z0-9]+)/?$")
_CONTEST_PROB_RE = re.compile(r"^/(?:contest|gym)/(\d+)/problem/([A-Za-z0-9]+)/?$")
_GROUP_PROB_RE = re.compile(r"^/group/([A-Za-z0-9]+)/contest/(\d+)/problem/([A-Za-z0-9]+)/?$")
_ACMSGURU_RE = re.compile(r"^/problemsets/acmsguru/problem/\d+/([A-Za-z0-9]+)/?$")
_SHORT_CODE_RE = re.compile(r"^(\d+)\s*[-/]?\s*([A-Za-z][A-Za-z0-9]*)$")


def parse_problem_input(raw: str) -> tuple[str, int, str, str] | None:
    """Parse a Codeforces problem URL or short code (e.g. 1234A) into
    (problem_key, contest_id, problem_index, canonical_url).
    Returns None if invalid.
    """
    text = raw.strip()
    if not text:
        return None

    short_match = _SHORT_CODE_RE.match(text)
    if short_match:
        contest_id = int(short_match.group(1))
        index = short_match.group(2).upper()
        url = (
            f"https://codeforces.com/gym/{contest_id}/problem/{index}"
            if contest_id >= 100000
            else f"https://codeforces.com/problemset/problem/{contest_id}/{index}"
        )
        return f"{contest_id}-{index}", contest_id, index, url

    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or "codeforces.com" not in (parsed.netloc or "").lower():
        return None

    path = parsed.path
    group_match = _GROUP_PROB_RE.match(path)
    if group_match:
        group_id = group_match.group(1)
        contest_id = int(group_match.group(2))
        index = group_match.group(3).upper()
        canonical_url = f"https://codeforces.com/group/{group_id}/contest/{contest_id}/problem/{index}"
        return f"{contest_id}-{index}", contest_id, index, canonical_url

    m = _PROBLEMSET_RE.match(path) or _CONTEST_PROB_RE.match(path)
    if m:
        contest_id = int(m.group(1))
        index = m.group(2).upper()
        is_gym = path.startswith("/gym/") or contest_id >= 100000
        canonical_url = (
            f"https://codeforces.com/gym/{contest_id}/problem/{index}"
            if is_gym
            else f"https://codeforces.com/problemset/problem/{contest_id}/{index}"
        )
        return f"{contest_id}-{index}", contest_id, index, canonical_url

    guru_match = _ACMSGURU_RE.match(path)
    if guru_match:
        index = guru_match.group(1).upper()
        canonical_url = f"https://codeforces.com/problemsets/acmsguru/problem/99999/{index}"
        return f"acmsguru-{index}", 0, index, canonical_url

    return None
