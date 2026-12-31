"""Optional, private reference-odds archive. Disabled unless explicitly enabled.

Never publishes predictions or SportyBet prices. One attempted API request per
UTC day at most, reserved in the database before contacting the provider.
API request costs about 3 credits (one region, three markets). No retries within
a UTC day, even on errors, to protect the existing football odds quota.
"""
import json
import os
import threading
from datetime import datetime, timedelta, timezone
import requests
import odds_shared_guard as odds_guard
from fastapi import APIRouter, Depends
from sqlalchemy import Column, DateTime, Float, Integer, String
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import declarative_base
from app import engine, SessionLocal, User, get_db
from admin import require_admin
from sports_models import RatingsCache
from basketball_feed import parse_time
from basketball_reference_odds import match_event, quotes

router=APIRouter(prefix='/admin/basketball-prices',tags=['admin'])
ReferenceBase=declarative_base()
_lock=threading.Lock()
API_URL='https://api.the-odds-api.com/v4/sports/basketball_nba/odds'

class ReferenceRun(ReferenceBase):
    __tablename__='basketball_reference_runs'
    day=Column(String(10),primary_key=True)
    attempted_at=Column(DateTime,nullable=False)
    status=Column(String(24),nullable=False)
    snapshot_count=Column(Integer,nullable=False,default=0)
    remaining_credits=Column(Integer)

class ReferenceQuote(ReferenceBase):
    __tablename__='basketball_reference_quotes'
    id=Column(Integer,primary_key=True)
    game_id=Column(String(64),nullable=False,index=True)
    event_id=Column(String(100),nullable=False)
    bookmaker=Column(String(100),nullable=False)
    market=Column(String(20),nullable=False)
    side=Column(String(16),nullable=False)
    line=Column(String(32))
    decimal_price=Column(Float,nullable=False)
    captured_at=Column(DateTime,nullable=False,index=True)
    provider_updated_at=Column(DateTime,nullable=False)
    kickoff_utc=Column(DateTime,nullable=False)
    rules=Column(String(64),nullable=False,default='unverified_bookmaker_rules')


def enabled():
    return os.getenv('BASKETBALL_REFERENCE_ODDS_ENABLED','').strip().lower() in ('1','true','yes','on')

def naive_utc(d):return d.astimezone(timezone.utc).replace(tzinfo=None)

def read_schedule(db,now):
    row=db.query(RatingsCache).filter_by(cache_key='basketball:schedule:v1').first()
    if not row:return []
    try:
        data=json.loads(row.teams_json);updated=parse_time(data.get('updated_at'));games=data.get('games')
        if not updated or updated>now+timedelta(minutes=5) or now-updated>timedelta(hours=8) or not isinstance(games,list):return []
        return [g for g in games if isinstance(g,dict) and g.get('league')=='NBA' and g.get('status')=='scheduled' and parse_time(g.get('start_utc')) and parse_time(g.get('start_utc'))>now+timedelta(minutes=10)]
    except (TypeError,ValueError,AttributeError):return []

def fetch_odds(key,session=requests):
    r=odds_guard.guarded_get(engine,session,API_URL,headers={'x-api-key':key},params={'regions':'us','markets':'h2h,spreads,totals','oddsFormat':'decimal','dateFormat':'iso'},timeout=20)
    r.raise_for_status();data=r.json()
    if not isinstance(data,list):raise ValueError('invalid odds response')
    remaining=r.headers.get('x-requests-remaining')
    return data,int(remaining) if remaining and remaining.isdigit() else None

def run_capture():
    """Fail closed; never retries within same day once provider call is reserved."""
    key=os.getenv('ODDS_API_KEY','').strip()
    if not enabled() or not key or not _lock.acquire(blocking=False):return
    db=None;run=None
    try:
        ReferenceBase.metadata.create_all(bind=engine)
        db=SessionLocal();now=datetime.now(timezone.utc)
        fixtures=read_schedule(db,now)
        if not fixtures:
            print('Basketball reference odds: no fresh NBA schedule; skipped without using quota.')
            return
        day=now.date().isoformat()
        run=ReferenceRun(day=day,attempted_at=naive_utc(now),status='reserved',snapshot_count=0)
        db.add(run)
        try:db.commit()
        except IntegrityError:
            db.rollback();return
        # Never retry if anything fails from here, because quota may be consumed.
        events,remaining=fetch_odds(key)
        capture_time=datetime.now(timezone.utc);all_quotes=[]
        for fixture in fixtures:
            event=match_event(fixture,events)
            if not event:continue
            event=dict(event)
            # Bound storage without selecting by odds: first five bookmaker keys alphabetically.
            books=event.get('bookmakers')
            event['bookmakers']=sorted([b for b in books if isinstance(b,dict) and isinstance(b.get('key'),str)],key=lambda b:b['key'])[:5] if isinstance(books,list) else []
            all_quotes.extend(quotes(fixture,event,capture_time))
        for q in all_quotes:
            db.add(ReferenceQuote(game_id=q['game_id'][:64],event_id=q['source_event_id'][:100],
                bookmaker=q['bookmaker'][:100],market=q['market'],side=q['side'],line=q['line'],
                decimal_price=q['decimal_price'],captured_at=naive_utc(parse_time(q['captured_at'])),
                provider_updated_at=naive_utc(parse_time(q['provider_updated_at'])),
                kickoff_utc=naive_utc(parse_time(q['kickoff'])),rules=q['period']))
        run.status='ok';run.snapshot_count=len(all_quotes);run.remaining_credits=remaining
        db.commit()
        print('Basketball reference odds: saved %d private quotes (not SportyBet).'%len(all_quotes))
    except Exception as e:
        if db is not None:
            db.rollback()
            try:
                if run is not None:
                    saved=db.query(ReferenceRun).filter_by(day=run.day).first()
                    if saved:saved.status='error';db.commit()
            except Exception:db.rollback()
        print('Basketball reference odds error (%s); no same-day retry.'%type(e).__name__)
    finally:
        if db is not None:db.close()
        _lock.release()

@router.get('/summary')
def summary(user:User=Depends(require_admin),db=Depends(get_db)):
    if not enabled():return {'status':'disabled','message':'Reference capture is off; no quota used.'}
    try:
        latest=db.query(ReferenceRun).order_by(ReferenceRun.day.desc()).first()
        count=db.query(ReferenceQuote).count()
        return {'status':'ok' if latest else 'waiting', 'latest_day':latest.day if latest else None,
                'latest_run':latest.status if latest else None,'latest_quotes':latest.snapshot_count if latest else 0,
                'total_quotes':count,'remaining_credits':latest.remaining_credits if latest else None,
                'notice':'Private US-book reference prices, not SportyBet. Rules unverified; no betting edge claimed.'}
    except SQLAlchemyError:
        db.rollback();return {'status':'waiting','message':'Waiting for first capture.'}
