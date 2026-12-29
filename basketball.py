"""Basketball schedule and experimental, recorded NBA beta picks."""
import json
import os
import threading
from datetime import datetime, timezone, timedelta
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from app import get_db, get_current_user, SessionLocal, User
from sports_models import RatingsCache
from basketball_feed import BasketballFeedError, fetch_upcoming, parse_time

router = APIRouter(prefix='/basketball', tags=['basketball'])
CACHE_KEY = 'basketball:schedule:v1'
_lock = threading.Lock()

def sync_basketball():
    """Batch-only fetch. A failed or partial run never overwrites the good cache."""
    if not os.getenv('BASKETBALL_API_KEY', '').strip():
        print('Basketball sync: API key not configured; skipped.')
        return 'not_configured'
    if not _lock.acquire(blocking=False):
        return 'already_running'
    db = None
    try:
        games = fetch_upcoming()
        now = datetime.now(timezone.utc)
        payload = json.dumps({'updated_at': now.isoformat(), 'games': games}, separators=(',', ':'))
        db = SessionLocal()
        row = db.query(RatingsCache).filter(RatingsCache.cache_key == CACHE_KEY).first()
        if row is None:
            row = RatingsCache(cache_key=CACHE_KEY)
        row.updated = now.date().isoformat()
        row.teams_json = payload
        db.add(row)
        db.commit()
        print('Basketball sync: saved %d scheduled games.' % len(games))
        return 'ok'
    except Exception as exc:
        if db is not None:
            db.rollback()
        # Never log exception strings: provider errors can contain request details.
        print('Basketball sync failed (%s); previous cache retained.' % type(exc).__name__)
        return 'error'
    finally:
        if db is not None:
            db.close()
        _lock.release()

def schedule_from_cache(db, now=None):
    now = now or datetime.now(timezone.utc)
    if not os.getenv('BASKETBALL_API_KEY', '').strip():
        return {'status':'not_configured', 'updated_at':None, 'games':[]}
    row = db.query(RatingsCache).filter(RatingsCache.cache_key == CACHE_KEY).first()
    if not row:
        return {'status':'waiting', 'updated_at':None, 'games':[]}
    try:
        payload = json.loads(row.teams_json)
        updated = parse_time(payload.get('updated_at'))
        games = payload.get('games')
        if not updated or not isinstance(games, list) or updated > now + timedelta(minutes=5):
            raise ValueError('invalid cache')
        # A 48-hour slate must not be presented as current when it is old.
        if now - updated > timedelta(hours=8):
            return {'status':'stale', 'updated_at':updated.isoformat(), 'games':[]}
        upcoming = []
        for game in games:
            if not isinstance(game, dict):
                continue
            start = parse_time(game.get('start_utc'))
            if start and start > now and game.get('status') == 'scheduled':
                upcoming.append(game)
        return {'status':'ok', 'updated_at':updated.isoformat(), 'games':upcoming}
    except (ValueError, TypeError, AttributeError):
        return {'status':'waiting', 'updated_at':None, 'games':[]}

@router.get('/schedule')
def basketball_schedule(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    try:
        from basketball_board import board_response
        result=board_response(db)
    except Exception:
        return {'status':'unavailable', 'updated_at':None, 'games':[], 'record':None}
    if result.get('status')=='ok':
        try:
            from basketball_published import attach_picks
            attach_picks(db,result['games'],datetime.now(timezone.utc))
        except Exception:
            db.rollback()  # Missing beta tables must never block fixture display.
    try:
        from basketball_published import public_record
        result['record']=public_record(db)
    except Exception:
        db.rollback();result['record']=None
    return result
