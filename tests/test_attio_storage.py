import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from buhhu.integrations.windows_token import store_verified_token, check_saved_token


class WindowsTokenTests(unittest.TestCase):
    def test_failed_check_never_saves_or_overwrites(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'token.win'
            path.write_bytes(b'previous-encrypted-value')
            with patch('buhhu.integrations.windows_token.check_attio', return_value={'ready': False}), \
                    patch('buhhu.integrations.windows_token._transform') as encrypt:
                self.assertFalse(store_verified_token('fixture-token', 'fixture-workspace', path=path)['ready'])
                encrypt.assert_not_called()
                self.assertEqual(path.read_bytes(), b'previous-encrypted-value')

    def test_verified_token_is_written_only_as_encrypted_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'token.win'
            with patch('buhhu.integrations.windows_token.check_attio', return_value={'ready': True, 'status': 'identity_verified'}), \
                    patch('buhhu.integrations.windows_token._transform', return_value=b'opaque-encrypted-data'):
                result = store_verified_token('fixture-token', 'fixture-workspace', path=path)
            self.assertEqual(result['credential_storage'], 'saved_windows_dpapi')
            self.assertEqual(path.read_bytes(), b'opaque-encrypted-data')
            self.assertEqual(len(list(Path(directory).iterdir())), 1)

    def test_unreadable_or_wrong_workspace_never_calls_provider(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'token.win'
            path.write_bytes(b'encrypted')
            with patch('buhhu.integrations.windows_token._transform', return_value=b'{"workspace":"other","token":"fixture-token"}'), \
                    patch('buhhu.integrations.windows_token.check_attio') as check:
                self.assertFalse(check_saved_token('fixture-workspace', path=path)['ready'])
                check.assert_not_called()

    def test_reuse_passes_token_in_memory_without_returning_it(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'token.win'
            path.write_bytes(b'encrypted')
            with patch('buhhu.integrations.windows_token._transform', return_value=b'{"workspace":"fixture-workspace","token":"fixture-token"}'), \
                    patch('buhhu.integrations.windows_token.check_attio', return_value={'ready': True}) as check:
                result = check_saved_token('fixture-workspace', path=path)
                self.assertEqual(check.call_args.args[0]['INDAVIO_ATTIO_TOKEN'], 'fixture-token')
                self.assertNotIn('fixture-token', json.dumps(result))


if __name__ == '__main__':
    unittest.main()
