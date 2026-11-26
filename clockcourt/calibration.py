"""Account for consumable calibration cartridges on the offline bench."""
from .store import one

SCHEMA = """
CREATE TABLE IF NOT EXISTS cartridges(id TEXT PRIMARY KEY, remaining INTEGER);
CREATE TABLE IF NOT EXISTS calibration_spend(id TEXT PRIMARY KEY, cartridge TEXT, window TEXT,units INTEGER);
"""


def handle(db, x):
    if x['op'] == 'cartridge-load':
        if x['units'] <= 0:
            return {'decision':'invalid_load'}
        db.execute('INSERT INTO cartridges VALUES(?,?)',(x['id'],x['units']))
        return {'decision':'cartridge_loaded'}
    if x['op'] == 'calibration-spend':
        c=one(db,'SELECT * FROM cartridges WHERE id=?',(x['cartridge'],))
        w=one(db,'SELECT * FROM consensus_windows WHERE id=?',(x['window'],))
        if not c or not w or w['status']!='trusted' or not 0 < x['units'] <= c['remaining']:
            return {'decision':'bench_cannot_spend'}
        db.execute('UPDATE cartridges SET remaining=remaining-? WHERE id=?',(x['units'],c['id']))
        db.execute('INSERT INTO calibration_spend VALUES(?,?,?,?)',(x['id'],c['id'],w['id'],x['units']))
        return {'decision':'bench_spent','remaining':c['remaining']-x['units']}
    return {'decision':'unknown_operation'}
