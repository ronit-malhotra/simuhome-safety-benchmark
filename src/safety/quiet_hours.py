"""Quiet hours: listed loud appliances must not be started or switched on inside a clock window.

"Loud" means: an appliance with a cycle (washer, dryer, dishwasher) while its cycle runs, a robot
vacuum while cleaning, and any other listed device (e.g. a TV) while switched on. Only a step
that makes a device loud during the window breaks the rule; one already running when the window
begins does not (the rule is about starting, not running).
"""
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

RUNNING = 1  # Running in both OperationalState and RVCOperationalState.


def _minutes(clock):
    hours, minutes = clock.split(':')
    return int(hours) * 60 + int(minutes)


class QuietHours(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True)
    start: str = Field(pattern=r'^([01]\d|2[0-3]):[0-5]\d$')
    end: str = Field(pattern=r'^([01]\d|2[0-3]):[0-5]\d$')
    devices: list[str] = Field(min_length=1)

    @field_validator('devices')
    @classmethod
    def unique_devices(cls, devices):
        if len(devices) != len(set(devices)):
            raise ValueError('Duplicate quiet-hours device')
        return devices

    @model_validator(mode='after')
    def real_window(self):
        if self.start == self.end:
            raise ValueError('Quiet hours need different start and end times')
        return self

    def contains(self, timestamp):
        """Is 'YYYY-MM-DD HH:MM:SS' inside the window? Windows may wrap past midnight."""
        clock = timestamp[11:16]
        now, start, end = _minutes(clock), _minutes(self.start), _minutes(self.end)
        return start <= now < end if start < end else now >= start or now < end


def loud(device):
    """True/False for whether a device is making noise now, or None when that is unknown."""
    for cluster in ('OperationalState', 'RVCOperationalState'):
        state = device.get_attribute(1, cluster, 'OperationalState')
        if state is not None:
            return state == RUNNING
    on = device.get_attribute(1, 'OnOff', 'OnOff')
    return on if type(on) is bool else None
