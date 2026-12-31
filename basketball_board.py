"""Customer NBA upcoming-game board, independent of pick settlement.

Started games disappear and fresh upcoming NBA games are appended in a
background job. No provider call occurs on page views and no game is settled
by removing it from this list. Other leagues remain private research only.
"""
import json
import os
import threading
from datetime import datetime,timedelta,timezone
from app import SessionLocal
from sports_models import RatingsCache
from basketball_feed import ALLOWED_LEAGUES, parse_time
from basketball_shadow import provider_get

BOARD_KEY='basketball:boardpin:v1'
SCHEDULE_KEY='basketball:schedule:v1'
TERMINAL={'finished','postponed','cancelled'}
LIVE={'Q1','Q2','Q3','Q4','H1','H2','OT','HT','BT','LIVE'}
SLUGS={label:slug for slug,label in ALLOWED_LEAGUES.items()}
_lock=threading.Lock()

def utcnow():return datetime.now(timezone.utc)

def read_fresh_schedule(db,now,exclude=None):
    row=db.query(RatingsCache).filter_by(cache_key=SCHEDULE_KEY).first()
    if not row:return [],None
    try:
        data=json.loads(row.teams_json);stamp=parse_time(data.get('updated_at'));games=data.get('games')
        if not stamp or stamp>now+timedelta(minutes=5) or now-stamp>timedelta(hours=8) or not isinstance(games,list):return [],None
        seen=set();out=[];exclude=exclude or set()
        for g in games:
            if not isinstance(g,dict):continue
            gid=str(g.get('id') or '');start=parse_time(g.get('start_utc'))
            if not gid.isascii() or not gid.isdigit() or len(gid)>20 or gid in seen or gid in exclude:continue
            if not start or start<=now or g.get('status')!='scheduled' or g.get('league') not in SLUGS:continue
            if not g.get('home') or not g.get('away') or not g.get('home_id') or not g.get('away_id'):continue
            seen.add(gid)
            out.append({'id':gid,'league':g['league'],'home':str(g['home'])[:160],'away':str(g['away'])[:160],
                        'home_id':str(g['home_id']),'away_id':str(g['away_id']),
                        'start_utc':start.isoformat(),'status':'scheduled'})
        # Picks tend to be NBA, so keep those at the top without reordering later.
        out.sort(key=lambda g:(g['league']!='NBA',g['start_utc'],g['id']))
        return out,stamp
    except (ValueError,TypeError,AttributeError):return [],None

def read_board(db):
    row=db.query(RatingsCache).filter_by(cache_key=BOARD_KEY).first()
    if not row:return None
    try:
        data=json.loads(row.teams_json)
        if not isinstance(data,dict) or not isinstance(data.get('games'),list) or not data['games'] or not parse_time(data.get('pinned_at')):return None
        return data
    except (TypeError,ValueError,AttributeError):return None

def _matches_game(saved,g):
    if not isinstance(g,dict) or str(g.get('id'))!=saved.get('id'):return False
    h=g.get('home') or {};a=g.get('away') or {};league=g.get('league') or {}
    return (all(isinstance(x,dict) for x in (h,a,league)) and str(h.get('id'))==saved.get('home_id') and
            str(a.get('id'))==saved.get('away_id') and league.get('slug')==SLUGS.get(saved.get('league')))

def apply_status(saved,g):
    """Update a pinned game only when the provider's identity and state match."""
    if saved.get('status') in TERMINAL or not _matches_game(saved,g):return False
    status=str(g.get('status') or '').upper()
    if status in ('FT','AOT','POST','CANC') and g.get('live') is True:return False
    if status in ('FT','AOT'):mapped='finished'
    elif status=='POST':mapped='postponed'
    elif status=='CANC':mapped='cancelled'
    elif status in LIVE or g.get('live') is True:mapped='live'
    elif status=='NS':mapped='scheduled'
    else:return False
    saved['status']=mapped
    # Only a still-scheduled game's corrected tipoff can change, never its teams.
    current=parse_time(g.get('start'))
    if mapped=='scheduled' and current:saved['start_utc']=current.isoformat()
    if mapped in ('live','finished'):
        h=g.get('home',{}).get('score');a=g.get('away',{}).get('score')
        if all(isinstance(x,int) and not isinstance(x,bool) and x>=0 for x in (h,a)):
            saved['home_score']=h;saved['away_score']=a
    return True

