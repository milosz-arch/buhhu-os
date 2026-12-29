"""The public edition must not silently use any owner's provider identity."""
import os
import unittest
from unittest.mock import patch

from buhhu.integrations.apollo import check_apollo, expected_apollo_email
from buhhu.integrations.apollo_setup import store_apollo_key, check_saved_apollo
from buhhu.integrations.windows_token import (
    check_saved_token, store_verified_token, expected_attio_workspace,
)
from buhhu.integrations.attio import main as attio_main


class PublicAccountConfigurationTests(unittest.TestCase):
    def test_no_default_apollo_account_means_no_network(self):
        with patch.dict(os.environ, {}, clear=True), \
                patch('buhhu.integrations.apollo.http.client.HTTPSConnection') as network:
            self.assertEqual(check_apollo('fixture-key')['status'], 'not_configured')
            network.assert_not_called()

    def test_no_apollo_identity_means_no_credential_storage_or_read(self):
        with patch.dict(os.environ, {}, clear=True), \
                patch('buhhu.integrations.apollo_setup.check_apollo') as provider, \
                patch('buhhu.integrations.apollo_setup._transform') as transform:
            self.assertEqual(store_apollo_key('fixture-key')['status'], 'not_configured')
            self.assertEqual(check_saved_apollo()['status'], 'not_configured')
            provider.assert_not_called()
            transform.assert_not_called()

    def test_apollo_explicit_identity_supersedes_environment(self):
        with patch.dict(os.environ, {'BUHHU_APOLLO_EXPECTED_EMAIL': 'owner@fixture.invalid'}, clear=True):
            self.assertEqual(expected_apollo_email(), 'owner@fixture.invalid')
            self.assertEqual(expected_apollo_email('other@fixture.invalid'), 'other@fixture.invalid')
            self.assertEqual(expected_apollo_email(''), '')

    def test_no_attio_workspace_means_no_credential_storage_or_read(self):
        with patch.dict(os.environ, {}, clear=True), \
                patch('buhhu.integrations.windows_token.check_attio') as provider, \
                patch('buhhu.integrations.windows_token._transform') as transform:
            self.assertEqual(store_verified_token('fixture-key')['status'], 'not_configured')
            self.assertEqual(check_saved_token()['status'], 'not_configured')
            provider.assert_not_called()
            transform.assert_not_called()

    def test_attio_explicit_workspace_supersedes_environment(self):
        with patch.dict(os.environ, {'INDAVIO_ATTIO_WORKSPACE_SLUG': 'fixture'}, clear=True):
            self.assertEqual(expected_attio_workspace(), 'fixture')
            self.assertEqual(expected_attio_workspace('second'), 'second')
            self.assertEqual(expected_attio_workspace(''), '')

    def test_attio_prompt_does_not_request_token_without_workspace(self):
        import io
        with patch.dict(os.environ, {}, clear=True), \
                patch('buhhu.integrations.attio.sys.stdin.isatty', return_value=True), \
                patch('buhhu.integrations.attio.getpass.getpass') as prompt, \
                patch('sys.stdout', new_callable=io.StringIO) as output:
            self.assertEqual(attio_main(['--prompt']), 2)
            self.assertIn('not_configured', output.getvalue())
            prompt.assert_not_called()


if __name__ == '__main__':
    unittest.main()
