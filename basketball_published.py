"""Experimental NBA public board and its immutable dealt-pick receipt.

This is NOT a value/odds claim. Only pre-match moneyline picks including OT.
No predictions from other leagues and no prices or unsupported point lines.
"""
import json
import os
from datetime import datetime, timedelta, timezone
from sqlalchemy import Column, DateTime, Integer, String, UniqueConstraint, func
from sqlalchemy.exc import SQLAlchemyError
from sports_models import RatingsCache
from basketball_feed import parse_time
from basketball_shadow import BasketballShadow, ShadowBase, VERSION, naive_utc

class BasketballPublished(ShadowBase):
    __tablename__='basketball_public_picks'
    __table_args__=(UniqueConstraint('game_id', name='uq_basketball_public_game'),)
    id=Column(Integer,primary_key=True)
    game_id=Column(String(64),nullable=False,index=True)
    shadow_id=Column(Integer,nullable=False,unique=True)
    published_at_utc=Column(DateTime,nullable=False)
    kickoff_utc=Column(DateTime,nullable=False)
    home_id=Column(String(64),nullable=False)
    away_id=Column(String(64),nullable=False)
    home=Column(String(160),nullable=False)
    away=Column(String(160),nullable=False)
    selection=Column(String(8),nullable=False)
    model_version=Column(String(40),nullable=False)


def enabled():
    return os.getenv('BASKETBALL_PUBLIC_BETA_ENABLED','true').strip().lower() in ('1','true','yes','on')

def fresh_schedule(db,now):
    # Publish only fixtures on the currently pinned public board, never the
    # rotating feed behind it; otherwise records could include unseen picks.
    from basketball_board import read_board
    board=read_board(db)
    if not board:return []
    checked=parse_time(board.get('checked_at'));games=board.get('games')
    if not checked or checked>now+timedelta(minutes=5) or now-checked>timedelta(hours=8) or not isinstance(games,list):return []
    return [g for g in games if isinstance(g,dict) and g.get('league')=='NBA' and g.get('status')=='scheduled' and parse_time(g.get('start_utc')) and parse_time(g.get('start_utc'))>now]

def same_fixture(game, row):
    start=parse_time(game.get('start_utc'))
    return (start is not None and str(game.get('id'))==row.game_id and
            str(game.get('home_id'))==row.home_id and str(game.get('away_id'))==row.away_id and
            abs((naive_utc(start)-row.kickoff_utc).total_seconds())<=300)

def publish_ready(db,now=None):
    """Commit publicly dealt receipts first; no game can later be changed."""
    if not enabled():return 0
    now=now or datetime.now(timezone.utc);games=fresh_schedule(db,now)
    ids=[str(g.get('id')) for g in games if g.get('id')]
    if not ids:return 0
    shadows=db.query(BasketballShadow).filter(BasketballShadow.game_id.in_(ids),
        BasketballShadow.model_version==VERSION,BasketballShadow.result=='pending').all()
    byid={p.game_id:p for p in shadows};already={r[0] for r in db.query(BasketballPublished.game_id).filter(BasketballPublished.game_id.in_(ids)).all()}
    count=0
    for game in games:
        sid=str(game.get('id') or '');p=byid.get(sid);start=parse_time(game.get('start_utc'))
        if not p or sid in already or not start or not same_fixture(game,p):continue
        # Timestamp at publication is the actual server clock, not provider time.
        stamp=datetime.now(timezone.utc)
        if start<=stamp+timedelta(minutes=10) or p.predicted_at_utc>=naive_utc(stamp) or p.selection not in ('home','away'):continue
        db.add(BasketballPublished(game_id=sid,shadow_id=p.id,published_at_utc=naive_utc(stamp),
            kickoff_utc=p.kickoff_utc,home_id=p.home_id,away_id=p.away_id,home=p.home,away=p.away,
            selection=p.selection,model_version=p.model_version))
        already.add(sid);count+=1
    db.commit()
    return count

