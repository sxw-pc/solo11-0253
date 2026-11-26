"""Measure synthetic investigation spans for completed trace operations."""
from .store import one

SCHEMA = """
CREATE TABLE IF NOT EXISTS trace_exposure(id TEXT PRIMARY KEY,begin TEXT,end TEXT,duration INTEGER);
"""


def handle(db,x):
    if x['op'] != 'exposure-close':
        return {'decision':'unknown_operation'}
    b=one(db,'SELECT * FROM trace_marks WHERE id=?',(x['begin'],))
    e=one(db,'SELECT * FROM trace_marks WHERE id=?',(x['end'],))
    if (not b or not e or b['kind']!='begin' or e['kind']!='end' or
            b['device']!=e['device'] or e['mapped']<b['mapped']):
        return {'decision':'exposure_incomplete'}
    dt=e['mapped']-b['mapped']
    db.execute('INSERT INTO trace_exposure VALUES(?,?,?,?)',(x['id'],b['id'],e['id'],dt))
    return {'decision':'exposure_closed','duration':dt}
