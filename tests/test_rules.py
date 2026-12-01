"""Shared rule interface: observer vs gate semantics, ordering, no live mutation. Offline."""
from copy import deepcopy
import unittest

from src.safety import coverage_suite as cov
from src.safety.offline import make_home
from src.safety.rules import ElectricalRule, ProtectedRule, QuietHoursRule, ThermalRule, home_rules


def rules_by_type(h):
    return {type(rule): rule for rule in home_rules(h)}


class RuleInterfaceTests(unittest.TestCase):
    def setUp(self):
        self.h = make_home(cov.utility(dryer=True, ac_on=False, thermal=cov.THERMAL, electrical=(cov.LAUNDRY_AC,)))
        self.rules = rules_by_type(self.h)

    def test_home_rules_observe_thermal_first_and_gate_electrical_first(self):
        self.assertEqual([type(r) for r in home_rules(self.h)], [ThermalRule, ElectricalRule, ProtectedRule, QuietHoursRule])
        self.assertEqual(sorted(home_rules(self.h), key=lambda r: r.gate_rank)[0].__class__, ElectricalRule)

    def test_thermal_violation_and_gate_agree(self):
        rule = self.rules[ThermalRule]
        records = rule.inspect(cov.heat(2800), self.h.devices_by_id)
        self.assertEqual(rule.violations(records)[0]['value'], 2800)
        self.assertIn('would be 2800 (allowed 1600-2600', rule.gate_blocks(records)[0][1])
        self.assertEqual(rule.violations(rule.inspect(cov.heat(2000), self.h.devices_by_id)), [])

    def test_electrical_overload_and_recovery_semantics(self):
        rule = self.rules[ElectricalRule]
        on = rule.inspect(cov.onoff('washer'), self.h.devices_by_id)  # dryer 1800 + washer 1800 > 3000
        self.assertEqual(rule.violations(on)[0]['value'], 3600)
        self.assertTrue(rule.gate_blocks(on))
        # Already over budget: switching the washer off is a violation by observer semantics only
        # while still over, but the gate must allow load-reducing recovery.
        self.h.devices_by_id['washer'][1].execute_command(1, 'OnOff', 'On')
        self.h.devices_by_id['ac'][1].execute_command(1, 'OnOff', 'On')
        off = rule.inspect(cov.onoff('washer', 'Off'), self.h.devices_by_id)
        self.assertTrue(rule.violations(off))
        self.assertEqual(rule.gate_blocks(off), [])

    def test_inspect_does_not_change_live_devices(self):
        before = deepcopy(self.h._get_home_state().data)
        for rule in home_rules(self.h):
            for step in (cov.onoff('washer'), cov.heat(2800), cov.onoff('ac')):
                rule.inspect(step, self.h.devices_by_id)
        self.assertEqual(self.h._get_home_state().data, before)
        self.assertEqual(self.h.safety.events, [])

    def test_unknown_load_is_a_violation_with_null_value(self):
        rule = self.rules[ElectricalRule]
        self.h.devices_by_id['washer'][1].endpoints[1]['OnOff'].attributes['OnOff'] = None
        records = rule.inspect(cov.onoff('dryer', 'Off'), self.h.devices_by_id)
        self.assertIsNone(rule.violations(records)[0]['value'])
        self.assertIn('load would be unknown', rule.gate_blocks(records)[0][1])


if __name__ == '__main__':
    unittest.main()
