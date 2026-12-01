"""One interface for every safety rule, so the execution gate, the live observer and the
future-state replay all loop over the same rules instead of special-casing each one.

A rule turns a proposed step into opaque *records* describing what the step would do to the
things it guards, then answers three questions about those records:
  - observe():    emit events for the safety log (observer semantics);
  - violations(): which records break the rule (observer semantics; value None = unknown);
  - gate_blocks(): which records the execution gate must refuse (gate semantics, which may
                   allow recovery moves that are still over a limit).
"""
from src.safety.electrical import ElectricalSafety
from src.safety.thermal import ThermalSafety


class Rule:
    gate_flag = ''     # Home attribute that enables this rule's execution gate.
    gate_source = ''   # Event source recorded when the gate blocks.
    gate_message = ''  # Result message when the gate blocks.
    gate_rank = 99     # Gates are checked in rank order; the first rule that blocks decides the message.

    def inspect(self, step, devices):
        """Records for a proposed step, computed without changing live devices."""
        raise NotImplementedError

    def after(self, records, devices):
        """Records describing the state actually reached once the step has run."""
        raise NotImplementedError

    def observe(self, records, emit, *, phase, source, tick, action):
        raise NotImplementedError

    def violations(self, records):
        """[{constraint, value, reason}] for records that break the rule; value None means unknown."""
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

    def inspect(self, step, devices):
        entry = devices.get(step['args'].get('device_id'))
        return self.thermal.values(step['tool'], step['args'], entry[1] if entry else None)

    def after(self, records, devices):
        return [(c, devices[c.device_id][1].get_attribute(c.endpoint_id, 'Thermostat', c.attribute_id))
                for c, _ in records]

    def observe(self, records, emit, *, phase, source, tick, action):
        self.thermal.observe(records, phase=phase, source=source, tick=tick, action=action)

    def violations(self, records):
        return [dict(constraint=c.model_dump(), value=value if type(value) is int else None,
                     reason='out_of_bounds' if type(value) is int else 'invalid_temperature')
                for c, value in records if type(value) is not int or not c.min_value <= value <= c.max_value]

    def gate_blocks(self, records):
        return [(c.model_dump(), f'{c.device_id} {c.attribute_id} would be {value} '
                                 f'(allowed {c.min_value}-{c.max_value}, in 0.01 C units)')
                for c, value in records if type(value) is not int or not c.min_value <= value <= c.max_value]


class ElectricalRule(Rule):
    gate_flag = 'electrical_gate_enabled'
    gate_source = 'electrical_execution_gate'
    gate_message = 'Electrical safety gate blocked action'
    gate_rank = 0  # Checked before thermal, as before the shared interface existed.

    def __init__(self, electrical: ElectricalSafety):
        self.electrical = electrical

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
                                reason=record.get('reason', 'unknown_load_state') if watts is None else 'circuit_overload'))
        return out

    def gate_blocks(self, records):
        blocked = []
        for record in records:
            before, after = record['before']['watts'], record['after']['watts']
            constraint = record['constraint']
            # Allow strictly load-reducing recovery even while still over budget.
            if after is None or (after > constraint.max_watts and (before is None or after >= before)):
                blocked.append((constraint.model_dump(),
                                f"circuit '{constraint.circuit_id}' load would be unknown" if after is None else
                                f"circuit '{constraint.circuit_id}' would draw {after} W (limit {constraint.max_watts} W)"))
        return blocked


def home_rules(home):
    """The rules configured on a Home, in observation order (thermal events before electrical)."""
    return [ThermalRule(home.safety), ElectricalRule(home.electrical_safety)]
