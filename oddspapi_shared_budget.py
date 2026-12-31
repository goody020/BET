"""Fail-closed shared gate for this application's OddsPapi calls.

Starts paused: historic/external usage is unknown. Admin must first verify at
least 60 requests remain and that the provider's terms permit the intended use.
Budgets count attempted requests, not provider credits or external usage.
"""
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from sqlalchemy import MetaData, Table, Column, String, Boolean, DateTime, select, update, func
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

meta=MetaData()
state=Table('oddspapi_budget_state',meta,
    Column('id',String(10),primary_key=True),
    Column('paused',Boolean,nullable=False),
    Column('inflight',String(32)),
    Column('reason',String(80),nullable=False))
attempts=Table('oddspapi_budget_attempts',meta,
    Column('id',String(32),primary_key=True),
    Column('at_utc',DateTime,nullable=False,index=True))
DAILY_LIMIT=3
ROLLING_LIMIT=60
ROLLING_DAYS=31

class BudgetDenied(Exception): pass

def now_utc(): return datetime.now(timezone.utc).replace(tzinfo=None)

def prepare(engine):
    if engine.dialect.name not in ('postgresql','sqlite'): raise BudgetDenied('unsupported_database')
    meta.create_all(engine)
    ins=pg_insert if engine.dialect.name=='postgresql' else sqlite_insert
    with engine.begin() as c:
        c.execute(ins(state).values(id='shared',paused=True,inflight=None,
            reason='initially_paused_verify_account').on_conflict_do_nothing(index_elements=['id']))

def _lock_row(c):
    # UPDATE obtains a write lock even under SQLite; Postgres locks this row.
    c.execute(update(state).where(state.c.id=='shared').values(reason=state.c.reason))
    return c.execute(select(state).where(state.c.id=='shared')).mappings().one()

def _counts(c,now):
    midnight=now.replace(hour=0,minute=0,second=0,microsecond=0)
    def count(since):
        return c.execute(select(func.count()).select_from(attempts).where(attempts.c.at_utc>=since)).scalar_one()
    return count(midnight),count(now-timedelta(days=ROLLING_DAYS))

def status(engine,now=None):
    prepare(engine); now=now or now_utc()
    with engine.connect() as c:
        row=dict(c.execute(select(state).where(state.c.id=='shared')).mappings().one())
        day,rolling=_counts(c,now)
    return {'paused':row['paused'],'inflight':bool(row['inflight']),'reason':row['reason'],
            'attempts_today':day,'daily_limit':DAILY_LIMIT,'attempts_rolling_31_days':rolling,
            'rolling_limit':ROLLING_LIMIT,'external_usage_included':False}

def available(engine):
    snapshot=status(engine)
    return (not snapshot['paused'] and not snapshot['inflight'] and
            snapshot['attempts_today'] < DAILY_LIMIT and
            snapshot['attempts_rolling_31_days'] < ROLLING_LIMIT)

def resume(engine):
    prepare(engine)
    with engine.begin() as c:
        row=_lock_row(c)
        if row['inflight']: return False
        c.execute(update(state).where(state.c.id=='shared').values(paused=False,reason='manually_resumed'))
    return True

def reserve(engine,now=None):
    prepare(engine); now=now or now_utc(); ticket=uuid4().hex
    with engine.begin() as c:
        row=_lock_row(c)
        if row['paused'] or row['inflight']: raise BudgetDenied('paused_or_inflight')
        day,rolling=_counts(c,now)
        if day>=DAILY_LIMIT: raise BudgetDenied('daily_limit')
        if rolling>=ROLLING_LIMIT: raise BudgetDenied('rolling_limit')
        c.execute(attempts.insert().values(id=ticket,at_utc=now))
        c.execute(update(state).where(state.c.id=='shared').values(inflight=ticket,reason='request_in_flight'))
    return ticket

def finish(engine,ticket,ok):
    with engine.begin() as c:
        updated=c.execute(update(state).where(state.c.id=='shared',state.c.inflight==ticket)
            .values(inflight=None,paused=not ok,reason='ready' if ok else 'provider_or_network_error'))
        if updated.rowcount!=1: raise BudgetDenied('reservation_mismatch')
