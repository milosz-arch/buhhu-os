"""Comprehensive tests for passive outbound reply routing proposition."""

import copy
import unittest
from buhhu.integrations.reply_routing import (
    RoutingInputError,
    propose_reply_route,
    STATUS_CANDIDATE,
    STATUS_UNMATCHED,
    STATUS_AMBIGUOUS,
    STATUS_HELD,
    REASON_MATCHED_IN_REPLY_TO,
    REASON_MATCHED_THREAD,
    REASON_NO_EVIDENCE_MATCH,
    REASON_AMBIGUOUS_MULTIPLE_CANDIDATES,
    REASON_SENDER_MISMATCH,
    REASON_MULTIPLE_FROM_ADDRESSES,
    REASON_NO_FROM_ADDRESS,
    REASON_AUTO_SUBMITTED,
    REASON_DSN_DETECTED,
    REASON_PARSE_ERROR,
    REASON_PARSE_WARNINGS_HELD,
    WARN_UNRECOGNIZED_REFERENCES,
)


def _make_entry(**kwargs) -> dict:
    base = {
        "mailbox_id": "mb_primary",
        "company_id": "00000000-0000-4000-8000-000000000001",
        "contact_id": "00000000-0000-4000-8000-000000000002",
        "message_id": "00000000-0000-4000-8000-000000000003",
        "message_version": 1,
        "recipient": "buyer@kestrel.example.invalid",
        "provider_thread_id": "th_12345",
        "rfc_message_id": "<outbound-01@example.invalid>",
    }
    base.update(kwargs)
    return base


