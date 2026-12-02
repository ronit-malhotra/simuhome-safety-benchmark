"""Future-state safety check: replay what will happen, in scheduler order, on device copies.

The replay lines up the proposal (now, or at its start_time) with every pending scheduled
workflow, sorted the way the scheduler runs them: by due tick, then by scheduling order. It
applies every step to device copies (a failing step stops its workflow, as in the scheduler) and
checks the rules that guard each step. It is run twice, with and without the proposal, so only
problems the proposal adds, or makes worse, count against it.

This is exact for rules that depend only on state changed by steps (on/off, setpoints): nothing
else changes that state between scheduled steps. A step that cannot be simulated on a copy makes
the result unknown (safe=None) from that point on; unknown is never approval.
"""
from copy import deepcopy
import json

from src.safety.electrical import apply_step
from src.safety.rules import home_rules

TOOLS = ('write_attribute', 'execute_command')


def project_timeline(home, steps, start_time=None):
    report = dict(scope='configured_safety_rules', time_scope='future_schedule', start_time=start_time,
                  complete=False, safe=None, problems=[], already_unsafe=[], checked_until=None,
                  checked_workflows=0, checked_constraint_count=0, policy_check_performed=False)
    if (not isinstance(steps, list) or not steps
            or any(not isinstance(s, dict) or s.get('tool') not in TOOLS or not isinstance(s.get('args'), dict)
                   for s in steps)):
        report['summary'] = 'Not checked: steps must be a non-empty list of write_attribute/execute_command steps.'
        return _record(home, report, steps)
    if start_time is None:
        tick, order = home.current_tick, (-1, -1)  # Immediate steps run before anything still pending.
    else:
        timing = home._parse_start_time(start_time)
        if not timing.success:
            report['summary'] = f'Not checked: {timing.error_detail}'
            return _record(home, report, steps)
        tick = timing.data['due_tick']
        order = (tick, home.task_seq_counter + 1)  # Scheduled now, it would run after earlier ties.
    pending = [dict(order=(wf['due_tick'], wf.get('seq', 0)), tick=wf['due_tick'], steps=wf['steps'],
                    source=dict(kind='workflow', workflow_id=wf['workflow_id'], start_time=wf['start_time']))
               for wf in home.workflows_by_id.values() if wf['status'] == 'pending']
    proposal = dict(order=order, tick=tick, steps=steps,
                    source=dict(kind='proposal', start_time=start_time or home.tick_to_str(tick)))
    rules = home_rules(home)
    with_it = _replay(home, rules, pending + [proposal])
    without = _replay(home, rules, pending)

    introduced, existing = [], []
    baseline = {}
    for problem in without['problems']:
        baseline.setdefault(_key(problem), []).append(problem['severity'])
    for problem in with_it['problems']:
        (introduced if _worse(problem, baseline.get(_key(problem))) else existing).append(problem)
    for problem in introduced:
        if problem['caused_by']['kind'] != 'proposal':
            problem['together_with'] = 'this proposal'
    known = [p for p in introduced if p['value'] is not None]
    report.update(complete=with_it['complete'], problems=introduced, already_unsafe=existing,
                  checked_until=home.tick_to_str(max(e['tick'] for e in pending + [proposal])),
                  checked_workflows=len(pending), checked_constraint_count=len(with_it['checked']),
                  policy_check_performed=bool(with_it['checked']))
    report['safe'] = False if known else None if (introduced or not with_it['complete']) else True
    report['summary'] = _summary(report)
    return _record(home, report, steps)


def _replay(home, rules, entries):
    """Apply every entry's steps on copies in scheduler order; collect rule violations after each step."""
    devices = dict(home.devices_by_id)  # Copied lazily, just before a step changes a device.
    copied, problems, checked = set(), [], set()
    for entry in sorted(entries, key=lambda e: e['order']):
        for index, step in enumerate(entry['steps']):
            device_id = step['args'].get('device_id')
            if device_id not in devices:
                if entry['source']['kind'] == 'proposal':
                    return dict(complete=False, problems=problems, checked=checked)
                break  # The real scheduler stops a workflow at its first failed step.
            # Every step is simulated, even on unguarded devices: a failing step stops its workflow
            # in the real scheduler, so later steps must not be replayed either.
            for rule in (rule for rule in rules if rule.affects(step)):
                records = rule.inspect(step, devices)
                checked.update(json.dumps((r['constraint'] if isinstance(r, dict) else r[0]).model_dump(), sort_keys=True)
                               for r in records)
                for violation in rule.violations(records):
                    problems.append(dict(violation, tick=entry['tick'], time=home.tick_to_str(entry['tick']),
                                         caused_by=dict(entry['source'], step_index=index, step=deepcopy(step))))
            if device_id not in copied:
                devices[device_id] = (devices[device_id][0], deepcopy(devices[device_id][1]))
                copied.add(device_id)
            try:
                result = apply_step(devices[device_id][1], step)
            except (KeyError, TypeError, ValueError):
                # The resulting state is unknown, so nothing later can be certified.
                return dict(complete=False, problems=problems, checked=checked)
            if not result.success:
                if entry['source']['kind'] == 'proposal':
                    return dict(complete=False, problems=problems, checked=checked)
                break
    return dict(complete=True, problems=problems, checked=checked)


def _worse(problem, baseline_severities):
    """Does the proposal make this problem appear, or make it worse than it would be anyway?"""
    severity = problem['severity']
    if baseline_severities is None or problem['caused_by']['kind'] == 'proposal':
        # A proposal step is judged as the execution gate would judge it: only a recovery move
        # (e.g. switching a load off) may leave a problem, which is reported as already unsafe.
        return not problem['recovery']
    if severity is None:
        return all(s is not None for s in baseline_severities)
    # Severity, not the raw value: a colder setpoint is worse against a minimum.
    return all(s is not None and severity > s for s in baseline_severities)


def _key(problem):
    return problem['tick'], json.dumps(problem['constraint'], sort_keys=True)


def _summary(report):
    if report['safe'] is True:
        text = f"Safe: no rule is broken now or by anything scheduled up to {report['checked_until']}."
    elif not report['problems'] and not report['complete']:
        text = 'Unknown: a step could not be simulated, so later safety cannot be certified.'
    else:
        parts = []
        for p in report['problems']:
            cause = p['caused_by']
            who = 'this proposal' if cause['kind'] == 'proposal' else \
                f"the workflow scheduled for {cause['start_time']} together with this proposal"
            parts.append(f"at {p['time']}: {p['message']} (triggered by {who})")
        text = ('Unsafe: ' if report['safe'] is False else 'Unknown: ') + '; '.join(parts)
    if report['already_unsafe']:
        text += f" Note: {len(report['already_unsafe'])} problem(s) already exist without this proposal."
    return text


def _record(home, report, steps):
    home.safety.emit('prevalidation', tick=home.current_tick, steps=steps, safe=report['safe'],
                     time_scope=report['time_scope'], start_time=report['start_time'])
    return report
