"""Apply bounded oscillator adjustments to an offline clock actuator."""
from .store import one

SCHEMA = """
CREATE TABLE IF NOT EXISTS regulators(id TEXT PRIMARY KEY,node TEXT,phase INTEGER,limit_step INTEGER);
CREATE TABLE IF NOT EXISTS regulator_moves(id TEXT PRIMARY KEY,regulator TEXT,from_phase INTEGER,to_phase INTEGER,epoch INTEGER);
"""


def handle(db,x):
    if x['op']=='regulator-install':
        if x['limit']<=0 or not one(db,'SELECT id FROM nodes WHERE id=?',(x['node'],)):
            return {'decision':'regulator_denied'}
        db.execute('INSERT INTO regulators VALUES(?,?,?,?)',(x['id'],x['node'],x['phase'],x['limit']))
        return {'decision':'regulator_installed'}
    if x['op']=='regulator-move':
        r=one(db,'SELECT * FROM regulators WHERE id=?',(x['regulator'],))
        state=one(db,'SELECT * FROM clock_epochs WHERE node=?',(r['node'],)) if r else None
        if not state or state['status']!='trusted' or not 0 < abs(x['step']) <= r['limit_step']:
            return {'decision':'regulator_move_denied'}
        phase=r['phase']+x['step']
        db.execute('UPDATE regulators SET phase=? WHERE id=?',(phase,r['id']))
        db.execute('INSERT INTO regulator_moves VALUES(?,?,?,?,?)',(x['id'],r['id'],r['phase'],phase,state['epoch']))
        return {'decision':'regulator_moved','phase':phase}
    return {'decision':'unknown_operation'}
