"""Account for synthetic UPS withdrawals by completed clock leases."""
from .store import one

SCHEMA = """
CREATE TABLE IF NOT EXISTS batteries(id TEXT PRIMARY KEY,reserve INTEGER);
CREATE TABLE IF NOT EXISTS battery_draws(id TEXT PRIMARY KEY,battery TEXT,lease TEXT UNIQUE,units INTEGER);
"""


def handle(db,x):
    if x['op']=='battery-load':
        if x['reserve']<=0:return {'decision':'reserve_invalid'}
        db.execute('INSERT INTO batteries VALUES(?,?)',(x['id'],x['reserve']))
        return {'decision':'battery_loaded'}
    if x['op']=='battery-draw':
        b=one(db,'SELECT * FROM batteries WHERE id=?',(x['battery'],))
        l=one(db,'SELECT * FROM lease_grants WHERE id=?',(x['lease'],))
        if (not b or not l or l['status']!='complete' or not 0 < x['units'] <= b['reserve'] or
                one(db,'SELECT id FROM battery_draws WHERE lease=?',(x['lease'],))):
            return {'decision':'battery_draw_denied'}
        db.execute('UPDATE batteries SET reserve=reserve-? WHERE id=?',(x['units'],b['id']))
        db.execute('INSERT INTO battery_draws VALUES(?,?,?,?)',(x['id'],b['id'],l['id'],x['units']))
        return {'decision':'battery_drawn','reserve':b['reserve']-x['units']}
    return {'decision':'unknown_operation'}
