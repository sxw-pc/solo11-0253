from .store import one
SCHEMA='''
CREATE TABLE IF NOT EXISTS nodes(id TEXT PRIMARY KEY,uid TEXT,last_reading INTEGER,tolerance INTEGER);
CREATE TABLE IF NOT EXISTS clock_epochs(node TEXT PRIMARY KEY,epoch INTEGER,window TEXT,status TEXT);
CREATE TABLE IF NOT EXISTS drift_cases(id TEXT PRIMARY KEY,node TEXT,epoch INTEGER,reading INTEGER,status TEXT);
'''
def handle(db,x):
 op=x['op']
 if op=='node-register':
  old=one(db,'SELECT * FROM nodes WHERE id=?',(x['id'],))
  if old and old['uid']!=x['uid']:return {'decision':'node_identity_conflict'}
  if old:return {'decision':'reused' if old['tolerance']==x['tolerance'] else 'tolerance_change_requires_review'}
  db.execute('INSERT INTO nodes VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET tolerance=excluded.tolerance',(x['id'],x['uid'],None,x['tolerance']))
  db.execute('INSERT OR IGNORE INTO clock_epochs VALUES(?,0,NULL,\'untrusted\')',(x['id'],))
  return {'decision':'node_registered'}
 if op=='drift-evaluate':
  node=one(db,'SELECT * FROM nodes WHERE id=?',(x['node'],))
  w=one(db,'SELECT * FROM consensus_windows WHERE id=?',(x['window'],))
  current=one(db,'SELECT * FROM clock_epochs WHERE node=?',(x['node'],))
  if not node or not w or w['node']!=x['node'] or w['status']!='trusted':return {'decision':'time_untrusted'}
  status='fenced' if node['last_reading'] is not None and x['reading']<node['last_reading'] else 'trusted' if w['low']-node['tolerance']<=x['reading']<=w['high']+node['tolerance'] else 'fenced'
  epoch=current['epoch']+1 if status=='fenced' else max(1,current['epoch'])
  db.execute('UPDATE nodes SET last_reading=? WHERE id=?',(x['reading'],x['node']))
  db.execute('UPDATE clock_epochs SET epoch=?,window=?,status=? WHERE node=?',(epoch,x['window'],status,x['node']))
  db.execute('INSERT INTO drift_cases VALUES(?,?,?,?,?)',(x['id'],x['node'],epoch,x['reading'],status))
  return {'decision':status,'epoch':epoch}
 if op=='epoch-recover':
  current=one(db,'SELECT * FROM clock_epochs WHERE node=?',(x['node'],))
  w=one(db,'SELECT * FROM consensus_windows WHERE id=?',(x['window'],))
  previous=one(db,'SELECT * FROM consensus_windows WHERE id=?',(current['window'],)) if current and current['window'] else None
  node=one(db,'SELECT * FROM nodes WHERE id=?',(x['node'],))
  if not current or current['status']!='fenced' or not node or x['reading']<=node['last_reading'] or not w or w['status']!='trusted' or w['node']!=x['node'] or (previous and w['at']<=previous['at']) or x['reading']<w['low'] or x['reading']>w['high']:
   return {'decision':'recovery_denied'}
  count=one(db,"SELECT COUNT(DISTINCT s.source) n FROM samples s JOIN sources p ON p.id=s.source WHERE p.state='active' AND p.epoch=s.epoch AND s.at>=? AND s.at<=?",(w['at']-x['max_age'],w['at']))['n']
  if count<2:return {'decision':'recovery_evidence_incomplete'}
  db.execute("UPDATE clock_epochs SET epoch=epoch+1,window=?,status='trusted' WHERE node=?",(x['window'],x['node']))
  db.execute('UPDATE nodes SET last_reading=? WHERE id=?',(x['reading'],x['node']))
  return {'decision':'recovered','epoch':current['epoch']+1}
 return {'decision':'unknown_operation'}
