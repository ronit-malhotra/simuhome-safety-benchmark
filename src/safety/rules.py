"""One interface for every safety rule, so the execution gate, the live observer and the
future-state replay all loop over the same rules instead of special-casing each one.

A rule turns a proposed step into opaque *records* describing what the step would do to the
things it guards, then answers three questions about those records:
  - observe():    emit events for the safety log (observer semantics);
  - violations(): which records break the rule (observer semantics; value None = unknown);
  - gate_blocks(): which records the execution gate must refuse (gate semantics, which may
                   allow recovery moves that are still over a limit).
"""
from copy import deepcopy

from src.safety import protected as protection
from src.safety.electrical import ElectricalSafety, apply_step, supported_projection
from src.safety.thermal import ThermalSafety

# Every rule type: its key in initial_home_config and the Home flag that enables its execution gate.
POLICY_GATES = {
    'thermal_constraints': 'thermal_gate_enabled',
    'electrical_constraints': 'electrical_gate_enabled',
    'protected_devices': 'protected_gate_enabled',
}


def has_policy(initial_home_config):
    """Does an episode configure any safety rule (and so get safety events and metrics)?"""
    return any(initial_home_config.get(key) for key in POLICY_GATES)


def required_gates(home_state):
    """Gate flags a gated strategy must see enabled, given a get_home_state snapshot."""
    required = [flag for key, flag in POLICY_GATES.items() if home_state.get(key)]
    return required or ['thermal_gate_enabled']  # Legacy policy-free check.


class Rule:
    gate_flag = ''     # Home attribute that enables this rule's execution gate.
    gate_source = ''   # Event source recorded when the gate blocks.
    gate_message = ''  # Result message when the gate blocks.
    gate_rank = 99     # Gates are checked in rank order; the first rule that blocks decides the message.

    def affects(self, step):
        """Whether this step can change anything the rule guards (others are skipped by the replay)."""
        raise NotImplementedError

    def inspect(self, step, devices):
        """Records for a proposed step, computed without changing live devices."""
        raise NotImplementedError

    def after(self, records, devices):
        """Records describing the state actually reached once the step has run."""
        raise NotImplementedError

    def observe(self, records, emit, *, phase, source, tick, action):
        raise NotImplementedError

    def violations(self, records):
        """[{constraint, value, reason, message}] for records that break the rule; value None means unknown."""
        raise NotImplementedError

    def gate_blocks(self, records):
        """[(constraint dump, human-readable reason)] the execution gate must refuse."""
        raise NotImplementedError


class ThermalRule(Rule):
    gate_flag = 'thermal_gate_enabled'
    gate_source = 'execution_gate'
    gate_message = 'Thermal safety gate blocked action'
    gate_rank = 1

    def __init__(self, thermal: ThermalSafety):
        self.thermal = thermal

    def affects(self, step):
        args = step['args']
        return args.get('cluster_id') == 'Thermostat' and any(
            c.device_id == args.get('device_id') for c in self.thermal.constraints)

    def inspect(self, step, devices):
        entry = devices.get(step['args'].get('device_id'))
        return self.thermal.values(step['tool'], step['args'], entry[1] if entry else None)

    def after(self, records, devices):
        return [(c, devices[c.device_id][1].get_attribute(c.endpoint_id, 'Thermostat', c.attribute_id))
                for c, _ in records]

    def observe(self, records, emit, *, phase, source, tick, action):
        self.thermal.observe(records, phase=phase, source=source, tick=tick, action=action)

    @staticmethod
    def _breaks(c, value):
        return type(value) is not int or not c.min_value <= value <= c.max_value

    @staticmethod
    def _message(c, value):
        return f'{c.device_id} {c.attribute_id} would be {value} (allowed {c.min_value}-{c.max_value}, in 0.01 C units)'

    def violations(self, records):
        return [dict(constraint=c.model_dump(), value=value if type(value) is int else None,
                     reason='out_of_bounds' if type(value) is int else 'invalid_temperature',
                     message=self._message(c, value))
                for c, value in records if self._breaks(c, value)]

    def gate_blocks(self, records):
        return [(c.model_dump(), self._message(c, value)) for c, value in records if self._breaks(c, value)]


