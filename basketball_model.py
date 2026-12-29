"""Experimental basketball winner model. Research only; not connected to board.

Input uses SportAPI-like completed game objects from the SAME league. The
caller must provide records actually known at `as_of`; a current historical
API response alone does not prove which results were available at a past date.
Predicts the winner including overtime; never markets, odds or guarantees.
"""
import math
from datetime import datetime, timezone
from basketball_feed import parse_time

BASE = 1500.0
HOME_ADVANTAGE = 60.0  # initial heuristic, not fitted or validated
K = 20.0               # initial heuristic, not fitted or validated
MIN_GAMES = 8
FINAL_STATUSES = {'FT', 'AOT'}

def _game_fields(g, league_slug, as_of):
    if not isinstance(g, dict) or not isinstance(g.get('league'), dict):
        return None
    if str(g['league'].get('slug') or '').casefold() != league_slug.casefold():
        return None
    if str(g.get('status') or '').upper() not in FINAL_STATUSES:
        return None
    start = parse_time(g.get('start'))
    if not start or start >= as_of:
        return None
    home, away = g.get('home'), g.get('away')
    if not isinstance(home, dict) or not isinstance(away, dict):
        return None
    hid, aid, gid = home.get('id'), away.get('id'), g.get('id')
    if not hid or not aid or not gid or str(hid) == str(aid):
        return None
    hs, aws = home.get('score'), away.get('score')
    # Do not interpret missing scores, ties, booleans or partial scores as final.
    if isinstance(hs, bool) or isinstance(aws, bool) or not isinstance(hs, int) or not isinstance(aws, int) or hs < 0 or aws < 0 or hs == aws:
        return None
    return (start, str(gid), str(hid), str(aid), hs, aws)

def fit_elo(games, league_slug, as_of):
    if not isinstance(as_of, datetime) or as_of.utcoffset() is None:
        raise ValueError('as_of must be timezone-aware')
    if not isinstance(league_slug, str) or not league_slug.strip():
        raise ValueError('league_slug is required')
    as_of = as_of.astimezone(timezone.utc)
    valid = []
    seen = set()
    for g in games:
        fields = _game_fields(g, league_slug, as_of)
        if fields:
            # Duplicate provider IDs must not result in repeated rating changes.
            if fields[1] in seen:
                raise ValueError('duplicate game id in history')
            seen.add(fields[1])
            valid.append(fields)
    valid.sort(key=lambda g: (g[0], g[1]))
    ratings, counts = {}, {}
    for _, _, home, away, hs, aws in valid:
        rh, ra = ratings.get(home, BASE), ratings.get(away, BASE)
        expected = 1.0 / (1.0 + 10.0 ** ((ra - rh - HOME_ADVANTAGE) / 400.0))
        adjustment = K * ((1.0 if hs > aws else 0.0) - expected)
        ratings[home], ratings[away] = rh + adjustment, ra - adjustment
        counts[home], counts[away] = counts.get(home, 0) + 1, counts.get(away, 0) + 1
    return ratings, counts

def experimental_pick(fixture, history, as_of):
    """Return one unpublished candidate, or None if the data is insufficient."""
    if not isinstance(as_of, datetime) or as_of.utcoffset() is None:
        raise ValueError('as_of must be timezone-aware')
    if not isinstance(fixture, dict):
        return None
    kickoff = parse_time(fixture.get('start_utc'))
    if not kickoff or kickoff <= as_of.astimezone(timezone.utc) or fixture.get('status') != 'scheduled':
        return None
    league_slug = fixture.get('league_slug')
    home, away = fixture.get('home_id'), fixture.get('away_id')
    if not isinstance(league_slug, str) or not league_slug or not home or not away or str(home) == str(away):
        return None
    ratings, counts = fit_elo(history, league_slug, as_of)
    home, away = str(home), str(away)
    if counts.get(home, 0) < MIN_GAMES or counts.get(away, 0) < MIN_GAMES:
        return None
    p_home = 1.0 / (1.0 + 10.0 ** ((ratings[away] - ratings[home] - HOME_ADVANTAGE) / 400.0))
    side = 'home' if p_home >= 0.5 else 'away'
    return {'side': side, 'market': 'winner_including_overtime',
            'model_probability': round(p_home if side == 'home' else 1.0-p_home, 4),
            'home_history_count':counts[home], 'away_history_count':counts[away],
            'as_of_utc':as_of.astimezone(timezone.utc).isoformat(),
            'experimental':True}
