"""Private, prospective NBA points research from existing snapshots only.

No provider requests, odds prices, public picks, profitability claims or changes
in the winner model. The scoring heuristic is exploratory and was weak in
prior historical totals tests. A saved line is not proof of executable odds.
"""
import json
import math
import threading
from collections import defaultdict
from datetime import datetime,timedelta,timezone
from decimal import Decimal,InvalidOperation
from fastapi import APIRouter,Depends
from sqlalchemy import Column,DateTime,Float,Integer,String,UniqueConstraint,func
from sqlalchemy.exc import SQLAlchemyError,IntegrityError
from sqlalchemy.orm import declarative_base
from app import engine,SessionLocal,User,get_db
from admin import require_admin
from sports_models import RatingsCache
from basketball_feed import parse_time
from basketball_shadow import BasketballShadow,VERSION as WINNER_VERSION,naive_utc

router=APIRouter(prefix='/admin/basketball-points-research',tags=['admin'])
PointsBase=declarative_base()
VERSION='nba-points-shadow-v1'
PREFIX='basketball:oddspapi:lines:'
KINDS=('game_total','home_total','away_total')
_lock=threading.Lock()

class PointsShadow(PointsBase):
    __tablename__='basketball_points_shadow'
    __table_args__=(UniqueConstraint('game_id','kind','model_version',name='uq_points_game_kind_version'),)
    id=Column(Integer,primary_key=True)
    game_id=Column(String(64),nullable=False,index=True)
    shadow_id=Column(Integer,nullable=False,index=True)
    model_version=Column(String(48),nullable=False,index=True)
    kind=Column(String(20),nullable=False,index=True)
    side=Column(String(8),nullable=False)
    line=Column(String(24),nullable=False)
    bookmaker=Column(String(100),nullable=False)
    source_event_id=Column(String(100),nullable=False)
    captured_at_utc=Column(DateTime,nullable=False)
    predicted_at_utc=Column(DateTime,nullable=False)
    kickoff_utc=Column(DateTime,nullable=False,index=True)
    forecast_home=Column(Float,nullable=False)
    forecast_away=Column(Float,nullable=False)
    result=Column(String(12),nullable=False,default='pending',index=True)
    home_score=Column(Integer)
    away_score=Column(Integer)
    settled_at_utc=Column(DateTime)


def now_utc():return datetime.now(timezone.utc)

def line_value(raw):
    if raw is None or isinstance(raw,bool):return None
    try:value=Decimal(str(raw))
    except (InvalidOperation,ValueError):return None
    if not value.is_finite() or value<=0 or value>1000 or value*2!=(value*2).to_integral_value():return None
    return value

def forecast_points(shadow,as_of):
    """Use only the already-frozen validated same-league history snapshot."""
    predicted=shadow.predicted_at_utc.replace(tzinfo=timezone.utc)
    kickoff=shadow.kickoff_utc.replace(tzinfo=timezone.utc)
    if shadow.model_version!=WINNER_VERSION or predicted>as_of or predicted>=kickoff:return None
    try:games=json.loads(shadow.history_json)
    except (ValueError,TypeError):return None
    if not isinstance(games,list) or not games or len(games)>200:return None
    scores=defaultdict(lambda:[0,0,0]);seen=set();total=0
    for g in games:
        if not isinstance(g,dict) or not isinstance(g.get('league'),dict) or g['league'].get('slug')!='nba':return None
        if str(g.get('status') or '').upper() not in ('FT','AOT'):return None
        start=parse_time(g.get('start'));home=g.get('home');away=g.get('away');gid=str(g.get('id') or '')
        if not start or start>=predicted-timedelta(hours=24) or not gid or gid in seen or gid==shadow.game_id:return None
        if not isinstance(home,dict) or not isinstance(away,dict):return None
        h=str(home.get('id') or '');a=str(away.get('id') or '');hs=home.get('score');aws=away.get('score')
        if not h or not a or h==a or any(isinstance(x,bool) or not isinstance(x,int) or x<0 for x in (hs,aws)) or hs==aws:return None
        seen.add(gid);total+=hs+aws
        for tid,own,opp in ((h,hs,aws),(a,aws,hs)):
            scores[tid][0]+=1;scores[tid][1]+=own;scores[tid][2]+=opp
    h=scores.get(shadow.home_id);a=scores.get(shadow.away_id)
    if not h or not a or h[0]<8 or a[0]<8:return None
    mean=total/(2*len(games))
    def delta(team,index):return (team[index]/team[0]-mean)*team[0]/(team[0]+10)
    hp=mean+delta(h,1)+delta(a,2)+1.5
    ap=mean+delta(a,1)+delta(h,2)-1.5
    return (hp,ap) if all(math.isfinite(v) and 0<=v<=300 for v in (hp,ap)) else None

