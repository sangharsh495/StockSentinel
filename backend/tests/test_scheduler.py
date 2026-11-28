"""Scheduled jobs run on the app's own event loop (the DB pool lives there)."""

import asyncio
import os
import sys
import threading

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.scheduler import jobs  # noqa: E402


def test_job_from_worker_thread_runs_on_main_loop():
    async def main():
        jobs.set_main_loop(asyncio.get_running_loop())
        seen = {}

        async def job():
            seen["loop"] = asyncio.get_running_loop()

        t = threading.Thread(target=jobs._run_async, args=(job(),))
        t.start()
        while t.is_alive():
            await asyncio.sleep(0.01)
        return seen.get("loop") is asyncio.get_running_loop()

    try:
        assert asyncio.run(main())
    finally:
        jobs.set_main_loop(None)


def test_every_schedule_runs_in_indian_time():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from apscheduler.triggers.cron import CronTrigger

    ist = ZoneInfo("Asia/Kolkata")
    sched = jobs.create_scheduler()
    crons = {j.id: j.trigger for j in sched.get_jobs() if isinstance(j.trigger, CronTrigger)}
    assert crons
    for jid, trig in crons.items():
        assert str(trig.timezone) == "Asia/Kolkata", jid
    # Thursday 8:00 AM IST: next live NSE price fetch is 9:00 IST the same morning, not 14:30.
    start = datetime(2026, 11, 5, 8, 0, tzinfo=ist)
    nxt = crons["nse_stocks"].get_next_fire_time(None, start).astimezone(ist)
    assert (nxt.date(), nxt.hour, nxt.minute) == (start.date(), 9, 0)
    # Friday's US close (2:30 AM IST Saturday) is fetched early Saturday morning IST.
    sat = datetime(2026, 11, 7, 0, 5, tzinfo=ist)
    late = crons["us_stocks_late"].get_next_fire_time(None, sat).astimezone(ist)
    assert late.date() == sat.date() and (late.hour, late.minute) == (2, 40)



def test_database_awake_hours_fit_the_free_plan():
    """
    Neon's free plan allows about 100 compute-hours a month and sleeps after
    5 idle minutes. Count how long the schedule keeps it awake (each run keeps
    it up ~6 minutes) over 4 weeks; at 0.25 CU that must leave room for the
    nightly training and people using the app.
    """
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from apscheduler.triggers.cron import CronTrigger

    ist = ZoneInfo("Asia/Kolkata")
    start = datetime(2026, 11, 2, 0, 0, tzinfo=ist)       # a Monday
    end = start + timedelta(days=28)
    fires = []
    for j in jobs.create_scheduler().get_jobs():
        if not isinstance(j.trigger, CronTrigger):
            continue
        t = j.trigger.get_next_fire_time(None, start)
        while t and t < end:
            fires.append(t)
            t = j.trigger.get_next_fire_time(t, t + timedelta(seconds=1))
    fires.sort()
    awake, until = timedelta(0), None
    for t in fires:
        stop = t + timedelta(minutes=6)
        if until is None or t > until:
            awake += stop - t
        elif stop > until:
            awake += stop - until
        until = max(until or stop, stop)
    hours = awake.total_seconds() / 3600
    assert hours < 260, f"schedule keeps the database awake {hours:.0f} h per 4 weeks"
    # and it is not awake around the clock any more (it was ~650 h)
    assert hours > 100   # market hours alone are ~140 h
