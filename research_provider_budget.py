"""Shared transactional provider budget for private research.

No network calls. Initialize as an explicit migration before use. Postgres is
intended for deployment; SQLite support is only for offline tests. Counters
cover only callers that use this guard, not dashboards or external services.
"""
from datetime import datetime, timezone
from sqlalchemy import (MetaData, Table, Column, String, Integer, Boolean,
                        CheckConstraint, select, update)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

metadata = MetaData()
state = Table('research_provider_state', metadata,
              Column('provider', String(64), primary_key=True),
              Column('halted', Boolean, nullable=False, default=False))
counters = Table('research_provider_counters', metadata,
                 Column('provider', String(64), primary_key=True),
                 Column('window', String(24), primary_key=True),
                 Column('period', String(32), primary_key=True),
                 Column('used', Integer, nullable=False, default=0),
                 CheckConstraint('used >= 0', name='research_budget_used_nonnegative'))

class BudgetDenied(Exception): pass


def initialize(engine):
    """Explicit setup only; do not call from application startup."""
    if engine.dialect.name not in ('postgresql', 'sqlite'):
        raise ValueError('unsupported database')
    metadata.create_all(engine)


def _insert(engine, table, values, keys):
    if engine.dialect.name == 'postgresql':
        ins = pg_insert(table)
    elif engine.dialect.name == 'sqlite':
        ins = sqlite_insert(table)
    else:
        raise ValueError('unsupported database')
    return ins.values(**values).on_conflict_do_nothing(index_elements=keys)


def windows_at(now, limits):
    if not isinstance(now, datetime) or now.utcoffset() is None:
        raise ValueError('UTC-aware datetime required')
    now = now.astimezone(timezone.utc)
    formats = {'minute':'%Y-%m-%dT%H:%M', 'day':'%Y-%m-%d', 'month':'%Y-%m'}
    if not isinstance(limits, dict) or not limits:
        raise ValueError('limits required')
    out=[]
    for window, cap in sorted(limits.items()):
        if window not in formats or type(cap) is not int or cap <= 0:
            raise ValueError('invalid limit')
        out.append((window, now.strftime(formats[window]), cap))
    return out


def _provider(value):
    if not isinstance(value, str) or not value or len(value)>64 or not all(c.isalnum() or c in '_-' for c in value):
        raise ValueError('invalid provider')


def reserve(engine, provider, now, limits):
    """Atomically count one attempt in all configured windows, or none.

    Caller must reserve before I/O and halt separately on provider warning.
    DB exceptions propagate and MUST stop the caller before it makes a request.
    """
    _provider(provider); periods=windows_at(now, limits)
    with engine.begin() as conn:
        conn.execute(_insert(engine, state, {'provider':provider,'halted':False}, ['provider']))
        # Serialize all reservations and halts for the same provider.
        row=conn.execute(select(state.c.halted).where(state.c.provider==provider).with_for_update()).one()
        if row.halted: raise BudgetDenied('provider halted')
        for window, period, cap in periods:
            values={'provider':provider,'window':window,'period':period,'used':0}
            conn.execute(_insert(engine,counters,values,['provider','window','period']))
            stmt=(update(counters).where(counters.c.provider==provider,counters.c.window==window,
                   counters.c.period==period,counters.c.used<cap).values(used=counters.c.used+1))
            if conn.execute(stmt).rowcount != 1: raise BudgetDenied('budget reached')
    return True


def halt(engine, provider):
    """Persistent explicit stop; reset only through an explicit operator action."""
    _provider(provider)
    with engine.begin() as conn:
        conn.execute(_insert(engine,state,{'provider':provider,'halted':True},['provider']))
        conn.execute(update(state).where(state.c.provider==provider).values(halted=True))
