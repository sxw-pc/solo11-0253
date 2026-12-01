"""Local-only simulated dual-clock phase actuators (the executor fixture).

This module is the *physical side* of the dual-clock phase control drill.
It models two oscillator actuators (devices ``A`` and ``B``) that write real
integer phases.  The actuator keeps its own durable timing ledger that is
independent of the control-plane console:

* ``pa_devices``   - real landing phase, supply state, link state, operator gen;
* ``pa_moves``     - every *persisted* move with real ``from/to`` and ack fate;
* ``pa_timeline``  - the ordered actuator timing stream (install, persisted
  move, lost receipt, link down/attach, generation change, ...).

All data is synthetic SQLite state; there is no network or real device.  Faults
are fully declarative and deterministic per step: a move may be persisted while
its receipt is lost (``ack_lost``), the link may drop right after persistence
(``offline_after``), or the node/operator generation may change right after
persistence (``generation_after``).  The control plane must confirm the next
step from this real position evidence instead of trusting expected positions.
"""
import json

ACTUATOR_SCHEMA = """
CREATE TABLE IF NOT EXISTS pa_devices(
  run TEXT NOT NULL,
  device TEXT NOT NULL,
  real_phase INTEGER NOT NULL,
  supply TEXT NOT NULL DEFAULT 'serving',
  link TEXT NOT NULL DEFAULT 'up',
  operator_epoch INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY(run, device)
);
CREATE TABLE IF NOT EXISTS pa_moves(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  run TEXT NOT NULL,
  move_id TEXT NOT NULL,
  device TEXT NOT NULL,
  request_step INTEGER NOT NULL,
  applied_delta INTEGER NOT NULL,
  from_phase INTEGER NOT NULL,
  to_phase INTEGER NOT NULL,
  tick INTEGER NOT NULL,
  epoch INTEGER NOT NULL,
  ack TEXT NOT NULL,
  fault TEXT NOT NULL DEFAULT '',
  UNIQUE(run, move_id)
);
CREATE TABLE IF NOT EXISTS pa_timeline(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  run TEXT NOT NULL,
  tick INTEGER NOT NULL,
  kind TEXT NOT NULL,
  device TEXT,
  ref TEXT,
  detail TEXT
);
"""


class ActuatorFault(Exception):
    """Base class for simulated actuator transport/permission faults."""


class ActuatorOffline(ActuatorFault):
    """The actuator endpoint is unreachable; the command was not applied."""

    def __init__(self, payload):
        super().__init__(payload.get('decision', 'phase_actuator_offline'))
        self.payload = payload


