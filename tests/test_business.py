import json,tempfile,unittest
from pathlib import Path
import clockcourt
from clockcourt.store import connect,run,replay,one
ROOT=Path(__file__).resolve().parents[1]
class Business(unittest.TestCase):
 def setUp(self):self.tmp=tempfile.TemporaryDirectory();self.path=Path(self.tmp.name)/'db.sqlite';self.db=connect(str(self.path))
 def tearDown(self):self.db.close();self.tmp.cleanup()
 def path_run(self):return [run(self.db,x['command'],x['input']) for x in json.loads((ROOT/'fixtures/path.json').read_text(encoding='utf-8'))]
 def test_time_window_fences_old_receipt_and_reclaims(self):
  out=self.path_run();self.assertEqual(out[4]['decision'],'trusted');self.assertEqual(out[7]['decision'],'lease_issued')
  self.assertEqual(out[8]['decision'],'fenced');self.assertEqual(out[9]['decision'],'stale_execution')
  self.assertEqual(out[-1]['decision'],'task_reclaimed');self.assertTrue(replay(str(self.path))['verified'])
 def test_source_revocation_blocks_old_window(self):
  p=json.loads((ROOT/'fixtures/path.json').read_text(encoding='utf-8'))
  for x in p[:8]:run(self.db,x['command'],x['input'])
  got=run(self.db,'source',{'event_id':'revoke','op':'source-revoke','id':'time-b','epoch':2})
  self.assertEqual(got['decision'],'source_revoked')
  self.assertEqual(one(self.db,'SELECT status FROM clock_epochs WHERE node=?',('node-a',))['status'],'fenced')
  self.assertEqual(run(self.db,'lease',{'event_id':'ack','op':'execution-ack','id':'late','lease':'lease-1','uid':'nuid-a','at':103})['decision'],'stale_execution')
 def test_disjoint_time_intervals_do_not_authorize_lease(self):
  p=json.loads((ROOT/'fixtures/path.json').read_text(encoding='utf-8'))
  for x in p[:3]:run(self.db,x['command'],x['input'])
  run(self.db,'source',{'event_id':'bad','op':'sample-record','id':'b1','source':'time-b','epoch':1,'seq':1,'low':200,'high':202,'at':100})
  self.assertEqual(run(self.db,'source',p[4]['input'])['decision'],'disputed')
 def test_one_source_cannot_form_trusted_window(self):
  p=json.loads((ROOT/'fixtures/path.json').read_text(encoding='utf-8'))
  for x in (p[0],p[2]):run(self.db,x['command'],x['input'])
  self.assertEqual(run(self.db,'source',p[4]['input'])['decision'],'quorum_missing')
 def test_recovery_needs_two_active_sources_and_new_window(self):
  p=json.loads((ROOT/'fixtures/path.json').read_text(encoding='utf-8'))
  for x in p[:9]:run(self.db,x['command'],x['input'])
  self.assertEqual(run(self.db,'clock',{'event_id':'recover-old','op':'epoch-recover','node':'node-a','window':'w1','reading':102,'max_age':5})['decision'],'recovery_denied')
  for x in p[10:13]:run(self.db,x['command'],x['input'])
  self.assertEqual(run(self.db,'clock',{'event_id':'recover-new','op':'epoch-recover','node':'node-a','window':'w2','reading':108,'max_age':5})['decision'],'recovered')
  self.assertEqual(one(self.db,'SELECT epoch FROM clock_epochs WHERE node=?',('node-a',))['epoch'],3)
 def test_expiry_requires_trusted_lower_bound(self):
  p=json.loads((ROOT/'fixtures/path.json').read_text(encoding='utf-8'))
  for x in p[:8]:run(self.db,x['command'],x['input'])
  self.assertEqual(run(self.db,'lease',{'event_id':'early','op':'lease-reclaim','id':'early','lease':'lease-1','window':'w1'})['decision'],'expiry_uncertain')
 def test_late_source_sample_does_not_change_recovered_epoch(self):
  p=json.loads((ROOT/'fixtures/path.json').read_text(encoding='utf-8'))
  for x in p[:13]:run(self.db,x['command'],x['input'])
  old=dict(p[2]['input'],event_id='late',id='late',seq=1,low=1,high=2)
  self.assertEqual(run(self.db,'source',old)['decision'],'stale_sample')
  self.assertEqual(one(self.db,'SELECT status FROM consensus_windows WHERE id=?',('w2',))['status'],'trusted')
 def test_regressing_source_bound_is_rejected_before_consensus(self):
  p=json.loads((ROOT/'fixtures/path.json').read_text(encoding='utf-8'))
  for x in p[:4]:run(self.db,x['command'],x['input'])
  bad=dict(p[2]['input'],event_id='regress',id='regress',seq=2,low=90,high=95,at=101)
  self.assertEqual(run(self.db,'source',bad)['decision'],'non_monotonic_source')
  self.assertEqual(run(self.db,'source',p[4]['input'])['decision'],'trusted')
 def test_tolerance_cannot_be_raised_to_authorize_drifted_clock(self):
  p=json.loads((ROOT/'fixtures/path.json').read_text(encoding='utf-8'))
  for x in p[:7]:run(self.db,x['command'],x['input'])
  changed=dict(p[5]['input'],event_id='raise-tolerance',tolerance=999)
  self.assertEqual(run(self.db,'clock',changed)['decision'],'tolerance_change_requires_review')
  self.assertEqual(one(self.db,'SELECT tolerance FROM nodes WHERE id=?',('node-a',))['tolerance'],1)
 def test_fenced_clock_cannot_recover_by_rewinding_again(self):
  p=json.loads((ROOT/'fixtures/path.json').read_text(encoding='utf-8'))
  for x in p[:13]:run(self.db,x['command'],x['input'])
  self.assertEqual(run(self.db,'clock',{'event_id':'rewind','op':'epoch-recover','node':'node-a','window':'w2','reading':80,'max_age':5})['decision'],'recovery_denied')
 def test_each_fixture_runs_from_empty_database_and_replays(self):
  expected={'source': 'trusted', 'clock': 'trusted', 'lease': 'lease_issued'}
  for c in ('source', 'clock', 'lease'):
   for suffix in ('normal','failure'):
    with self.subTest(command=c,variant=suffix), tempfile.TemporaryDirectory() as td:
     path=Path(td)/'fixture.sqlite';db=connect(str(path))
     commands=json.loads((ROOT/'fixtures'/f'{c}_{suffix}.json').read_text(encoding='utf-8'))
     results=[run(db,x['command'],x['input']) for x in commands]
     db.close()
     self.assertEqual(results[-1]['decision'],expected[c] if suffix=='normal' else {'source': 'quorum_missing', 'clock': 'time_untrusted', 'lease': 'stale_execution'}[c])
     self.assertTrue(replay(str(path))['verified'])
  self.assertEqual(Path(clockcourt.__file__).resolve().parents[1],ROOT)
print('module_file',clockcourt.__file__)
