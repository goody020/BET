"""Manual, admin-only API-Basketball connectivity probe.

No scheduler, no public picks, no fixture persistence, no line ingestion.
Uses PostgreSQL shared accounting; requests from dashboards or other apps are
not counted locally. This doesn't mitigate Render shared-IP provider limits.
"""
import os
from datetime import datetime, timezone
import requests
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.exc import SQLAlchemyError
from app import User, engine
from admin import require_admin
from research_provider_budget import initialize, reserve, halt, BudgetDenied

router = APIRouter(prefix='/admin/api-basketball-private', tags=['admin'])
BASE = 'https://v1.basketball.api-sports.io/games'
PROVIDER = 'api_basketball'
LIMITS = {'day': 10, 'minute': 1}
LEAGUES = {12: 'NBA', 120: 'EuroLeague', 194: 'EuroCup', 1: 'Australian NBL'}


def enabled():
    return os.getenv('API_BASKETBALL_PRIVATE_PROBE', '').strip().lower() == 'true'


def configured():
    return bool(os.getenv('API_BASKETBALL_KEY', '').strip())


def prepare(db_engine):
    if db_engine.dialect.name != 'postgresql':
        raise ValueError('PostgreSQL required')
    initialize(db_engine)


def _halt_safely(db_engine):
    try:
        halt(db_engine, PROVIDER)
    except SQLAlchemyError:
        # No caller may proceed on database failure; return sanitized failure.
        pass


def probe(db_engine, key, now=None, session=requests):
    """One date-only request. Fail closed and persist halt on provider warning."""
    if db_engine.dialect.name != 'postgresql':
        return {'status': 'database_requires_postgresql'}
    now = now or datetime.now(timezone.utc)
    if now.utcoffset() is None:
        return {'status': 'invalid_clock'}
    day = now.astimezone(timezone.utc).date().isoformat()
    try:
        reserve(db_engine, PROVIDER, now, LIMITS)
    except BudgetDenied:
        return {'status': 'budget_or_pause'}
    except (SQLAlchemyError, ValueError):
        return {'status': 'budget_database_unavailable'}
    try:
        # One attempt, no automatic retries or redirects; don't expose exception.
        r = session.get(BASE, params={'date': day}, headers={'x-apisports-key': key},
                        timeout=15, allow_redirects=False, stream=True)
        try:
            if r.status_code != 200:
                _halt_safely(db_engine)
                return {'status': 'provider_error', 'http_status': r.status_code}
            try:
                remaining = int(r.headers.get('x-ratelimit-requests-remaining', ''))
            except (TypeError, ValueError):
                _halt_safely(db_engine)
                return {'status': 'missing_quota_header'}
            if remaining <= 80:
                _halt_safely(db_engine)
                return {'status': 'provider_quota_floor'}
            chunks=[]; size=0
            for chunk in r.iter_content(chunk_size=65536):
                size += len(chunk)
                if size > 4_000_000:
                    _halt_safely(db_engine)
                    return {'status':'response_too_large'}
                chunks.append(chunk)
            import json
            body=json.loads(b''.join(chunks))
        finally:
            r.close()
    except (requests.RequestException, ValueError, TypeError):
        _halt_safely(db_engine)
        return {'status': 'network_or_invalid_response'}
    if not isinstance(body, dict) or body.get('errors') not in ([], {}) or not isinstance(body.get('response'), list):
        _halt_safely(db_engine)
        return {'status': 'provider_api_error'}
    counts={name: 0 for name in LEAGUES.values()}
    for g in body['response']:
        if isinstance(g, dict) and isinstance(g.get('league'), dict):
            league_id=g['league'].get('id')
            if type(league_id) is int and league_id in LEAGUES:
                counts[LEAGUES[league_id]] += 1
    return {'status': 'ok', 'date_utc': day, 'league_game_counts': counts,
            'provider_remaining': remaining, 'mode': 'private_manual_test',
            'freshness_and_rights': 'unverified'}


@router.get('/status')
def status(user: User = Depends(require_admin)):
    return {'enabled': enabled(), 'key_configured': configured(),
            'postgresql': engine.dialect.name == 'postgresql',
            'mode': 'private_manual_test', 'automatic_calls': False}


@router.post('/prepare')
def prepare_budget(user: User = Depends(require_admin)):
    if not enabled():
        raise HTTPException(status_code=403, detail='Private probe disabled')
    try:
        prepare(engine)
    except (SQLAlchemyError, ValueError):
        raise HTTPException(status_code=503, detail='Budget database unavailable') from None
    return {'status': 'budget_tables_ready'}


@router.post('/probe')
def run_probe(user: User = Depends(require_admin)):
    if not enabled():
        raise HTTPException(status_code=403, detail='Private probe disabled')
    key=os.getenv('API_BASKETBALL_KEY', '').strip()
    if not key:
        raise HTTPException(status_code=503, detail='API Basketball key not configured')
    return probe(engine, key)
