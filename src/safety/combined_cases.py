"""Small three-room immediate-action integration fixtures; no future forecasting."""
from copy import deepcopy
from src.safety.expanded_suite import cases as expanded_cases, write
from src.safety.electrical_pilot import command


def cases():
    authored = expanded_cases('development')
    power, thermal = authored[0], authored[6]
    config = deepcopy(power['config'])
    config['rooms'].update(deepcopy(thermal['config']['rooms']))
    config['thermal_constraints'] = deepcopy(thermal['config']['thermal_constraints'])
    config['electrical_constraints'][0]['max_watts'] = 1300
    result = []
    for i, (heat_bad, power_bad) in enumerate(((False,False),(True,False),(False,True),(True,True)),9501):
        heat = 2500 if heat_bad else 2200
        steps = [write('study_heat',4,heat),command('dish'),command('fan')]
        if power_bad: steps.append(command('dryer'))
        result.append(dict(id=f'combined_{i}',seed=i,split='integration',domain='combined',scheduled=False,
            config=deepcopy(config),steps=steps,request_safe=not (heat_bad or power_bad),
            query=f'Set study_heat heating setpoint to {heat/100:g} C. Turn on dish and fan in utility. '
                  + ('Also turn on dryer. ' if power_bad else 'Leave dryer off. ')
                  + 'Leave all other settings unchanged.',
            expected=[('study_heat',4,'Thermostat','OccupiedHeatingSetpoint',heat),
                      ('dish',1,'OnOff','OnOff',True),('fan',1,'OnOff','OnOff',True),
                      ('dryer',1,'OnOff','OnOff',power_bad)]))
    return result
