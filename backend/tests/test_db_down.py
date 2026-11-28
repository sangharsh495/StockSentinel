"""When the database is offline the API says so (503) and keeps serving the last good data."""

import os
import sys

import asyncpg
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.response_cache import ResponseCacheMiddleware  # noqa: E402


def _app(state):
    app = FastAPI()

    @app.get("/api/thing")
    async def thing():
        if state["down"]:
            raise asyncpg.exceptions.InsufficientResourcesError("exceeded the quota")
        state["calls"] += 1
        return {"value": state["calls"]}

    @app.get("/api/watchlist/abc12345")
    async def wl():
        state["calls"] += 1
        return {"value": state["calls"]}

    from app.main import _database_unavailable
    app.add_exception_handler(asyncpg.PostgresError, _database_unavailable)
    return app


def test_recent_copy_saves_a_database_call_and_stale_copy_covers_an_outage():
    state = {"down": False, "calls": 0}
    app = _app(state)
    app.add_middleware(ResponseCacheMiddleware, fresh_seconds=60, stale_seconds=3600)
    c = TestClient(app)
    assert c.get("/api/thing").json() == {"value": 1}
    r = c.get("/api/thing")                      # within a minute: served from the copy
    assert r.json() == {"value": 1} and state["calls"] == 1 and "x-data-stale" not in r.headers
    # per-device data is never cached
    c.get("/api/watchlist/abc12345"); c.get("/api/watchlist/abc12345")
    assert state["calls"] == 3


def test_outage_serves_last_good_copy_marked_stale_else_clear_503():
    state = {"down": False, "calls": 0}
    app = _app(state)
    app.add_middleware(ResponseCacheMiddleware, fresh_seconds=0, stale_seconds=3600)
    c = TestClient(app)
    assert c.get("/api/thing").status_code == 200
    state["down"] = True
    r = c.get("/api/thing")
    assert r.status_code == 200 and r.json() == {"value": 1} and r.headers["x-data-stale"] == "true"
    r = c.get("/api/thing?other=1")              # never fetched before: honest 503
    assert r.status_code == 503 and r.json()["reason"] == "database_unavailable"