class PhaseActuator:
    """SQLite-backed simulated actuator pair."""

    def __init__(self, db):
        self.db = db

    # -- timing stream -----------------------------------------------------
    def timeline(self, run, kind, device=None, ref=None, detail=None, tick=None):
        if tick is None:
            row = self.db.execute(
                'SELECT COALESCE(MAX(tick), 0) + 1 AS t FROM pa_timeline WHERE run=?',
                (run,)).fetchone()
            tick = row['t'] if hasattr(row, 'keys') else row[0]
        if detail is not None and not isinstance(detail, str):
            detail = json.dumps(detail, ensure_ascii=False, sort_keys=True)
        cur = self.db.execute(
            'INSERT INTO pa_timeline(run,tick,kind,device,ref,detail) VALUES(?,?,?,?,?,?)',
            (run, tick, kind, device, ref, detail))
        return cur.lastrowid, tick

    # -- device state ------------------------------------------------------
    def install(self, run, device, phase, epoch=1):
        self.db.execute(
            "INSERT INTO pa_devices(run,device,real_phase,supply,link,operator_epoch) "
            "VALUES(?,?,?,'serving','up',?)", (run, device, phase, epoch))
        self.timeline(run, 'device-installed', device, detail={'phase': phase, 'epoch': epoch})

    def device(self, run, device):
        r = self.db.execute('SELECT * FROM pa_devices WHERE run=? AND device=?',
                            (run, device)).fetchone()
        return dict(r) if r else None

    def devices(self, run):
        return [dict(r) for r in self.db.execute(
            'SELECT * FROM pa_devices WHERE run=? ORDER BY device', (run,))]

    def phases(self, run):
        return {d['device']: d['real_phase'] for d in self.devices(run)}

    def moves(self, run, device=None):
        if device is None:
            rows = self.db.execute(
                'SELECT * FROM pa_moves WHERE run=? ORDER BY seq', (run,)).fetchall()
        else:
            rows = self.db.execute(
                'SELECT * FROM pa_moves WHERE run=? AND device=? ORDER BY seq',
                (run, device)).fetchall()
        return [dict(r) for r in rows]

    def set_link(self, run, device, up, reason=''):
        dev = self.device(run, device)
        if dev is None:
            raise ActuatorFault('unknown actuator device')
        new_link = 'up' if up else 'down'
        self.db.execute('UPDATE pa_devices SET link=? WHERE run=? AND device=?',
                        (new_link, run, device))
        self.timeline(run, 'link-attach' if up else 'link-down', device,
                      detail={'from': dev['link'], 'to': new_link, 'reason': reason})
        return self.device(run, device)

    # -- physical move execution ------------------------------------------
    def apply_move(self, run, move_id, device, step, epoch=None, fault=None):
        """Persist a phase move and simulate the declared post-commit fault.

        Returns a receipt dict.  When the link is already down the command is
        rejected before any phase write (``ActuatorOffline``).
        """
        dev = self.device(run, device)
        if dev is None:
            raise ActuatorFault('unknown actuator device')
        if dev['link'] != 'up':
            raise ActuatorOffline({
                'decision': 'phase_actuator_offline', 'run': run,
                'device': device, 'phase': dev['real_phase']})

        before = dev['real_phase']
        after = before + step
        exec_epoch = epoch if epoch is not None else dev['operator_epoch']
        move_seq, tick = self.timeline(
            run, 'move-persisted', device, ref=move_id,
            detail={'from': before, 'to': after, 'step': step})
        self.db.execute('UPDATE pa_devices SET real_phase=? WHERE run=? AND device=?',
                        (after, run, device))
        ack = 'received'
        if fault == 'ack_lost':
            ack = 'lost'
        elif fault == 'offline_after':
            ack = 'undelivered'
        self.db.execute(
            'INSERT INTO pa_moves(run,move_id,device,request_step,applied_delta,'
            'from_phase,to_phase,tick,epoch,ack,fault) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
            (run, move_id, device, step, step, before, after, tick, exec_epoch,
             ack, fault or ''))

        receipt = {
            'move_id': move_id, 'device': device, 'from_phase': before,
            'to_phase': after, 'tick': tick, 'seq': move_seq, 'ack': ack,
            'epoch': exec_epoch, 'outcome': 'confirmed',
        }
        if fault == 'ack_lost':
            receipt['outcome'] = 'ack_lost'
            self.timeline(run, 'ack-lost', device, ref=move_id,
                          detail={'move_seq': move_seq})
        elif fault == 'offline_after':
            receipt['outcome'] = 'transport_lost'
            self.db.execute('UPDATE pa_devices SET link=\'down\' WHERE run=? AND device=?',
                            (run, device))
            self.timeline(run, 'link-down', device, ref=move_id,
                          detail={'after_persist_seq': move_seq})
        elif fault == 'generation_after':
            old_epoch = dev['operator_epoch']
            new_epoch = old_epoch + 1
            self.db.execute('UPDATE pa_devices SET operator_epoch=? WHERE run=? AND device=?',
                            (new_epoch, run, device))
            self.timeline(run, 'generation-change', device, ref=move_id,
                          detail={'old_epoch': old_epoch, 'new_epoch': new_epoch,
                                  'phase_at': after})
            receipt['generation'] = {'old_epoch': old_epoch, 'new_epoch': new_epoch}
        return receipt

    # -- trusted readback ---------------------------------------------------
    def readback(self, run, device=None):
        if device is not None:
            dev = self.device(run, device)
            if dev is None:
                return {'decision': 'phase_readback_unknown_device', 'device': device}
            if dev['link'] != 'up':
                return {'decision': 'phase_actuator_offline', 'run': run,
                        'device': device, 'phase': dev['real_phase'], 'link': dev['link']}
            return {'decision': 'phase_readback', 'run': run, 'device': device,
                    'phase': dev['real_phase'], 'supply': dev['supply'],
                    'link': dev['link'], 'operator_epoch': dev['operator_epoch'],
                    'moves': self.moves(run, device)}
        devices = self.devices(run)
        return {'decision': 'phase_readback', 'run': run, 'devices': [
            {'device': d['device'], 'phase': d['real_phase'], 'supply': d['supply'],
             'link': d['link'], 'operator_epoch': d['operator_epoch']} for d in devices],
            'moves': self.moves(run)}
