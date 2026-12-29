"""Private NBA line research: match an odds board to explicit market metadata.

No HTTP, persistence or publication. Produces no picks and never uses odds as
model input. Inputs must already be authorized API responses. Market/selection
status, full-game overtime, numeric line, outcome identity, timestamps and
both sides must match. Provider contract and rights remain to be verified.
"""
from datetime import datetime,timedelta,timezone
from decimal import Decimal,InvalidOperation
from basketball_feed import parse_time
from basketball_reference_odds import name

KINDS={'totals':'game_total','teamtotals-team1':'home_total','teamtotals-team2':'away_total'}

def half_line(x):
 if isinstance(x,bool) or x is None:return None
 try:d=Decimal(str(x))
 except (InvalidOperation,ValueError):return None
 if not d.is_finite() or d<=0 or d>1000 or d*2!=(d*2).to_integral_value():return None
 return str(d)

def build_catalog(markets):
 if not isinstance(markets,list):raise ValueError('invalid catalogue')
 rows={};bad=set()
 for m in markets:
  if not isinstance(m,dict) or m.get('sportId')!=11 or m.get('playerProp') is not False or m.get('period')!='result':continue
  kind=KINDS.get(m.get('marketType'));line=half_line(m.get('handicap'));mid=str(m.get('marketId') or '')
  if not kind or not line or not mid.isascii() or not mid.isdigit():continue
  if mid in rows or mid in bad:rows.pop(mid,None);bad.add(mid);continue
  labels={}
  for o in m.get('outcomes') or []:
   if not isinstance(o,dict):continue
   oid=str(o.get('outcomeId') or '');label=str(o.get('outcomeName') or '').strip().casefold()
   if oid and oid.isascii() and oid.isdigit() and label in ('over','under'):labels[oid]=label
  if len(labels)!=2 or set(labels.values())!={'over','under'}:continue
  rows[mid]={'kind':kind,'line':line,'outcomes':labels}
 return rows

def normalize(fixture,board,catalog,now,max_age=timedelta(hours=3)):
 if not isinstance(now,datetime) or now.utcoffset() is None:raise ValueError('timezone required')
 if not isinstance(fixture,dict) or not isinstance(board,dict) or not isinstance(catalog,dict):return []
 start=parse_time(fixture.get('start_utc'));remote=parse_time(board.get('startTime'))
 if (not start or not remote or now>=start or now>=remote or abs((start-remote).total_seconds())>3600 or
     board.get('sportId')!=11 or board.get('statusId')!=0 or board.get('hasOdds') is not True or
     not name(fixture.get('home')) or not name(fixture.get('away')) or
     name(fixture.get('home'))==name(fixture.get('away')) or
     name(fixture.get('home'))!=name(board.get('participant1Name')) or name(fixture.get('away'))!=name(board.get('participant2Name'))):return []
 if not fixture.get('id') or not isinstance(board.get('fixtureId'),str) or not board['fixtureId']:return []
 books=board.get('bookmakerOdds')
 if not isinstance(books,dict):return []
 out=[]
 for slug,book in books.items():
  if not isinstance(slug,str) or not slug or len(slug)>100 or not isinstance(book,dict):continue
  if book.get('bookmakerIsActive') is not True or book.get('suspended') is not False:continue
  markets=book.get('markets')
  if not isinstance(markets,dict):continue
  for mid,market in markets.items():
   spec=catalog.get(str(mid))
   if not spec or not isinstance(market,dict) or market.get('marketActive') is not True:continue
   raw=market.get('outcomes')
   if not isinstance(raw,dict):continue
   entries={}
   for oid,side in spec['outcomes'].items():
    outcome=raw.get(oid)
    if not isinstance(outcome,dict) or not isinstance(outcome.get('players'),dict):continue
    item=outcome['players'].get('0')
    if not isinstance(item,dict) or item.get('active') is not True or item.get('mainLine') is not True:continue
    stamp=parse_time(item.get('changedAt'))
    if not stamp or stamp>now+timedelta(minutes=1) or now-stamp>max_age:continue
    entries[side]=stamp
   if set(entries)!={'over','under'}:continue
   out.append({'game_id':str(fixture['id']),'source_event_id':board['fixtureId'],'bookmaker':slug,
    'kind':spec['kind'],'line':spec['line'],'period':'full_game_including_overtime',
    'captured_at':now.astimezone(timezone.utc).isoformat(),'oldest_change_at':min(entries.values()).isoformat(),
    'kickoff':start.isoformat()})
 return out
