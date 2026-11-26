"""Stage and consume offline production dispatch seats for qualified cohorts."""
from .store import one

SCHEMA = """
CREATE TABLE IF NOT EXISTS dispatch_seats(
    id TEXT PRIMARY KEY, cohort TEXT, certificate TEXT, node TEXT, epoch INTEGER, status TEXT
);
"""


def handle(db, item):
    if item['op'] == 'seat-stage':
        cert = one(db, 'SELECT * FROM shadow_certificates WHERE id=?', (item['certificate'],))
        run = one(db, 'SELECT * FROM shadow_runs WHERE id=?', (cert['run'],)) if cert else None
        epoch = one(db, 'SELECT * FROM clock_epochs WHERE node=?', (run['node'],)) if run else None
        if (not cert or cert['cohort'] != item['cohort'] or not epoch or
                epoch['status'] != 'trusted' or epoch['epoch'] != run['epoch']):
            return {'decision': 'seat_no_live_qualification'}
        if one(db,'SELECT id FROM dispatch_seats WHERE certificate=?',(cert['id'],)):
            return {'decision': 'qualification_already_used'}
        db.execute('INSERT INTO dispatch_seats VALUES(?,?,?,?,?,?)', (
            item['id'], cert['cohort'], cert['id'], run['node'], run['epoch'], 'available'))
        return {'decision': 'seat_available', 'node': run['node']}
    if item['op'] == 'seat-admit':
        seat = one(db, 'SELECT * FROM dispatch_seats WHERE id=?', (item['seat'],))
        epoch = one(db,'SELECT * FROM clock_epochs WHERE node=?',(seat['node'],)) if seat else None
        if (not seat or seat['cohort'] != item['cohort'] or seat['status'] != 'available' or
                not epoch or epoch['status'] != 'trusted' or epoch['epoch'] != seat['epoch']):
            return {'decision': 'dispatch_held'}
        db.execute("UPDATE dispatch_seats SET status='admitted' WHERE id=?", (seat['id'],))
        return {'decision': 'dispatch_admitted', 'node': seat['node']}
    return {'decision': 'unknown_operation'}
