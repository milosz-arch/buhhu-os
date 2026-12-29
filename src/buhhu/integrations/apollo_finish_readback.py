"""Read-only Apollo finish readback adapter.

Queries Apollo API via an injected callable to observe whether a contact has reached
finished status in a specific sequence, using the scoped finish observation decoder.
Network reads occur only through the injected callable; no DB, OAuth or mutations.
Production wiring must use the fixed-host transport; injection is not authentication.
"""

from __future__ import annotations

from typing import Any, Callable

from buhhu.integrations.apollo_sequence_stop import ApolloStopError, _email, _id
from buhhu.integrations.apollo_stop_observation import observe_sequence_finish

__all__ = [
    "ApolloFinishReadback",
]

ALLOWED_PATH_PROFILE = "/api/v1/users/api_profile"
ALLOWED_PATH_CONTACTS_PREFIX = "/api/v1/contacts/"


class ApolloFinishReadback:
    """Read-only finish readback adapter verifying account binding before reading contact."""

    def __init__(
        self,
        request_json: Callable[[str, str], Any],
        *,
        expected_account_email: str,
        expected_team_id: str,
        allow_reads: bool = False,
    ) -> None:
        if not callable(request_json):
            raise ApolloStopError("invalid_configuration")
        if type(allow_reads) is not bool:
            raise ApolloStopError("invalid_configuration")

        self._request_json = request_json
        self.expected_account_email = _email(expected_account_email)
        self.expected_team_id = _id(expected_team_id)
        self.expected_email = self.expected_account_email
        self.team_id = self.expected_team_id
        self.allow_reads = allow_reads

    def _safe_get(self, path: str) -> dict[str, Any]:
        try:
            val = self._request_json("GET", path)
        except ApolloStopError as exc:
            safe_codes = {"unauthorized", "forbidden", "rate_limited", "provider_error",
                          "response_too_large", "invalid_response", "connection_failed"}
            code = exc.code if type(exc.code) is str and exc.code in safe_codes else "transport_error"
            raise ApolloStopError(code) from None
        except Exception:
            raise ApolloStopError("transport_error") from None

        if type(val) is not dict:
            raise ApolloStopError("invalid_response")
        return val

    def observe(
        self,
        *,
        contact_id: str,
        contact_email: str,
        sequence_id: str,
    ) -> dict[str, Any]:
        """Observes contact finish state for sequence after validating configuration and inputs."""
        # 1. Validate all call arguments before any network callable invocation
        valid_contact_id = _id(contact_id)
        valid_contact_email = _email(contact_email)
        valid_sequence_id = _id(sequence_id)

        # 2. Check disabled flag (disabled means safe explicit error and zero calls)
        if not self.allow_reads:
            raise ApolloStopError("reads_disabled")

        # 3. GET /api/v1/users/api_profile
        profile = self._safe_get(ALLOWED_PATH_PROFILE)

        # Verify exact team ID
        if profile.get("team_id") != self.expected_team_id:
            raise ApolloStopError("account_identity_mismatch")

        # Verify normalized account email (local part exact, domain case-insensitive)
        profile_email = profile.get("email")
        if type(profile_email) is not str:
            raise ApolloStopError("account_identity_mismatch")
        try:
            norm_profile_email = _email(profile_email)
        except ApolloStopError:
            raise ApolloStopError("account_identity_mismatch") from None

        if norm_profile_email != self.expected_account_email:
            raise ApolloStopError("account_identity_mismatch")

        # Validate profile user ID
        _id(profile.get("id"))

        # 4. GET /api/v1/contacts/{validated contact_id}
        contact_path = ALLOWED_PATH_CONTACTS_PREFIX + valid_contact_id
        contact_response = self._safe_get(contact_path)

        # 5. Pass complete response directly to observe_sequence_finish
        # observe_sequence_finish handles payload structure, email/id checks and status decoding
        return observe_sequence_finish(
            contact_response,
            expected_contact_id=valid_contact_id,
            expected_contact_email=valid_contact_email,
            expected_sequence_id=valid_sequence_id,
        )
