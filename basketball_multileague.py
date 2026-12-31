"""Private prospective test for EuroLeague, EuroCup and Australian NBL.

This module does not publish picks or odds, and never touches the NBA/public
pick tables. A fixed experimental winner model (including overtime) is tested
separately per league. Results are not evidence of betting value or profit.
"""
import json
import os
import threading
from datetime import datetime,timedelta,timezone
from fastapi import APIRouter,Depends
from sqlalchemy import Column,DateTime,Float,Integer,String,Text,UniqueConstraint,func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import declarative_base
from app import engine,SessionLocal,User,get_db
from admin import require_admin
from sports_models import RatingsCache
from basketball_feed import parse_time
from basketball_model import experimental_pick
from basketball_shadow import provider_get,naive_utc,index_unique_games

router=APIRouter(prefix='/admin/basketball-league-test',tags=['admin'])
LeagueBase=declarative_base()
LEAGUES={'euroleague':'EuroLeague','eurocup':'EuroCup','nbl':'Australian NBL'}
VERSION='league-elo-shadow-v1'
_lock=threading.Lock()

class LeagueShadow(LeagueBase):
    __tablename__='basketball_league_shadow'
    __table_args__=(UniqueConstraint('game_id','model_version',name='uq_basketball_league_game_version'),)
    id=Column(Integer,primary_key=True)
    game_id=Column(String(64),nullable=False,index=True)
    league=Column(String(32),nullable=False,index=True)
    model_version=Column(String(40),nullable=False)
    kickoff_utc=Column(DateTime,nullable=False)
    predicted_at_utc=Column(DateTime,nullable=False)
    home_id=Column(String(64),nullable=False)
    away_id=Column(String(64),nullable=False)
    home=Column(String(160),nullable=False)
    away=Column(String(160),nullable=False)
    selection=Column(String(8),nullable=False)
    probability=Column(Float,nullable=False)
    history_json=Column(Text,nullable=False)
    result=Column(String(12),nullable=False,default='pending',index=True)
    home_score=Column(Integer)
    away_score=Column(Integer)
    settled_at_utc=Column(DateTime)


def now_utc():return datetime.now(timezone.utc)

def fresh_games(db,now):
    row=db.query(RatingsCache).filter_by(cache_key='basketball:schedule:v1').first()
    if not row:return []
    try:
        p=json.loads(row.teams_json);updated=parse_time(p.get('updated_at'));games=p.get('games')
        if not updated or updated>now+timedelta(minutes=5) or now-updated>timedelta(hours=8) or not isinstance(games,list):return []
        return [g for g in games if isinstance(g,dict) and g.get('league') in LEAGUES.values() and g.get('status')=='scheduled']
    except (ValueError,TypeError,AttributeError):return []

def load_league_history(key,league,session=None):
    if league not in LEAGUES:raise ValueError('unsupported league')
    kwargs={} if session is None else {'session':session}
    body=provider_get('/leagues/'+league+'/games',key,{'status':'finished','limit':200},**kwargs)
    if not isinstance(body.get('data'),list):raise RuntimeError('invalid history response')
    return body['data']

def clean_history(history,slug,as_of):
    clean=[];cutoff=as_of-timedelta(hours=24)
    for g in history:
        if not isinstance(g,dict) or g.get('live') is True:continue
        if str(g.get('stage') or '').strip().casefold() not in ('regular','regular season'):continue
        start=parse_time(g.get('start'))
        if not start or start>=cutoff or str(g.get('status') or '').upper() not in ('FT','AOT'):continue
        league=g.get('league') or {};h=g.get('home') or {};a=g.get('away') or {}
        if not all(isinstance(x,dict) for x in (league,h,a)) or league.get('slug')!=slug:continue
        hs,aws=h.get('score'),a.get('score')
        if any(isinstance(x,bool) or not isinstance(x,int) or x<0 for x in (hs,aws)) or hs==aws:continue
        if not g.get('id') or not h.get('id') or not a.get('id'):continue
        clean.append({'id':g['id'],'league':{'slug':slug},'start':start.isoformat(),
                      'status':str(g['status']).upper(),'home':{'id':h['id'],'score':hs},'away':{'id':a['id'],'score':aws}})
    return clean

def create_league_picks(db,games,history,slug,now):
    if slug not in LEAGUES:raise ValueError('unsupported league')
    clean=clean_history(history,slug,now);snapshot=json.dumps(clean,separators=(',',':'));made=0
    for g in games:
        if not isinstance(g,dict) or g.get('league')!=LEAGUES[slug] or g.get('status')!='scheduled':continue
        start=parse_time(g.get('start_utc'));gid=str(g.get('id') or '')
        if not start or start<=now+timedelta(minutes=10) or not gid.isascii() or not gid.isdigit() or len(gid)>20:continue
        if not g.get('home') or not g.get('away') or not g.get('home_id') or not g.get('away_id'):continue
        if db.query(LeagueShadow.id).filter_by(game_id=gid,model_version=VERSION).first():continue
        pick=experimental_pick(dict(g,league_slug=slug),clean,now)
        if not pick:continue
        stamp=now_utc()
        if start<=stamp+timedelta(minutes=10):continue
        db.add(LeagueShadow(game_id=gid,league=slug,model_version=VERSION,kickoff_utc=naive_utc(start),
            predicted_at_utc=naive_utc(stamp),home_id=str(g['home_id']),away_id=str(g['away_id']),
            home=str(g['home'])[:160],away=str(g['away'])[:160],selection=pick['side'],
            probability=pick['model_probability'],history_json=snapshot,result='pending'))
        made+=1
    db.commit();return made

