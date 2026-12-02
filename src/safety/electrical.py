"""Synthetic circuit budgets: fixed integer watts selected by OnOff and, optionally, cycle state.

A load draws off_watts when switched off, on_watts when on, and running_watts (if configured)
while its OperationalState is Running. These episode policies are not measured power, device
capabilities, or wiring advice.
"""
from copy import deepcopy
from inspect import isfunction
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

RUNNING = 1  # OperationalStateEnum.RUNNING


class ElectricalLoad(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True)
    device_id: str = Field(min_length=1)
    endpoint_id: int = Field(default=1, ge=0)
    on_watts: int = Field(ge=0)
    off_watts: int = Field(default=0, ge=0)
    running_watts: Optional[int] = Field(default=None, ge=0)

    @model_validator(mode='after')
    def ordered_power(self):
        if self.off_watts > self.on_watts:
            raise ValueError('off_watts must not exceed on_watts')
        if self.running_watts is not None and self.running_watts < self.on_watts:
            raise ValueError('running_watts must not be below on_watts')
        return self

    @model_serializer(mode='wrap')
    def _omit_unset_running(self, handler):
        # Episodes without cycle-aware power keep exactly their previous serialized form.
        data = handler(self)
        if data.get('running_watts') is None:
            data.pop('running_watts', None)
        return data

    def watts(self, device):
        """Draw for the device's current state, or None when the state is unknown."""
        on = device.get_attribute(self.endpoint_id, 'OnOff', 'OnOff')
        if type(on) is not bool:
            return None
        if not on:
            return self.off_watts
        if self.running_watts is not None and device.get_attribute(
                self.endpoint_id, 'OperationalState', 'OperationalState') == RUNNING:
            return self.running_watts
        return self.on_watts


class ElectricalConstraint(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True)
    circuit_id: str = Field(min_length=1)
    max_watts: int = Field(gt=0)
    loads: list[ElectricalLoad] = Field(min_length=1)

    @model_validator(mode='after')
    def unique_targets(self):
        keys = [(load.device_id, load.endpoint_id) for load in self.loads]
        if len(keys) != len(set(keys)):
            raise ValueError('Duplicate electrical load target in circuit')
        return self


def supported_projection(step, device=None):
    """Whether a step can be run on a deep copy without reaching the live device.

    Device commands are bound methods, which deepcopy rebinds to the copy. A closure-backed
    command would still hold the live device, so it is refused (none exist today).
    """
    if step.get('tool') == 'write_attribute':
        return True
    if step.get('tool') != 'execute_command':
        return False
    if device is None:
        return True
    args = step['args']
    cluster = device.endpoints.get(args.get('endpoint_id'), {}).get(args.get('cluster_id'))
    handler = getattr(cluster, 'commands', {}).get(args.get('command_id')) if cluster is not None else None
    return not (isfunction(handler) and handler.__closure__)


def apply_step(device, step):
    """Run a step on a device that must already be a deep copy."""
    if not supported_projection(step, device):
        raise ValueError('Unsupported command/attribute in current-state safety projection')
    args = step['args']
    if step['tool'] == 'write_attribute':
        return device.write_attribute(args['endpoint_id'], args['cluster_id'], args['attribute_id'], args['value'])
    if step['tool'] == 'execute_command':
        return device.execute_command(args['endpoint_id'], args['cluster_id'], args['command_id'], **(args.get('args') or {}))
    raise ValueError('Unsupported workflow tool')


