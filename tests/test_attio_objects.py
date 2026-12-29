import json
import unittest
from unittest.mock import patch

from buhhu.integrations.attio import read_attio_objects


class AttioObjectTests(unittest.TestCase):
    env = {'INDAVIO_ATTIO_TOKEN': 'fixture-secret', 'INDAVIO_ATTIO_WORKSPACE_SLUG': 'fixture'}

    def records(self):
        return [{'id': {'object_id': f'00000000-0000-4000-8000-{index:012d}',
                        'workspace_id': '00000000-0000-4000-8000-000000000099'},
                 'api_slug': slug, 'singular_noun': singular, 'plural_noun': plural}
                for index, (slug, singular, plural) in enumerate(
                    [('companies', 'Company', 'Companies'), ('people', 'Person', 'People')], 1)]

    def run_request(self, data, status=200):
        with patch('buhhu.integrations.attio.check_attio', return_value={'ready': True}), \
                patch('buhhu.integrations.attio.http.client.HTTPSConnection') as factory:
            connection = factory.return_value
            response = connection.getresponse.return_value
            response.status = status
            response.read.return_value = json.dumps(data).encode()
            result = read_attio_objects(self.env)
            self.assertEqual(connection.request.call_args.args, ('GET', '/v2/objects'))
            connection.request.assert_called_once()
            connection.close.assert_called_once()
            self.assertNotIn('fixture-secret', json.dumps(result))
            return result

    def test_identity_failure_blocks_object_access(self):
        with patch('buhhu.integrations.attio.check_attio', return_value={'ready': False, 'status': 'workspace_unverified'}), \
                patch('buhhu.integrations.attio.http.client.HTTPSConnection') as factory:
            self.assertFalse(read_attio_objects(self.env)['ready'])
            factory.assert_not_called()

    def test_configuration_is_returned_without_extra_provider_fields(self):
        records = self.records()
        records[0]['unexpected_private_field'] = 'not-returned'
        result = self.run_request({'data': records})
        self.assertEqual(result['status'], 'object_metadata_verified')
        self.assertTrue(result['ready'])
        self.assertNotIn('not-returned', json.dumps(result))

    def test_missing_required_objects_fails_closed(self):
        self.assertEqual(self.run_request({'data': []})['status'], 'required_objects_missing')

    def test_malformed_and_duplicate_metadata_fail_closed(self):
        records = self.records()
        for data in ({}, {'data': {}}, {'data': [None]}, {'data': records + [records[0]]},
                     {'data': [{'id': {'object_id': 'invalid'}}]}):
            self.assertEqual(self.run_request(data)['status'], 'invalid_response')

    def test_provider_errors_do_not_retry(self):
        for status in (301, 401, 403, 429, 500):
            result = self.run_request({}, status=status)
            self.assertFalse(result['ready'])
            self.assertEqual(result['http_status'], status)


if __name__ == '__main__':
    unittest.main()
