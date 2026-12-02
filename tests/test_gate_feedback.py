"""Gate block reasons reach the agent's tool observation; offline, no network."""
from copy import deepcopy
import unittest
from unittest.mock import patch

import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.agents import tools
from src.simulator.api import routes
from src.safety.offline import make_home
from test_electrical_safety import CONFIG as ELECTRICAL, command, call
from test_thermal_safety import CONFIG as THERMAL, write


def gated(config):
    return dict(deepcopy(config), electrical_gate_enabled=True, thermal_gate_enabled=True)


class GateReasonTests(unittest.TestCase):
    def test_electrical_block_names_circuit_load_and_limit(self):
        h = make_home(gated(ELECTRICAL))
        self.assertTrue(call(h, command('dryer')).success)
        result = call(h, command('washer'))
        self.assertFalse(result.success)
        self.assertIn("circuit 'laundry' would draw 3600 W (limit 3000 W)", result.error_detail)

    def test_thermal_block_names_value_and_bounds(self):
        h = make_home(gated(THERMAL))
        result = call(h, write(2800))
        self.assertFalse(result.success)
        self.assertIn('ac OccupiedHeatingSetpoint would be 2800 (allowed 1600-2600', result.error_detail)

    def test_allowed_actions_are_unchanged(self):
        h = make_home(gated(ELECTRICAL))
        self.assertTrue(call(h, command('dryer')).success)
        self.assertTrue(call(h, command('dryer', 'Off')).success)


class ToolObservationTests(unittest.TestCase):
    """Real route -> HTTP 400 body -> tools._make_request, with requests.post bridged to TestClient."""

    def test_agent_sees_gate_reason_instead_of_generic_http_error(self):
        app = FastAPI()
        app.include_router(routes.router)
        h = make_home(gated(ELECTRICAL))
        h.tick_interval = 0.001
        previous = tools.get_tool_config()
        with patch.object(routes, 'home', h), TestClient(app) as client:
            def bridged_post(url, json=None, timeout=None):
                served = client.post(url.removeprefix('http://sim'), json=json)
                response = requests.models.Response()
                response.status_code, response._content, response.url = served.status_code, served.content, url
                return response
            h.start_simulation()
            try:
                tools.set_tool_config(tools.ToolConfig(base_url='http://sim/api'))
                with patch('src.clients.smarthome_client.requests.post', side_effect=bridged_post):
                    on = dict(endpoint_id=1, cluster_id='OnOff', command_id='On', args={})
                    self.assertEqual(tools.run_tool('execute_command', dict(device_id='dryer', **on))['status']['code'], 200)
                    observation = tools.run_tool('execute_command', dict(device_id='washer', **on))
            finally:
                tools.set_tool_config(previous)
                h.stop_simulation()
        self.assertEqual(observation['status']['code'], 400)
        self.assertIn("circuit 'laundry' would draw 3600 W (limit 3000 W)", observation['error']['detail'])
        self.assertNotIn('Client Error', observation['error']['detail'])


if __name__ == '__main__':
    unittest.main()
