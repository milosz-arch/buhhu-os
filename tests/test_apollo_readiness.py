import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from buhhu.integrations.apollo import check_apollo
from buhhu.integrations.apollo_setup import store_apollo_key, check_saved_apollo


class ApolloReadinessTests(unittest.TestCase):
    def request(self, payload, status=200, failure=None):
        with patch('buhhu.integrations.apollo.http.client.HTTPSConnection') as factory:
            connection = factory.return_value
            if failure:
                connection.request.side_effect = failure
            response = connection.getresponse.return_value
            response.status = status
            response.read.return_value = json.dumps(payload).encode()
            result = check_apollo('fixture-secret', 'owner@fixture.invalid')
            self.assertEqual(connection.request.call_args.args, ('GET', '/api/v1/users/api_profile'))
            self.assertEqual(connection.request.call_args.kwargs['headers']['x-api-key'], 'fixture-secret')
            connection.request.assert_called_once()
            connection.close.assert_called_once()
            self.assertNotIn('fixture-secret', json.dumps(result))
            return result

    def test_verified_expected_identity(self):
        result = self.request({'id': 'fixture-user', 'team_id': 'fixture-team', 'email': 'owner@fixture.invalid'})
        self.assertTrue(result['ready'])

    def test_wrong_account_or_missing_identity_fails_closed(self):
        for payload in ({}, [], {'email': 'other@fixture.invalid'}, {'email': 'owner@fixture.invalid'}):
            self.assertFalse(self.request(payload)['ready'])

    def test_invalid_key_does_not_open_network(self):
        with patch('buhhu.integrations.apollo.http.client.HTTPSConnection') as factory:
            for key in ('', 'fixture\x16secret', 'fixture secret'):
                self.assertFalse(check_apollo(key, 'owner@fixture.invalid')['ready'])
            factory.assert_not_called()

    def test_http_failures_and_redirect_do_not_retry(self):
        for status in (301, 401, 403, 429, 500):
            self.assertFalse(self.request({}, status=status)['ready'])

    def test_timeout_does_not_expose_key(self):
        self.assertEqual(self.request({}, failure=TimeoutError('fixture-secret'))['status'], 'connection_failed')

    def test_failed_identity_never_overwrites_saved_key(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'key.win'
            path.write_bytes(b'previous-encrypted')
            with patch('buhhu.integrations.apollo_setup.check_apollo', return_value={'ready': False}), \
                    patch('buhhu.integrations.apollo_setup._transform') as encrypt:
                self.assertFalse(store_apollo_key('fixture-secret', 'owner@fixture.invalid', path=path)['ready'])
                self.assertEqual(path.read_bytes(), b'previous-encrypted')
                encrypt.assert_not_called()

    def test_success_saves_only_encrypted_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'key.win'
            with patch('buhhu.integrations.apollo_setup.check_apollo', return_value={'ready': True, 'status': 'identity_verified'}), \
                    patch('buhhu.integrations.apollo_setup._transform', return_value=b'opaque-encrypted'):
                self.assertEqual(store_apollo_key('fixture-secret', 'owner@fixture.invalid', path=path)['credential_storage'], 'saved_windows_dpapi')
                self.assertEqual(path.read_bytes(), b'opaque-encrypted')

    def test_saved_wrong_provider_is_not_used(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'key.win'
            path.write_bytes(b'encrypted')
            with patch('buhhu.integrations.apollo_setup._transform', return_value=b'{"provider":"attio"}'), \
                    patch('buhhu.integrations.apollo_setup.check_apollo') as check:
                self.assertFalse(check_saved_apollo('owner@fixture.invalid', path=path)['ready'])
                check.assert_not_called()


if __name__ == '__main__':
    unittest.main()