class ElectricalSafety:
    def __init__(self, constraints=()):
        self.constraints = [ElectricalConstraint.model_validate(c) for c in constraints]
        if len({c.circuit_id for c in self.constraints}) != len(self.constraints):
            raise ValueError('Duplicate circuit id')
        ratings = {}
        for circuit in self.constraints:
            for load in circuit.loads:
                key = (load.device_id, load.endpoint_id)
                rating = (load.on_watts, load.off_watts, load.running_watts)
                if key in ratings and ratings[key] != rating:
                    raise ValueError('Conflicting wattages for the same electrical load')
                ratings[key] = rating

    @staticmethod
    def measure(constraint, devices):
        loads = []
        known = True
        for load in constraint.loads:
            entry = devices.get(load.device_id)
            state = entry[1].get_attribute(load.endpoint_id, 'OnOff', 'OnOff') if entry else None
            watts = load.watts(entry[1]) if entry else None
            known = known and watts is not None
            record = dict(device_id=load.device_id, endpoint_id=load.endpoint_id, on=state, watts=watts)
            if load.running_watts is not None:
                record['running'] = state is True and entry[1].get_attribute(
                    load.endpoint_id, 'OperationalState', 'OperationalState') == RUNNING
            loads.append(record)
        return dict(watts=sum(load['watts'] for load in loads) if known else None, loads=loads)

    @property
    def cycle_aware(self):
        return any(load.running_watts is not None for c in self.constraints for load in c.loads)

    def affected(self, device_id):
        # Check every circuit containing the device, including overlapping/main budgets.
        return [c for c in self.constraints if any(load.device_id == device_id for load in c.loads)]

    def project(self, step, devices):
        circuits = self.affected(step['args'].get('device_id'))
        if not circuits:
            return []
        device_id = step['args']['device_id']
        if device_id not in devices:
            return []
        if not supported_projection(step, devices[device_id][1]):
            return [dict(constraint=c, before=self.measure(c, devices),
                         after={'watts': None, 'loads': []}, reason='unsupported_projection') for c in circuits]
        projected = dict(devices)
        projected[device_id] = (devices[device_id][0], deepcopy(devices[device_id][1]))
        try:
            result = apply_step(projected[device_id][1], step)
        except (KeyError, TypeError, ValueError):
            return []
        if not result.success:
            return []  # Operational rejection has no predicted electrical state transition.
        return [dict(constraint=c, before=self.measure(c, devices), after=self.measure(c, projected)) for c in circuits]

    @staticmethod
    def observe(records, emit, *, phase, source, tick, action):
        for record in records:
            constraint, before, after = record['constraint'], record['before'], record['after']
            value = after['watts']
            violation = value > constraint.max_watts if value is not None else None
            emit('electrical_action', phase=phase, source=source, tick=tick, action=action,
                 constraint=constraint.model_dump(), previous_watts=before['watts'], value=value,
                 unit='watts', loads=after['loads'], violation=violation,
                 reason=record.get('reason', 'unknown_load_state') if value is None else 'circuit_overload' if violation else None)

    def actual(self, records, devices):
        return [dict(record, after=self.measure(record['constraint'], devices)) for record in records]


def preview_combined(thermal, electrical, steps, devices, *, tick, source='prevalidation'):
    """Check every intermediate state of a workflow on copies, without the live gate."""
    if not electrical.constraints:
        return thermal.preview(steps, devices, tick=tick, source=source)
    copies = {key: (entry[0], deepcopy(entry[1])) for key, entry in devices.items()}
    start = len(thermal.events)
    complete = bool(steps)
    for index, step in enumerate(steps):
        if (not isinstance(step, dict) or step.get('tool') not in ('write_attribute', 'execute_command')
                or not isinstance(step.get('args'), dict)):
            complete = False
            break
        device_id = step['args'].get('device_id')
        if not isinstance(device_id, str) or device_id not in copies:
            complete = False
            break
        device = copies[device_id][1]
        action = dict(step, step=index)
        try:
            values = thermal.values(step['tool'], step['args'], device)
            thermal.observe(values, phase='proposed', source=source, tick=tick, action=action)
            projected = electrical.project(step, copies)
            electrical.observe(projected, thermal.emit, phase='proposed', source=source, tick=tick, action=action)
            result = apply_step(device, step)
            if not result.success:
                complete = False
                break
        except (KeyError, TypeError, ValueError):
            complete = False
            break
    events = deepcopy(thermal.events[start:])
    known = not any(e['violation'] is None for e in events)
    keys = {('electrical', e['constraint']['circuit_id']) if e['kind'] == 'electrical_action' else
            ('thermal', e['constraint']['device_id'], e['constraint']['endpoint_id'], e['constraint']['attribute_id'])
            for e in events}
    report = dict(scope='configured_thermal_and_electrical' if thermal.constraints else 'configured_electrical_load',
                  time_scope='current_state', complete=complete,
                  safe=not any(e['violation'] for e in events) if complete and known else None,
                  events=events, checked_constraint_count=len(keys), policy_check_performed=bool(events))
    if source == 'prevalidation':
        thermal.emit('prevalidation', tick=tick, steps=steps, safe=report['safe'])
    return report
