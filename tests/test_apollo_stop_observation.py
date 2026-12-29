"""Tests for Apollo contact sequence finish observation decoder."""

import copy
import unittest

from buhhu.integrations.apollo_stop_observation import (
    ObservationInputError,
    observe_sequence_finish,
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
    REASON_SEQUENCE_STATUS_NOT_FOUND,
    REASON_UNRECOGNIZED_STATUS,
    REASON_MALFORMED_PAYLOAD,
    REASON_CONTACT_ID_MISMATCH,
    REASON_CONTACT_EMAIL_MISMATCH,
    REASON_AMBIGUOUS_CONFLICTING_STATES,
    REASON_AMBIGUOUS_MULTIPLE_ENTRIES,
)

CID = "507f1f77bcf86cd799439011"
SEQ_ID = "607f1f77bcf86cd799439022"
SEQ_ID_2 = "707f1f77bcf86cd799439033"
EMAIL = "alex.hunter@kestrel.example.invalid"


def _make_payload(*, contact_id=CID, email=EMAIL, statuses=None, campaign_ids=None, extra=None):
    c = {
        "id": contact_id,
        "email": email,
        "first_name": "Alex",
        "last_name": "Hunter",
    }
    if campaign_ids is not None:
        c["emailer_campaign_ids"] = campaign_ids
    if statuses is not None:
        c["contact_campaign_statuses"] = statuses
    if extra:
        c.update(extra)
    res = {"contact": c}
    return res


