"""Offline virtual swivel, cable travel, and completed-motion receipts."""
from .store import one

SCHEMA = """
CREATE TABLE IF NOT EXISTS swivel_plant (
    unit TEXT PRIMARY KEY, winding INTEGER NOT NULL, cover TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS swivel_readouts (
    unit TEXT PRIMARY KEY, detent INTEGER NOT NULL, cover TEXT NOT NULL, revision INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS swivel_movements (
    event_id TEXT PRIMARY KEY, unit TEXT NOT NULL, before_revision INTEGER NOT NULL,
    after_revision INTEGER NOT NULL, start_detent INTEGER NOT NULL, end_detent INTEGER NOT NULL,
    requested INTEGER NOT NULL, applied INTEGER NOT NULL, cover TEXT NOT NULL);
"""

PERIOD = 8
CABLE_MIN = -8
CABLE_MAX = 8
OPEN_ARC = {7, 0, 1, 2}


def jog(db, event, plant, prior):
    steps = event['steps']
    if type(steps) is not int or not 0 < abs(steps) <= PERIOD:
        return {'decision': 'invalid_motion'}
    direction = 1 if steps > 0 else -1
    start = winding = plant['winding']
    for _ in range(abs(steps)):
        next_winding = winding + direction
        if not CABLE_MIN <= next_winding <= CABLE_MAX:
            break
        if plant['cover'] == 'open' and next_winding % PERIOD not in OPEN_ARC:
            break
        winding = next_winding
    applied = winding - start
    detent = winding % PERIOD
    revision = prior['revision'] + 1
    db.execute('UPDATE swivel_plant SET winding=? WHERE unit=?', (winding, event['unit']))
    db.execute('UPDATE swivel_readouts SET detent=?,revision=? WHERE unit=?', (detent, revision, event['unit']))
    db.execute('INSERT INTO swivel_movements VALUES(?,?,?,?,?,?,?,?,?)', (
        event['event_id'], event['unit'], prior['revision'], revision, prior['detent'], detent,
        steps, applied, plant['cover']))
    return {'decision': 'motion_applied' if steps == applied else 'motion_stopped',
            'detent': detent, 'applied': applied, 'revision': revision}


def handle(db, event):
    unit = event['unit']
    op = event['op']
    plant = one(db, 'SELECT * FROM swivel_plant WHERE unit=?', (unit,))
    if op == 'install':
        winding = event['winding']
        if plant or type(winding) is not int or not CABLE_MIN <= winding <= CABLE_MAX:
            return {'decision': 'install_denied'}
        detent = winding % PERIOD
        if detent not in OPEN_ARC:
            return {'decision': 'install_denied'}
        db.execute("INSERT INTO swivel_plant VALUES(?,?,'open')", (unit, winding))
        db.execute("INSERT INTO swivel_readouts VALUES(?,?,'open',0)", (unit, detent))
        return {'decision': 'swivel_installed', 'detent': detent}
    if not plant:
        return {'decision': 'swivel_missing'}
    prior = one(db, 'SELECT * FROM swivel_readouts WHERE unit=?', (unit,))
    if op == 'jog':
        return jog(db, event, plant, prior)
    if op == 'cover':
        cover = event['state']
        if cover not in ('open', 'closed') or (cover == 'open' and prior['detent'] not in OPEN_ARC):
            return {'decision': 'cover_denied'}
        db.execute('UPDATE swivel_plant SET cover=? WHERE unit=?', (cover, unit))
        db.execute('UPDATE swivel_readouts SET cover=? WHERE unit=?', (cover, unit))
        return {'decision': 'cover_set', 'state': cover}
    if op == 'read':
        return {'decision': 'readout', **prior}
    return {'decision': 'unknown_operation'}
