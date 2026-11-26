from .store import one
SCHEMA='''
CREATE TABLE IF NOT EXISTS lease_grants(id TEXT PRIMARY KEY,task TEXT,node TEXT,uid TEXT,epoch INTEGER,start INTEGER,expires INTEGER,status TEXT);
CREATE TABLE IF NOT EXISTS task_receipts(id TEXT PRIMARY KEY,lease TEXT,node TEXT,epoch INTEGER,at INTEGER,status TEXT);
CREATE TABLE IF NOT EXISTS expiry_cases(id TEXT PRIMARY KEY,lease TEXT,window TEXT,status TEXT);
'''
def handle(db,x):
 op=x['op']
 if op=='lease-issue':
  node=one(db,'SELECT * FROM nodes WHERE id=?',(x['node'],));epoch=one(db,'SELECT * FROM clock_epochs WHERE node=?',(x['node'],))
  w=one(db,'SELECT * FROM consensus_windows WHERE id=?',(epoch['window'],)) if epoch else None
  if not node or not epoch or epoch['status']!='trusted' or not w or w['status']!='trusted' or node['uid']!=x['uid'] or not w['low']<=x['start']<x['expires']<=w['high']:
   return {'decision':'lease_denied'}
  db.execute('INSERT INTO lease_grants VALUES(?,?,?,?,?,?,?,?)',(x['id'],x['task'],x['node'],x['uid'],epoch['epoch'],x['start'],x['expires'],'active'))
  return {'decision':'lease_issued','epoch':epoch['epoch']}
 if op=='execution-ack':
  lease=one(db,'SELECT * FROM lease_grants WHERE id=?',(x['lease'],))
  epoch=one(db,'SELECT * FROM clock_epochs WHERE node=?',(lease['node'],)) if lease else None
  if not lease or lease['status']!='active' or not epoch or epoch['status']!='trusted' or epoch['epoch']!=lease['epoch'] or x['uid']!=lease['uid'] or not lease['start']<=x['at']<=lease['expires']:
   return {'decision':'stale_execution'}
  db.execute('INSERT INTO task_receipts VALUES(?,?,?,?,?,?)',(x['id'],x['lease'],lease['node'],lease['epoch'],x['at'],'complete'))
  db.execute("UPDATE lease_grants SET status='complete' WHERE id=?",(x['lease'],))
  return {'decision':'task_complete'}
 if op=='lease-reclaim':
  lease=one(db,'SELECT * FROM lease_grants WHERE id=?',(x['lease'],));w=one(db,'SELECT * FROM consensus_windows WHERE id=?',(x['window'],))
  if not lease or lease['status']!='active' or not w or w['node']!=lease['node'] or w['status']!='trusted' or w['low']<=lease['expires']:
   return {'decision':'expiry_uncertain'}
  db.execute('INSERT INTO expiry_cases VALUES(?,?,?,?)',(x['id'],x['lease'],x['window'],'reclaimed'))
  db.execute("UPDATE lease_grants SET status='reclaimed' WHERE id=?",(x['lease'],))
  return {'decision':'task_reclaimed'}
 return {'decision':'unknown_operation'}