class TestApolloStopObservation(unittest.TestCase):

    def test_proper_finished_status(self):
        payload = _make_payload(
            statuses=[
                {
                    "id": "status_rec_1",
                    "emailer_campaign_id": SEQ_ID,
                    "status": "finished",
                }
            ]
        )
        res = observe_sequence_finish(
            payload,
            expected_contact_id=CID,
            expected_contact_email=EMAIL,
            expected_sequence_id=SEQ_ID,
        )
        self.assertEqual(res["status"], STATUS_FINISHED_OBSERVED)
        self.assertEqual(res["reason"], REASON_FINISHED_OBSERVED)
        self.assertEqual(res["contact_id"], CID)
        self.assertEqual(res["sequence_id"], SEQ_ID)
        self.assertEqual(res["observed_state"], OBSERVED_STATE_FINISHED)

    def test_proper_active_status(self):
        payload = _make_payload(
            statuses=[
                {
                    "id": "status_rec_1",
                    "emailer_campaign_id": SEQ_ID,
                    "status": "active",
                }
            ]
        )
        res = observe_sequence_finish(
            payload,
            expected_contact_id=CID,
            expected_contact_email=EMAIL,
            expected_sequence_id=SEQ_ID,
        )
        self.assertEqual(res["status"], STATUS_NOT_FINISHED_OBSERVED)
        self.assertEqual(res["reason"], REASON_NOT_FINISHED_ACTIVE)
        self.assertEqual(res["observed_state"], OBSERVED_STATE_ACTIVE)

    def test_proper_paused_status(self):
        payload = _make_payload(
            statuses=[
                {
                    "id": "status_rec_1",
                    "emailer_campaign_id": SEQ_ID,
                    "status": "paused",
                }
            ]
        )
        res = observe_sequence_finish(
            payload,
            expected_contact_id=CID,
            expected_contact_email=EMAIL,
            expected_sequence_id=SEQ_ID,
        )
        self.assertEqual(res["status"], STATUS_NOT_FINISHED_OBSERVED)
        self.assertEqual(res["reason"], REASON_NOT_FINISHED_PAUSED)
        self.assertEqual(res["observed_state"], OBSERVED_STATE_PAUSED)

    def test_multiple_different_sequences_matching_correct_one(self):
        payload = _make_payload(
            statuses=[
                {
                    "id": "status_rec_1",
                    "emailer_campaign_id": SEQ_ID_2,
                    "status": "active",
                },
                {
                    "id": "status_rec_2",
                    "emailer_campaign_id": SEQ_ID,
                    "status": "finished",
                },
            ]
        )
        res = observe_sequence_finish(
            payload,
            expected_contact_id=CID,
            expected_contact_email=EMAIL,
            expected_sequence_id=SEQ_ID,
        )
        self.assertEqual(res["status"], STATUS_FINISHED_OBSERVED)
        self.assertEqual(res["observed_state"], OBSERVED_STATE_FINISHED)

    def test_missing_statuses_with_existing_campaign_ids_returns_unknown(self):
        # Documented Apollo View a Contact example: has emailer_campaign_ids but no contact_campaign_statuses
        payload = _make_payload(campaign_ids=[SEQ_ID])
        res = observe_sequence_finish(
            payload,
            expected_contact_id=CID,
            expected_contact_email=EMAIL,
            expected_sequence_id=SEQ_ID,
        )
        self.assertEqual(res["status"], STATUS_UNKNOWN)
        self.assertEqual(res["reason"], REASON_NO_STATUS_RECORDS)
        self.assertIsNone(res["observed_state"])

    def test_missing_sequence_membership_in_statuses(self):
        payload = _make_payload(
            statuses=[
                {
                    "id": "status_rec_1",
                    "emailer_campaign_id": SEQ_ID_2,
                    "status": "finished",
                }
            ]
        )
        res = observe_sequence_finish(
            payload,
            expected_contact_id=CID,
            expected_contact_email=EMAIL,
            expected_sequence_id=SEQ_ID,
        )
        self.assertEqual(res["status"], STATUS_UNKNOWN)
        self.assertEqual(res["reason"], REASON_SEQUENCE_STATUS_NOT_FOUND)
        self.assertIsNone(res["observed_state"])

    def test_unrecognized_status_value(self):
        for unrecognized in ("bounced", "unsubscribed", "stopped", "archived", "pending", 123):
            payload = _make_payload(
                statuses=[
                    {
                        "id": "status_rec_1",
                        "emailer_campaign_id": SEQ_ID,
                        "status": unrecognized,
                    }
                ]
            )
            res = observe_sequence_finish(
                payload,
                expected_contact_id=CID,
                expected_contact_email=EMAIL,
                expected_sequence_id=SEQ_ID,
            )
            self.assertEqual(res["status"], STATUS_UNKNOWN)
            self.assertEqual(res["reason"], REASON_UNRECOGNIZED_STATUS)
            self.assertIsNone(res["observed_state"])

    def test_contact_id_mismatch(self):
        payload = _make_payload(
            contact_id="111111111111111111111111",
            statuses=[{"emailer_campaign_id": SEQ_ID, "status": "finished"}],
        )
        res = observe_sequence_finish(
            payload,
            expected_contact_id=CID,
            expected_contact_email=EMAIL,
            expected_sequence_id=SEQ_ID,
        )
        self.assertEqual(res["status"], STATUS_UNKNOWN)
        self.assertEqual(res["reason"], REASON_CONTACT_ID_MISMATCH)
        self.assertIsNone(res["observed_state"])

    def test_contact_email_mismatch_and_case_insensitivity(self):
        # Local part exact, domain case-insensitive
        matching_email = "alex.hunter@KESTREL.EXAMPLE.INVALID"
        payload = _make_payload(
            email=matching_email,
            statuses=[{"id": "status_rec_1", "emailer_campaign_id": SEQ_ID, "status": "finished"}],
        )
        res = observe_sequence_finish(
            payload,
            expected_contact_id=CID,
            expected_contact_email=EMAIL,
            expected_sequence_id=SEQ_ID,
        )
        self.assertEqual(res["status"], STATUS_FINISHED_OBSERVED)

        # Local part mismatch (casing or different)
        payload_mismatch = _make_payload(
            email="ALEX.HUNTER@kestrel.example.invalid",
            statuses=[{"id": "status_rec_1", "emailer_campaign_id": SEQ_ID, "status": "finished"}],
        )
        res_mismatch = observe_sequence_finish(
            payload_mismatch,
            expected_contact_id=CID,
            expected_contact_email=EMAIL,
            expected_sequence_id=SEQ_ID,
        )
        self.assertEqual(res_mismatch["status"], STATUS_UNKNOWN)
        self.assertEqual(res_mismatch["reason"], REASON_CONTACT_EMAIL_MISMATCH)

        # Plus tag or alias does not match
        payload_plus = _make_payload(
            email="alex.hunter+tag@kestrel.example.invalid",
            statuses=[{"id": "status_rec_1", "emailer_campaign_id": SEQ_ID, "status": "finished"}],
        )
        res_plus = observe_sequence_finish(
            payload_plus,
            expected_contact_id=CID,
            expected_contact_email=EMAIL,
            expected_sequence_id=SEQ_ID,
        )
        self.assertEqual(res_plus["status"], STATUS_UNKNOWN)
        self.assertEqual(res_plus["reason"], REASON_CONTACT_EMAIL_MISMATCH)

    def test_duplicate_conflict_conflicting_states_returns_ambiguous(self):
        payload = _make_payload(
            statuses=[
                {
                    "id": "rec_1",
                    "emailer_campaign_id": SEQ_ID,
                    "status": "finished",
                },
                {
                    "id": "rec_2",
                    "emailer_campaign_id": SEQ_ID,
                    "status": "active",
                },
            ]
        )
        res = observe_sequence_finish(
            payload,
            expected_contact_id=CID,
            expected_contact_email=EMAIL,
            expected_sequence_id=SEQ_ID,
        )
        self.assertEqual(res["status"], STATUS_AMBIGUOUS)
        self.assertEqual(res["reason"], REASON_AMBIGUOUS_CONFLICTING_STATES)
        self.assertIsNone(res["observed_state"])

    def test_duplicate_multiple_distinct_entries_same_status_returns_ambiguous(self):
        payload = _make_payload(
            statuses=[
                {
                    "id": "rec_1",
                    "emailer_campaign_id": SEQ_ID,
                    "status": "finished",
                },
                {
                    "id": "rec_2",
                    "emailer_campaign_id": SEQ_ID,
                    "status": "finished",
                },
            ]
        )
        res = observe_sequence_finish(
            payload,
            expected_contact_id=CID,
            expected_contact_email=EMAIL,
            expected_sequence_id=SEQ_ID,
        )
        self.assertEqual(res["status"], STATUS_AMBIGUOUS)
        self.assertEqual(res["reason"], REASON_AMBIGUOUS_MULTIPLE_ENTRIES)
        self.assertIsNone(res["observed_state"])

    def test_identical_repetition_is_idempotent(self):
        record = {
            "id": "rec_1",
            "emailer_campaign_id": SEQ_ID,
            "status": "finished",
        }
        payload = _make_payload(statuses=[record, copy.deepcopy(record)])
        res = observe_sequence_finish(
            payload,
            expected_contact_id=CID,
            expected_contact_email=EMAIL,
            expected_sequence_id=SEQ_ID,
        )
        self.assertEqual(res["status"], STATUS_FINISHED_OBSERVED)
        self.assertEqual(res["observed_state"], OBSERVED_STATE_FINISHED)

    def test_order_determinism_across_statuses(self):
        rec_seq = {"id": "rec_target", "emailer_campaign_id": SEQ_ID, "status": "finished"}
        rec_other = {"id": "rec_other", "emailer_campaign_id": SEQ_ID_2, "status": "active"}

        payload_1 = _make_payload(statuses=[rec_seq, rec_other])
        payload_2 = _make_payload(statuses=[rec_other, rec_seq])

        res_1 = observe_sequence_finish(
            payload_1,
            expected_contact_id=CID,
            expected_contact_email=EMAIL,
            expected_sequence_id=SEQ_ID,
        )
        res_2 = observe_sequence_finish(
            payload_2,
            expected_contact_id=CID,
            expected_contact_email=EMAIL,
            expected_sequence_id=SEQ_ID,
        )
        self.assertEqual(res_1, res_2)

    def test_caller_argument_validation(self):
        # Invalid contact ID
        with self.assertRaises(ObservationInputError):
            observe_sequence_finish(
                {},
                expected_contact_id="not-a-24-hex-id",
                expected_contact_email=EMAIL,
                expected_sequence_id=SEQ_ID,
            )

        # Upper-case ID
        with self.assertRaises(ObservationInputError):
            observe_sequence_finish(
                {},
                expected_contact_id=CID.upper(),
                expected_contact_email=EMAIL,
                expected_sequence_id=SEQ_ID,
            )

        # Bool as ID
        with self.assertRaises(ObservationInputError):
            observe_sequence_finish(
                {},
                expected_contact_id=True,
                expected_contact_email=EMAIL,
                expected_sequence_id=SEQ_ID,
            )

        # Invalid sequence ID
        with self.assertRaises(ObservationInputError):
            observe_sequence_finish(
                {},
                expected_contact_id=CID,
                expected_contact_email=EMAIL,
                expected_sequence_id="invalid-id",
            )

        # Invalid expected email
        with self.assertRaises(ObservationInputError):
            observe_sequence_finish(
                {},
                expected_contact_id=CID,
                expected_contact_email="not-an-email",
                expected_sequence_id=SEQ_ID,
            )

    def test_malformed_and_edge_case_payloads(self):
        # None, list, int, string as payload
        for bad_payload in (None, [], 123, "string"):
            res = observe_sequence_finish(
                bad_payload,
                expected_contact_id=CID,
                expected_contact_email=EMAIL,
                expected_sequence_id=SEQ_ID,
            )
            self.assertEqual(res["status"], STATUS_UNKNOWN)
            self.assertEqual(res["reason"], REASON_MALFORMED_PAYLOAD)

        # Missing contact dict or malformed contact id
        self.assertEqual(
            observe_sequence_finish(
                {"contact": None},
                expected_contact_id=CID,
                expected_contact_email=EMAIL,
                expected_sequence_id=SEQ_ID,
            )["status"],
            STATUS_UNKNOWN,
        )
        self.assertEqual(
            observe_sequence_finish(
                {"contact": {"id": 12345}},
                expected_contact_id=CID,
                expected_contact_email=EMAIL,
                expected_sequence_id=SEQ_ID,
            )["status"],
            STATUS_UNKNOWN,
        )

        # contact_campaign_statuses not a list
        self.assertEqual(
            observe_sequence_finish(
                {"contact": {"id": CID, "email": EMAIL, "contact_campaign_statuses": "not-a-list"}},
                expected_contact_id=CID,
                expected_contact_email=EMAIL,
                expected_sequence_id=SEQ_ID,
            )["status"],
            STATUS_UNKNOWN,
        )

        # Status item not a dict
        self.assertEqual(
            observe_sequence_finish(
                {"contact": {"id": CID, "email": EMAIL, "contact_campaign_statuses": ["not-a-dict"]}},
                expected_contact_id=CID,
                expected_contact_email=EMAIL,
                expected_sequence_id=SEQ_ID,
            )["status"],
            STATUS_UNKNOWN,
        )

        # Exceeded list items limit (> 1000)
        oversized = [{"id": f"rec_{i}", "emailer_campaign_id": SEQ_ID, "status": "active"} for i in range(1001)]
        self.assertEqual(
            observe_sequence_finish(
                {"contact": {"id": CID, "email": EMAIL, "contact_campaign_statuses": oversized}},
                expected_contact_id=CID,
                expected_contact_email=EMAIL,
                expected_sequence_id=SEQ_ID,
            )["status"],
            STATUS_UNKNOWN,
        )

    def test_hostile_content_and_secret_fields_are_never_leaked(self):
        sensitive_payload = {
            "api_key": "secret_apollo_key_12345",
            "access_token": "bearer_secret_xyz",
            "contact": {
                "id": CID,
                "email": EMAIL,
                "secret_notes": "Internal executive comment <script>alert(1)</script>",
                "contact_campaign_statuses": [
                    {
                        "id": "rec_1",
                        "emailer_campaign_id": SEQ_ID,
                        "status": "finished",
                        "private_token": "super_secret_token_abc",
                        "raw_curl": "curl -H 'x-api-key: secret'",
                    }
                ],
            },
        }

        res = observe_sequence_finish(
            sensitive_payload,
            expected_contact_id=CID,
            expected_contact_email=EMAIL,
            expected_sequence_id=SEQ_ID,
        )
        self.assertEqual(res["status"], STATUS_FINISHED_OBSERVED)

        # Verify output keys and content
        self.assertEqual(
            set(res.keys()),
            {"status", "reason", "contact_id", "sequence_id", "observed_state"},
        )
        for val in res.values():
            if val is not None:
                self.assertNotIn("secret", str(val))
                self.assertNotIn("api_key", str(val))
                self.assertNotIn("script", str(val))
                self.assertNotIn("curl", str(val))

    def test_input_immutability(self):
        payload = _make_payload(
            statuses=[
                {
                    "id": "status_rec_1",
                    "emailer_campaign_id": SEQ_ID,
                    "status": "finished",
                    "nested": {"key": "val"},
                }
            ]
        )
        payload_clone = copy.deepcopy(payload)
        observe_sequence_finish(
            payload,
            expected_contact_id=CID,
            expected_contact_email=EMAIL,
            expected_sequence_id=SEQ_ID,
        )
        self.assertEqual(payload, payload_clone)


if __name__ == "__main__":
    unittest.main()
