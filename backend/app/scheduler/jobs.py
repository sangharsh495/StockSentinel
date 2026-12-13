"""
APScheduler Job Definitions — all scheduled data collection tasks.

Schedule overview:
- Every 5 min during India market (9:15-15:30 IST): NSE/BSE prices
- Every 5 min during US market (9:30-16:00 ET): US prices
- Every 15 min: Market indices
- Every 30 min: News + sentiment
- Every 2 hours: Dividends + IPOs
- Daily at 6 AM IST: Push notification alerts
- Daily at 2 AM IST: Cleanup old data
"""

import logging
import asyncio
import concurrent.futures
from typing import Optional
from datetime import datetime
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

logger = logging.getLogger(__name__)


# The server's event loop. The database pool belongs to it, so every job's
# coroutine must run on it. Jobs are started from APScheduler's worker
# threads, which have no event loop of their own; creating a new loop there
# (the old behaviour) made every database call fail silently.
_MAIN_LOOP: Optional[asyncio.AbstractEventLoop] = None


def set_main_loop(loop: asyncio.AbstractEventLoop) -> None:
    global _MAIN_LOOP
    _MAIN_LOOP = loop


def _run_async(coro, timeout: float = 1800):
    """Run an async job on the server's main event loop and wait for it."""
    loop = _MAIN_LOOP
    if loop is None or not loop.is_running():
        # Not inside the web server (e.g. a script): run on a private loop.
        asyncio.run(coro)
        return
    future = asyncio.run_coroutine_threadsafe(coro, loop)
    try:
        future.result(timeout=timeout)
    except concurrent.futures.TimeoutError:
        # Stop it, or the stuck run keeps going and the next runs pile up behind it.
        future.cancel()
        logger.error(f"Scheduled job ran over {timeout:.0f}s and was cancelled")
    except Exception:
        logger.exception("Scheduled job failed")


async def _log_job(job_name: str, func):
    """Run a job and log its execution."""
    from app.database import execute
    started = datetime.utcnow()
    try:
        result = await func()
        await execute(
            """
            INSERT INTO job_runs (job_name, status, records_processed, started_at, finished_at)
            VALUES ($1, $2, $3, $4, NOW())
            """,
            # a job that reports 0 records fetched nothing: record it as 'empty', not 'success'
            job_name, "empty" if result == 0 and isinstance(result, int) else "success", result or 0, started,
        )
    except Exception as e:
        logger.error(f"Job {job_name} failed: {e}")
        try:
            await execute(
                """
                INSERT INTO job_runs (job_name, status, error_message, started_at, finished_at)
                VALUES ($1, 'failed', $2, $3, NOW())
                """,
                job_name, str(e)[:500], started,
            )
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Job wrappers (called by APScheduler)
# ---------------------------------------------------------------------------
def job_fetch_nse():
    """Delayed live NSE prices from Yahoo for the most-traded companies (market hours)."""
    async def _run():
        from app.scrapers.nse_prices import fetch_nse_intraday
        await _log_job("nse_stocks", fetch_nse_intraday)
    _run_async(_run())


def job_nse_eod(only_if_needed: bool = False):
    """End-of-day prices for every NSE company from NSE's public daily file."""
    async def _run():
        from app.scrapers.nse_prices import eod_needed, fetch_nse_eod
        if only_if_needed and not await eod_needed():
            return
        await _log_job("nse_eod", fetch_nse_eod)
    _run_async(_run())


def job_fetch_bse():
    """Fetch BSE India stock prices."""
    async def _run():
        from app.scrapers.bse_scraper import fetch_bse_stocks
        await _log_job("bse_stocks", fetch_bse_stocks)
    _run_async(_run())


def job_fetch_us():
    """Fetch US stock prices."""
    async def _run():
        from app.scrapers.us_scraper import fetch_us_prices
        await _log_job("us_stocks", fetch_us_prices)
    _run_async(_run())


def job_fetch_indices():
    """Fetch market indices."""
    async def _run():
        from app.scrapers.us_scraper import fetch_market_indices
        await _log_job("indices", fetch_market_indices)
    _run_async(_run())


def job_fetch_us_stock_list():
    """Fetch US stock list from Finnhub (daily)."""
    async def _run():
        from app.scrapers.us_scraper import fetch_us_stock_list
        await _log_job("us_stock_list", fetch_us_stock_list)
    _run_async(_run())


