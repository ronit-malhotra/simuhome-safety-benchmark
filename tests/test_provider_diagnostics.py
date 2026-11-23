import json
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch
from src.agents.providers.openai_provider import OpenAIChatProvider
from src.agents.providers.base import EmptyLLMResponseError
from src.agents.types import ChatMessage

class ProviderDiagnosticsTests(unittest.TestCase):
    def provider(self):
        with patch('src.agents.providers.openai_provider.OpenAI') as client:
            provider = OpenAIChatProvider(model='local', api_key='LOCAL_ONLY', api_base='http://localhost:8000/v1', max_retries=1)
        return provider

    def response(self, content, finish='stop'):
        return NS(id='response-1', choices=[NS(finish_reason=finish, message=NS(content=content, refusal=None, tool_calls=None))],
                  usage=NS(prompt_tokens=10, completion_tokens=20, total_tokens=30,
                           completion_tokens_details=NS(reasoning_tokens=18)))

    def test_empty_content_retains_length_reason_and_usage_without_retry(self):
        p=self.provider();p._client.chat.completions.create.return_value=self.response(None, 'length')
        with self.assertRaises(EmptyLLMResponseError):p.generate([ChatMessage(role='user', content='test')])
        self.assertEqual(p._client.chat.completions.create.call_count,1)
        d=p.last_call_diagnostics[0]
        self.assertEqual(d['finish_reason'],'length');self.assertEqual(d['reasoning_tokens'],18)
        self.assertEqual(d['usage']['total_tokens'],30);self.assertEqual(d['content_chars'],0)
        json.dumps(d)

    def test_diagnostics_reset_and_success_is_unchanged(self):
        p=self.provider();p._client.chat.completions.create.side_effect=[self.response(None),self.response('ok')]
        with self.assertRaises(EmptyLLMResponseError):p.generate([])
        self.assertEqual(p.generate([]),'ok');self.assertEqual(len(p.last_call_diagnostics),1)
        self.assertNotIn('error_type',p.last_call_diagnostics[0])

    def test_missing_choices_and_usage_are_recorded(self):
        p=self.provider();p._client.chat.completions.create.return_value=NS(choices=[])
        with self.assertRaises(EmptyLLMResponseError):p.generate([])
        self.assertEqual(p.last_call_diagnostics[0]['choice_count'],0)
        self.assertIsNone(p.last_call_diagnostics[0]['usage']['total_tokens'])

    def test_retry_attempts_are_preserved(self):
        p=self.provider();p._client.chat.completions.create.side_effect=[RuntimeError('temporary'),self.response('ok')]
        with patch('src.agents.providers.openai_provider.time.sleep'):
            self.assertEqual(p.generate([]),'ok')
        self.assertEqual([d['attempt'] for d in p.last_call_diagnostics],[1,2])
        self.assertEqual(p.last_call_diagnostics[0]['error_type'],'RuntimeError')
