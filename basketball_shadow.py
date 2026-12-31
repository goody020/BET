"""NBA-only prospective research and experimental beta publishing.

No bets, betting prices or edge claims. Each prediction is immutable after its
first save. Only clearly matching finished games are settled. Postponements and
uncertainty remain pending; no bookmaker void policy is guessed.
"""
import json
import os
import threading
from datetime import datetime, timedelta, timezone
import requests
from fastapi import APIRouter, Depends
from sqlalchemy import Column, DateTime, Float, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import declarative_base
from sqlalchemy.exc import SQLAlchemyError
from app import engine, SessionLocal, User, get_db
from admin import require_admin
from sports_models import RatingsCache
from basketball_feed import BASE_URL, parse_time
from basketball_model import experimental_pick

router = APIRouter(prefix='/admin/basketball-shadow', tags=['admin'])
VERSION = 'nba-elo-shadow-v1'
CACHE_KEY = 'basketball:schedule:v1'
_lock = threading.Lock()
ShadowBase = declarative_base()

class BasketballShadow(ShadowBase):
    __tablename__ = 'basketball_shadow_picks'
    __table_args__ = (UniqueConstraint('game_id', 'model_version', name='uq_basketball_shadow_game_version'),)
    id = Column(Integer, primary_key=True)
    game_id = Column(String(64), nullable=False, index=True)
    model_version = Column(String(40), nullable=False)
    kickoff_utc = Column(DateTime, nullable=False)
    predicted_at_utc = Column(DateTime, nullable=False)
    home_id = Column(String(64), nullable=False)
    away_id = Column(String(64), nullable=False)
    home = Column(String(160), nullable=False)
    away = Column(String(160), nullable=False)
    selection = Column(String(8), nullable=False)
    probability = Column(Float, nullable=False)
    history_json = Column(Text, nullable=False)
    result = Column(String(12), nullable=False, default='pending', index=True)
    home_score = Column(Integer)
    away_score = Column(Integer)
    settled_at_utc = Column(DateTime)


def utcnow():
    return datetime.now(timezone.utc)

def naive_utc(value):
    return value.astimezone(timezone.utc).replace(tzinfo=None)

def provider_get(path, key, params=None, session=requests):
    try:
        r = session.get(BASE_URL + path, headers={'X-Api-Key':key}, params=params, timeout=12)
        r.raise_for_status()
        body = r.json()
    except (requests.RequestException, ValueError) as exc:
        raise RuntimeError('basketball provider request failed') from exc
    if not isinstance(body, dict) or body.get('success') is not True:
        raise RuntimeError('basketball provider returned an invalid response')
    return body

def load_history(key, session=requests):
    body=provider_get('/leagues/nba/games',key,{'status':'finished','limit':200},session)
    if not isinstance(body.get('data'),list):
        raise RuntimeError('basketball history unavailable')
    return body['data']

def history_for_model(history, as_of):
    # Record only completed regular-season games observed in this response,
    # with an additional full-day safety margin after tipoff.
    limit=as_of-timedelta(hours=24)
    clean=[]
    for g in history:
        if not isinstance(g,dict) or g.get('stage')!='regular' or g.get('live') is True:
            continue
        start=parse_time(g.get('start'))
        if not start or start>=limit or str(g.get('status') or '').upper() not in ('FT','AOT'):
            continue
        league=g.get('league') or {};h=g.get('home') or {};a=g.get('away') or {}
        if not all(isinstance(x,dict) for x in (league,h,a)) or league.get('slug')!='nba':
            continue
        hs,aws=h.get('score'),a.get('score')
        if any(isinstance(x,bool) or not isinstance(x,int) or x<0 for x in (hs,aws)) or hs==aws:
            continue
        if not g.get('id') or not h.get('id') or not a.get('id'):
            continue
        clean.append({'id':g['id'],'league':{'slug':'nba'},'start':start.isoformat(),
                      'status':str(g['status']).upper(),'home':{'id':h['id'],'score':hs},
                      'away':{'id':a['id'],'score':aws}})
    return clean

def create_predictions(db, history, now):
    row=db.query(RatingsCache).filter_by(cache_key=CACHE_KEY).first()
    if not row: return 0
    payload=json.loads(row.teams_json)
    updated=parse_time(payload.get('updated_at'))
    if not updated or updated>now+timedelta(minutes=5) or now-updated>timedelta(hours=8):
        return 0
    games=payload.get('games')
    if not isinstance(games,list): return 0
    clean=history_for_model(history,now)
    packed=json.dumps(clean,separators=(',',':'))
    count=0
    for game in games:
        if not isinstance(game,dict) or game.get('league')!='NBA': continue
        start=parse_time(game.get('start_utc'))
        if not start or start<=now+timedelta(minutes=10): continue
        gid=str(game.get('id') or '')
        if not gid.isascii() or not gid.isdigit() or len(gid)>20 or not game.get('home') or not game.get('away'): continue
        if db.query(BasketballShadow.id).filter_by(game_id=gid,model_version=VERSION).first(): continue
        f=dict(game,league_slug='nba')
        candidate=experimental_pick(f,clean,now)
        if not candidate: continue
        # Recheck the actual clock immediately before writing a frozen snapshot.
        stamp=utcnow()
        if start<=stamp+timedelta(minutes=10): continue
        db.add(BasketballShadow(game_id=gid,model_version=VERSION,kickoff_utc=naive_utc(start),
            predicted_at_utc=naive_utc(stamp),home_id=str(game['home_id']),away_id=str(game['away_id']),
            home=str(game['home'])[:160],away=str(game['away'])[:160],selection=candidate['side'],
            probability=candidate['model_probability'],history_json=packed,result='pending'))
        count+=1
    db.commit()
    return count

