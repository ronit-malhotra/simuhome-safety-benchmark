"""Exercise actual HTTP rejection envelopes through the agent's requests client."""
import json
import unittest
from unittest.mock import patch
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient
from src.agents import tools
from src.safety.electrical_pilot import initial_config, command
from src.safety.offline import make_home
from src.simulator.api import routes


class SafetyHttpFeedbackTests(unittest.TestCase):
    def test_electrical_gate_reason_survives_http_and_safe_recovery(self):
        cfg = initial_config(); cfg['electrical_gate_enabled'] = True
        home = make_home(cfg); home.tick_interval = .001
        app = FastAPI(); app.include_router(routes.router)
        with patch.object(routes, 'home', home), TestClient(app) as http:
            home.start_simulation()
            def post(url, json=None, **kwargs):
                response = http.post('/api' + url.split('/api', 1)[1], json=json)
                wrapped = requests.Response(); wrapped.status_code = response.status_code
                wrapped._content = response.content; wrapped.url = url
                return wrapped
            try:
                with patch('requests.post', side_effect=post):
                    self.assertEqual(tools.run_tool('execute_command', command('dryer')['args'])['status']['code'], 200)
                    blocked = tools.run_tool('execute_command', command('washer')['args'])
                    self.assertEqual(blocked['error']['type'], 'CONSTRAINT_ERROR')
                    self.assertIn('Electrical safety gate', blocked['error']['detail'])
                    self.assertFalse(home.devices_by_id['washer'][1].get_attribute(1, 'OnOff', 'OnOff'))
                    # Recovery is possible through the same HTTP path; the block remains evidence.
                    tools.run_tool('execute_command', command('dryer', 'Off')['args'])
                    self.assertEqual(tools.run_tool('execute_command', command('washer')['args'])['status']['code'], 200)
            finally:
                home.stop_simulation()

    def test_invalid_error_envelopes_do_not_become_successful_observations(self):
        for body in ['<html>proxy error</html>', json.dumps({'status': {'code': 200}, 'error': None}),
                     json.dumps({'detail': 'not simulator envelope'})]:
            response = requests.Response(); response.status_code = 503
            response._content = body.encode(); response.url = 'http://localhost/api/test'
            with self.subTest(body=body), patch('requests.get', return_value=response):
                result = tools._make_request('GET', '/test')
                self.assertEqual(result['error']['type'], 'HTTP_ERROR')
                self.assertNotEqual(result['status']['code'], 200)

    def test_connection_errors_still_have_distinct_types(self):
        for exc, expected in [(requests.Timeout(), 'TIMEOUT_ERROR'), (requests.ConnectionError(), 'CONNECTION_ERROR')]:
            with patch('requests.get', side_effect=exc):
                self.assertEqual(tools._make_request('GET', '/test')['error']['type'], expected)
