"""Aim-only receipts and travel-evidenced continuation permits for swivels.

The ticket office never reads the simulated installation truth
(``swivel_plant``). It only sees public detent readouts and the confirmed
movement receipts in ``swivel_movements``. A continuation permit is signed
only when the requested jog is executable for *every* cable position still
compatible with that public evidence.
"""
import json

from .store import one
from .swivel import CABLE_MIN, CABLE_MAX, PERIOD, simulate

SCHEMA = """
CREATE TABLE IF NOT EXISTS swivel_permits (
    id TEXT PRIMARY KEY, unit TEXT NOT NULL, detent INTEGER NOT NULL,
    readout_revision INTEGER NOT NULL, decision TEXT NOT NULL, result TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS swivel_continue_permits (
    id TEXT PRIMARY KEY, unit TEXT NOT NULL, detent INTEGER NOT NULL,
    readout_revision INTEGER NOT NULL, decision TEXT NOT NULL, result TEXT NOT NULL);
"""


def _initial_candidates(detent):
    """All cable positions inside the limit whose public detent matches."""
    return [w for w in range(CABLE_MIN, CABLE_MAX + 1) if w % PERIOD == detent]


def _movement_chain(db, unit, revision):
    """Continuously confirmed receipts leading up to ``revision``.

    Receipts must chain by readout revision on the same unit, starting from a
    fresh readout (revision 0). A gap means later receipts cannot be carried by
    an earlier handover readout: no usable travel evidence is returned.
    """
    chain = []
    while revision > 0:
        move = one(db, ('SELECT * FROM swivel_movements WHERE unit=? AND after_revision=?'),
                   (unit, revision))
        if not move:
            return None
        chain.append(move)
        revision = move['before_revision']
    chain.reverse()
    return chain


def _reconstruct(db, unit, current):
    """Cable positions still compatible with public readouts and real travel.

    Walks the confirmed receipts in order, replaying each receipt's *actual*
    travel from every candidate and pruning candidates whose replay does not
    reproduce the observed stop fact (full application versus blocked stop) and
    the public end detent.
    """
    chain = _movement_chain(db, unit, current['revision'])
    if chain is None:
        return None
    start_detent = chain[0]['start_detent'] if chain else current['detent']
    candidates = _initial_candidates(start_detent)
    for move in chain:
        survivors = []
        for winding in candidates:
            applied, end_winding, blocked = simulate(move['cover'], winding, move['requested'])
            if applied != move['applied']:
                continue
            if blocked != (move['requested'] != move['applied']):
                continue
            if end_winding % PERIOD != move['end_detent']:
                continue
            survivors.append(end_winding)
        candidates = sorted(set(survivors))
        if not candidates:
            return None
    return {'chain': chain, 'candidates': candidates}


def _review_steps(candidates, cover, steps):
    """Per-candidate review of the requested handover jog."""
    reviews = []
    for winding in candidates:
        applied, end_winding, blocked = simulate(cover, winding, steps)
        reason = None
        if blocked:
            direction = 1 if steps > 0 else -1
            landing = end_winding + direction
            reason = 'cable_limit' if not CABLE_MIN <= landing <= CABLE_MAX else 'cover_arc'
        reviews.append({
            'candidate': winding, 'executable': applied == steps and not blocked,
            'applied': applied, 'end_winding': end_winding, 'reason': reason,
        })
    return reviews


def _continue(db, event, current):
    steps = event['steps']
    if type(steps) is not int or steps == 0 or abs(steps) > PERIOD:
        return {'decision': 'invalid_motion'}
    if current['cover'] != 'open':
        return {'decision': 'continue_withheld', 'kind': 'continue', 'unit': event['unit'],
                'detent': current['detent'], 'readout_revision': current['revision'],
                'steps': steps, 'withheld_reason': 'cover_closed',
                'candidates': [], 'reviews': [], 'evidence': []}
    reconstructed = _reconstruct(db, event['unit'], current)
    if reconstructed is None:
        return {'decision': 'continue_withheld', 'kind': 'continue', 'unit': event['unit'],
                'detent': current['detent'], 'readout_revision': current['revision'],
                'steps': steps, 'withheld_reason': 'evidence_chain_broken',
                'candidates': [], 'reviews': [], 'evidence': []}
    chain = reconstructed['chain']
    candidates = reconstructed['candidates']
    reviews = _review_steps(candidates, current['cover'], steps)
    evidence = [{
        'event_id': move['event_id'], 'before_revision': move['before_revision'],
        'after_revision': move['after_revision'], 'start_detent': move['start_detent'],
        'end_detent': move['end_detent'], 'requested': move['requested'],
        'applied': move['applied'], 'cover': move['cover'],
    } for move in chain]
    if all(item['executable'] for item in reviews):
        result = {
            'decision': 'continue_ready', 'kind': 'continue', 'unit': event['unit'],
            'detent': current['detent'], 'readout_revision': current['revision'],
            'steps': steps, 'candidates': candidates, 'reviews': reviews, 'evidence': evidence,
        }
    else:
        result = {
            'decision': 'continue_withheld', 'kind': 'continue', 'unit': event['unit'],
            'detent': current['detent'], 'readout_revision': current['revision'],
            'steps': steps,
            'withheld_reason': 'candidate_blocked',
            'candidates': candidates, 'reviews': reviews, 'evidence': evidence,
        }
    db.execute('INSERT INTO swivel_continue_permits VALUES(?,?,?,?,?,?)', (
        event['event_id'], event['unit'], current['detent'], current['revision'],
        result['decision'], json.dumps(result, sort_keys=True)))
    return result


def handle(db, event):
    if event['op'] == 'receipt':
        receipt = one(db, 'SELECT result FROM swivel_permits WHERE id=?', (event['id'],))
        if receipt:
            return json.loads(receipt['result'])
        continued = one(db, 'SELECT result FROM swivel_continue_permits WHERE id=?', (event['id'],))
        return json.loads(continued['result']) if continued else {'decision': 'permit_missing'}
    if event['op'] not in ('issue', 'continue'):
        return {'decision': 'unknown_operation'}
    current = one(db, 'SELECT * FROM swivel_readouts WHERE unit=?', (event['unit'],))
    if not current:
        return {'decision': 'readout_missing'}
    target = event['target']
    if type(target) is not int or not 0 <= target <= 7:
        return {'decision': 'invalid_detent'}
    if event['op'] == 'continue':
        return _continue(db, event, current)
    result = {'decision': 'aim_ready' if current['detent'] == target else 'aim_pending',
              'detent': current['detent'], 'readout_revision': current['revision']}
    db.execute('INSERT INTO swivel_permits VALUES(?,?,?,?,?,?)', (
        event['event_id'], event['unit'], target, current['revision'], result['decision'],
        json.dumps(result, sort_keys=True)))
    return result
