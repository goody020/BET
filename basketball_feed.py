"""SportAPI basketball schedule adapter; called in a server-side batch.

BASKETBALL_API_KEY contains a SportAPI key, never sent to the browser. This
adapter does not generate picks, odds or results. Verify account licensing and
live provider coverage before using its data commercially.
"""
import os
from datetime import datetime, timedelta, timezone
import requests

BASE_URL = 'https://sportapi.ai/api/basketball'
ALLOWED_LEAGUES = {'nba':'NBA', 'wnba':'WNBA', 'euroleague':'EuroLeague',
                   'eurocup':'EuroCup', 'nbl':'Australian NBL'}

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
    home, away = item.get('home') or {}, item.get('away') or {}
    if not all(isinstance(x, dict) for x in (league, home, away)):
        return None
    league_label = ALLOWED_LEAGUES.get(str(league.get('slug') or '').strip().casefold())
    kickoff = parse_time(item.get('start'))
    if not league_label or not kickoff or str(item.get('status') or '').upper() != 'NS' or item.get('live') is True:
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
    """Return a complete 48-hour slate or raise; never return partial pages."""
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
            response = session.get(BASE_URL + '/games/date/' + day,
                                   params={'tz':'UTC', 'league':','.join(ALLOWED_LEAGUES)},
                                   headers={'X-Api-Key':key}, timeout=12)
            response.raise_for_status()
            body = response.json()
        except (requests.RequestException, ValueError) as exc:
            raise BasketballFeedError('Basketball provider request failed') from exc
        if not isinstance(body, dict) or body.get('success') is not True or not isinstance(body.get('data'), list):
            raise BasketballFeedError('Basketball provider returned an error or invalid response')
        for item in body['data']:
            game = normalize_game(item)
            if game and now < parse_time(game['start_utc']) <= end:
                games[game['id']] = game
    return sorted(games.values(), key=lambda g: (g['start_utc'], g['id']))
