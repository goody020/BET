import os,tempfile,unittest
from datetime import datetime,timezone,timedelta
from types import SimpleNamespace
from unittest.mock import patch
from sqlalchemy import create_engine,select
import requests
import apisports_private_probe as p
import research_provider_budget as b

NOW=datetime(2026,12,31,12,0,tzinfo=timezone.utc)
class Proxy:
 def __init__(self,real):self.real=real;self.dialect=SimpleNamespace(name='postgresql')
 def begin(self):return self.real.begin()
class Reply:
 def __init__(self,body=None,code=200,headers=None):
  self.body=body if body is not None else b'{"errors":[],"response":[{"league":{"id":12}},{"league":{"id":1}}]}'
  self.status_code=code;self.headers={'x-ratelimit-requests-remaining':'99'} if headers is None else headers;self.closed=False
 def iter_content(self,chunk_size):yield self.body
 def close(self):self.closed=True
class Session:
 def __init__(self,reply=None,exc=None):self.reply=reply or Reply();self.exc=exc;self.calls=0;self.kwargs=None
 def get(self,*a,**kw):
  self.calls+=1;self.kwargs=kw
  if self.exc:raise self.exc
  return self.reply
class ProbeTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.real=create_engine('sqlite:///'+os.path.join(self.tmp.name,'test.db'));b.metadata.create_all(self.real);self.db=Proxy(self.real)
 def tearDown(self):self.real.dispose();self.tmp.cleanup()
 def test_success_private_counts(self):
  s=Session();out=p.probe(self.db,'secret-value',NOW,s)
  self.assertEqual(out['status'],'ok');self.assertEqual(out['league_game_counts']['NBA'],1);self.assertEqual(out['league_game_counts']['Australian NBL'],1)
  self.assertNotIn('secret-value',str(out));self.assertFalse(s.kwargs['allow_redirects']);self.assertTrue(s.reply.closed)
 def test_minute_budget(self):
  s=Session();self.assertEqual(p.probe(self.db,'key',NOW,s)['status'],'ok');self.assertEqual(p.probe(self.db,'key',NOW,s)['status'],'budget_or_pause');self.assertEqual(s.calls,1)
 def test_failed_reservation_no_http(self):
  b.halt(self.db,p.PROVIDER);s=Session();self.assertEqual(p.probe(self.db,'key',NOW,s)['status'],'budget_or_pause');self.assertEqual(s.calls,0)
 def test_http_429_halts_persistently(self):
  s=Session(Reply(code=429));self.assertEqual(p.probe(self.db,'key',NOW,s)['status'],'provider_error');self.assertEqual(p.probe(self.db,'key',NOW+timedelta(minutes=1),s)['status'],'budget_or_pause');self.assertEqual(s.calls,1)
 def test_missing_headers_and_low_remaining_halt(self):
  for idx,headers in enumerate(({}, {'x-ratelimit-requests-remaining':'80'})):
   with self.subTest(headers=headers):
    key='provider'+str(idx)
    with patch.object(p,'PROVIDER',key):
     s=Session(Reply(headers=headers));self.assertIn(p.probe(self.db,'key',NOW,s)['status'],('missing_quota_header','provider_quota_floor'));self.assertEqual(p.probe(self.db,'key',NOW+timedelta(minutes=1),s)['status'],'budget_or_pause')
 def test_network_failure_halts(self):
  s=Session(exc=requests.Timeout('sensitive'));out=p.probe(self.db,'key',NOW,s);self.assertEqual(out['status'],'network_or_invalid_response');self.assertNotIn('sensitive',str(out));self.assertEqual(p.probe(self.db,'key',NOW+timedelta(minutes=1),s)['status'],'budget_or_pause')
 def test_bad_json_and_provider_errors_halt(self):
  for idx,body in enumerate((b'{',b'{"errors":{"plan":"denied"},"response":[]}')):
   with patch.object(p,'PROVIDER','bad'+str(idx)):
    s=Session(Reply(body=body));self.assertNotEqual(p.probe(self.db,'key',NOW,s)['status'],'ok');self.assertEqual(p.probe(self.db,'key',NOW+timedelta(minutes=1),s)['status'],'budget_or_pause')
 def test_uninitialized_database_fails_before_http(self):
  b.metadata.drop_all(self.real);s=Session();self.assertEqual(p.probe(self.db,'key',NOW,s)['status'],'budget_database_unavailable');self.assertEqual(s.calls,0)
 def test_sqlite_rejected_in_production(self):
  s=Session();self.assertEqual(p.probe(self.real,'key',NOW,s)['status'],'database_requires_postgresql');self.assertEqual(s.calls,0)
 def test_flag_default_off(self):
  with patch.dict(os.environ,{},clear=True):self.assertFalse(p.enabled())
if __name__=='__main__':unittest.main()
