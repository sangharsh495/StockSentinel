"""
Short-lived copies of GET /api responses.

- Fresh copy (under FRESH_SECONDS old): served without touching the database,
  so people opening the app don't keep waking it (the database has a monthly
  compute allowance).
- Stale copy (up to STALE_SECONDS old): served only when the live answer fails
  (5xx, e.g. database offline), marked with X-Data-Stale, so the app keeps
  showing the last good data instead of an error.
"""

import time
from collections import OrderedDict

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

FRESH_SECONDS = 60
STALE_SECONDS = 3 * 24 * 3600
MAX_ENTRIES = 600
MAX_BODY_BYTES = 1_500_000
# Per-device data must reflect a change at once; status must be live.
SKIP_PREFIXES = ("/api/watchlist", "/api/system/status", "/api/register-device", "/api/unregister-device")


class ResponseCacheMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, fresh_seconds: float = FRESH_SECONDS, stale_seconds: float = STALE_SECONDS):
        super().__init__(app)
        self.fresh, self.stale = fresh_seconds, stale_seconds
        self.store: "OrderedDict[str, tuple]" = OrderedDict()

    def _key(self, request: Request) -> str:
        return request.url.path + ("?" + request.url.query if request.url.query else "")

    def _served(self, entry, stale: bool) -> Response:
        saved_at, status, body, media = entry
        headers = {"X-Data-Age-Seconds": str(int(time.time() - saved_at))}
        if stale:
            headers["X-Data-Stale"] = "true"
        return Response(content=body, status_code=status, media_type=media, headers=headers)

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if request.method != "GET" or not path.startswith("/api/") or path.startswith(SKIP_PREFIXES):
            return await call_next(request)
        key = self._key(request)
        entry = self.store.get(key)
        now = time.time()
        if entry and now - entry[0] < self.fresh:
            self.store.move_to_end(key)
            return self._served(entry, stale=False)

        response = await call_next(request)
        if response.status_code >= 500:
            if entry and now - entry[0] < self.stale:
                return self._served(entry, stale=True)
            return response
        if response.status_code != 200:
            return response
        body = b"".join([chunk async for chunk in response.body_iterator])
        if len(body) <= MAX_BODY_BYTES:
            self.store[key] = (now, 200, body, response.media_type or "application/json")
            self.store.move_to_end(key)
            while len(self.store) > MAX_ENTRIES:
                self.store.popitem(last=False)
        headers = {k: v for k, v in response.headers.items() if k.lower() != "content-length"}
        return Response(content=body, status_code=200, headers=headers, media_type=response.media_type)
