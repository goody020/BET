"""Private, bounded OddsPapi compatibility probe. Not a prediction/odds feed.

At most two v4 requests per UTC day, reserved in the database before network
I/O across workers and restarts. Records counts only, never API keys, raw odds,
lines or recommendations. This is NOT proof of display rights, exact market
rules, bookmaker availability in Nigeria or an executable bet.
"""
import json
import os
import re
import threading
from datetime import datetime, timedelta, timezone
import requests
from fastapi import APIRouter, Depends
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from app import SessionLocal, User, get_db, engine
import oddspapi_shared_budget as shared_budget
from admin import require_admin
from sports_models import RatingsCache
from basketball_feed import parse_time
from basketball_reference_odds import name
from basketball_board import read_fresh_schedule

router=APIRouter(prefix='/admin/basketball-oddspapi',tags=['admin'])
PREFIX='basketball:oddspapi:probe:'
BASE='https://api.oddspapi.io/v4'
_lock=threading.Lock()

class ProbeError(Exception):
    def __init__(self, code):self.code=code

def now_utc():return datetime.now(timezone.utc)

def get_json(path,key,params,session=requests):
    if path not in ('fixtures','odds','markets'):raise ProbeError('invalid_request')
    try:
        ticket=shared_budget.reserve(engine)
    except Exception:
        raise ProbeError('shared_budget_denied')
    try:
        response=session.get(BASE+'/'+path,params=dict(params,apiKey=key),timeout=20,allow_redirects=False)
        if response.status_code!=200:raise ProbeError('http_'+str(response.status_code))
        data=response.json()
    except Exception as exc:
        # If this update fails, the committed in-flight reservation still blocks requests.
        try:shared_budget.finish(engine,ticket,False)
        except Exception:pass
        if isinstance(exc,ProbeError):raise
        raise ProbeError('network_or_invalid_json')
    try:shared_budget.finish(engine,ticket,True)
    except Exception:raise ProbeError('shared_budget_error')
    return data