def job_fetch_news():
    """Fetch news from RSS feeds."""
    async def _run():
        from app.scrapers.news_scraper import fetch_news
        await _log_job("news_fetch", fetch_news)
    _run_async(_run())


def job_sentiment():
    """Run sentiment analysis on new headlines."""
    async def _run():
        from app.scrapers.sentiment import analyze_sentiment
        await _log_job("sentiment", analyze_sentiment)
    _run_async(_run())


def job_stock_impact():
    """Run ML stock impact analysis on new headlines."""
    async def _run():
        from app.ml.stock_impact_analyzer import run_stock_impact_analysis
        await _log_job("stock_impact", run_stock_impact_analysis)
    _run_async(_run())


def job_fetch_dividends():
    """Fetch dividend data."""
    async def _run():
        from app.scrapers.nse_scraper import fetch_nse_dividends
        await _log_job("dividends", fetch_nse_dividends)
    _run_async(_run())


def job_fetch_ipos():
    """Fetch IPO data."""
    async def _run():
        from app.scrapers.ipo_live import fetch_india_ipos_live
        from app.scrapers.ipo_scraper import fetch_us_ipos
        await _log_job("ipos_india", fetch_india_ipos_live)
        await _log_job("ipos_us", fetch_us_ipos)
    _run_async(_run())


def job_send_alerts():
    """Send push notification alerts for tomorrow's events."""
    async def _run():
        from app.notifications.fcm import send_dividend_alerts, send_ipo_alerts
        await send_dividend_alerts()
        await send_ipo_alerts()
    _run_async(_run())


def job_cleanup():
    """Clean up old data to keep DB small."""
    async def _run():
        from app.scrapers.news_scraper import cleanup_old_news
        from app.database import execute
        from app.config import settings
        await cleanup_old_news()
        # Clean old job logs
        await execute(
            "DELETE FROM job_runs WHERE started_at < NOW() - $1 * INTERVAL '1 day'",
            settings.JOB_LOG_RETENTION_DAYS,
        )
    _run_async(_run())


def job_fetch_fundamentals():
    """Fetch financial fundamentals for top stocks."""
    async def _run():
        from app.scrapers.fundamentals_scraper import fetch_fundamentals_batch
        await _log_job("fundamentals", lambda: fetch_fundamentals_batch(limit=100))
    _run_async(_run())


def job_backfill_price_history():
    """Backfill daily price history for top stocks."""
    async def _run():
        from app.scrapers.fundamentals_scraper import fundamentals_scraper
        from app.database import get_pool
        import yfinance as yf
        import asyncio

        pool = await get_pool()
        async with pool.acquire() as conn:
            stocks = await conn.fetch(
                """
                SELECT symbol, exchange FROM stocks
                WHERE is_active = TRUE AND current_price IS NOT NULL
                ORDER BY market_cap DESC NULLS LAST
                LIMIT 200
                """
            )

        count = 0
        for stock in stocks:
            try:
                sym = stock["symbol"]
                ex = stock["exchange"]
                yf_ticker = fundamentals_scraper._get_yf_ticker(sym, ex) if hasattr(fundamentals_scraper, '_get_yf_ticker') else f"{sym}.NS"

                # Simple yf_ticker resolution
                clean = sym.strip().upper()
                if ex.upper() == "NSE":
                    yf_ticker = f"{clean}.NS"
                elif ex.upper() == "BSE":
                    yf_ticker = f"{clean}.BO"
                else:
                    yf_ticker = clean

                loop = asyncio.get_event_loop()
                hist = await loop.run_in_executor(
                    None,
                    lambda t=yf_ticker: yf.Ticker(t).history(period="1mo", interval="1d")
                )

                if hist is None or hist.empty:
                    continue

                # Get stock_id
                async with pool.acquire() as conn:
                    stock_row = await conn.fetchrow(
                        "SELECT id FROM stocks WHERE UPPER(symbol) = $1 AND UPPER(exchange) = $2",
                        sym.upper(), ex.upper(),
                    )
                    stock_id = stock_row["id"] if stock_row else None

                    for idx, row in hist.iterrows():
                        trade_date = idx.date() if hasattr(idx, 'date') else idx
                        try:
                            await conn.execute(
                                """
                                INSERT INTO price_history
                                    (stock_id, symbol, exchange, trade_date,
                                     open_price, high_price, low_price, close_price, volume)
                                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                                ON CONFLICT (symbol, exchange, trade_date) DO UPDATE SET
                                    close_price = EXCLUDED.close_price,
                                    volume = EXCLUDED.volume
                                """,
                                stock_id, sym.upper(), ex.upper(), trade_date,
                                round(float(row["Open"]), 4),
                                round(float(row["High"]), 4),
                                round(float(row["Low"]), 4),
                                round(float(row["Close"]), 4),
                                int(row["Volume"]),
                            )
                            count += 1
                        except Exception:
                            pass

                await asyncio.sleep(1)  # Rate limit
            except Exception as e:
                logging.getLogger(__name__).debug(f"Price history failed for {stock['symbol']}: {e}")

        return count
    _run_async(_run())


