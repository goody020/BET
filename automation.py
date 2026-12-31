import os
import threading
import time
from datetime import date, datetime, timedelta, timezone

from apscheduler.schedulers.background import BackgroundScheduler

from app import SessionLocal
from sync_sports import sync_fixtures_and_predictions
from settle_predictions import update_fixtures_from_api, settle_all
from sync_odds import match_and_save_odds
from sync_trends import sync_trends
from sync_sportybet import sync_sportybet


AUTOMATION_ENABLED = os.getenv("AUTOMATION_ENABLED", "true").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}

try:
    SYNC_HOUR = int(os.getenv("SYNC_HOUR", "7"))
except Exception:
    SYNC_HOUR = 7

try:
    SYNC_MINUTE = int(os.getenv("SYNC_MINUTE", "0"))
except Exception:
    SYNC_MINUTE = 0

try:
    SETTLEMENT_INTERVAL_HOURS = int(os.getenv("SETTLEMENT_INTERVAL_HOURS", "12"))
except Exception:
    SETTLEMENT_INTERVAL_HOURS = 12


_lock = threading.Lock()

RUNNING = {
    "sync": False,
    "settlement": False,
}

scheduler = BackgroundScheduler()


def load_state():
    from sports_models import AutomationState

    db = SessionLocal()
    try:
        state = {}
        for row in db.query(AutomationState).all():
            state[row.state_key] = row.state_value
        return state
    except Exception:
        return {}
    finally:
        db.close()


def update_state(key):
    from sports_models import AutomationState

    db = SessionLocal()
    try:
        row = db.query(AutomationState).filter(
            AutomationState.state_key == key
        ).first()

        value = datetime.now(timezone.utc).isoformat()

        if not row:
            db.add(AutomationState(state_key=key, state_value=value))
        else:
            row.state_value = value

        db.commit()
    except Exception as e:
        print(f"Automation state error: {e}")
    finally:
        db.close()


def pin_daily_board():
    """Freeze today's card after a successful sync (write-once per day).
    Runs in its own session + try/except so a pin hiccup can never break the sync."""
    try:
        from picks import store_board_pins

        db = SessionLocal()
        try:
            result = store_board_pins(db, date.today())
        finally:
            db.close()

        if result == "pinned":
            print("Automation: today's board pinned (card frozen until tomorrow's sync).")
        elif result == "exists":
            print("Automation: board already pinned today (card unchanged).")
        else:
            print("Automation: nothing to pin today (empty pool, live fallback stays on).")
    except Exception as e:
        print(f"Board pin error (non-fatal): {e}")


def run_sync():
    with _lock:
        if RUNNING["sync"]:
            return {"status": "already_running"}
        RUNNING["sync"] = True

    try:
        print("Automation: starting fixture sync...")
        sync_fixtures_and_predictions()

        print("Automation: starting odds sync...")
        db = SessionLocal()
        match_and_save_odds(db)

        print("Automation: starting SportyBet price ingest (bettable prices for dealt picks)...")
        try:
            sync_sportybet(db)
        except Exception as e:
            # prices are garnish — a SportyBet outage must NEVER block the board
            print(f"SportyBet ingest error (non-fatal, board never blocked): {e}")
            db.rollback()

        print("Automation: starting trends ingest (streak chips)...")
        try:
            sync_trends(db)
        except Exception as e:
            # chips are garnish — a scores24 outage must NEVER block the board
            print(f"Trends ingest error (non-fatal, board never blocked): {e}")
            db.rollback()

        db.close()

        pin_daily_board()

        update_state("last_sync")
        print("Automation: fixture sync complete.")
        return {"status": "success"}
    except Exception as e:
        import traceback
        print(f"Automation sync error: {e}")
        traceback.print_exc()
        return {"status": "error", "detail": str(e)}
    finally:
        with _lock:
            RUNNING["sync"] = False


def run_settlement():
    with _lock:
        if RUNNING["settlement"]:
            return {"status": "already_running"}
        RUNNING["settlement"] = True

    try:
        print("Automation: starting settlement...")
        db = SessionLocal()
        updated = update_fixtures_from_api(db)
        counts = settle_all(db)
        db.close()

        update_state("last_settlement")
        print("Automation: settlement complete.")
        return {"status": "success", "updated_fixtures": updated, "counts": counts}
    except Exception as e:
        print(f"Automation settlement error: {e}")
        return {"status": "error", "detail": str(e)}
    finally:
        with _lock:
            RUNNING["settlement"] = False


def run_all():
    settlement_result = run_settlement()
    sync_result = run_sync()
    return {"settlement": settlement_result, "sync": sync_result}