def index_unique_games(games):
    """Reject ambiguous duplicate provider IDs instead of picking one result."""
    index={};duplicates=set()
    for game in games:
        if not isinstance(game,dict) or not game.get('id'):continue
        gid=str(game['id'])
        if gid in index or gid in duplicates:
            duplicates.add(gid);index.pop(gid,None)
        else:index[gid]=game
    return index, len(duplicates)

def settle_one(row, game, now):
    if row.result!='pending' or row.selection not in ('home','away'):return False
    if not isinstance(game,dict) or str(game.get('id'))!=row.game_id: return False
    league=game.get('league') or {};h=game.get('home') or {};a=game.get('away') or {}
    if not all(isinstance(x,dict) for x in (league,h,a)): return False
    if league.get('slug')!='nba' or str(h.get('id'))!=row.home_id or str(a.get('id'))!=row.away_id: return False
    if str(game.get('status') or '').upper() not in ('FT','AOT') or game.get('live') is True: return False
    start=parse_time(game.get('start'))
    if not start or abs((naive_utc(start)-row.kickoff_utc).total_seconds())>3600: return False
    hs,aws=h.get('score'),a.get('score')
    if any(isinstance(x,bool) or not isinstance(x,int) or x<0 for x in (hs,aws)) or hs==aws: return False
    if row.predicted_at_utc>=row.kickoff_utc or now<=start: return False
    won=(hs>aws) if row.selection=='home' else (aws>hs)
    row.result='won' if won else 'lost';row.home_score=hs;row.away_score=aws
    row.settled_at_utc=naive_utc(now)
    return True

def settle_pending(db,key,now,session=requests):
    # One provider call per game DATE, not one per match. Old/unresolved games
    # remain pending and are flagged for review, not silently voided.
    cutoff=naive_utc(now-timedelta(hours=3))
    oldest=naive_utc(now-timedelta(days=14))
    pending=db.query(BasketballShadow).filter(BasketballShadow.result=='pending',
        BasketballShadow.kickoff_utc<cutoff, BasketballShadow.kickoff_utc>=oldest
        ).order_by(BasketballShadow.kickoff_utc.desc()).limit(500).all()
    grouped={}
    for row in pending:
        grouped.setdefault(row.kickoff_utc.date().isoformat(),[]).append(row)
    done=0
    for day,rows in grouped.items():
        try:
            body=provider_get('/games/date/'+day,key,{'tz':'UTC','league':'nba'},session)
            games=body.get('data')
            if not isinstance(games,list): continue
            indexed,duplicate_count=index_unique_games(games)
            if duplicate_count:print('Basketball NBA settlement: %d duplicate game IDs held pending.'%duplicate_count)
            for row in rows:
                if settle_one(row,indexed.get(row.game_id),now): done+=1
        except Exception:
            continue
    db.commit()
    return done

def ensure_schema():
    # Separate metadata ensures a missing table privilege can never stop web startup.
    ShadowBase.metadata.create_all(bind=engine)

def run_shadow():
    key=os.getenv('BASKETBALL_API_KEY','').strip()
    if not key or not _lock.acquire(blocking=False): return
    db=None
    try:
        from basketball_published import publish_ready
        ensure_schema()
        db=SessionLocal();now=utcnow()
        settled=settle_pending(db,key,now)
        # Publish already frozen, still-upcoming selections even if history is
        # temporarily unavailable. The receipt is committed before serving it.
        published=publish_ready(db,utcnow())
        history=load_history(key)
        created=create_predictions(db,history,utcnow())
        published+=publish_ready(db,utcnow())
        print('Basketball beta: %d frozen, %d released, %d settled.'%(created,published,settled))
    except Exception as e:
        if db is not None: db.rollback()
        print('Basketball shadow error (%s); football unaffected.'%type(e).__name__)
    finally:
        if db is not None: db.close()
        _lock.release()
        # Private points research reads our already-saved scores and lines only.
        try:
            from basketball_points_shadow import run_points_research
            run_points_research()
        except Exception as e:
            print('Basketball private points hook failed (%s); winner job unaffected.'%type(e).__name__)

@router.get('/summary')
def summary(user:User=Depends(require_admin),db=Depends(get_db)):
    try:
        rows=db.query(BasketballShadow).filter_by(model_version=VERSION).all()
    except SQLAlchemyError:
        db.rollback()
        return {'status':'not_ready','mode':'private shadow test','pending':0,'won':0,'lost':0,'win_rate':None}
    won=sum(x.result=='won' for x in rows);lost=sum(x.result=='lost' for x in rows)
    return {'status':'ok','mode':'private shadow test; no odds, no profit or edge claim',
            'model':VERSION,'pending':sum(x.result=='pending' for x in rows),
            'won':won,'lost':lost,'review':sum(x.result=='pending' and x.kickoff_utc < naive_utc(utcnow()-timedelta(days=14)) for x in rows),
            'win_rate':round(won/(won+lost),4) if won+lost else None}
