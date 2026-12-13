"""
Is every model and data job up to date?

    python scripts/freshness.py --guard     # used by the nightly workflow: skip if tonight's run already happened
    python scripts/freshness.py --check     # morning health check: exit 1 (GitHub emails the owner) if anything is stale

Reads the database directly (DATABASE_URL), so it works even if the API
server is asleep.
"""

import argparse
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "backend"))

# model_key -> how often it must be refreshed ("daily" = every weekday, "weekly")
MODELS = {
    "stock_report_card": "daily", "dividend_income": "daily", "market_scanner": "daily",
    "price_ranges": "daily", "stock_swing": "daily", "stock_investor_factor": "daily",
    "market_5d": "daily", "data_quality": "daily", "ipo_listing": "daily",
    "stock_day": "daily", "market_day": "daily", "analyst_consensus": "daily",
    "multibagger_radar": "weekly", "analyst_panel": "weekly",
}
# background jobs on the API server -> max age in hours
JOBS = {"nse_eod": 30, "bse_stocks": 30, "news_fetch": 6, "indices": 26, "ipos_india": 30}
# the data itself (a job can "succeed" and still save nothing) -> max age in hours
DATA = {
    "NSE stock prices": ("SELECT MAX(last_updated) FROM stocks WHERE exchange = 'NSE' AND market = 'IN'", 40),
    "IPO list": ("SELECT MAX(updated_at) FROM ipos WHERE market = 'IN'", 30),
}


def last_weekday_close(now: datetime) -> datetime:
    """The most recent weekday 12:00 UTC (5:30 PM IST, after NSE closes) that is at least 14 hours ago."""
    t = (now - timedelta(hours=14)).replace(hour=12, minute=0, second=0, microsecond=0)
    if t > now - timedelta(hours=14):
        t -= timedelta(days=1)
    while t.weekday() >= 5:
        t -= timedelta(days=1)
    return t


def latest_close(now: datetime) -> datetime:
    """The most recent weekday NSE close (10:00 UTC) at or before `now`."""
    close = now.replace(hour=10, minute=0, second=0, microsecond=0)
    if close > now:
        close -= timedelta(days=1)
    while close.weekday() >= 5:
        close -= timedelta(days=1)
    return close


async def status():
    from app.database import close_pool, create_pool, fetch

    await create_pool()
    try:
        models = {r["model_key"]: r["t"] for r in await fetch(
            "SELECT model_key, MAX(trained_at) AS t FROM quant_model_runs GROUP BY model_key")}
        jobs = {r["job_name"]: r["t"] for r in await fetch(
            "SELECT job_name, MAX(finished_at) AS t FROM job_runs WHERE status = 'success' GROUP BY job_name")}
        data = {}
        for name, (sql, _) in DATA.items():
            rows = await fetch(sql)
            data[name] = list(rows[0].values())[0] if rows else None
    finally:
        await close_pool()
    return models, jobs, data


def main(args):
    now = datetime.now(timezone.utc)
    try:
        models, jobs, data = asyncio.run(status())
    except Exception as e:
        from app.database import explain_db_error
        why = explain_db_error(e)
        print(f"::error::Database unreachable: {why}")
        if args.guard:          # can't tell, so let tonight's run try (it fails with the same reason)
            if os.environ.get("GITHUB_OUTPUT"):
                with open(os.environ["GITHUB_OUTPUT"], "a") as f:
                    f.write("done=false\n")
            return 0
        return 1
    if args.guard:
        # Done if the report cards were trained after the latest finished session's close
        # (10:00 UTC on a weekday). A schedule that fires many hours late, next morning,
        # then sees last night's run and does not retrain mid-session on the same data.
        close = latest_close(now)
        t = models.get("stock_report_card")
        done = t is not None and t >= close
        print(f"report cards last trained {t}; already done today: {done}")
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a") as f:
                f.write(f"done={'true' if done else 'false'}\n")
        return 0

    due = last_weekday_close(now)
    problems = []
    for key, freq in MODELS.items():
        t = models.get(key)
        limit = due - timedelta(days=7) if freq == "weekly" else due
        state = "MISSING" if t is None else ("STALE" if t < limit else "ok")
        print(f"{state:8s} model {key:24s} last trained {t}")
        if state != "ok":
            problems.append(key)
    for job, hours in JOBS.items():
        t = jobs.get(job)
        state = "MISSING" if t is None else ("STALE" if t < now - timedelta(hours=hours) else "ok")
        print(f"{state:8s} job   {job:24s} last success {t}")
        if state != "ok":
            problems.append(job)
    for name, (_, hours) in DATA.items():
        t = data.get(name)
        state = "MISSING" if t is None else ("STALE" if t < now - timedelta(hours=hours) else "ok")
        print(f"{state:8s} data  {name:24s} newest {t}")
        if state != "ok":
            problems.append(name)
    if problems:
        print(f"::error::Out of date: {', '.join(problems)}")
        return 1
    print("Everything is up to date.")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--guard", action="store_true")
    g.add_argument("--check", action="store_true")
    sys.exit(main(ap.parse_args()))