def start_scheduler():
    if not AUTOMATION_ENABLED:
        print("Automation disabled.")
        return

    if scheduler.running:
        return

    scheduler.add_job(
        run_sync,
        "cron",
        hour=SYNC_HOUR,
        minute=SYNC_MINUTE,
        id="daily_sync",
        replace_existing=True,
    )

    scheduler.add_job(
        run_settlement,
        "interval",
        hours=SETTLEMENT_INTERVAL_HOURS,
        id="settlement_interval",
        replace_existing=True,
    )

    # Separate bounded basketball schedule batch; never affects football sync.
    from basketball import sync_basketball
    scheduler.add_job(sync_basketball, "interval", hours=6,
                      id="basketball_schedule", replace_existing=True,
                      max_instances=1, coalesce=True)
    scheduler.add_job(sync_basketball, "date",
                      run_date=datetime.now(timezone.utc) + timedelta(seconds=100),
                      id="basketball_boot", replace_existing=True)

    # Upcoming board reconciles every 30 minutes; status calls are throttled
    # inside the board job to roughly two hours. No calls occur on page views.
    from basketball_board import run_board
    scheduler.add_job(run_board, "interval", minutes=30,
                      next_run_time=datetime.now(timezone.utc) + timedelta(seconds=155),
                      id="basketball_pinned_board", replace_existing=True,
                      max_instances=1, coalesce=True)

    # Research-only NBA snapshots and settlement; isolated from football.
    from basketball_shadow import run_shadow
    scheduler.add_job(run_shadow, "interval", hours=6,
                      next_run_time=datetime.now(timezone.utc) + timedelta(seconds=180),
                      id="basketball_shadow", replace_existing=True,
                      max_instances=1, coalesce=True)

    # Optional reference-price research, OFF by default. One attempt per UTC
    # day at most. Uses existing Odds API quota; never claims SportyBet prices.
    from basketball_reference_capture import run_capture
    scheduler.add_job(run_capture, "cron", hour=7, minute=10, timezone=timezone.utc,
                      id="basketball_reference_odds", replace_existing=True,
                      max_instances=1, coalesce=True)

    # Private compatibility check only. One reserved UTC-day run, max two
    # OddsPapi calls, independent from football and the customer board.
    from basketball_oddspapi_probe import run_probe
    scheduler.add_job(run_probe, "interval", minutes=30,
                      next_run_time=datetime.now(timezone.utc) + timedelta(seconds=310),
                      id="basketball_oddspapi_probe", replace_existing=True,
                      max_instances=1, coalesce=True)

    # Private NBA line snapshots, never public picks. Reserved once per UTC
    # day before requests; at most three API calls/day, plus two in the probe.
    from basketball_oddspapi_research import run_lines
    scheduler.add_job(run_lines, "interval", minutes=30,
                      next_run_time=datetime.now(timezone.utc) + timedelta(seconds=370),
                      id="basketball_oddspapi_lines", replace_existing=True,
                      max_instances=1, coalesce=True)

    # Other basketball leagues: private test only, separate tables and errors.
    from basketball_multileague import run_league_test
    scheduler.add_job(run_league_test, "interval", hours=6,
                      next_run_time=datetime.now(timezone.utc) + timedelta(seconds=240),
                      id="basketball_league_research", replace_existing=True,
                      max_instances=1, coalesce=True)

    scheduler.start()

    print(
        f"Automation started: sync daily at {SYNC_HOUR:02d}:{SYNC_MINUTE:02d}, "
        f"settlement every {SETTLEMENT_INTERVAL_HOURS} hours."
    )

    threading.Thread(target=_boot_catchup, daemon=True).start()


def _boot_catchup():
    """Self-heal after every deploy/restart: if today's SportyBet price ingest
    never ran (e.g. the deploy landed AFTER the 07:00 sync), run it once instead
    of waiting a full day with empty chips. Board pins and settlement stay
    scheduler-only — this only fills display garnish, never the dealt card."""
    time.sleep(90)  # let the app finish booting before touching the network
    db = SessionLocal()
    try:
        from sync_sportybet import load_lastrun
        last = load_lastrun(db)
        # Only "ok" counts as done. A "partial"/failed record from earlier today
        # (e.g. the blocked direct path) must NOT suppress the retry on a new
        # build — that's the whole point of deploying.
        if last and last.get("d") == date.today().isoformat() and last.get("s") == "ok":
            print("Catch-up: SportyBet prices already ingested today — nothing to do.")
            return
        print(f"Catch-up: SportyBet prices not ingested today yet (last run: {(last or {}).get('s')}) — running now.")
        sync_sportybet(db)
    except Exception as e:
        print(f"Catch-up SportyBet ingest error (non-fatal): {e}")
        try:
            db.rollback()
        except Exception:
            pass
    finally:
        db.close()


def stop_scheduler():
    if scheduler.running:
        scheduler.shutdown(wait=False)
        print("Automation stopped.")


_last_auto_check = {"time": None}


def maybe_run_automation():
    try:
        now = datetime.now(timezone.utc)

        if _last_auto_check["time"] and (now - _last_auto_check["time"]) < timedelta(minutes=10):
            return

        _last_auto_check["time"] = now

        state = load_state()

        def is_stale(value, hours):
            if not value:
                return True
            try:
                then = datetime.fromisoformat(value)
            except Exception:
                return True
            return (now - then) > timedelta(hours=hours)

        jobs = []

        if is_stale(state.get("last_settlement"), 12):
            jobs.append(run_settlement)

        if is_stale(state.get("last_sync"), 20):
            jobs.append(run_sync)

        if not jobs:
            return

        def runner():
            for job in jobs:
                job()

        threading.Thread(target=runner, daemon=True).start()
    except Exception as e:
        print(f"Automation check error: {e}")
