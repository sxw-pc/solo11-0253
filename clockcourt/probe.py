"""Acquire actual bench samples after the hold associated with the last sample."""
from .store import one

SCHEMA = """
CREATE TABLE IF NOT EXISTS bench_channel_values(timer TEXT, tick INTEGER, marker TEXT, cooldown INTEGER, PRIMARY KEY(timer,tick));
CREATE TABLE IF NOT EXISTS bench_samples(id TEXT PRIMARY KEY, timer TEXT, pulse TEXT UNIQUE, tick INTEGER, marker TEXT, ready INTEGER);
"""


def handle(db, x):
    if x['op'] == 'profile':
        if type(x['cooldown']) is not int or x['cooldown'] < 1 or one(db, 'SELECT timer FROM bench_channel_values WHERE timer=? AND tick=?', (x['timer'],x['tick'])):
            return {'decision': 'profile_denied'}
        db.execute('INSERT INTO bench_channel_values VALUES (?,?,?,?)', (x['timer'],x['tick'],x['marker'],x['cooldown']))
        return {'decision': 'profile_ready'}
    if x['op'] != 'sample':
        return {'decision': 'unknown_operation'}
    pulse = one(db, 'SELECT * FROM bench_pulses WHERE id=? AND timer=?', (x['pulse'],x['timer']))
    if not pulse or one(db, 'SELECT id FROM bench_samples WHERE pulse=?', (x['pulse'],)):
        return {'decision': 'sample_denied'}
    head = one(db, 'SELECT tick FROM bench_timers WHERE id=?', (x['timer'],))
    if not head or pulse['tick'] != head['tick']:
        return {'decision': 'pulse_stale'}
    prev = one(db, 'SELECT ready FROM bench_samples WHERE timer=? ORDER BY tick DESC LIMIT 1', (x['timer'],))
    if prev and pulse['tick'] < prev['ready']:
        return {'decision': 'probe_cooling', 'ready': prev['ready']}
    row = one(db, 'SELECT * FROM bench_channel_values WHERE timer=? AND tick=?', (x['timer'],pulse['tick']))
    if not row:
        return {'decision': 'sample_missing'}
    ready = pulse['tick'] + row['cooldown']
    db.execute('INSERT INTO bench_samples VALUES (?,?,?,?,?,?)', (x['id'],x['timer'],x['pulse'],pulse['tick'],row['marker'],ready))
    return {'decision': 'sampled', 'marker': row['marker'], 'tick': pulse['tick'], 'ready': ready}