def find_match(schedule,fixtures,now):
    """Exactly one same-orientation and time match, no fuzzy or reversed joins."""
    if not isinstance(fixtures,list):raise ProbeError('invalid_fixtures')
    ordered=sorted(schedule,key=lambda g:(g.get('start_utc') or '',g.get('id') or ''))
    for g in ordered:
        start=parse_time(g.get('start_utc'));h=name(g.get('home'));a=name(g.get('away'))
        if not start or start<=now+timedelta(minutes=10) or not h or not a or h==a:continue
        candidates=[]
        for f in fixtures:
            if not isinstance(f,dict) or f.get('sportId')!=11 or f.get('hasOdds') is not True or f.get('statusId')!=0:continue
            fid=f.get('fixtureId');t=parse_time(f.get('startTime'))
            if not isinstance(fid,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',fid):continue
            if not t or abs((start-t).total_seconds())>3600:continue
            if name(f.get('participant1Name'))==h and name(f.get('participant2Name'))==a:candidates.append(f)
        if len(candidates)==1:return candidates[0]
    return None

def count_open_markets(data,fixture_id):
    """Only inspect shape and counts; never infer the market or settlement rules."""
    if not isinstance(data,dict) or str(data.get('fixtureId') or '')!=fixture_id:raise ProbeError('invalid_odds')
    books=data.get('bookmakerOdds')
    if not isinstance(books,dict):raise ProbeError('invalid_odds')
    open_books=0;open_markets=0
    for book in books.values():
        if not isinstance(book,dict) or book.get('suspended') is True or book.get('bookmakerIsActive') is False or not isinstance(book.get('markets'),dict):continue
        active_count=0
        for market in book['markets'].values():
            if not isinstance(market,dict) or market.get('marketActive') is False or not isinstance(market.get('outcomes'),dict):continue
            active=False
            for outcome in market['outcomes'].values():
                if not isinstance(outcome,dict) or not isinstance(outcome.get('players'),dict):continue
                node=outcome['players'].get('0')
                if isinstance(node,dict) and node.get('active') is True:active=True;break
            if active:active_count+=1
        if active_count:open_books+=1;open_markets+=active_count
    return open_books,open_markets

def _save(db,row,result):
    row.teams_json=json.dumps(result,separators=(',',':'));db.add(row);db.commit()

def run_probe():
    # Off by default so the separate probe cannot consume the line collector's budget.
    if os.getenv('ODDSPAPI_COMPATIBILITY_PROBE_ENABLED','').strip().lower() not in ('1','true','yes','on'):return
    key=os.getenv('ODDSPAPI_API_KEY','').strip()
    if not key or not _lock.acquire(blocking=False):return
    db=None;row=None
    try:
        db=SessionLocal();now=now_utc();schedule,_=read_fresh_schedule(db,now)
        if not schedule:
            print('OddsPapi basketball probe: no fresh schedule; skipped without API calls.');return
        if not shared_budget.available(engine):
            print('OddsPapi basketball probe: shared budget unavailable; no calls.')
            return
        day=now.date().isoformat();row=RatingsCache(cache_key=PREFIX+day,updated=day,
            teams_json=json.dumps({'status':'reserved','day':day,'requests':0}))
        db.add(row)
        try:db.commit()
        except IntegrityError:db.rollback();return
        result={'status':'checking','day':day,'requests':1,'matched':False,'books':0,'markets':0}
        _save(db,row,result)
        fixtures=get_json('fixtures',key,{'sportId':11,'from':day,'to':(now+timedelta(days=3)).date().isoformat()})
        match=find_match(schedule,fixtures,now)
        if match:
            result.update({'matched':True,'requests':2})
            _save(db,row,result)
            data=get_json('odds',key,{'fixtureId':match['fixtureId']})
            result['books'],result['markets']=count_open_markets(data,match['fixtureId'])
        result['status']='ok';_save(db,row,result)
        print('OddsPapi basketball probe: %s, %d requests, %d books, %d open market entries.'%('matched' if result['matched'] else 'no exact match',result['requests'],result['books'],result['markets']))
    except Exception as exc:
        if db is not None:
            db.rollback()
            try:
                if row is not None:
                    saved=db.query(RatingsCache).filter_by(cache_key=row.cache_key).first()
                    if saved:
                        info=json.loads(saved.teams_json);info['status']='error';info['error']=exc.code if isinstance(exc,ProbeError) else 'internal_error';_save(db,saved,info)
            except Exception:db.rollback()
        print('OddsPapi basketball probe failed (%s); football and public board unaffected.'%(exc.code if isinstance(exc,ProbeError) else type(exc).__name__))
    finally:
        if db is not None:db.close()
        _lock.release()

@router.get('/summary')
def summary(user:User=Depends(require_admin),db=Depends(get_db)):
    if not os.getenv('ODDSPAPI_API_KEY','').strip():return {'status':'not_configured'}
    try:
        row=db.query(RatingsCache).filter(RatingsCache.cache_key.like(PREFIX+'%')).order_by(RatingsCache.updated.desc()).first()
        if not row:return {'status':'waiting'}
        data=json.loads(row.teams_json)
        if not isinstance(data,dict):return {'status':'unavailable'}
        return {k:data[k] for k in ('status','day','requests','matched','books','markets','error') if k in data}
    except (SQLAlchemyError,ValueError,TypeError):
        db.rollback();return {'status':'unavailable'}


@router.get('/budget')
def budget_status(user:User=Depends(require_admin)):
    return shared_budget.status(engine)

from pydantic import BaseModel
from fastapi import HTTPException

class BudgetResume(BaseModel):
    confirmation: str

@router.post('/budget/resume')
def budget_resume(body:BudgetResume,user:User=Depends(require_admin)):
    if body.confirmation != 'I verified at least 60 requests remain and the account permits this use':
        raise HTTPException(status_code=400,detail='Verify quota and terms first')
    if not shared_budget.resume(engine):
        raise HTTPException(status_code=409,detail='In-flight reservation cannot be reset here')
    return shared_budget.status(engine)
