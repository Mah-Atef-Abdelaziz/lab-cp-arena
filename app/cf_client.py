from __future__ import annotations

import asyncio
import time
from email.utils import parsedate_to_datetime
from typing import Any

import httpx


class CodeforcesAPIError(Exception):
    """Raised when the Codeforces API returns an error or cannot be reached."""


class CodeforcesClient:
    """Async Codeforces API client enforcing at least 2 seconds between requests."""

    def __init__(
        self,
        base_url: str = "https://codeforces.com/api",
        min_interval_seconds: float = 2.1,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_seconds: float = 15.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.min_interval_seconds = max(2.0, min_interval_seconds)
        self._lock = asyncio.Lock()
        self._last_request_at: float | None = None
        self._clock_offset_seconds: float | None = None
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            transport=transport,
            timeout=timeout_seconds,
        )

    def server_now_ts(self) -> int:
        """Return current UTC epoch seconds adjusted to the Codeforces server Date header if seen."""
        if self._clock_offset_seconds is not None:
            return int(time.time() + self._clock_offset_seconds)
        return int(time.time())

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _request(self, method: str, params: dict[str, Any] | None = None) -> Any:
        async with self._lock:
            if self._last_request_at is not None:
                elapsed = time.monotonic() - self._last_request_at
                wait_for = self.min_interval_seconds - elapsed
                if wait_for > 0:
                    await asyncio.sleep(wait_for)
            try:
                response = await self._client.get(f"/{method}", params=params or {})
            except httpx.HTTPError as exc:
                self._last_request_at = time.monotonic()
                raise CodeforcesAPIError(f"Network error calling {method}: {exc}") from exc
            self._last_request_at = time.monotonic()

        date_header = response.headers.get("date")
        if date_header:
            try:
                server_dt = parsedate_to_datetime(date_header)
                self._clock_offset_seconds = server_dt.timestamp() - time.time()
            except (TypeError, ValueError):
                pass

        try:
            payload = response.json()
        except ValueError as exc:
            raise CodeforcesAPIError(
                f"Invalid JSON from {method} (HTTP {response.status_code})"
            ) from exc

        if response.status_code >= 400 or payload.get("status") != "OK":
            comment = payload.get("comment") or f"HTTP {response.status_code}"
            raise CodeforcesAPIError(f"Codeforces API {method} failed: {comment}")

        return payload.get("result")

    async def get_user_status(
        self, handle: str, from_index: int = 1, count: int = 100
    ) -> list[dict[str, Any]]:
        result = await self._request(
            "user.status",
            params={"handle": handle, "from": from_index, "count": count},
        )
        return list(result or [])

    async def get_user_rating(self, handle: str) -> list[dict[str, Any]]:
        result = await self._request("user.rating", params={"handle": handle})
        return list(result or [])

    async def get_user_info(self, handles: list[str]) -> list[dict[str, Any]]:
        result = await self._request(
            "user.info",
            params={"handles": ";".join(handles)},
        )
        return list(result or [])

    async def get_problemset_problems(
        self, tags: list[str] | None = None
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        params: dict[str, Any] = {}
        if tags:
            params["tags"] = ";".join(tags)
        result = await self._request("problemset.problems", params=params)
        problems = list((result or {}).get("problems") or [])
        stats = list((result or {}).get("problemStatistics") or [])
        return problems, stats
