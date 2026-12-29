"""Research-only normalizer for reference NBA odds (NOT SportyBet).

This file performs no network calls, no predictions, and no database writes.
Caller must obtain a licensed response, preserve receipt time, verify the
bookmaker's overtime rules and respect quotas. Never treat a historic capture
as proof that a price was offered or executable at the time a pick was made.
"""
import math
import re
import unicodedata
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from basketball_feed import parse_time


def name(value):
    if not isinstance(value,str):return ''
    s=unicodedata.normalize('NFKD',value).encode('ascii','ignore').decode().casefold()
    return re.sub(r'[^a-z0-9]+','',s)

def match_event(fixture,events):
    """Fail closed unless exactly one same-orientation exact-name/time match."""
    start=parse_time(fixture.get('start_utc'));home=name(fixture.get('home'));away=name(fixture.get('away'))
    if not start or not home or not away or home==away:return None
    matches=[]
    for event in events:
        if not isinstance(event,dict):continue
        t=parse_time(event.get('commence_time'))
        if not t or abs((start-t).total_seconds())>3600:continue
        if name(event.get('home_team'))==home and name(event.get('away_team'))==away and event.get('id'):
            matches.append(event)
    return matches[0] if len(matches)==1 else None

def _price(p):
    if isinstance(p,bool):return None
    try:p=float(p)
    except (TypeError,ValueError):return None
    return p if math.isfinite(p) and 1 < p <= 1000 else None

def _line(x):
    if isinstance(x,bool) or x is None:return None
    try:d=Decimal(str(x))
    except (InvalidOperation,ValueError):return None
    if not d.is_finite() or abs(d)>1000 or d*2!=(d*2).to_integral_value():return None
    return str(d)

def quotes(fixture, event, captured_at, max_age=timedelta(hours=12)):
    """Return attributed individual quotes, only for exact pre-match snapshots.

    Captured_at must be measured by our server when the response is received.
    Do not call after kickoff or present these as SportyBet odds. An outcome
    does not imply the corresponding pair was returned by the provider.
    """
    if captured_at.utcoffset() is None:raise ValueError('capture time needs timezone')
    kickoff=parse_time(fixture.get('start_utc'))
    if not kickoff or not fixture.get('id') or captured_at>=kickoff or match_event(fixture,[event]) is None:return []
    books=event.get('bookmakers')
    if not isinstance(books,list):return []
    result=[]
    for book in books:
        if not isinstance(book,dict) or not isinstance(book.get('key'),str) or not book['key']:continue
        markets=book.get('markets') or []
        if not isinstance(markets,list):continue
        for market in markets:
            if not isinstance(market,dict) or market.get('key') not in ('h2h','spreads','totals'):continue
            updated=parse_time(market.get('last_update') or book.get('last_update'))
            if not updated or updated>captured_at or captured_at-updated>max_age:continue
            outcomes=market.get('outcomes') or []
            if not isinstance(outcomes,list):continue
            for outcome in outcomes:
                if not isinstance(outcome,dict):continue
                market_key=market['key'];label=outcome.get('name');side=None
                if market_key=='totals':
                    side=label.casefold() if isinstance(label,str) and label.casefold() in ('over','under') else None
                else:
                    if name(label)==name(fixture.get('home')):side='home'
                    elif name(label)==name(fixture.get('away')):side='away'
                price=_price(outcome.get('price'))
                line=None if market_key=='h2h' else _line(outcome.get('point'))
                if not side or price is None or (market_key!='h2h' and line is None):continue
                if market_key=='totals' and Decimal(line)<0:continue
                result.append({'game_id':str(fixture.get('id')),'source_event_id':str(event['id']),
                  'bookmaker':book['key'],'market':market_key,'side':side,'line':line,'decimal_price':price,
                  'provider_updated_at':updated.isoformat(),'captured_at':captured_at.isoformat(),
                  'kickoff':kickoff.isoformat(),'period':'unverified_bookmaker_rules'})
    return result
