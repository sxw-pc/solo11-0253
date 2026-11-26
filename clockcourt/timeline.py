"""Translate local trace timestamps during synthetic clock investigations."""
from .store import one

SCHEMA = """
CREATE TABLE IF NOT EXISTS trace_devices(id TEXT PRIMARY KEY,node TEXT,epoch INTEGER,offset INTEGER);
CREATE TABLE IF NOT EXISTS trace_marks(id TEXT PRIMARY KEY,device TEXT,kind TEXT,tick INTEGER,mapped INTEGER);
"""


def handle(db, x):
    op = x['op']
    if op == 'trace-calibrate':
        e = one(db, 'SELECT * FROM clock_epochs WHERE node=?', (x['node'],))
        if not e or e['status'] != 'trusted':
            return {'decision': 'trace_untrusted_node'}
        db.execute('INSERT INTO trace_devices VALUES(?,?,?,?)',
                   (x['id'], x['node'], e['epoch'], x['reference']-x['tick']))
        return {'decision': 'trace_calibrated', 'epoch': e['epoch']}
    if op == 'trace-mark':
        d = one(db, 'SELECT * FROM trace_devices WHERE id=?', (x['device'],))
        e = one(db, 'SELECT * FROM clock_epochs WHERE node=?', (d['node'],)) if d else None
        if not e or e['status'] != 'trusted' or e['epoch'] != d['epoch']:
            return {'decision': 'trace_mark_unusable'}
        t=x['tick']+d['offset']
        db.execute('INSERT INTO trace_marks VALUES(?,?,?,?,?)', (x['id'],d['id'],x['kind'],x['tick'],t))
        return {'decision':'trace_mark_recorded','at':t}
    return {'decision':'unknown_operation'}
