"""Persistent, fail-closed gate shared by both in-app The Odds API callers.

Starts paused because the last observed balance was exhausted. No automatic
reset: an administrator must verify the balance before resuming. A committed
in-flight reservation survives crashes, intentionally blocking later calls.
Does not account for other applications or dashboard usage.
"""
from uuid import uuid4
from sqlalchemy import MetaData, Table, Column, String, Boolean, Integer, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

metadata = MetaData()
state = Table('odds_shared_guard', metadata,
    Column('id', Integer, primary_key=True),
    Column('paused', Boolean, nullable=False),
    Column('inflight', String(32)),
    Column('reason', String(80), nullable=False),
    Column('remaining', Integer))
FLOOR = 35

class GuardDenied(Exception): pass

def prepare(engine):
    if engine.dialect.name not in ('postgresql', 'sqlite'):
        raise GuardDenied('unsupported database')
    metadata.create_all(engine)
    insert = pg_insert if engine.dialect.name == 'postgresql' else sqlite_insert
    with engine.begin() as c:
        c.execute(insert(state).values(id=1, paused=True, inflight=None,
            reason='initially_paused_verify_credits', remaining=None)
            .on_conflict_do_nothing(index_elements=['id']))

def status(engine):
    prepare(engine)
    with engine.connect() as c:
        return dict(c.execute(select(state).where(state.c.id == 1)).mappings().one())

def resume(engine):
    prepare(engine)
    with engine.begin() as c:
        result = c.execute(update(state).where(state.c.id == 1, state.c.inflight.is_(None))
            .values(paused=False, reason='manually_resumed', remaining=None))
        return result.rowcount == 1

def reserve(engine):
    prepare(engine)
    ticket = uuid4().hex
    with engine.begin() as c:
        result = c.execute(update(state).where(state.c.id == 1, state.c.paused.is_(False),
            state.c.inflight.is_(None)).values(inflight=ticket, reason='request_in_flight'))
        if result.rowcount != 1:
            raise GuardDenied('paused or another request is in flight')
    return ticket

def finish(engine, ticket, response=None):
    """Only a successful HTTP response with a verified safe balance resumes calls."""
    remaining = None
    try:
        raw = response.headers.get('x-requests-remaining') if response is not None else None
        if raw is not None and str(raw).isdigit(): remaining = int(raw)
    except (AttributeError, ValueError, TypeError):
        pass
    safe = response is not None and response.status_code == 200 and remaining is not None and remaining > FLOOR
    reason = 'ready' if safe else 'provider_error_or_low_or_unknown_balance'
    with engine.begin() as c:
        result = c.execute(update(state).where(state.c.id == 1, state.c.inflight == ticket)
            .values(inflight=None, paused=not safe, reason=reason, remaining=remaining))
        if result.rowcount != 1: raise GuardDenied('reservation mismatch')

def guarded_get(engine, session, url, **kwargs):
    ticket = reserve(engine)
    try:
        response = session.get(url, **kwargs)
    except Exception:
        finish(engine, ticket)
        raise
    finish(engine, ticket, response)
    return response