def pick_evidence(item, shadow):
    """Explain only information actually frozen with this exact public pick."""
    try:
        if (not shadow or shadow.model_version!=VERSION or item.model_version!=VERSION or
            shadow.game_id!=item.game_id or shadow.home_id!=item.home_id or shadow.away_id!=item.away_id or
            shadow.selection!=item.selection or shadow.kickoff_utc!=item.kickoff_utc or
            shadow.predicted_at_utc>=item.published_at_utc or item.published_at_utc>=item.kickoff_utc):return None
        history=json.loads(shadow.history_json)
        if not isinstance(history,list) or len(history)>2000:return None
        as_of=shadow.predicted_at_utc.replace(tzinfo=timezone.utc)
        # Stored history is a snapshot; do not infer availability from later data.
        cutoff=as_of-timedelta(hours=24)
        for game in history:
            t=parse_time(game.get('start')) if isinstance(game,dict) else None
            if not t or t>=cutoff:return None
        from basketball_model import fit_elo
        _,counts=fit_elo(history,'nba',as_of)
        h=counts.get(item.home_id,0);a=counts.get(item.away_id,0)
        if h<8 or a<8:return None
        return {'home_games':h,'away_games':a,'as_of_utc':as_of.isoformat()}
    except (ValueError,TypeError,AttributeError,OverflowError):return None

def attach_picks(db,games,now):
    if not enabled() or not games:return games
    ids=[str(g.get('id')) for g in games if isinstance(g,dict) and g.get('id')]
    if not ids:return games
    rows=db.query(BasketballPublished).filter(BasketballPublished.game_id.in_(ids)).all()
    byid={x.game_id:x for x in rows}
    shadow_ids=[x.shadow_id for x in rows]
    shadows={x.id:x for x in db.query(BasketballShadow).filter(BasketballShadow.id.in_(shadow_ids)).all()} if shadow_ids else {}
    for game in games:
        if not isinstance(game,dict):continue
        item=byid.get(str(game.get('id')))
        if not item or not same_fixture(game,item) or item.published_at_utc>=item.kickoff_utc:continue
        if item.selection not in ('home','away'):continue
        selected=item.home if item.selection=='home' else item.away
        game['pick']={'label':selected+' to win','market':'Game winner including overtime',
                      'note':'Experimental NBA model using recent team results. No odds shown.',
                      'closed':item.kickoff_utc<=naive_utc(now) or game.get('status')!='scheduled'}
        evidence=pick_evidence(item,shadows.get(item.shadow_id))
        if evidence:game['pick']['evidence']=evidence
    return games

def public_record(db):
    if not enabled():return None
    try:
        base=db.query(BasketballPublished,BasketballShadow).join(BasketballShadow,BasketballPublished.shadow_id==BasketballShadow.id).filter(BasketballPublished.published_at_utc<BasketballPublished.kickoff_utc)
        counts=dict(db.query(BasketballShadow.result,func.count(BasketballPublished.id)).join(BasketballPublished,BasketballPublished.shadow_id==BasketballShadow.id).filter(BasketballPublished.published_at_utc<BasketballPublished.kickoff_utc).group_by(BasketballShadow.result).all())
        won=counts.get('won',0);lost=counts.get('lost',0);pending=counts.get('pending',0)
        rows=base.filter(BasketballShadow.result.in_(['won','lost'])).order_by(BasketballPublished.kickoff_utc.desc()).limit(10).all()
        recent=[]
        for p,s in rows:
            recent.append({'home':p.home,'away':p.away,'pick':(p.home if p.selection=='home' else p.away)+' to win',
                           'result':s.result,'score':str(s.home_score)+'–'+str(s.away_score),
                           'kickoff_utc':p.kickoff_utc.replace(tzinfo=timezone.utc).isoformat()})
        return {'won':won,'lost':lost,'pending':pending,'recent':recent}
    except SQLAlchemyError:
        db.rollback();return None
