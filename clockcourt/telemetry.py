"""Capture synthetic heartbeat samples anchored to active source consensus."""
from .store import one

SCHEMA = """
CREATE TABLE IF NOT EXISTS tick_pulses(id TEXT PRIMARY KEY,node TEXT,window TEXT,counter INTEGER,reading INTEGER);
CREATE TABLE IF NOT EXISTS tick_alerts(id TEXT PRIMARY KEY,node TEXT,window TEXT,missing INTEGER);
"""


def handle(db,x):
    if x['op']=='pulse-read':
        w=one(db,'SELECT * FROM consensus_windows WHERE id=?',(x['window'],))
        if not w or w['node']!=x['node'] or w['status']!='trusted' or not w['low']<=x['at']<=w['high']:
            return {'decision':'pulse_invalid'}
        prev=one(db,'SELECT MAX(counter) newest FROM tick_pulses WHERE node=? AND window=?',(x['node'],w['id']))
        if prev['newest'] is not None and prev['newest']>=x['counter']:
            return {'decision':'pulse_old'}
        db.execute('INSERT INTO tick_pulses VALUES(?,?,?,?,?)',(x['id'],x['node'],w['id'],x['counter'],x['at']))
        return {'decision':'pulse_recorded'}
    if x['op']=='pulse-inspect':
        counts=one(db,'SELECT COUNT(*) total, MIN(counter) first, MAX(counter) last FROM tick_pulses WHERE node=? AND window=?',(x['node'],x['window']))
        missing=counts['last']-counts['first']+1-counts['total'] if counts['total'] else 0
        if missing:
            db.execute('INSERT INTO tick_alerts VALUES(?,?,?,?)',(x['id'],x['node'],x['window'],missing))
        return {'decision':'pulse_gap' if missing else 'no_observed_gap','missing':missing}
    return {'decision':'unknown_operation'}
