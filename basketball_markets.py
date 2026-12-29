"""Experimental full-game basketball market definitions; not yet deployed.

All markets require explicitly confirmed full-game INCLUDING overtime rules.
No inferred lines, prices, probabilities or bookmaker-specific rules. Only
integer and half-point lines are supported; quarter/Asian lines are rejected.
"""
from decimal import Decimal, InvalidOperation

MARKETS = {'MONEYLINE': {'home', 'away'},
           'TOTAL': {'over', 'under'},
           'SPREAD': {'home', 'away'},
           'TEAM_TOTAL': {'home_over', 'home_under', 'away_over', 'away_under'}}

class InvalidMarket(ValueError):
    pass

def validate_market(market):
    if not isinstance(market, dict): raise InvalidMarket('market must be an object')
    kind, side = market.get('kind'), market.get('side')
    if kind not in MARKETS or side not in MARKETS[kind]: raise InvalidMarket('unsupported market or side')
    if market.get('period') != 'full_game_including_overtime':
        raise InvalidMarket('explicit overtime-inclusive rules required')
    raw=market.get('line')
    if kind=='MONEYLINE':
        if raw is not None: raise InvalidMarket('moneyline has no point line')
        return None
    if isinstance(raw, bool) or raw is None: raise InvalidMarket('point line required')
    try: line=Decimal(str(raw))
    except (InvalidOperation, ValueError): raise InvalidMarket('invalid point line')
    if not line.is_finite() or abs(line)>Decimal('1000') or line*2 != (line*2).to_integral_value():
        raise InvalidMarket('only finite integer or half-point lines are supported')
    if kind in ('TOTAL','TEAM_TOTAL') and line < 0: raise InvalidMarket('total must be nonnegative')
    return line

def settle(market, home_score, away_score, status):
    """Return won/lost/void/pending. Caller must verify final scores and rules.

    status must be normalized by a trusted adapter: final, void or pending.
    A canceled/postponed contest must be marked void only when the specific
    bookmaker's rules actually mandate a void; do not infer it from a feed.
    """
    line=validate_market(market)
    if status not in ('final','void','pending'): raise InvalidMarket('unsupported settlement status')
    if status=='pending': return 'pending'
    if status=='void': return 'void'
    if any(isinstance(n,bool) or not isinstance(n,int) or n<0 for n in (home_score,away_score)):
        raise InvalidMarket('final scores must be nonnegative integers')
    if home_score==away_score: raise InvalidMarket('final full-game basketball score cannot be tied')
    kind, side=market['kind'],market['side']
    if kind=='MONEYLINE':
        margin=Decimal(home_score-away_score)*(1 if side=='home' else -1)
    elif kind=='SPREAD':
        # line belongs to the selected team, e.g. home -4.5 or away +4.5
        margin=Decimal((home_score-away_score) if side=='home' else (away_score-home_score))+line
    elif kind=='TOTAL':
        margin=Decimal(home_score+away_score)-line
        if side=='under': margin=-margin
    else:
        margin=Decimal(home_score if side.startswith('home_') else away_score)-line
        if side.endswith('_under'): margin=-margin
    return 'won' if margin>0 else 'lost' if margin<0 else 'void'
