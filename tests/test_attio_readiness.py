"""Provider contract tests use only fakes; no credentials or network required."""

import json
import io
import unittest
from unittest.mock import patch

from buhhu.integrations.attio import check_attio, main


class AttioReadinessTests(unittest.TestCase):
    env = {"INDAVIO_ATTIO_TOKEN": "fixture-secret",
           "INDAVIO_ATTIO_WORKSPACE_SLUG": "fixture-workspace"}

    def check(self, data=None, status=200, failure=None):
        with patch("buhhu.integrations.attio.http.client.HTTPSConnection") as factory:
            connection = factory.return_value
            if failure:
                connection.request.side_effect = failure
            response = connection.getresponse.return_value
            response.status = status
            response.read.return_value = json.dumps(data).encode()
            result = check_attio(self.env)
            connection.close.assert_called_once()
            self.assertNotIn("fixture-secret", json.dumps(result))
            args, kwargs = connection.request.call_args
            self.assertEqual(args, ("GET", "/v2/self"))
            self.assertEqual(kwargs["headers"]["Authorization"], "Bearer fixture-secret")
            return result

    def test_missing_configuration_does_not_open_connection(self):
        with patch("buhhu.integrations.attio.http.client.HTTPSConnection") as factory:
            self.assertEqual(check_attio({})["status"], "not_configured")
            self.assertEqual(check_attio({"INDAVIO_ATTIO_TOKEN": "x"})["ready"], False)
            factory.assert_not_called()

    def test_control_character_from_paste_shortcut_is_rejected_locally(self):
        with patch("buhhu.integrations.attio.http.client.HTTPSConnection") as factory:
            env = self.env | {"INDAVIO_ATTIO_TOKEN": "fixture\x16secret"}
            self.assertEqual(check_attio(env)["status"], "invalid_configuration")
            factory.assert_not_called()

    def test_matching_identity_and_read_scope(self):
        for scope in ("object_configuration:read", "object_configuration:read-write"):
            self.assertTrue(self.check({"active": True, "workspace_id": "fixture-id",
                                       "workspace_slug": "fixture-workspace", "scope": scope})["ready"])

    def test_inactive_minimal_and_unknown_payloads_fail_closed(self):
        for data in ({"active": False}, {"active": True}, {}, [], {"active": "true"}):
            self.assertFalse(self.check(data)["ready"])

    def test_wrong_workspace_and_missing_scope_fail_closed(self):
        for slug, scope in (("other", "object_configuration:read"),
                            ("fixture-workspace", "record_permission:read")):
            self.assertFalse(self.check({"active": True, "workspace_id": "fixture-id",
                                         "workspace_slug": slug, "scope": scope})["ready"])

    def test_http_errors_and_redirect_are_not_followed(self):
        for status in (301, 401, 403, 429, 500):
            self.assertFalse(self.check(status=status)["ready"])

    def test_timeout_does_not_leak_credentials(self):
        self.assertEqual(self.check(failure=TimeoutError("fixture-secret"))["status"], "connection_failed")

    def test_malformed_or_oversized_response_fails_closed(self):
        for body in (b"not json fixture-secret", b"x" * 65537, b"\xff"):
            with patch("buhhu.integrations.attio.http.client.HTTPSConnection") as factory:
                response = factory.return_value.getresponse.return_value
                response.status = 200
                response.read.return_value = body
                self.assertEqual(check_attio(self.env)["status"], "invalid_response")

    def test_prompt_refuses_noninteractive_input(self):
        with patch("buhhu.integrations.attio.sys.stdin.isatty", return_value=False), \
                patch("buhhu.integrations.attio.getpass.getpass") as prompt, \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(main(["--prompt"]), 2)
            prompt.assert_not_called()
            self.assertIn("interactive_terminal_required", output.getvalue())

    def test_prompt_passes_hidden_input_without_printing_secret(self):
        with patch("buhhu.integrations.attio.sys.stdin.isatty", return_value=True), \
                patch("buhhu.integrations.attio.os.environ", {}), \
                patch("buhhu.integrations.attio.getpass.getpass", return_value="fixture-secret"), \
                patch("buhhu.integrations.attio.check_attio", return_value={"ready": True}) as check, \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(main(["--prompt", "--workspace", "fixture-workspace"]), 0)
            self.assertEqual(check.call_args.args[0]["INDAVIO_ATTIO_TOKEN"], "fixture-secret")
            self.assertEqual(check.call_args.args[0]["INDAVIO_ATTIO_WORKSPACE_SLUG"], "fixture-workspace")
            self.assertNotIn("fixture-secret", output.getvalue())


if __name__ == "__main__":
    unittest.main()
