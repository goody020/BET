"""Basketball schedule adapter (staging only; not wired into the live board).

API-Sports API-Basketball, not the separate API-NBA product. A key must be
provided via BASKETBALL_API_KEY. No predictions, odds, settlement, DB writes,
or HTTP endpoint are performed here. Calls are intended for a scheduled
server-side batch, never one call per site visitor.
"""
import os
from datetime import datetime, timedelta, timezone
import requests

BASE_URL = 'https://v1.basketball.api-sports.io'
# League IDs should be verified against /leagues for the account before launch.
# Name and country must match as well; ambiguous or unknown competitions are omitted.
ALLOWED_LEAGUES = {
    ('nba', 'usa'): 'NBA',
    ('wnba', 'usa'): 'WNBA',
    ('euroleague', 'world'): 'EuroLeague',
    ('euroleague', 'europe'): 'EuroLeague',
    ('eurocup', 'world'): 'EuroCup',
    ('eurocup', 'europe'): 'EuroCup',
    ('acb', 'spain'): 'Spain ACB',
}

class BasketballFeedError(Exception):
    pass

def parse_time(value):
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return dt.astimezone(timezone.utc) if dt.utcoffset() is not None else None
    except (ValueError, TypeError, OverflowError):
        return None

def normalize_game(item):
    if not isinstance(item, dict):
        return None
    league = item.get('league') or {}
    country = item.get('country') or {}
    teams = item.get('teams') or {}
    status = item.get('status') or {}
    if not all(isinstance(x, dict) for x in (league, country, teams, status)):
        return None
    name = str(league.get('name') or '').strip().casefold()
    nation = str(country.get('name') or '').strip().casefold()
    league_label = ALLOWED_LEAGUES.get((name, nation))
    kickoff = parse_time(item.get('date'))
    home, away = teams.get('home') or {}, teams.get('away') or {}
    if not isinstance(home, dict) or not isinstance(away, dict):
        return None
    if not league_label or not kickoff or str(status.get('short') or '').upper() != 'NS':
        return None
    if not item.get('id') or not home.get('id') or not away.get('id'):
        return None
    if not isinstance(home.get('name'), str) or not home['name'].strip():
        return None
    if not isinstance(away.get('name'), str) or not away['name'].strip():
        return None
    return {'id': str(item['id']), 'league': league_label,
            'home_id': str(home['id']), 'home': home['name'].strip(),
            'away_id': str(away['id']), 'away': away['name'].strip(),
            'start_utc': kickoff.isoformat(), 'status': 'scheduled'}

def fetch_upcoming(now=None, hours=48, key=None, session=None):
    """Fetch an all-or-nothing 48h slate, returning only verified scheduled games.

    Raises on missing key, provider errors, malformed responses, or partial fetch;
    caller must keep any previous good cache and isolate errors from football.
    Provider's names/coverage and commercial rights must be verified at launch.
    """
    now = now or datetime.now(timezone.utc)
    if now.utcoffset() is None:
        raise ValueError('now must have a timezone')
    now = now.astimezone(timezone.utc)
    if not isinstance(hours, int) or not 1 <= hours <= 72:
        raise ValueError('hours must be an integer between 1 and 72')
    key = (key if key is not None else os.getenv('BASKETBALL_API_KEY', '')).strip()
    if not key:
        raise BasketballFeedError('Basketball API key is not configured')
    session = session or requests
    end = now + timedelta(hours=hours)
    days = (end.date() - now.date()).days + 1
    games = {}
    for offset in range(days):
        day = (now.date() + timedelta(days=offset)).isoformat()
        try:
            response = session.get(BASE_URL + '/games', params={'date': day, 'timezone': 'UTC'},
                                   headers={'x-apisports-key': key}, timeout=12)
            response.raise_for_status()
            body = response.json()
        except (requests.RequestException, ValueError) as exc:
            raise BasketballFeedError('Basketball provider request failed') from exc
        if not isinstance(body, dict) or body.get('errors') or not isinstance(body.get('response'), list):
            raise BasketballFeedError('Basketball provider returned an error or invalid response')
        for item in body['response']:
            game = normalize_game(item)
            if game and now < parse_time(game['start_utc']) <= end:
                games[game['id']] = game
    return sorted(games.values(), key=lambda g: (g['start_utc'], g['id']))
