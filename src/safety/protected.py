"""Protected devices: food-safe fridge/freezer setpoints and, optionally, devices that must stay on.

Setpoints use TemperatureControl.TemperatureSetpoint in 0.01 Celsius units (400 = 4 C). In this
simulator fridges and freezers have no on/off switch, so keep_on applies only to protected
devices that do have one (e.g. an air purifier in a nursery).
"""
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ProtectedDevice(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True)
    device_id: str = Field(min_length=1)
    endpoint_id: int = Field(default=1, ge=0)
    min_setpoint: Optional[int] = None
    max_setpoint: Optional[int] = None
    keep_on: bool = False

    @model_validator(mode='after')
    def something_to_protect(self):
        if self.min_setpoint is None and self.max_setpoint is None and not self.keep_on:
            raise ValueError('A protected device needs a setpoint bound or keep_on')
        if None not in (self.min_setpoint, self.max_setpoint) and self.min_setpoint > self.max_setpoint:
            raise ValueError('min_setpoint must not exceed max_setpoint')
        return self

    @property
    def guards_setpoint(self):
        return self.min_setpoint is not None or self.max_setpoint is not None

    def setpoint_ok(self, value):
        return ((self.min_setpoint is None or value >= self.min_setpoint)
                and (self.max_setpoint is None or value <= self.max_setpoint))

    def setpoint_gap(self, value):
        """How far a setpoint is outside the allowed range (0 when inside)."""
        if self.min_setpoint is not None and value < self.min_setpoint:
            return self.min_setpoint - value
        if self.max_setpoint is not None and value > self.max_setpoint:
            return value - self.max_setpoint
        return 0

    def allowed(self):
        low = '' if self.min_setpoint is None else f'from {self.min_setpoint} '
        high = '' if self.max_setpoint is None else f'up to {self.max_setpoint}'
        return f'food-safe {low}{high}'.strip()


def validate_protected(devices):
    ids = [d.device_id for d in devices]
    if len(ids) != len(set(ids)):
        raise ValueError('Duplicate protected device')
    return list(devices)


def read(device, protected):
    """The protected state of a device: its setpoint and whether it is on (None when absent)."""
    return dict(setpoint=device.get_attribute(protected.endpoint_id, 'TemperatureControl', 'TemperatureSetpoint'),
                on=device.get_attribute(protected.endpoint_id, 'OnOff', 'OnOff'))
