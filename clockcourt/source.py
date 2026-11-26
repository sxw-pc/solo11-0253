from .store import one,rows
SCHEMA='''
CREATE TABLE IF NOT EXISTS sources(id TEXT PRIMARY KEY,epoch INTEGER,state TEXT);
CREATE TABLE IF NOT EXISTS samples(id TEXT PRIMARY KEY,source TEXT,epoch INTEGER,seq INTEGER,low INTEGER,high INTEGER,at INTEGER);
CREATE TABLE IF NOT EXISTS consensus_windows(id TEXT PRIMARY KEY,node TEXT,low INTEGER,high INTEGER,at INTEGER,status TEXT);
CREATE TABLE IF NOT EXISTS consensus_members(window TEXT,source TEXT,source_epoch INTEGER,PRIMARY KEY(window,source));
'''
def handle(db,x):
 op=x['op']
 if op=='source-register':
  old=one(db,'SELECT * FROM sources WHERE id=?',(x['id'],))
  if old and x['epoch']<=old['epoch']:return {'decision':'stale_source'}
  db.execute('INSERT INTO sources VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET epoch=excluded.epoch,state=excluded.state',(x['id'],x['epoch'],'active'));return {'decision':'source_active'}
 if op=='source-revoke':
  old=one(db,'SELECT * FROM sources WHERE id=?',(x['id'],))
  if not old or x['epoch']<=old['epoch']:return {'decision':'stale_revoke'}
  db.execute("UPDATE sources SET epoch=?,state='revoked' WHERE id=?",(x['epoch'],x['id']))
  affected=rows(db,"SELECT DISTINCT window FROM consensus_members WHERE source=? AND source_epoch<?",(x['id'],x['epoch']))
  for item in affected:
   db.execute("UPDATE consensus_windows SET status='invalid' WHERE id=? AND status='trusted'",(item['window'],))
   db.execute("UPDATE clock_epochs SET status='fenced' WHERE window=? AND status='trusted'",(item['window'],))
  return {'decision':'source_revoked'}
 if op=='sample-record':
  source=one(db,'SELECT * FROM sources WHERE id=?',(x['source'],))
  if not source or source['epoch']!=x['epoch'] or source['state']!='active' or x['low']>x['high']:return {'decision':'invalid_sample'}
  last=one(db,'SELECT MAX(seq) n FROM samples WHERE source=? AND epoch=?',(x['source'],x['epoch']))['n']
  if last is not None and x['seq']<=last:return {'decision':'stale_sample'}
  previous=one(db,'SELECT * FROM samples WHERE source=? AND epoch=? ORDER BY seq DESC LIMIT 1',(x['source'],x['epoch']))
  if previous and (x['at']<=previous['at'] or x['low']<previous['low']):return {'decision':'non_monotonic_source'}
  db.execute('INSERT INTO samples VALUES(?,?,?,?,?,?,?)',(x['id'],x['source'],x['epoch'],x['seq'],x['low'],x['high'],x['at']));return {'decision':'sampled'}
 if op=='window-consensus':
  latest=[]
  for source in rows(db,"SELECT * FROM sources WHERE state='active'"):
   s=one(db,'SELECT * FROM samples WHERE source=? AND epoch=? AND at<=? ORDER BY seq DESC LIMIT 1',(source['id'],source['epoch'],x['at']))
   if s and x['at']-s['at']<=x['max_age']:latest.append(s)
  if len(latest)<2:return {'decision':'quorum_missing'}
  low=max(s['low'] for s in latest); high=min(s['high'] for s in latest)
  status='trusted' if low<=high else 'disputed'
  db.execute('INSERT INTO consensus_windows VALUES(?,?,?,?,?,?)',(x['id'],x['node'],low,high,x['at'],status))
  for sample in latest:db.execute('INSERT INTO consensus_members VALUES(?,?,?)',(x['id'],sample['source'],sample['epoch']))
  return {'decision':status,'low':low,'high':high}
 return {'decision':'unknown_operation'}
