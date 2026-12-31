"""Bounded, private NBA over/under line research. No public picks or odds.

At most three OddsPapi calls per UTC day, plus the separate two-call probe.
Snapshots identify real pre-game lines; they do not prove executable prices,
profitability, platform rights, or bookmaker availability to Nigerian users.
"""
import json
import os
import threading
from datetime import datetime,timedelta,timezone
from fastapi import APIRouter,Depends
from sqlalchemy.exc import IntegrityError,SQLAlchemyError
from app import SessionLocal,User,get_db,engine
import oddspapi_shared_budget as shared_budget
from admin import require_admin
from sports_models import RatingsCache
from basketball_board import read_fresh_schedule
from basketball_feed import parse_time
from basketball_oddspapi_probe import get_json,find_match,ProbeError
from basketball_oddspapi_lines import build_catalog,normalize

router=APIRouter(prefix='/admin/basketball-line-research',tags=['admin'])
PREFIX='basketball:oddspapi:lines:'
_lock=threading.Lock()

def now_utc():return datetime.now(timezone.utc)

def write(db,row,data):
 row.teams_json=json.dumps(data,separators=(',',':'));db.add(row);db.commit()

def run_lines():
 key=os.getenv('ODDSPAPI_API_KEY','').strip()
 if not key or not _lock.acquire(blocking=False):return
 db=None;row=None
 try:
  db=SessionLocal();now=now_utc();games,_=read_fresh_schedule(db,now)
  games=[g for g in games if g.get('league')=='NBA']
  if not games:
   print('OddsPapi line research: no fresh NBA schedule; no calls.');return
  if not shared_budget.available(engine):
   print('OddsPapi line research: shared budget unavailable; no calls.');return
  day=now.date().isoformat();row=RatingsCache(cache_key=PREFIX+day,updated=day,teams_json=json.dumps({'status':'reserved','day':day,'requests':0,'lines':[]}));db.add(row)
  try:db.commit()
  except IntegrityError:db.rollback();return
  result={'status':'checking','day':day,'started_at':now.isoformat(),'stage':'fixtures','requests':1,'matched':False,'lines':[]};write(db,row,result)
  print('OddsPapi line research stage: fixtures.')
  fixtures=get_json('fixtures',key,{'sportId':11,'from':day,'to':(now+timedelta(days=3)).date().isoformat()})
  if not isinstance(fixtures,list):raise ProbeError('invalid_fixtures')
  nba=[f for f in fixtures if isinstance(f,dict) and str(f.get('tournamentName') or '').strip().casefold()=='nba']
  match=find_match(games,nba,now)
  if match:
   matching_games=[g for g in games if find_match([g],nba,now)==match]
   if len(matching_games)!=1:raise ProbeError('ambiguous_game')
   result.update({'matched':True,'requests':2,'stage':'odds'});write(db,row,result)
   print('OddsPapi line research stage: odds.')
   board=get_json('odds',key,{'fixtureId':match['fixtureId']})
   if not isinstance(board,dict) or board.get('fixtureId')!=match['fixtureId']:raise ProbeError('invalid_odds')
   result['requests']=3;result['stage']='catalogue';write(db,row,result)
   print('OddsPapi line research stage: catalogue.')
   catalog=build_catalog(get_json('markets',key,{}))
   captured=now_utc()
   trace={}
   lines=normalize(matching_games[0],board,catalog,captured,diagnostics=trace)
   result['filter_counts']=trace
   print('OddsPapi line filter counts: '+json.dumps(trace,sort_keys=True,separators=(',',':')))
   # deterministic cap; no odds or predictions stored
   result['lines']=sorted(lines,key=lambda r:(r['bookmaker'],r['kind'],r['line']))[:200]
  result['status']='ok';result['stage']='complete';write(db,row,result)
  print('OddsPapi line research: %d calls, %d private line snapshots.'%(result['requests'],len(result['lines'])))
  # Consume only persisted snapshots; this hook makes no provider calls.
  try:
   from basketball_points_shadow import run_points_research
   run_points_research()
  except Exception as exc:print('Basketball private points hook failed (%s); line check unaffected.'%type(exc).__name__)
 except Exception as exc:
  if db is not None:
   db.rollback()
   try:
    if row is not None:
     saved=db.query(RatingsCache).filter_by(cache_key=row.cache_key).first()
     if saved:
      info=json.loads(saved.teams_json);info['status']='error';info['error']=exc.code if isinstance(exc,ProbeError) else 'internal_error';write(db,saved,info)
   except Exception:db.rollback()
  print('OddsPapi line research failed (%s); board unaffected.'%(exc.code if isinstance(exc,ProbeError) else type(exc).__name__))
 finally:
  if db is not None:db.close()
  _lock.release()

def diagnostics(db,now):
 # A schedule observation, not proof that the scheduler actually ran.
 games,stamp=read_fresh_schedule(db,now)
 return {'schedule_fresh':stamp is not None,
         'schedule_updated_utc':stamp.isoformat() if stamp else None,
         'upcoming_nba_games':sum(g.get('league')=='NBA' for g in games),
         'observed_at_utc':now.isoformat()}

def display_run_status(record, now):
 raw=record.get('status','unavailable')
 if raw not in ('checking','reserved'):return raw
 started=parse_time(record.get('started_at'))
 if not started:return 'incomplete_unknown'
 if now-started>timedelta(minutes=3):return 'possibly_interrupted'
 return raw

@router.get('/summary')
def summary(user:User=Depends(require_admin),db=Depends(get_db)):
 if not os.getenv('ODDSPAPI_API_KEY','').strip():return {'status':'not_configured'}
 try:
  row=db.query(RatingsCache).filter(RatingsCache.cache_key.like(PREFIX+'%')).order_by(RatingsCache.updated.desc()).first()
  if not row:return {'status':'waiting','diagnostics':diagnostics(db,now_utc())}
  d=json.loads(row.teams_json);lines=d.get('lines') if isinstance(d,dict) else None
  if not isinstance(lines,list):return {'status':'unavailable'}
  kinds={k:sum(isinstance(x,dict) and x.get('kind')==k for x in lines) for k in ('game_total','home_total','away_total')}
  raw_status=d.get('status','unavailable')
  display_status=display_run_status(d,now_utc())
  return {'status':display_status,'recorded_status':raw_status,'requests_note':'Recorded stages may not equal provider calls; consult shared budget attempts.', 'day':d.get('day'),'matched':d.get('matched',False),'requests':d.get('requests',0),'counts':kinds,'error':d.get('error'),'stage':d.get('stage'),'started_at':d.get('started_at'),
          'filter_counts':{k:v for k,v in (d.get('filter_counts') or {}).items() if k in ('catalog_entries','fixture_rejected','book_data_missing','inactive_books','active_books','catalog_market_entries','inactive_markets','active_market_entries','missing_outcome_data','missing_side_data','inactive_or_missing_sides','not_main_line_sides','invalid_time_sides','older_than_three_hours_sides','older_change_sides','incomplete_market_entries','accepted_market_entries') and isinstance(v,int) and not isinstance(v,bool) and v>=0},
          'diagnostics':diagnostics(db,now_utc())}
 except (SQLAlchemyError,ValueError,TypeError,AttributeError):
  db.rollback();return {'status':'unavailable'}
