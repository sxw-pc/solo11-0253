"""Schedule pulses on a manually adjustable synthetic timer."""
from .store import one

SCHEMA = """
CREATE TABLE IF NOT EXISTS bench_timers(id TEXT PRIMARY KEY, tick INTEGER, reload INTEGER, revision INTEGER);
CREATE TABLE IF NOT EXISTS bench_pulses(id TEXT PRIMARY KEY, timer TEXT, tick INTEGER, reload INTEGER, revision INTEGER);
"""

STRIDES = (2, 3, 4)


def get_timer(db, timer):
    return one(db, 'SELECT * FROM bench_timers WHERE id=?', (timer,))


def get_pulse(db, pulse_id):
    return one(db, 'SELECT * FROM bench_pulses WHERE id=?', (pulse_id,))


def write_reload(db, timer, stride):
    """Persist a reload; callers must have validated the stride and revision."""
    db.execute('INSERT INTO bench_timers VALUES (?,0,?,1) '
               'ON CONFLICT(id) DO UPDATE SET reload=excluded.reload, revision=bench_timers.revision+1',
               (timer, stride))
    return {'decision': 'reload_set', 'revision': (get_timer(db, timer) or {}).get('revision', 1)}


def write_pulse(db, x, old):
    """Persist one real pulse; callers must have validated the timer revision."""
    tick = old['tick'] + old['reload']
    db.execute('UPDATE bench_timers SET tick=? WHERE id=?', (tick, old['id']))
    db.execute('INSERT INTO bench_pulses VALUES (?,?,?,?,?)', (x['id'], old['id'], tick, old['reload'], old['revision']))
    return {'decision': 'pulsed', 'tick': tick}


def handle(db, x):
    old = get_timer(db, x['timer'])
    if x['op'] == 'reload':
        stride = x['stride']
        revision = old['revision'] if old else 0
        if stride not in STRIDES or x['revision'] != revision:
            return {'decision': 'reload_denied'}
        return write_reload(db, x['timer'], stride)
    if x['op'] != 'pulse' or not old or x['revision'] != old['revision']:
        return {'decision': 'pulse_denied'}
    return write_pulse(db, x, old)
