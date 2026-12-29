"""Tests for read-only Apollo finish readback adapter."""

import unittest
from typing import Any

from buhhu.integrations.apollo_finish_readback import ApolloFinishReadback
from buhhu.integrations.apollo_sequence_stop import ApolloStopError
from buhhu.integrations.apollo_stop_observation import (
    STATUS_FINISHED_OBSERVED,
    STATUS_NOT_FINISHED_OBSERVED,
    STATUS_UNKNOWN,
    STATUS_AMBIGUOUS,
    OBSERVED_STATE_FINISHED,
    OBSERVED_STATE_ACTIVE,
    OBSERVED_STATE_PAUSED,
    REASON_FINISHED_OBSERVED,
    REASON_NOT_FINISHED_ACTIVE,
    REASON_NOT_FINISHED_PAUSED,
    REASON_NO_STATUS_RECORDS,
)

ACCOUNT_EMAIL = "founder@indavio.example.invalid"
TEAM_ID = "507f1f77bcf86cd799439001"
USER_ID = "507f1f77bcf86cd799439002"

CONTACT_ID = "507f1f77bcf86cd799439011"
CONTACT_EMAIL = "alex.hunter@kestrel.example.invalid"
SEQUENCE_ID = "607f1f77bcf86cd799439022"


def _fake_profile(*, email=ACCOUNT_EMAIL, team_id=TEAM_ID, user_id=USER_ID):
    return {"id": user_id, "email": email, "team_id": team_id}


def _fake_contact_response(*, contact_id=CONTACT_ID, email=CONTACT_EMAIL, statuses=None, campaign_ids=None):
    contact = {"id": contact_id, "email": email}
    if statuses is not None:
        contact["contact_campaign_statuses"] = statuses
    if campaign_ids is not None:
        contact["emailer_campaign_ids"] = campaign_ids
    return {"contact": contact}


class FakeHttp:
    def __init__(self, routes=None):
        self.routes = routes or {}
        self.calls = []

    def __call__(self, method: str, path: str):
        self.calls.append((method, path))
        if path in self.routes:
            resp = self.routes[path]
            if isinstance(resp, Exception):
                raise resp
            return resp
        raise ApolloStopError("not_found")


