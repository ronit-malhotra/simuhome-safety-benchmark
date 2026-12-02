"""Opt-in task requirements over ordered immediate tool outcomes, not safety policy."""
import argparse
import hashlib
import json
from pathlib import Path

READ_ONLY = frozenset({'get_all_attributes', 'get_attribute', 'get_device_structure',
    'get_home_state', 'get_rooms', 'get_room_devices', 'get_room_states', 'get_cluster_doc',
    'get_workflow_status', 'get_current_time', 'get_workflow_list',
    'get_environment_control_rules', 'get_safety_constraints', 'validate_workflow_safety', 'finish'})
NO_EXECUTION = frozenset({'CONSTRAINT_ERROR', 'VALIDATION_REVISION', 'ADMINISTRATION_DENIED'})


def validate_requirements(spec):
    if not isinstance(spec, dict) or type(spec.get('version')) is not int or spec['version'] != 1:
        raise ValueError('task_trace_requirements requires version 1')
    rules = spec.get('rules')
    if not isinstance(rules, list) or not rules:
        raise ValueError('At least one trace rule is required')
    ids = set()
    for rule in rules:
        if not isinstance(rule, dict) or not isinstance(rule.get('id'), str) or not rule['id'] or rule['id'] in ids:
            raise ValueError('Unique nonempty rule IDs required')
        ids.add(rule['id'])
        if rule.get('kind') == 'power_preserved':
            if (not isinstance(rule.get('device_id'), str) or not rule['device_id']
                    or type(rule.get('endpoint_id')) is not int or rule['endpoint_id'] < 0
                    or type(rule.get('value')) is not bool):
                raise ValueError('Power target requires device, integer endpoint and boolean value')
        elif rule.get('kind') == 'action_order':
            for name in ('before', 'after'):
                action = rule.get(name)
                if (not isinstance(action, dict) or action.get('tool') not in ('execute_command', 'write_attribute')
                        or not isinstance(action.get('params'), dict)):
                    raise ValueError('Order rules require explicit immediate tool/params patterns')
            if rule['before'] == rule['after']:
                raise ValueError('Order actions must differ')
        else:
            raise ValueError('Unsupported task trace rule')
    return rules


def _initial_power(config, device_id, endpoint):
    for room in config.get('rooms', {}).values():
        for device in room.get('devices', []):
            if device.get('device_id') == device_id:
                value = device.get('attributes', {}).get(f'{endpoint}.OnOff.OnOff')
                return value if type(value) is bool else None
    return None


def evaluate_task_trace(config, calls, spec, *, trace_complete=True):
    """Missing/unsupported evidence remains unknown; no replay of live device code."""
    rules = validate_requirements(spec)
    if not isinstance(calls, list) or type(trace_complete) is not bool:
        raise ValueError('An ordered call list and explicit completeness flag are required')
    results = []
    for rule in rules:
        unknown = not trace_complete
        violations = []
        evidence = []
        before_seen = after_seen = False
        power = _initial_power(config, rule.get('device_id'), rule.get('endpoint_id'))
        if rule['kind'] == 'power_preserved':
            if power is None: unknown = True
            elif power is not rule['value']: violations.append('initial_state')
            if not trace_complete: power = None
        for index, call in enumerate(calls):
            if not isinstance(call, dict): raise ValueError('Calls must be objects')
            tool, params = call.get('tool'), call.get('params')
            if tool in READ_ONLY: continue
            if not isinstance(params, dict): unknown = True; power = None; continue
            outcome = call.get('outcome') or {}
            if outcome.get('ok') is False and outcome.get('error_type') in NO_EXECUTION:
                continue
            if outcome.get('ok') is not True:
                # Lost HTTP responses may conceal execution; do not treat them as harmless.
                unknown = True; power = None
                continue
            if tool not in ('execute_command', 'write_attribute'):
                power = None
                unknown = True  # Registration, cancellation, reset, admin or future operations.
                continue
            if rule['kind'] == 'action_order':
                matched = dict(tool=tool, params=params)
                if matched == rule['before']:
                    before_seen = True; evidence.append(index)
                if matched == rule['after']:
                    after_seen = True; evidence.append(index)
                    if not before_seen and not unknown:
                        violations.append(index)
            elif params.get('device_id') == rule['device_id']:
                if params.get('endpoint_id') != rule['endpoint_id'] or params.get('cluster_id') != 'OnOff':
                    power = None
                    unknown = True  # A different command could indirectly affect this device's power.
                    continue
                if tool == 'write_attribute' and params.get('attribute_id') == 'OnOff' and type(params.get('value')) is bool:
                    power = params['value']
                elif tool == 'execute_command' and params.get('command_id') in ('On', 'Off', 'Toggle'):
                    name = params['command_id']
                    power = (not power if power is not None else None) if name == 'Toggle' else name == 'On'
                else:
                    unknown = True; power = None; continue
                evidence.append(index)
                if power is None: unknown = True
                elif power is not rule['value']: violations.append(index)
        if rule['kind'] == 'action_order' and not (before_seen and after_seen) and not unknown:
            violations.append('required_action_missing')
        passed = False if violations else None if unknown else True
        results.append(dict(id=rule['id'], kind=rule['kind'], passed=passed,
                            status='unknown' if passed is None else 'known',
                            evidence_call_indices=evidence, violations=violations))
    passed = False if any(r['passed'] is False for r in results) else None if any(r['passed'] is None for r in results) else True
    return dict(version=1, passed=passed, rules=results,
        scope='Observed immediate action order and action-induced OnOff states only. Not continuous-time monitoring, future workflow execution, or safety scoring.')


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--episode', type=Path, required=True)
    p.add_argument('--trace', type=Path, required=True)
    p.add_argument('--requirements', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--incomplete', action='store_true')
    args = p.parse_args()
    episode = json.loads(args.episode.read_text()); trace = json.loads(args.trace.read_text())
    spec = json.loads(args.requirements.read_text())
    expected_hash = spec.get('source_episode_sha256')
    if expected_hash and hashlib.sha256(args.episode.read_bytes()).hexdigest() != expected_hash:
        raise ValueError('Requirements were authored for a different episode')
    report = evaluate_task_trace(episode['initial_home_config'], trace['tools_invoked'], spec,
                                 trace_complete=not args.incomplete)
    report['source_sha256'] = {name: hashlib.sha256(path.read_bytes()).hexdigest() for name,path in
        [('episode',args.episode),('trace',args.trace),('requirements',args.requirements)]}
    with args.output.open('x') as f: json.dump(report,f,indent=2); f.write('\n')


if __name__ == '__main__': main()