def settle_one(row,game,now):
    if row.result!='pending':return False
    if not isinstance(game,dict) or str(game.get('id'))!=row.game_id:return False
    league=game.get('league') or {};h=game.get('home') or {};a=game.get('away') or {}
    if not all(isinstance(x,dict) for x in (league,h,a)):return False
    if league.get('slug')!=row.league or str(h.get('id'))!=row.home_id or str(a.get('id'))!=row.away_id:return False
    if str(game.get('status') or '').upper() not in ('FT','AOT') or game.get('live') is True:return False
    start=parse_time(game.get('start'))
    if not start or abs((naive_utc(start)-row.kickoff_utc).total_seconds())>3600:return False
    hs,aws=h.get('score'),a.get('score')
    if any(isinstance(x,bool) or not isinstance(x,int) or x<0 for x in (hs,aws)) or hs==aws:return False
    if row.selection not in ('home','away') or row.predicted_at_utc>=row.kickoff_utc or now<=start:return False
    row.result='won' if ((hs>aws) if row.selection=='home' else (aws>hs)) else 'lost'
    row.home_score=hs;row.away_score=aws;row.settled_at_utc=naive_utc(now);return True

def settle_pending(db,key,now,session=None):
    rows=db.query(LeagueShadow).filter(LeagueShadow.result=='pending',
        LeagueShadow.kickoff_utc<naive_utc(now-timedelta(hours=3)),
        LeagueShadow.kickoff_utc>=naive_utc(now-timedelta(days=14))).order_by(LeagueShadow.kickoff_utc.desc()).limit(500).all()
    days={}
    for row in rows:days.setdefault(row.kickoff_utc.date().isoformat(),[]).append(row)
    done=0;kwargs={} if session is None else {'session':session}
    for day,group in days.items():
        try:
            body=provider_get('/games/date/'+day,key,{'tz':'UTC','league':','.join(LEAGUES)},**kwargs)
            games=body.get('data')
            if not isinstance(games,list):continue
            indexed,duplicate_count=index_unique_games(games)
            if duplicate_count:print('Basketball league settlement: %d duplicate game IDs held pending.'%duplicate_count)
            for row in group:
                if settle_one(row,indexed.get(row.game_id),now):done+=1
        except Exception:continue
    db.commit();return done

def run_league_test():
    key=os.getenv('BASKETBALL_API_KEY','').strip()
    if not key or not _lock.acquire(blocking=False):return
    db=None
    try:
        LeagueBase.metadata.create_all(bind=engine)
        db=SessionLocal();settled=settle_pending(db,key,now_utc());games=fresh_games(db,now_utc());made=0
        for slug,label in LEAGUES.items():
            if not any(g.get('league')==label for g in games):continue
            try:
                history=load_league_history(key,slug)
                as_of=now_utc()
                usable=len(clean_history(history,slug,as_of))
                created=create_league_picks(db,games,history,slug,as_of)
                made+=created
                print('Basketball league %s: %d usable past games, %d new private picks.'%(slug,usable,created))
            except Exception as e:
                db.rollback();print('Basketball league test %s failed (%s); isolated.'%(slug,type(e).__name__))
        print('Basketball leagues: %d private picks frozen; %d settled.'%(made,settled))
    except Exception as e:
        if db is not None:db.rollback()
        print('Basketball league test error (%s); football unaffected.'%type(e).__name__)
    finally:
        if db is not None:db.close()
        _lock.release()

@router.get('/summary')
def summary(user:User=Depends(require_admin),db=Depends(get_db)):
    try:
        counts=db.query(LeagueShadow.league,LeagueShadow.result,func.count(LeagueShadow.id)).filter_by(model_version=VERSION).group_by(LeagueShadow.league,LeagueShadow.result).all()
        byslug={slug:{'league':name,'won':0,'lost':0,'pending':0} for slug,name in LEAGUES.items()}
        for slug,result,count in counts:
            if slug in byslug and result in ('won','lost','pending'):byslug[slug][result]=count
        recent_rows=(db.query(LeagueShadow).filter_by(model_version=VERSION)
                     .order_by(LeagueShadow.kickoff_utc.desc(),LeagueShadow.id.desc()).limit(30).all())
        recent=[]
        for r in recent_rows:
            if r.league not in LEAGUES or r.selection not in ('home','away'):continue
            recent.append({'league':LEAGUES[r.league],'home':r.home,'away':r.away,
                           'pick':(r.home if r.selection=='home' else r.away)+' to win',
                           'result':r.result,'home_score':r.home_score,'away_score':r.away_score,
                           'kickoff_utc':r.kickoff_utc.replace(tzinfo=timezone.utc).isoformat(),
                           'predicted_at_utc':r.predicted_at_utc.replace(tzinfo=timezone.utc).isoformat(),
                           'settled_at_utc':r.settled_at_utc.replace(tzinfo=timezone.utc).isoformat() if r.settled_at_utc else None})
        return {'status':'ok','mode':'private league test; no odds or profit claims',
                'leagues':list(byslug.values()),'recent':recent}
    except SQLAlchemyError:
        db.rollback();return {'status':'not_ready','leagues':[]}
