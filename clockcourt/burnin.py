"""Offline shadow execution qualification using completed fenced leases."""
from .store import one

SCHEMA = """
CREATE TABLE IF NOT EXISTS shadow_runs(
    id TEXT PRIMARY KEY, cohort TEXT, lease TEXT UNIQUE, receipt TEXT UNIQUE,
    node TEXT, epoch INTEGER, started INTEGER, ended INTEGER
);
CREATE TABLE IF NOT EXISTS shadow_certificates(
    id TEXT PRIMARY KEY, cohort TEXT, run TEXT, required INTEGER, issued_at INTEGER
);
"""


def handle(db, item):
    if item['op'] == 'shadow-record':
        lease = one(db, 'SELECT * FROM lease_grants WHERE id=?', (item['lease'],))
        receipt = one(db, 'SELECT * FROM task_receipts WHERE id=?', (item['receipt'],))
        if (not lease or lease['status'] != 'complete' or not receipt or
                receipt['status'] != 'complete' or receipt['lease'] != lease['id'] or
                receipt['epoch'] != lease['epoch'] or receipt['at'] <= lease['start']):
            return {'decision': 'no_completed_shadow_run'}
        if one(db, 'SELECT id FROM shadow_runs WHERE lease=?', (lease['id'],)):
            return {'decision': 'shadow_run_already_attached'}
        db.execute('INSERT INTO shadow_runs VALUES(?,?,?,?,?,?,?,?)', (
            item['id'],item['cohort'],lease['id'],receipt['id'],lease['node'],lease['epoch'],
            lease['start'],receipt['at']))
        return {'decision': 'shadow_recorded', 'span': [lease['start'],receipt['at']]}
    if item['op'] == 'shadow-qualify':
        if item['required'] <= 0:
            return {'decision': 'invalid_shadow_duration'}
        run = one(db, """SELECT r.* FROM shadow_runs r JOIN clock_epochs e ON e.node=r.node
                           AND e.epoch=r.epoch AND e.status='trusted'
                           WHERE r.cohort=? AND r.ended<=? AND r.ended-r.started>=?
                           ORDER BY r.ended-r.started DESC,r.id LIMIT 1""",
                  (item['cohort'],item['at'],item['required']))
        if not run:
            return {'decision': 'shadow_duration_unproven'}
        db.execute('INSERT INTO shadow_certificates VALUES(?,?,?,?,?)',
                   (item['id'],item['cohort'],run['id'],item['required'],item['at']))
        return {'decision': 'shadow_qualified', 'run': run['id'], 'node': run['node']}
    return {'decision': 'unknown_operation'}