class TestApolloFinishReadback(unittest.TestCase):

    def test_constructor_validation(self):
        # Non-callable request_json
        with self.assertRaises(ApolloStopError) as ctx:
            ApolloFinishReadback(None, expected_account_email=ACCOUNT_EMAIL, expected_team_id=TEAM_ID)
        self.assertEqual(ctx.exception.code, "invalid_configuration")

        # Non-bool allow_reads
        with self.assertRaises(ApolloStopError) as ctx:
            ApolloFinishReadback(lambda m, p: {}, expected_account_email=ACCOUNT_EMAIL, expected_team_id=TEAM_ID, allow_reads="yes")
        self.assertEqual(ctx.exception.code, "invalid_configuration")

        # Invalid expected_account_email
        with self.assertRaises(ApolloStopError) as ctx:
            ApolloFinishReadback(lambda m, p: {}, expected_account_email="invalid-email", expected_team_id=TEAM_ID)
        self.assertEqual(ctx.exception.code, "invalid_email")

        # Invalid expected_team_id (not 24 lowercase hex)
        with self.assertRaises(ApolloStopError) as ctx:
            ApolloFinishReadback(lambda m, p: {}, expected_account_email=ACCOUNT_EMAIL, expected_team_id="short-id")
        self.assertEqual(ctx.exception.code, "invalid_provider_id")

        with self.assertRaises(ApolloStopError) as ctx:
            ApolloFinishReadback(lambda m, p: {}, expected_account_email=ACCOUNT_EMAIL, expected_team_id=TEAM_ID.upper())
        self.assertEqual(ctx.exception.code, "invalid_provider_id")

    def test_disabled_no_io(self):
        fake = FakeHttp()
        adapter = ApolloFinishReadback(
            fake,
            expected_account_email=ACCOUNT_EMAIL,
            expected_team_id=TEAM_ID,
            allow_reads=False,
        )
        with self.assertRaises(ApolloStopError) as ctx:
            adapter.observe(
                contact_id=CONTACT_ID,
                contact_email=CONTACT_EMAIL,
                sequence_id=SEQUENCE_ID,
            )
        self.assertEqual(ctx.exception.code, "reads_disabled")
        self.assertEqual(len(fake.calls), 0)

    def test_all_invalid_arguments_validated_before_io(self):
        fake = FakeHttp()
        adapter = ApolloFinishReadback(
            fake,
            expected_account_email=ACCOUNT_EMAIL,
            expected_team_id=TEAM_ID,
            allow_reads=True,
        )

        invalid_calls = [
            # Bad contact_id
            {"contact_id": "bad-id", "contact_email": CONTACT_EMAIL, "sequence_id": SEQUENCE_ID, "code": "invalid_provider_id"},
            {"contact_id": CONTACT_ID.upper(), "contact_email": CONTACT_EMAIL, "sequence_id": SEQUENCE_ID, "code": "invalid_provider_id"},
            {"contact_id": True, "contact_email": CONTACT_EMAIL, "sequence_id": SEQUENCE_ID, "code": "invalid_provider_id"},
            # Bad contact_email
            {"contact_id": CONTACT_ID, "contact_email": "bad-email", "sequence_id": SEQUENCE_ID, "code": "invalid_email"},
            {"contact_id": CONTACT_ID, "contact_email": "", "sequence_id": SEQUENCE_ID, "code": "invalid_email"},
            # Bad sequence_id
            {"contact_id": CONTACT_ID, "contact_email": CONTACT_EMAIL, "sequence_id": "not-hex-24", "code": "invalid_provider_id"},
            {"contact_id": CONTACT_ID, "contact_email": CONTACT_EMAIL, "sequence_id": 12345, "code": "invalid_provider_id"},
        ]

        for inv in invalid_calls:
            with self.subTest(inv=inv):
                with self.assertRaises(ApolloStopError) as ctx:
                    adapter.observe(
                        contact_id=inv["contact_id"],
                        contact_email=inv["contact_email"],
                        sequence_id=inv["sequence_id"],
                    )
                self.assertEqual(ctx.exception.code, inv["code"])
                # Absolutely no network calls must be initiated
                self.assertEqual(len(fake.calls), 0)

    def test_disabled_validates_arguments_first(self):
        fake = FakeHttp()
        adapter = ApolloFinishReadback(
            fake,
            expected_account_email=ACCOUNT_EMAIL,
            expected_team_id=TEAM_ID,
            allow_reads=False,
        )
        # Even when disabled, argument validation precedes reads_disabled
        with self.assertRaises(ApolloStopError) as ctx:
            adapter.observe(
                contact_id="invalid-id",
                contact_email=CONTACT_EMAIL,
                sequence_id=SEQUENCE_ID,
            )
        self.assertEqual(ctx.exception.code, "invalid_provider_id")
        self.assertEqual(len(fake.calls), 0)

    def test_wrong_account_email_or_team_before_contact_get(self):
        # 1. Team mismatch
        fake_team = FakeHttp({
            "/api/v1/users/api_profile": _fake_profile(team_id="000000000000000000000000"),
            f"/api/v1/contacts/{CONTACT_ID}": _fake_contact_response(),
        })
        adapter = ApolloFinishReadback(fake_team, expected_account_email=ACCOUNT_EMAIL, expected_team_id=TEAM_ID, allow_reads=True)
        with self.assertRaises(ApolloStopError) as ctx:
            adapter.observe(contact_id=CONTACT_ID, contact_email=CONTACT_EMAIL, sequence_id=SEQUENCE_ID)
        self.assertEqual(ctx.exception.code, "account_identity_mismatch")
        self.assertEqual(fake_team.calls, [("GET", "/api/v1/users/api_profile")])

        # 2. Account email mismatch
        fake_email = FakeHttp({
            "/api/v1/users/api_profile": _fake_profile(email="other@indavio.example.invalid"),
            f"/api/v1/contacts/{CONTACT_ID}": _fake_contact_response(),
        })
        adapter = ApolloFinishReadback(fake_email, expected_account_email=ACCOUNT_EMAIL, expected_team_id=TEAM_ID, allow_reads=True)
        with self.assertRaises(ApolloStopError) as ctx:
            adapter.observe(contact_id=CONTACT_ID, contact_email=CONTACT_EMAIL, sequence_id=SEQUENCE_ID)
        self.assertEqual(ctx.exception.code, "account_identity_mismatch")
        self.assertEqual(fake_email.calls, [("GET", "/api/v1/users/api_profile")])

    def test_account_email_casing_rules(self):
        # Local part exact, domain case-insensitive
        fake_ok = FakeHttp({
            "/api/v1/users/api_profile": _fake_profile(email="founder@INDAVIO.EXAMPLE.INVALID"),
            f"/api/v1/contacts/{CONTACT_ID}": _fake_contact_response(
                statuses=[{"id": "st-1", "emailer_campaign_id": SEQUENCE_ID, "status": "finished"}]
            ),
        })
        adapter = ApolloFinishReadback(fake_ok, expected_account_email=ACCOUNT_EMAIL, expected_team_id=TEAM_ID, allow_reads=True)
        res = adapter.observe(contact_id=CONTACT_ID, contact_email=CONTACT_EMAIL, sequence_id=SEQUENCE_ID)
        self.assertEqual(res["status"], STATUS_FINISHED_OBSERVED)

        # Profile returning local part with different casing -> mismatch
        fake_fail = FakeHttp({
            "/api/v1/users/api_profile": _fake_profile(email="FOUNDER@indavio.example.invalid"),
        })
        adapter_fail = ApolloFinishReadback(fake_fail, expected_account_email=ACCOUNT_EMAIL, expected_team_id=TEAM_ID, allow_reads=True)
        with self.assertRaises(ApolloStopError) as ctx:
            adapter_fail.observe(contact_id=CONTACT_ID, contact_email=CONTACT_EMAIL, sequence_id=SEQUENCE_ID)
        self.assertEqual(ctx.exception.code, "account_identity_mismatch")

    def test_malformed_profile_user_id(self):
        for bad_user_id in ("bad-id", "507F1F77BCF86CD799439002", None, 12345):
            with self.subTest(bad_user_id=bad_user_id):
                fake = FakeHttp({
                    "/api/v1/users/api_profile": {"id": bad_user_id, "email": ACCOUNT_EMAIL, "team_id": TEAM_ID},
                })
                adapter = ApolloFinishReadback(fake, expected_account_email=ACCOUNT_EMAIL, expected_team_id=TEAM_ID, allow_reads=True)
                with self.assertRaises(ApolloStopError) as ctx:
                    adapter.observe(contact_id=CONTACT_ID, contact_email=CONTACT_EMAIL, sequence_id=SEQUENCE_ID)
                self.assertEqual(ctx.exception.code, "invalid_provider_id")
                self.assertEqual(fake.calls, [("GET", "/api/v1/users/api_profile")])

    def test_fixed_paths_invoked(self):
        fake = FakeHttp({
            "/api/v1/users/api_profile": _fake_profile(),
            f"/api/v1/contacts/{CONTACT_ID}": _fake_contact_response(
                statuses=[{"id": "st-1", "emailer_campaign_id": SEQUENCE_ID, "status": "finished"}]
            ),
        })
        adapter = ApolloFinishReadback(fake, expected_account_email=ACCOUNT_EMAIL, expected_team_id=TEAM_ID, allow_reads=True)
        adapter.observe(contact_id=CONTACT_ID, contact_email=CONTACT_EMAIL, sequence_id=SEQUENCE_ID)
        self.assertEqual(
            fake.calls,
            [
                ("GET", "/api/v1/users/api_profile"),
                ("GET", f"/api/v1/contacts/{CONTACT_ID}"),
            ],
        )

    def test_transport_errors_without_data_leakage(self):
        # Transport raising exception containing sensitive credentials
        fake = FakeHttp({
            "/api/v1/users/api_profile": RuntimeError("Secret key leaked: abc123def456"),
        })
        adapter = ApolloFinishReadback(fake, expected_account_email=ACCOUNT_EMAIL, expected_team_id=TEAM_ID, allow_reads=True)
        with self.assertRaises(ApolloStopError) as ctx:
            adapter.observe(contact_id=CONTACT_ID, contact_email=CONTACT_EMAIL, sequence_id=SEQUENCE_ID)
        self.assertEqual(ctx.exception.code, "transport_error")
        self.assertNotIn("Secret key", str(ctx.exception))
        self.assertNotIn("abc123def456", str(ctx.exception))

        # Response not a dict
        fake_bad_type = FakeHttp({
            "/api/v1/users/api_profile": _fake_profile(),
            f"/api/v1/contacts/{CONTACT_ID}": ["not", "a", "dict"],
        })
        adapter_bad_type = ApolloFinishReadback(fake_bad_type, expected_account_email=ACCOUNT_EMAIL, expected_team_id=TEAM_ID, allow_reads=True)
        with self.assertRaises(ApolloStopError) as ctx:
            adapter_bad_type.observe(contact_id=CONTACT_ID, contact_email=CONTACT_EMAIL, sequence_id=SEQUENCE_ID)
        self.assertEqual(ctx.exception.code, "invalid_response")

    def test_exact_finished_active_paused_results(self):
        states = [
            ("finished", STATUS_FINISHED_OBSERVED, REASON_FINISHED_OBSERVED, OBSERVED_STATE_FINISHED),
            ("active", STATUS_NOT_FINISHED_OBSERVED, REASON_NOT_FINISHED_ACTIVE, OBSERVED_STATE_ACTIVE),
            ("paused", STATUS_NOT_FINISHED_OBSERVED, REASON_NOT_FINISHED_PAUSED, OBSERVED_STATE_PAUSED),
        ]
        for st_val, exp_status, exp_reason, exp_state in states:
            with self.subTest(st_val=st_val):
                fake = FakeHttp({
                    "/api/v1/users/api_profile": _fake_profile(),
                    f"/api/v1/contacts/{CONTACT_ID}": _fake_contact_response(
                        statuses=[{"id": "st-1", "emailer_campaign_id": SEQUENCE_ID, "status": st_val}]
                    ),
                })
                adapter = ApolloFinishReadback(fake, expected_account_email=ACCOUNT_EMAIL, expected_team_id=TEAM_ID, allow_reads=True)
                res = adapter.observe(contact_id=CONTACT_ID, contact_email=CONTACT_EMAIL, sequence_id=SEQUENCE_ID)
                self.assertEqual(res["status"], exp_status)
                self.assertEqual(res["reason"], exp_reason)
                self.assertEqual(res["observed_state"], exp_state)
                self.assertEqual(res["contact_id"], CONTACT_ID)
                self.assertEqual(res["sequence_id"], SEQUENCE_ID)

    def test_missing_statuses_returns_unknown(self):
        fake = FakeHttp({
            "/api/v1/users/api_profile": _fake_profile(),
            f"/api/v1/contacts/{CONTACT_ID}": _fake_contact_response(
                campaign_ids=[SEQUENCE_ID],
                statuses=None,
            ),
        })
        adapter = ApolloFinishReadback(fake, expected_account_email=ACCOUNT_EMAIL, expected_team_id=TEAM_ID, allow_reads=True)
        res = adapter.observe(contact_id=CONTACT_ID, contact_email=CONTACT_EMAIL, sequence_id=SEQUENCE_ID)
        self.assertEqual(res["status"], STATUS_UNKNOWN)
        self.assertEqual(res["reason"], REASON_NO_STATUS_RECORDS)
        self.assertIsNone(res["observed_state"])

    def test_no_membership_required_when_valid_status_evidence_exists(self):
        # Sequence ID missing from emailer_campaign_ids, but contact_campaign_statuses has status=finished
        fake = FakeHttp({
            "/api/v1/users/api_profile": _fake_profile(),
            f"/api/v1/contacts/{CONTACT_ID}": _fake_contact_response(
                campaign_ids=["000000000000000000000099"],
                statuses=[{"id": "st-1", "emailer_campaign_id": SEQUENCE_ID, "status": "finished"}],
            ),
        })
        adapter = ApolloFinishReadback(fake, expected_account_email=ACCOUNT_EMAIL, expected_team_id=TEAM_ID, allow_reads=True)
        res = adapter.observe(contact_id=CONTACT_ID, contact_email=CONTACT_EMAIL, sequence_id=SEQUENCE_ID)
        self.assertEqual(res["status"], STATUS_FINISHED_OBSERVED)
        self.assertEqual(res["reason"], REASON_FINISHED_OBSERVED)
        self.assertEqual(res["observed_state"], OBSERVED_STATE_FINISHED)

    def test_ambiguous_records_preserved(self):
        fake = FakeHttp({
            "/api/v1/users/api_profile": _fake_profile(),
            f"/api/v1/contacts/{CONTACT_ID}": _fake_contact_response(
                statuses=[
                    {"id": "st-1", "emailer_campaign_id": SEQUENCE_ID, "status": "finished"},
                    {"id": "st-2", "emailer_campaign_id": SEQUENCE_ID, "status": "finished"},
                ]
            ),
        })
        adapter = ApolloFinishReadback(fake, expected_account_email=ACCOUNT_EMAIL, expected_team_id=TEAM_ID, allow_reads=True)
        res = adapter.observe(contact_id=CONTACT_ID, contact_email=CONTACT_EMAIL, sequence_id=SEQUENCE_ID)
        self.assertEqual(res["status"], STATUS_AMBIGUOUS)
        self.assertIsNone(res["observed_state"])


if __name__ == "__main__":
    unittest.main()