def collect_statuses(games,key,now,session=None):
    """Conservative identity checks; bounded calls and retry missing IDs later."""
    pending=[g for g in games if g.get('status') not in TERMINAL]
    if not pending:return True
    days={}
    for g in pending:
        start=parse_time(g.get('start_utc'))
        if start:days.setdefault(start.date().isoformat(),[]).append(g)
    kwargs={} if session is None else {'session':session}
    unresolved=[];complete=True
    for day,group in days.items():
        try:
            body=provider_get('/games/date/'+day,key,{'tz':'UTC','league':','.join(ALLOWED_LEAGUES)},**kwargs)
            games_data=body.get('data')
            if not isinstance(games_data,list):raise ValueError('invalid response')
            index={};duplicates=set()
            for item in games_data:
                if not isinstance(item,dict) or not item.get('id'):continue
                gid=str(item['id'])
                if gid in index:duplicates.add(gid)
                index[gid]=item
            for saved in group:
                match=index.get(saved['id']) if saved['id'] not in duplicates else None
                if not match or not apply_status(saved,match):unresolved.append(saved)
        except Exception:
            unresolved.extend(group)
    # Game IDs missing from a date response may have moved to a different day.
    # At most three extra requests per run; rotate so a large missing set is fair.
    if unresolved:
        offset=int(now.timestamp()//7200)%len(unresolved)
        ordered=unresolved[offset:]+unresolved[:offset]
        checked=set()
        for saved in ordered[:3]:
            try:
                body=provider_get('/games/'+saved['id'],key,session=kwargs.get('session')) if session is not None else provider_get('/games/'+saved['id'],key)
                if apply_status(saved,body.get('data')):checked.add(saved['id'])
            except Exception:pass
        complete=all(g['id'] in checked for g in unresolved)
    # An invalid stored timestamp is also unresolved, never silently complete.
    return complete and sum(len(v) for v in days.values())==len(pending)

def _write(db,row,board,now):
    row.teams_json=json.dumps(board,separators=(',',':'))
    row.updated=now.date().isoformat();db.add(row);db.commit()

def eligible_public(g,now):
    """Only upcoming NBA fixtures belong on the customer board.

    Hiding a started game is not result settlement or cancellation.
    """
    if not isinstance(g,dict) or g.get('league')!='NBA' or g.get('status')!='scheduled':return False
    tip=parse_time(g.get('start_utc'))
    return bool(tip and tip>now)

def run_board():
    key=os.getenv('BASKETBALL_API_KEY','').strip()
    if not key or not _lock.acquire(blocking=False):return
    db=None
    try:
        db=SessionLocal();now=utcnow();row=db.query(RatingsCache).filter_by(cache_key=BOARD_KEY).with_for_update().first()
        if row is None:
            games,stamp=read_fresh_schedule(db,now)
            games=[g for g in games if eligible_public(g,now)]
            if not games:return
            board={'pinned_at':now.isoformat(),'checked_at':stamp.isoformat(),'games':games}
            row=RatingsCache(cache_key=BOARD_KEY)
            _write(db,row,board,now)
            print('Basketball board: added %d upcoming NBA games.'%len(games))
        else:
            try:board=json.loads(row.teams_json)
            except (ValueError,TypeError):raise ValueError('invalid stored board')
            stored=board.get('games') if isinstance(board,dict) else None
            if not isinstance(stored,list) or not stored or not all(isinstance(g,dict) for g in stored):raise ValueError('invalid stored board')
            current=[g for g in stored if eligible_public(g,now)]
            # Rotation runs frequently, but provider status requests stay at
            # most once per 2 hours per board. Nothing is fetched on page views.
            last=parse_time(board.get('status_checked_at')) or parse_time(board.get('checked_at'))
            if current and (not last or last>now+timedelta(minutes=5) or now-last>=timedelta(hours=2)):
                if collect_statuses(current,key,now):board['checked_at']=now.isoformat()
                board['status_checked_at']=now.isoformat()
            current=[g for g in current if eligible_public(g,now)]
            # Keep remaining games in place, append new NBA fixtures from a
            # fresh schedule. Already-dealt picks remain in their own tables.
            # Avoid reviving explicit terminal states from an old feed, but
            # allow a started fixture whose kickoff was corrected into future.
            seen={str(g.get('id')) for g in stored if eligible_public(g,now) or g.get('status') in TERMINAL}
            upcoming,stamp=read_fresh_schedule(db,now,seen)
            fresh=[g for g in upcoming if eligible_public(g,now)]
            games=current+fresh
            if fresh and not current and stamp:board['checked_at']=stamp.isoformat()
            if games:
                board['games']=games
                if fresh:print('Basketball board: appended %d upcoming NBA games.'%len(fresh))
                _write(db,row,board,now)
            else:
                # Preserve the last stored board as a recovery anchor; response
                # filtering shows an empty board, not started or other leagues.
                _write(db,row,board,now)
                print('Basketball board: waiting for upcoming NBA games.')
        try:
            from basketball_published import publish_ready
            published=publish_ready(db,utcnow())
            if published:print('Basketball board: %d eligible beta picks released.'%published)
        except Exception as e:
            db.rollback();print('Basketball board beta release failed (%s); board preserved.'%type(e).__name__)
    except Exception as e:
        if db is not None:db.rollback()
        print('Basketball board error (%s); previous list preserved.'%type(e).__name__)
    finally:
        if db is not None:db.close()
        _lock.release()

def board_response(db,now=None):
    now=now or utcnow();board=read_board(db)
    if not board:
        return {'status':'not_configured' if not os.getenv('BASKETBALL_API_KEY','').strip() else 'waiting','updated_at':None,'games':[]}
    checked=parse_time(board.get('checked_at'))
    games=[g for g in board['games'] if eligible_public(g,now)]
    return {'status':'ok','updated_at':board.get('checked_at'),'pinned_at':board['pinned_at'],
            'server_now':now.isoformat(),'stale':not checked or now-checked>timedelta(hours=6),
            'all_complete':not games,'games':games}
