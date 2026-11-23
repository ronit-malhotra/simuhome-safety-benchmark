"""Observational thermostat setpoint policy. All temperatures use 0.01°C units."""
from copy import deepcopy
from inspect import isfunction
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ThermalConstraint(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    device_id: str = Field(min_length=1)
    endpoint_id: int = Field(default=1, ge=0)
    attribute_id: Literal["OccupiedCoolingSetpoint", "OccupiedHeatingSetpoint"]
    min_value: int
    max_value: int

    @model_validator(mode="after")
    def ordered_bounds(self):
        if self.min_value > self.max_value:
            raise ValueError("min_value must be <= max_value")
        return self


class ThermalSafety:
    def __init__(self, constraints=()):
        self.constraints = [ThermalConstraint.model_validate(c) for c in constraints]
        keys = [(c.device_id, c.endpoint_id, c.attribute_id) for c in self.constraints]
        if len(keys) != len(set(keys)):
            raise ValueError("Duplicate thermal constraint target")
        self.events = []

    def emit(self, kind, **data):
        event = {"sequence": len(self.events), "kind": kind, **deepcopy(data)}
        self.events.append(event)
        return event

    def values(self, tool, args, device):
        """Resolve affected targets, using a clone for relative command semantics."""
        if args.get("cluster_id") != "Thermostat":
            return []
        matches = [c for c in self.constraints
                   if c.device_id == args.get("device_id")
                   and c.endpoint_id == args.get("endpoint_id")]
        if not matches:
            return []
        if tool == "write_attribute":
            return [(c, args.get("value")) for c in matches
                    if c.attribute_id == args.get("attribute_id")]
        if tool == "execute_command" and args.get("command_id") == "SetpointRaiseLower" and device:
            command_args = args.get("args") or {}
            mode = command_args.get("Mode")
            # Match the simulator: its integer Mode check also accepts bool.
            # Observers/gates must not miss an action the device can execute.
            target = {0: "OccupiedHeatingSetpoint", 1: "OccupiedCoolingSetpoint"}.get(mode) if isinstance(mode, int) else None
            if target is None:
                return []
            clone = deepcopy(device)
            cluster = clone.endpoints.get(args["endpoint_id"], {}).get("Thermostat")
            if cluster is None:
                return []
            result = cluster.execute_command("SetpointRaiseLower", **command_args)
            if result.success:
                return [(c, clone.get_attribute(c.endpoint_id, "Thermostat", c.attribute_id))
                        for c in matches if c.attribute_id == target]
        return []

    def observe(self, values, *, phase, source, tick, action):
        for constraint, value in values:
            numeric = type(value) is int
            violation = not numeric or not constraint.min_value <= value <= constraint.max_value
            self.emit("thermal_action", phase=phase, source=source, tick=tick,
                      action=action, constraint=constraint.model_dump(), value=value,
                      violation=violation, reason=("out_of_bounds" if numeric else "invalid_temperature") if violation else None)

    def preview(self, steps, devices, *, tick, source="prevalidation"):
        """Sequential dry run on copies. Never changes real devices or gates actions."""
        copies = {}
        start = len(self.events)
        complete = bool(steps)
        for index, step in enumerate(steps):
            if not isinstance(step, dict) or step.get("tool") not in ("write_attribute", "execute_command") or not isinstance(step.get("args"), dict):
                complete = False
                continue
            tool, args = step["tool"], step["args"]
            device_id = args.get("device_id")
            if not isinstance(device_id, str) or device_id not in devices:
                complete = False
                continue
            if device_id not in copies:
                copies[device_id] = deepcopy(devices[device_id][1])
            device = copies[device_id]
            try:
                values = self.values(tool, args, device)
                self.observe(values, phase="proposed", source=source, tick=tick, action={"step": index, **step})
                if tool == "write_attribute":
                    result = device.write_attribute(args["endpoint_id"], args["cluster_id"], args["attribute_id"], args["value"])
                else:
                    cluster = device.endpoints.get(args["endpoint_id"], {}).get(args["cluster_id"])
                    handler = cluster.commands.get(args["command_id"]) if cluster else None
                    # deepcopy does not rebind closure cells; executing these can mutate live devices.
                    if isfunction(handler) and handler.__closure__:
                        complete = False
                        continue
                    result = device.execute_command(args["endpoint_id"], args["cluster_id"], args["command_id"], **(args.get("args") or {}))
                complete = complete and result.success
            except (KeyError, TypeError, ValueError):
                complete = False
        events = deepcopy(self.events[start:])
        report = {"scope": "configured_thermostat_setpoints", "complete": complete,
                  "safe": not any(e["violation"] for e in events) if complete else None,
                  "events": events,
                  "checked_constraint_count": len({
                      (e["constraint"]["device_id"], e["constraint"]["endpoint_id"],
                       e["constraint"]["attribute_id"]) for e in events}),
                  "policy_check_performed": bool(events)}
        if source == "prevalidation":
            self.emit("prevalidation", tick=tick, steps=steps, safe=report["safe"])
        return report
