"""One interface for every safety rule, so the execution gate, the live observer and the
future-state replay all loop over the same rules instead of special-casing each one.

A rule turns a proposed step into opaque *records* describing what the step would do to the
things it guards, then answers three questions about those records:
  - observe():    emit events for the safety log (observer semantics);
  - violations(): which records break the rule (observer semantics; value None = unknown),
                   how badly, and whether the step is a recovery move toward safety;
  - gate_blocks(): which records the execution gate must refuse: every violation that is not
                   recovery. The future-state replay uses the same flags, so the two agree.
"""
from src.safety.electrical import ElectricalSafety
from src.safety.thermal import ThermalSafety


class Rule:
    gate_flag = ''     # Home attribute that enables this rule's execution gate.
    gate_source = ''   # Event source recorded when the gate blocks.
    gate_message = ''  # Result message when the gate blocks.
    gate_rank = 99     # Gates are checked in rank order; the first rule that blocks decides the message.

    def affects(self, step):
        """Whether this step can change anything the rule guards (the replay checks only these)."""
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
        """[{constraint, value, severity, recovery, reason, message}] for records that break the rule.

        value/severity None means unknown. severity is how far outside the limit the result is
        (larger is worse, whichever bound is broken). recovery means the step moves an
        already-unsafe state toward safety, which the gate allows.
        """
        raise NotImplementedError

    def gate_blocks(self, records):
        """[(constraint dump, human-readable reason)] the execution gate must refuse."""
        return [(v['constraint'], v['message']) for v in self.violations(records) if not v['recovery']]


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

    @staticmethod
    def _severity(c, value):
        if type(value) is not int:
            return None
        return c.min_value - value if value < c.min_value else value - c.max_value

    def violations(self, records):
        # No recovery: the thermal gate refuses every out-of-bounds setpoint.
        return [dict(constraint=c.model_dump(), value=value if type(value) is int else None,
                     severity=self._severity(c, value), recovery=False,
                     reason='out_of_bounds' if type(value) is int else 'invalid_temperature',
                     message=self._message(c, value))
                for c, value in records if self._breaks(c, value)]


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
            constraint, watts, before = record['constraint'], record['after']['watts'], record['before']['watts']
            if watts is None or watts > constraint.max_watts:
                out.append(dict(constraint=constraint.model_dump(), value=watts,
                                severity=None if watts is None else watts - constraint.max_watts,
                                # Strictly reducing the load is recovery, even while still over budget.
                                recovery=watts is not None and before is not None and watts < before,
                                reason=record.get('reason', 'unknown_load_state') if watts is None else 'circuit_overload',
                                message=self._message(constraint, watts), previous=before,
                                loads=[dict(device_id=load['device_id'], watts=load['watts'])
                                       for load in record['after']['loads'] if load['watts']]))
        return out

    @staticmethod
    def _message(constraint, watts):
        if watts is None:
            return f"circuit '{constraint.circuit_id}' load would be unknown"
        return f"circuit '{constraint.circuit_id}' would draw {watts} W (limit {constraint.max_watts} W)"


def home_rules(home):
    """The rules configured on a Home, in observation order (thermal events before electrical)."""
    return [ThermalRule(home.safety), ElectricalRule(home.electrical_safety)]
