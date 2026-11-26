"""Schedule pulses on a manually adjustable synthetic timer."""
from .store import one

SCHEMA = """
CREATE TABLE IF NOT EXISTS bench_timers(id TEXT PRIMARY KEY, tick INTEGER, reload INTEGER, revision INTEGER);
CREATE TABLE IF NOT EXISTS bench_pulses(id TEXT PRIMARY KEY, timer TEXT, tick INTEGER, reload INTEGER, revision INTEGER);
"""


def handle(db, x):
    old = one(db, 'SELECT * FROM bench_timers WHERE id=?', (x['timer'],))
    if x['op'] == 'reload':
        stride = x['stride']
        revision = old['revision'] if old else 0
        if stride not in (2,3,4) or x['revision'] != revision:
            return {'decision': 'reload_denied'}
        db.execute('INSERT INTO bench_timers VALUES (?,0,?,1) '
                   'ON CONFLICT(id) DO UPDATE SET reload=excluded.reload, revision=bench_timers.revision+1',
                   (x['timer'],stride))
        return {'decision': 'reload_set', 'revision': revision+1}
    if x['op'] != 'pulse' or not old or x['revision'] != old['revision']:
        return {'decision': 'pulse_denied'}
    tick = old['tick'] + old['reload']
    db.execute('UPDATE bench_timers SET tick=? WHERE id=?', (tick,old['id']))
    db.execute('INSERT INTO bench_pulses VALUES (?,?,?,?,?)', (x['id'],old['id'],tick,old['reload'],old['revision']))
    return {'decision': 'pulsed', 'tick': tick}