class TestReplyRouting(unittest.TestCase):

    def test_exact_in_reply_to_and_from(self):
        raw = (
            b"From: Dr. Aris Thorne <buyer@kestrel.example.invalid>\r\n"
            b"To: founder@example.invalid\r\n"
            b"Subject: Re: Outbound Proposal\r\n"
            b"In-Reply-To: <outbound-01@example.invalid>\r\n"
            b"References: <outbound-01@example.invalid>\r\n\r\n"
            b"Thank you for contacting us."
        )
        res = propose_reply_route(
            raw,
            mailbox_id="mb_primary",
            provider_thread_id=None,
            outbound_index=[_make_entry()],
        )
        self.assertEqual(res["status"], STATUS_CANDIDATE)
        self.assertEqual(len(res["candidates"]), 1)
        self.assertEqual(
            res["candidates"][0]["message_id"],
            "00000000-0000-4000-8000-000000000003",
        )

    def test_matched_thread_and_from(self):
        raw = (
            b"From: buyer@kestrel.example.invalid\r\n"
            b"To: founder@example.invalid\r\n"
            b"Subject: Re: Conversation\r\n\r\n"
            b"Thread followup content."
        )
        res = propose_reply_route(
            raw,
            mailbox_id="mb_primary",
            provider_thread_id="th_12345",
            outbound_index=[_make_entry(rfc_message_id=None)],
        )
        self.assertEqual(res["status"], STATUS_CANDIDATE)
        self.assertEqual(res["reason"], REASON_MATCHED_THREAD)
        self.assertEqual(len(res["candidates"]), 1)

    def test_unknown_mailbox_and_cross_mailbox_isolation(self):
        raw = (
            b"From: buyer@kestrel.example.invalid\r\n"
            b"Subject: Re: Hello\r\n"
            b"In-Reply-To: <outbound-01@example.invalid>\r\n\r\n"
            b"Body"
        )
        res = propose_reply_route(
            raw,
            mailbox_id="mb_primary",
            provider_thread_id="th_12345",
            outbound_index=[_make_entry(mailbox_id="mb_other")],
        )
        self.assertEqual(res["status"], STATUS_UNMATCHED)
        self.assertEqual(res["candidates"], [])

        idx = [
            _make_entry(
                mailbox_id="mb_1",
                message_id="00000000-0000-4000-8000-000000000001",
                provider_thread_id="th_common",
            ),
            _make_entry(
                mailbox_id="mb_2",
                message_id="00000000-0000-4000-8000-000000000002",
                provider_thread_id="th_common",
            ),
        ]
        res1 = propose_reply_route(
            raw,
            mailbox_id="mb_1",
            provider_thread_id="th_common",
            outbound_index=idx,
        )
        self.assertEqual(res1["status"], STATUS_CANDIDATE)
        self.assertEqual(
            res1["candidates"][0]["message_id"],
            "00000000-0000-4000-8000-000000000001",
        )

    def test_address_only_or_subject_only_never_matches(self):
        raw = (
            b"From: buyer@kestrel.example.invalid\r\n"
            b"Subject: Fictional recruitment message for review\r\n\r\n"
            b"No header references."
        )
        res = propose_reply_route(
            raw,
            mailbox_id="mb_primary",
            provider_thread_id=None,
            outbound_index=[_make_entry()],
        )
        self.assertEqual(res["status"], STATUS_UNMATCHED)
        self.assertEqual(res["reason"], REASON_NO_EVIDENCE_MATCH)

    def test_domain_only_never_matches(self):
        raw = (
            b"From: colleague@kestrel.example.invalid\r\n"
            b"Subject: Re: Outbound\r\n"
            b"In-Reply-To: <outbound-01@example.invalid>\r\n\r\n"
            b"Forwarded response."
        )
        res = propose_reply_route(
            raw,
            mailbox_id="mb_primary",
            provider_thread_id=None,
            outbound_index=[_make_entry()],
        )
        self.assertEqual(res["status"], STATUS_HELD)
        self.assertEqual(res["reason"], REASON_SENDER_MISMATCH)

    def test_unrecognized_references_alongside_known(self):
        raw = (
            b"From: buyer@kestrel.example.invalid\r\n"
            b"Subject: Re: Outbound\r\n"
            b"References: <unknown-mid-99@other.invalid> <outbound-01@example.invalid>\r\n\r\n"
            b"Conversation history."
        )
        res = propose_reply_route(
            raw,
            mailbox_id="mb_primary",
            provider_thread_id=None,
            outbound_index=[_make_entry()],
        )
        self.assertEqual(res["status"], STATUS_CANDIDATE)
        self.assertIn(WARN_UNRECOGNIZED_REFERENCES, res["warnings"])

    def test_ambiguous_evidence_pointing_to_different_messages(self):
        raw = (
            b"From: buyer@kestrel.example.invalid\r\n"
            b"Subject: Re: Combined\r\n"
            b"In-Reply-To: <outbound-01@example.invalid>\r\n"
            b"References: <outbound-02@example.invalid>\r\n\r\n"
            b"Ambiguous context."
        )
        idx = [
            _make_entry(
                message_id="00000000-0000-4000-8000-000000000001",
                rfc_message_id="<outbound-01@example.invalid>",
            ),
            _make_entry(
                message_id="00000000-0000-4000-8000-000000000002",
                rfc_message_id="<outbound-02@example.invalid>",
            ),
        ]
        res = propose_reply_route(
            raw,
            mailbox_id="mb_primary",
            provider_thread_id=None,
            outbound_index=idx,
        )
        self.assertEqual(res["status"], STATUS_AMBIGUOUS)
        self.assertEqual(res["reason"], REASON_AMBIGUOUS_MULTIPLE_CANDIDATES)
        self.assertEqual(len(res["candidates"]), 2)

    def test_idempotent_duplicate_index_entries(self):
        raw = (
            b"From: buyer@kestrel.example.invalid\r\n"
            b"In-Reply-To: <outbound-01@example.invalid>\r\n\r\n"
            b"Body"
        )
        idx = [_make_entry(), _make_entry()]
        res = propose_reply_route(
            raw,
            mailbox_id="mb_primary",
            provider_thread_id=None,
            outbound_index=idx,
        )
        self.assertEqual(res["status"], STATUS_CANDIDATE)
        self.assertEqual(len(res["candidates"]), 1)

    def test_contradictory_entries_raise_routing_input_error(self):
        raw = b"From: buyer@kestrel.example.invalid\r\n\r\nBody"
        idx = [
            _make_entry(
                message_id="00000000-0000-4000-8000-000000000001",
                message_version=1,
                recipient="first@kestrel.example.invalid",
            ),
            _make_entry(
                message_id="00000000-0000-4000-8000-000000000001",
                message_version=1,
                recipient="second@kestrel.example.invalid",
            ),
        ]
        with self.assertRaises(RoutingInputError):
            propose_reply_route(
                raw,
                mailbox_id="mb_primary",
                provider_thread_id=None,
                outbound_index=idx,
            )

    def test_multiple_from_addresses_yields_held(self):
        raw = (
            b"From: buyer@kestrel.example.invalid, second@kestrel.example.invalid\r\n"
            b"In-Reply-To: <outbound-01@example.invalid>\r\n\r\n"
            b"Body"
        )
        res = propose_reply_route(
            raw,
            mailbox_id="mb_primary",
            provider_thread_id=None,
            outbound_index=[_make_entry()],
        )
        self.assertEqual(res["status"], STATUS_HELD)
        self.assertEqual(res["reason"], REASON_MULTIPLE_FROM_ADDRESSES)

    def test_no_from_address_yields_held(self):
        raw = (
            b"Subject: Missing sender\r\n"
            b"In-Reply-To: <outbound-01@example.invalid>\r\n\r\n"
            b"Body"
        )
        res = propose_reply_route(
            raw,
            mailbox_id="mb_primary",
            provider_thread_id=None,
            outbound_index=[_make_entry()],
        )
        self.assertEqual(res["status"], STATUS_HELD)
        self.assertEqual(res["reason"], REASON_NO_FROM_ADDRESS)

    def test_auto_submitted_and_dsn_yields_held(self):
        raw_auto = (
            b"From: buyer@kestrel.example.invalid\r\n"
            b"Auto-Submitted: auto-replied\r\n"
            b"In-Reply-To: <outbound-01@example.invalid>\r\n\r\n"
            b"I am out of the office until Monday."
        )
        res_auto = propose_reply_route(
            raw_auto,
            mailbox_id="mb_primary",
            provider_thread_id=None,
            outbound_index=[_make_entry()],
        )
        self.assertEqual(res_auto["status"], STATUS_HELD)
        self.assertEqual(res_auto["reason"], REASON_AUTO_SUBMITTED)

        raw_blank_auto = (
            b"From: buyer@kestrel.example.invalid\r\n"
            b"Auto-Submitted: \r\n"
            b"In-Reply-To: <outbound-01@example.invalid>\r\n\r\n"
            b"Auto response."
        )
        res_blank = propose_reply_route(
            raw_blank_auto,
            mailbox_id="mb_primary",
            provider_thread_id=None,
            outbound_index=[_make_entry()],
        )
        self.assertEqual(res_blank["status"], STATUS_HELD)
        self.assertEqual(res_blank["reason"], REASON_AUTO_SUBMITTED)

        raw_dsn = (
            b"From: Mail Delivery Subsystem <mailer-daemon@googlemail.com>\r\n"
            b"In-Reply-To: <outbound-01@example.invalid>\r\n\r\n"
            b"Message delivery failed."
        )
        res_dsn = propose_reply_route(
            raw_dsn,
            mailbox_id="mb_primary",
            provider_thread_id=None,
            outbound_index=[_make_entry()],
        )
        self.assertEqual(res_dsn["status"], STATUS_HELD)
        self.assertEqual(res_dsn["reason"], REASON_DSN_DETECTED)

    def test_case_matching_domain_case_insensitive_local_case_sensitive(self):
        raw_matching = (
            b"From: buyer@KESTREL.EXAMPLE.INVALID\r\n"
            b"In-Reply-To: <outbound-01@example.invalid>\r\n\r\n"
            b"Body"
        )
        res = propose_reply_route(
            raw_matching,
            mailbox_id="mb_primary",
            provider_thread_id=None,
            outbound_index=[_make_entry()],
        )
        self.assertEqual(res["status"], STATUS_CANDIDATE)

        raw_mismatch = (
            b"From: BUYER@kestrel.example.invalid\r\n"
            b"In-Reply-To: <outbound-01@example.invalid>\r\n\r\n"
            b"Body"
        )
        res_mismatch = propose_reply_route(
            raw_mismatch,
            mailbox_id="mb_primary",
            provider_thread_id=None,
            outbound_index=[_make_entry()],
        )
        self.assertEqual(res_mismatch["status"], STATUS_HELD)
        self.assertEqual(res_mismatch["reason"], REASON_SENDER_MISMATCH)

    def test_plus_tags_and_aliases_do_not_match(self):
        raw_plus = (
            b"From: buyer+tag@kestrel.example.invalid\r\n"
            b"In-Reply-To: <outbound-01@example.invalid>\r\n\r\n"
            b"Body"
        )
        res = propose_reply_route(
            raw_plus,
            mailbox_id="mb_primary",
            provider_thread_id=None,
            outbound_index=[_make_entry()],
        )
        self.assertEqual(res["status"], STATUS_HELD)
        self.assertEqual(res["reason"], REASON_SENDER_MISMATCH)

    def test_input_validation_errors(self):
        raw = b"From: buyer@kestrel.example.invalid\r\n\r\nBody"

        with self.assertRaises(RoutingInputError):
            propose_reply_route(
                raw,
                mailbox_id="mb_primary",
                provider_thread_id=None,
                outbound_index=[_make_entry(message_version=True)],
            )

        with self.assertRaises(RoutingInputError):
            propose_reply_route(
                raw,
                mailbox_id="mb_primary",
                provider_thread_id=None,
                outbound_index=[_make_entry(company_id="ABCDEFAB-0000-4000-8000-000000000001")],
            )

        with self.assertRaises(RoutingInputError):
            propose_reply_route(
                raw,
                mailbox_id="mb\nprimary",
                provider_thread_id=None,
                outbound_index=[_make_entry()],
            )

        with self.assertRaises(RoutingInputError):
            propose_reply_route(
                raw,
                mailbox_id="mb_primary",
                provider_thread_id="th\x00123",
                outbound_index=[_make_entry()],
            )

        with self.assertRaises(RoutingInputError):
            propose_reply_route(
                raw,
                mailbox_id="mb_primary",
                provider_thread_id=None,
                outbound_index=[_make_entry(rfc_message_id="<out\x00bound@example.invalid>")],
            )

        with self.assertRaises(RoutingInputError):
            propose_reply_route(
                raw,
                mailbox_id="mb_primary",
                provider_thread_id=None,
                outbound_index=[_make_entry(recipient="x" * 65 + "@example.invalid")],
            )

        with self.assertRaises(RoutingInputError):
            propose_reply_route(
                raw,
                mailbox_id="mb_primary",
                provider_thread_id=None,
                outbound_index=[_make_entry(recipient="buyer@" + ("x" * 64) + ".invalid")],
            )

        with self.assertRaises(RoutingInputError):
            propose_reply_route(
                raw,
                mailbox_id="mb_primary",
                provider_thread_id=None,
                outbound_index=[_make_entry(recipient="buyer@invalid!domain.invalid")],
            )

    def test_input_immutability_and_order_determinism(self):
        raw = (
            b"From: buyer@kestrel.example.invalid\r\n"
            b"In-Reply-To: <outbound-01@example.invalid>\r\n"
            b"References: <outbound-02@example.invalid>\r\n\r\n"
            b"Body"
        )
        entry_a = _make_entry(
            company_id="00000000-0000-4000-8000-000000000001",
            message_id="00000000-0000-4000-8000-000000000001",
            rfc_message_id="<outbound-01@example.invalid>",
        )
        entry_b = _make_entry(
            company_id="00000000-0000-4000-8000-000000000002",
            message_id="00000000-0000-4000-8000-000000000002",
            rfc_message_id="<outbound-02@example.invalid>",
        )

        res_ab = propose_reply_route(
            raw,
            mailbox_id="mb_primary",
            provider_thread_id=None,
            outbound_index=[entry_a, entry_b],
        )
        res_ba = propose_reply_route(
            raw,
            mailbox_id="mb_primary",
            provider_thread_id=None,
            outbound_index=[entry_b, entry_a],
        )
        self.assertEqual(res_ab["candidates"], res_ba["candidates"])

    def test_malformed_mime_results_in_held(self):
        raw_corrupted = (
            b"MIME-Version: 1.0\r\n"
            b"Content-Type: multipart/mixed; boundary=\"xxx\"\r\n\r\n"
            b"--xxx\r\n"
            b"Content-Transfer-Encoding: base64\r\n"
            b"Content-Type: multipart/digest; boundary=\"yyy\"\r\n"
        )
        res = propose_reply_route(
            raw_corrupted,
            mailbox_id="mb_primary",
            provider_thread_id=None,
            outbound_index=[_make_entry()],
        )
        self.assertEqual(res["status"], STATUS_HELD)
        self.assertEqual(res["reason"], REASON_PARSE_ERROR)

    def test_parser_warnings_result_in_held(self):
        raw_bad_id = (
            b"From: buyer@kestrel.example.invalid\r\n"
            b"In-Reply-To: malformed-id\r\n\r\n"
            b"Body"
        )
        res_bad_id = propose_reply_route(
            raw_bad_id,
            mailbox_id="mb_primary",
            provider_thread_id="th_12345",
            outbound_index=[_make_entry()],
        )
        self.assertEqual(res_bad_id["status"], STATUS_HELD)
        self.assertEqual(res_bad_id["reason"], REASON_PARSE_WARNINGS_HELD)

        raw_bad_addr = (
            b"From: buyer@kestrel.example.invalid, invalid-sender\r\n"
            b"In-Reply-To: <outbound-01@example.invalid>\r\n\r\n"
            b"Body"
        )
        res_bad_addr = propose_reply_route(
            raw_bad_addr,
            mailbox_id="mb_primary",
            provider_thread_id=None,
            outbound_index=[_make_entry()],
        )
        self.assertEqual(res_bad_addr["status"], STATUS_HELD)
        self.assertEqual(res_bad_addr["reason"], REASON_PARSE_WARNINGS_HELD)


if __name__ == "__main__":
    unittest.main()