def freeze_points(db,now):
    """Freeze at most one first-observed line per game and market kind."""
    rows=(db.query(RatingsCache).filter(RatingsCache.cache_key.like(PREFIX+'%'))
          .order_by(RatingsCache.updated.desc()).limit(2).all())
    candidates=[]
    for cached in rows:
        try:data=json.loads(cached.teams_json)
        except (TypeError,ValueError):continue
        if not isinstance(data,dict) or data.get('status')!='ok' or not isinstance(data.get('lines'),list):continue
        candidates.extend(x for x in data['lines'] if isinstance(x,dict))
    candidates.sort(key=lambda x:(str(x.get('captured_at') or ''),str(x.get('bookmaker') or ''),str(x.get('line') or '')))
    ids={str(x.get('game_id') or '') for x in candidates if x.get('game_id')}
    if not ids:return 0
    shadows=db.query(BasketballShadow).filter(BasketballShadow.game_id.in_(ids),BasketballShadow.model_version==WINNER_VERSION,BasketballShadow.result=='pending').all()
    byid={x.game_id:x for x in shadows}
    existing={(x[0],x[1]) for x in db.query(PointsShadow.game_id,PointsShadow.kind).filter(PointsShadow.model_version==VERSION,PointsShadow.game_id.in_(ids)).all()}
    created=0
    for line in candidates:
        gid=str(line.get('game_id') or '');kind=line.get('kind');p=byid.get(gid)
        if not p or kind not in KINDS or (gid,kind) in existing or line.get('period')!='full_game_including_overtime':continue
        captured=parse_time(line.get('captured_at'));start=parse_time(line.get('kickoff'));value=line_value(line.get('line'))
        book=line.get('bookmaker');source=line.get('source_event_id');kickoff=p.kickoff_utc.replace(tzinfo=timezone.utc)
        if not captured or not start or not value or line.get('freshness_verified') is not False:continue
        if not isinstance(book,str) or not book or len(book)>100 or not isinstance(source,str) or not source or len(source)>100:continue
        if captured>now or now-captured>timedelta(hours=1) or captured>=start or abs((start-kickoff).total_seconds())>300 or kickoff<=now+timedelta(minutes=10):continue
        forecast=forecast_points(p,now)
        if not forecast:continue
        hp,ap=forecast;target=hp+ap if kind=='game_total' else hp if kind=='home_total' else ap
        delta=target-float(value)
        if abs(delta)<1e-9:continue
        stamp=now_utc()  # Real write-time guard; never freeze after tipoff.
        if captured>stamp or kickoff<=stamp+timedelta(minutes=10) or p.predicted_at_utc>naive_utc(stamp):continue
        db.add(PointsShadow(game_id=gid,shadow_id=p.id,model_version=VERSION,kind=kind,side='over' if delta>0 else 'under',line=str(value),bookmaker=book,source_event_id=source,captured_at_utc=naive_utc(captured),predicted_at_utc=naive_utc(stamp),kickoff_utc=p.kickoff_utc,forecast_home=hp,forecast_away=ap,result='pending'))
        existing.add((gid,kind));created+=1
    db.commit();return created

def settle_points(db,now):
    rows=(db.query(PointsShadow,BasketballShadow).join(BasketballShadow,PointsShadow.shadow_id==BasketballShadow.id)
          .filter(PointsShadow.model_version==VERSION,PointsShadow.result=='pending',BasketballShadow.result.in_(('won','lost'))).limit(500).all())
    settled=0
    for row,base in rows:
        hs,aws=base.home_score,base.away_score;line=line_value(row.line)
        if (base.model_version!=WINNER_VERSION or row.game_id!=base.game_id or row.kickoff_utc!=base.kickoff_utc or
            base.predicted_at_utc>row.predicted_at_utc or row.predicted_at_utc>=row.kickoff_utc or row.predicted_at_utc>naive_utc(now) or
            row.captured_at_utc>row.predicted_at_utc or row.side not in ('over','under') or row.kind not in KINDS or not line or
            base.selection not in ('home','away') or not base.settled_at_utc or base.settled_at_utc<=base.kickoff_utc or
            base.settled_at_utc>naive_utc(now) or any(isinstance(x,bool) or not isinstance(x,int) or x<0 for x in (hs,aws)) or hs==aws):continue
        winner=(hs>aws) if base.selection=='home' else (aws>hs)
        if (base.result=='won')!=winner:continue
        actual=hs+aws if row.kind=='game_total' else hs if row.kind=='home_total' else aws
        margin=Decimal(actual)-line
        if row.side=='under':margin=-margin
        row.result='won' if margin>0 else 'lost' if margin<0 else 'push'
        row.home_score=hs;row.away_score=aws;row.settled_at_utc=naive_utc(now);settled+=1
    db.commit();return settled

def run_points_research():
    if not _lock.acquire(blocking=False):return
    db=None
    try:
        PointsBase.metadata.create_all(bind=engine)
        db=SessionLocal();now=now_utc();settled=settle_points(db,now);created=freeze_points(db,now)
        print('Basketball private points: %d frozen, %d settled.'%(created,settled))
    except Exception as exc:
        if db is not None:db.rollback()
        print('Basketball private points unavailable (%s); public picks unaffected.'%type(exc).__name__)
    finally:
        if db is not None:db.close()
        _lock.release()

@router.get('/summary')
def summary(user:User=Depends(require_admin),db=Depends(get_db)):
    try:
        raw=db.query(PointsShadow.kind,PointsShadow.result,func.count(PointsShadow.id)).filter_by(model_version=VERSION).group_by(PointsShadow.kind,PointsShadow.result).all()
        counts={k:{'kind':k,'won':0,'lost':0,'push':0,'pending':0} for k in KINDS}
        for kind,result,n in raw:
            if kind in counts and result in ('won','lost','push','pending'):counts[kind][result]=n
        return {'status':'ok','mode':'private experimental points research; no odds or profit claim','markets':list(counts.values())}
    except SQLAlchemyError:
        db.rollback();return {'status':'not_ready','markets':[]}