def job_news_outcomes():
    """Measure how stocks actually moved after tagged news (feeds the news model)."""
    async def _run():
        from app.quant.news_events import update_news_outcomes
        await _log_job("news_outcomes", update_news_outcomes)
    _run_async(_run())


def job_live_watch():
    """Market hours: live prices for tonight's watchlist vs their 80% ranges."""
    async def _run():
        from app.quant.live_watch import refresh_live_watch
        await _log_job("live_watch", refresh_live_watch)
    _run_async(_run())


async def dispatch_workflow(workflow: str, ref: str = "master") -> int:
    """Start a GitHub Actions workflow now. Returns 1 if started, 0 if no token is set."""
    import httpx
    from app.config import settings
    if not settings.GH_DISPATCH_TOKEN:
        return 0
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.post(
            f"https://api.github.com/repos/{settings.GH_REPO}/actions/workflows/{workflow}/dispatches",
            headers={"Authorization": f"Bearer {settings.GH_DISPATCH_TOKEN}",
                     "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
            json={"ref": ref},
        )
    if r.status_code != 204:
        raise RuntimeError(f"GitHub refused to start {workflow}: HTTP {r.status_code} {r.text[:200]}")
    return 1


def job_start_nightly_training():
    """Start tonight's model training on GitHub right after the close data is out (needs GH_DISPATCH_TOKEN)."""
    from app.config import settings
    if not settings.GH_DISPATCH_TOKEN:      # nothing to do, and no reason to wake the database
        return

    async def _run():
        await _log_job("nightly_dispatch", lambda: dispatch_workflow("train-quant.yml"))
    _run_async(_run())


def job_news_cycle():
    """News, then sentiment, then stock impact, back to back in one database wake-up."""
    job_fetch_news()
    job_sentiment()
    job_stock_impact()


def job_us_window():
    """US prices and the index board together."""
    job_fetch_us()
    job_fetch_indices()


# ---------------------------------------------------------------------------
# Scheduler factory
# ---------------------------------------------------------------------------
IST_ZONE = "Asia/Kolkata"


def _cron(**fields) -> CronTrigger:
    """A cron schedule in Indian time. CronTrigger ignores the scheduler's time zone
    and would otherwise use the server clock (UTC on Render), 5.5 hours off."""
    return CronTrigger(timezone=IST_ZONE, **fields)


def create_scheduler() -> BackgroundScheduler:
    """Create and configure the APScheduler instance."""
    scheduler = BackgroundScheduler(
        timezone=IST_ZONE,
        job_defaults={
            "coalesce": True,  # Merge missed runs
            "max_instances": 1,  # No overlapping
            "misfire_grace_time": 300,  # 5 min grace
        },
    )

    # The database (Neon free plan) has a monthly compute allowance and sleeps after
    # 5 idle minutes. Polling around the clock kept it awake 24/7 and used the
    # whole month by the 24th. So every job runs inside a few "wake windows";
    # between them nothing touches the database and it can sleep.
    #   weekdays: market 9:00-15:45, 16:00, 7:00, 18:45-19:00, 20:15, 21:15, 23:00, 2:40-3:00
    #   weekends: 8:00, 13:00, 18:00, 22:00
    def add(func, trigger, jid, name, **kw):
        scheduler.add_job(func, trigger, id=jid, name=name, **kw)

    # --- Market window (Mon-Fri 9:00-15:45 IST) ---
    add(job_fetch_nse, _cron(minute="*/5", hour="9-15", day_of_week="mon-fri"), "nse_stocks",
        "NSE live prices")
    add(job_live_watch, _cron(minute="*/15", hour="9-15", day_of_week="mon-fri"), "live_watch",
        "Live watchlist tracking")
    add(job_fetch_indices, _cron(minute="1,16,31,46", hour="9-15", day_of_week="mon-fri"), "indices",
        "Market indices")
    add(job_news_cycle, _cron(minute="3,33", hour="9-15", day_of_week="mon-fri"), "news_market",
        "News, sentiment and impact (market hours)")
    add(job_fetch_ipos, _cron(hour="10,14", minute="30", day_of_week="mon-fri"), "ipos",
        "IPO list")

    # --- Just after the close (16:00) ---
    add(job_fetch_indices, _cron(hour="16", minute="0", day_of_week="mon-fri"), "indices_close",
        "Closing indices")
    add(job_news_outcomes, _cron(hour="16", minute="2", day_of_week="mon-fri"), "news_outcomes",
        "News outcome measurement")

    # --- Morning (7:00, every day) ---
    add(job_news_cycle, _cron(hour="7", minute="0"), "news_morning", "News (morning)")
    add(job_send_alerts, _cron(hour="7", minute="5"), "alerts", "Push alerts")

    # --- Evening: official end-of-day files (18:45, retry 21:15) ---
    add(job_nse_eod, _cron(hour="18,21", minute="45,15", day_of_week="mon-fri"), "nse_eod",
        "NSE end-of-day prices")
    add(job_fetch_bse, _cron(hour="18,21", minute="47,17", day_of_week="mon-fri"), "bse_stocks",
        "BSE end-of-day prices")
    add(job_fetch_ipos, _cron(hour="18", minute="50", day_of_week="mon-fri"), "ipos_evening",
        "IPO list (evening)")
    add(job_fetch_us_stock_list, _cron(hour="18", minute="52", day_of_week="mon-fri"), "us_stock_list",
        "US stock list")
    add(job_news_cycle, _cron(hour="18", minute="55", day_of_week="mon-fri"), "news_evening",
        "News (evening)")

    # --- Start tonight's training on GitHub (its own schedule often runs 15+ hours late) ---
    add(job_start_nightly_training, _cron(hour="19", minute="5", day_of_week="mon-fri"), "nightly_dispatch",
        "Start nightly model training")

    # --- US session (8:15 PM, 11:00 PM, and just after the close at 2:40 AM IST) ---
    add(job_us_window, _cron(hour="20,23", minute="15,0", day_of_week="mon-fri"), "us_stocks",
        "US prices and indices")
    add(job_news_cycle, _cron(hour="23", minute="3", day_of_week="mon-fri"), "news_night",
        "News (night)")
    add(job_us_window, _cron(hour="2", minute="40", day_of_week="tue-sat"), "us_stocks_late",
        "US closing prices and indices")
    # Daily upkeep in the same window
    add(job_cleanup, _cron(hour="2", minute="45", day_of_week="tue-sat"), "cleanup", "Data cleanup")
    add(job_fetch_fundamentals, _cron(hour="2", minute="46", day_of_week="tue-sat"), "fundamentals",
        "Financial data")
    add(job_backfill_price_history, _cron(hour="2", minute="47", day_of_week="tue-sat"), "price_history",
        "Price history backfill")

    # --- Weekends: news and IPOs four times a day ---
    add(job_news_cycle, _cron(hour="8,13,18,22", minute="0", day_of_week="sat,sun"), "news_weekend",
        "News (weekend)")
    add(job_fetch_ipos, _cron(hour="13", minute="5", day_of_week="sat,sun"), "ipos_weekend",
        "IPO list (weekend)")

    # --- At start-up, only when something is behind ---
    add(job_nse_eod, None, "nse_eod_startup", "NSE end-of-day catch-up", kwargs={"only_if_needed": True})
    add(job_fetch_ipos, None, "ipos_startup", "IPO list at start-up")

    logger.info(f"Scheduler configured with {len(scheduler.get_jobs())} jobs")
    return scheduler
