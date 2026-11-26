"""Sign and retrieve simple aim-only permits from swivel readouts."""
import json

from .store import one

SCHEMA = """
CREATE TABLE IF NOT EXISTS swivel_permits (
    id TEXT PRIMARY KEY, unit TEXT NOT NULL, detent INTEGER NOT NULL,
    readout_revision INTEGER NOT NULL, decision TEXT NOT NULL, result TEXT NOT NULL);
"""


def handle(db, event):
    if event['op'] == 'receipt':
        receipt = one(db, 'SELECT result FROM swivel_permits WHERE id=?', (event['id'],))
        return json.loads(receipt['result']) if receipt else {'decision': 'permit_missing'}
    if event['op'] != 'issue':
        return {'decision': 'unknown_operation'}
    current = one(db, 'SELECT * FROM swivel_readouts WHERE unit=?', (event['unit'],))
    if not current:
        return {'decision': 'readout_missing'}
    target = event['target']
    if type(target) is not int or not 0 <= target <= 7:
        return {'decision': 'invalid_detent'}
    result = {'decision': 'aim_ready' if current['detent'] == target else 'aim_pending',
              'detent': current['detent'], 'readout_revision': current['revision']}
    db.execute('INSERT INTO swivel_permits VALUES(?,?,?,?,?,?)', (
        event['event_id'], event['unit'], target, current['revision'], result['decision'],
        json.dumps(result, sort_keys=True)))
    return result
