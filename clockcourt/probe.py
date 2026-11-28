"""Acquire actual bench samples after the hold associated with the last sample."""
from .store import one

SCHEMA = """
CREATE TABLE IF NOT EXISTS bench_channel_values(timer TEXT, tick INTEGER, marker TEXT, cooldown INTEGER, PRIMARY KEY(timer,tick));
CREATE TABLE IF NOT EXISTS bench_samples(id TEXT PRIMARY KEY, timer TEXT, pulse TEXT UNIQUE, tick INTEGER, marker TEXT, ready INTEGER);
"""


def get_hold(db, timer, tick):
    return one(db, 'SELECT * FROM bench_channel_values WHERE timer=? AND tick=?', (timer, tick))


def holds(db, timer):
    return one(db, 'SELECT COUNT(*) n FROM bench_channel_values WHERE timer=?', (timer,))['n']


def get_sample(db, sample_id):
    return one(db, 'SELECT * FROM bench_samples WHERE id=?', (sample_id,))


def samples_of(db, timer):
    return [dict(r) for r in db.execute('SELECT * FROM bench_samples WHERE timer=? ORDER BY tick', (timer,))]


def write_sample(db, x, pulse):
    """Persist one real sample receipt; mirrors the probe sample adjudication."""
    prev = one(db, 'SELECT ready FROM bench_samples WHERE timer=? ORDER BY tick DESC LIMIT 1', (x['timer'],))
    if prev and pulse['tick'] < prev['ready']:
        return {'decision': 'probe_cooling', 'ready': prev['ready']}
    row = get_hold(db, x['timer'], pulse['tick'])
    if not row:
        return {'decision': 'sample_missing'}
    ready = pulse['tick'] + row['cooldown']
    db.execute('INSERT INTO bench_samples VALUES (?,?,?,?,?,?)',
               (x['id'], x['timer'], x['pulse'], pulse['tick'], row['marker'], ready))
    return {'decision': 'sampled', 'marker': row['marker'], 'tick': pulse['tick'], 'ready': ready}


def handle(db, x):
    if x['op'] == 'profile':
        if type(x['cooldown']) is not int or x['cooldown'] < 1 or get_hold(db, x['timer'], x['tick']):
            return {'decision': 'profile_denied'}
        db.execute('INSERT INTO bench_channel_values VALUES (?,?,?,?)',
                   (x['timer'], x['tick'], x['marker'], x['cooldown']))
        return {'decision': 'profile_ready'}
    if x['op'] != 'sample':
        return {'decision': 'unknown_operation'}
    pulse = one(db, 'SELECT * FROM bench_pulses WHERE id=? AND timer=?', (x['pulse'], x['timer']))
    if not pulse or one(db, 'SELECT id FROM bench_samples WHERE pulse=?', (x['pulse'],)):
        return {'decision': 'sample_denied'}
    head = one(db, 'SELECT tick FROM bench_timers WHERE id=?', (x['timer'],))
    if not head or pulse['tick'] != head['tick']:
        return {'decision': 'pulse_stale'}
    return write_sample(db, x, pulse)
