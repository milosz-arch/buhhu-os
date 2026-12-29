import json
import unittest
from unittest.mock import patch

from buhhu.integrations.apollo import inspect_apollo_configuration, _read_configuration_endpoint


class ApolloConfigurationTests(unittest.TestCase):
    def responses(self, *, connected=True):
        return [
            {'ok': True, 'data': {'email_accounts': [{'email': 'owner@fixture.invalid', 'active': connected,
              'email_daily_threshold': 50, 'sendgrid_api_key_v3': 'fixture-private-provider-key'}]}},
            {'ok': True, 'data': {'emailer_schedules': [{'time_zone': 'Europe/Berlin'}]}},
            {'ok': True, 'data': {'credit_usage_stats': {'lead_credit': {'limit': 4000, 'consumed': 0, 'left_over': 4000}}}},
        ]

    def inspect(self, responses):
        with patch('buhhu.integrations.apollo.check_apollo', return_value={'ready': True}), \
                patch('buhhu.integrations.apollo._read_configuration_endpoint', side_effect=responses):
            result = inspect_apollo_configuration('fixture-secret', 'owner@fixture.invalid')
            self.assertNotIn('fixture-secret', json.dumps(result))
            self.assertNotIn('fixture-private-provider-key', json.dumps(result))
            self.assertFalse(result['send_authorized'])
            return result

    def test_reads_configuration_and_sanitizes_provider_fields(self):
        result = self.inspect(self.responses())
        self.assertTrue(result['ready'])
        self.assertEqual(result['email_daily_threshold'], 50)
        self.assertEqual(result['lead_credits']['left_over'], 4000)

    def test_inactive_sender_does_not_report_ready(self):
        self.assertFalse(self.inspect(self.responses(connected=False))['ready'])

    def test_revoked_mailbox_is_blocked_even_if_marked_active(self):
        responses = self.responses()
        responses[0]['data']['email_accounts'][0]['revoked_at'] = '2026-10-28T00:00:00Z'
        result = self.inspect(responses)
        self.assertTrue(result['mailbox_active'])
        self.assertTrue(result['mailbox_revoked'])
        self.assertFalse(result['ready'])

    def test_unknown_balance_fails_closed(self):
        responses = self.responses()
        responses[-1] = {'ok': True, 'data': {'credit_usage_stats': {'lead_credit': {'limit': 4000}}}}
        self.assertFalse(self.inspect(responses)['ready'])

    def test_scope_failure_stops_further_reads(self):
        result = self.inspect([{'ok': False, 'http_status': 403}])
        self.assertEqual(result['failed_section'], 'mailboxes')

    def test_identity_failure_blocks_configuration_reads(self):
        with patch('buhhu.integrations.apollo.check_apollo', return_value={'ready': False}), \
                patch('buhhu.integrations.apollo._read_configuration_endpoint') as read:
            self.assertFalse(inspect_apollo_configuration('fixture-secret', 'owner@fixture.invalid')['ready'])
            read.assert_not_called()

    def test_write_endpoints_are_rejected_locally(self):
        with patch('buhhu.integrations.apollo.http.client.HTTPSConnection') as factory:
            with self.assertRaises(ValueError):
                _read_configuration_endpoint('fixture-secret', 'POST', '/api/v1/emailer_messages')
            factory.assert_not_called()


if __name__ == '__main__':
    unittest.main()