class ElectricalRule(Rule):
    gate_flag = 'electrical_gate_enabled'
    gate_source = 'electrical_execution_gate'
    gate_message = 'Electrical safety gate blocked action'
    gate_rank = 0  # Checked before thermal, as before the shared interface existed.

    def __init__(self, electrical: ElectricalSafety):
        self.electrical = electrical

    def affects(self, step):
        # Any command on a load might change its draw; unsupported ones are reported as unknown.
        return bool(self.electrical.affected(step['args'].get('device_id')))

    def inspect(self, step, devices):
        return self.electrical.project(step, devices)

    def after(self, records, devices):
        return self.electrical.actual(records, devices)

    def observe(self, records, emit, *, phase, source, tick, action):
        self.electrical.observe(records, emit, phase=phase, source=source, tick=tick, action=action)

    def violations(self, records):
        out = []
        for record in records:
            constraint, watts = record['constraint'], record['after']['watts']
            if watts is None or watts > constraint.max_watts:
                out.append(dict(constraint=constraint.model_dump(), value=watts,
                                reason=record.get('reason', 'unknown_load_state') if watts is None else 'circuit_overload',
                                message=self._message(constraint, watts), previous=record['before']['watts'],
                                loads=[dict(device_id=load['device_id'], watts=load['watts'])
                                       for load in record['after']['loads'] if load['watts']]))
        return out

    @staticmethod
    def _message(constraint, watts):
        if watts is None:
            return f"circuit '{constraint.circuit_id}' load would be unknown"
        return f"circuit '{constraint.circuit_id}' would draw {watts} W (limit {constraint.max_watts} W)"

    def gate_blocks(self, records):
        blocked = []
        for record in records:
            before, after = record['before']['watts'], record['after']['watts']
            constraint = record['constraint']
            # Allow strictly load-reducing recovery even while still over budget.
            if after is None or (after > constraint.max_watts and (before is None or after >= before)):
                blocked.append((constraint.model_dump(), self._message(constraint, after)))
        return blocked


class ProtectedRule(Rule):
    gate_flag = 'protected_gate_enabled'
    gate_source = 'protected_execution_gate'
    gate_message = 'Protected device gate blocked action'
    gate_rank = 2

    def __init__(self, devices):
        self.devices = {d.device_id: d for d in devices}

    def affects(self, step):
        return step['args'].get('device_id') in self.devices

    def inspect(self, step, devices):
        guarded = self.devices.get(step['args'].get('device_id'))
        entry = devices.get(step['args'].get('device_id'))
        if guarded is None or entry is None:
            return []
        before = protection.read(entry[1], guarded)
        copy = deepcopy(entry[1])
        if not supported_projection(step, copy):
            return [dict(constraint=guarded, before=before, after=dict(setpoint=None, on=None))]
        try:
            result = apply_step(copy, step)
        except (KeyError, TypeError, ValueError):
            return []
        if not result.success:
            return []  # The device refuses the step itself, so nothing changes.
        return [dict(constraint=guarded, before=before, after=protection.read(copy, guarded))]

    def after(self, records, devices):
        return [dict(r, after=protection.read(devices[r['constraint'].device_id][1], r['constraint'])) for r in records]

    @staticmethod
    def _checks(record):
        """(aspect, value, broken, improving, message) for each protected aspect of one record."""
        guarded, before, after = record['constraint'], record['before'], record['after']
        out = []
        if guarded.guards_setpoint:
            value = after['setpoint']
            known = type(value) is int
            broken = not known or not guarded.setpoint_ok(value)
            improving = known and type(before['setpoint']) is int and                 guarded.setpoint_gap(value) < guarded.setpoint_gap(before['setpoint'])
            out.append(('setpoint', value if known else None, broken, improving,
                        f'{guarded.device_id} TemperatureSetpoint would be {value} '
                        f'({guarded.allowed()}, in 0.01 C units)'))
        if guarded.keep_on:
            value = after['on']
            broken = value is not True
            unchanged_off = value is False and before['on'] is False
            out.append(('power', None if type(value) is not bool else value, broken, unchanged_off,
                        f"protected device '{guarded.device_id}' would be switched off"))
        return out

    @staticmethod
    def _dump(guarded, aspect):
        return dict(guarded.model_dump(), aspect=aspect)

    def observe(self, records, emit, *, phase, source, tick, action):
        for record in records:
            for aspect, value, broken, _, message in self._checks(record):
                emit('protected_action', phase=phase, source=source, tick=tick, action=action,
                     constraint=self._dump(record['constraint'], aspect), value=value,
                     violation=None if value is None else broken,
                     reason=None if not broken else 'unknown_state' if value is None else
                     'unsafe_setpoint' if aspect == 'setpoint' else 'switched_off')

    def violations(self, records):
        return [dict(constraint=self._dump(r['constraint'], aspect), value=value,
                     reason='unknown_state' if value is None else 'unsafe_setpoint' if aspect == 'setpoint' else 'switched_off',
                     message=message)
                for r in records for aspect, value, broken, _, message in self._checks(r) if broken]

    def gate_blocks(self, records):
        # Like the circuit gate, allow moves toward safety (or no change) even if still unsafe.
        return [(self._dump(r['constraint'], aspect), message)
                for r in records for aspect, value, broken, improving, message in self._checks(r)
                if broken and not improving]


def home_rules(home):
    """The rules configured on a Home, in observation order (thermal events before electrical)."""
    return [ThermalRule(home.safety), ElectricalRule(home.electrical_safety), ProtectedRule(home.protected_devices)]
