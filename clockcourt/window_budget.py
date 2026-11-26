"""Track reservable maintenance blackout ticks for simulated node cohorts."""
from .store import one

SCHEMA = """
CREATE TABLE IF NOT EXISTS blackout_allowances(id TEXT PRIMARY KEY,node TEXT,limit_ticks INTEGER,used INTEGER);
CREATE TABLE IF NOT EXISTS blackout_logs(id TEXT PRIMARY KEY,allowance TEXT,begin INTEGER,end INTEGER,epoch INTEGER,state TEXT);
"""


def handle(db,x):
    if x['op']=='blackout-allow':
        n=one(db,'SELECT id FROM nodes WHERE id=?',(x['node'],))
        if not n or x['ticks'] <= 0:
            return {'decision':'allowance_denied'}
        db.execute('INSERT INTO blackout_allowances VALUES(?,?,?,0)',(x['id'],n['id'],x['ticks']))
        return {'decision':'blackout_allowed'}
    if x['op']=='blackout-charge':
        a=one(db,'SELECT * FROM blackout_allowances WHERE id=?',(x['allowance'],))
        e=one(db,'SELECT * FROM clock_epochs WHERE node=?',(a['node'],)) if a else None
        dt=x['end']-x['begin']
        if not e or e['status']!='trusted' or dt<=0 or dt>a['limit_ticks']-a['used']:
            return {'decision':'blackout_denied'}
        db.execute('INSERT INTO blackout_logs VALUES(?,?,?,?,?,?)',(x['id'],a['id'],x['begin'],x['end'],e['epoch'],'charged'))
        db.execute('UPDATE blackout_allowances SET used=used+? WHERE id=?',(dt,a['id']))
        return {'decision':'blackout_charged','remaining':a['limit_ticks']-a['used']-dt}
    return {'decision':'unknown_operation'}
