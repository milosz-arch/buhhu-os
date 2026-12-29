"""Adversarial and failure-handling tests for ApolloRuntime.

Probes non-owner access failing before credential load, sender mismatch failing before credential load,
missing/corrupt/oversized protected credentials raising safe Forbidden without secret leakage,
invalid team/email configuration raising expected errors, credential failure preventing HTTP,
and verification that default ReviewServer has no executor.
"""

from unittest.mock import patch, Mock
import pytest

from buhhu.bd.apollo_runtime import ApolloRuntime, load_saved_key
from buhhu.bd.apollo_draft_reviews import ApolloDraftReviews
from buhhu.bd.review_server import ReviewServer
from buhhu.bd.service import BDService
from buhhu.core import Actor, Forbidden, InvalidInput
from buhhu.integrations.apollo_sequence_stop import ApolloStopError
from test_apollo_draft_reviews import E, payload


def test_non_owner_access_fails_before_credential_load(service, owner):
    stranger = Actor("stranger", "human")
    agent = Actor("buhhu", "agent")
    runtime = ApolloRuntime(service, expected_email=E.sender, team_id="5" * 24, send_policy=lambda **kw: True)
    source = service.create(owner, title="Source")["id"]
    
    from buhhu.bd.apollo_draft_reviews import ApolloDraftReviews
    reviews = ApolloDraftReviews(service)
    saved = reviews.prepare(owner, source_task_id=source, expected=E, provider_draft=payload())

    with patch("buhhu.bd.apollo_runtime.load_saved_key") as loader:
        for caller in (stranger, agent):
            with pytest.raises(Forbidden):
                runtime.run_once(caller, saved["review_id"], expected_digest=saved["digest"])
            with pytest.raises(Forbidden):
                runtime.observe(caller, saved["review_id"])
        loader.assert_not_called()


def test_sender_mismatch_fails_before_credential_load(service, owner):
    reviews = ApolloDraftReviews(service)
    source = service.create(owner, title="Source")["id"]
    saved = reviews.prepare(owner, source_task_id=source, expected=E, provider_draft=payload())

    runtime = ApolloRuntime(service, expected_email="wrong@company.invalid", team_id="5" * 24, send_policy=lambda **kw: True)

    with patch("buhhu.bd.apollo_runtime.load_saved_key") as loader:
        with pytest.raises(Forbidden, match="Runtime sender mismatch"):
            runtime.run_once(owner, saved["review_id"], expected_digest=saved["digest"])
        loader.assert_not_called()


def test_missing_corrupt_or_oversized_credential_raises_safe_forbidden_without_leakage(service, owner):
    reviews = ApolloDraftReviews(service)
    source = service.create(owner, title="Source")["id"]
    saved = reviews.prepare(owner, source_task_id=source, expected=E, provider_draft=payload())

    runtime = ApolloRuntime(service, expected_email=E.sender, team_id="5" * 24, send_policy=lambda **kw: True)

    with patch("buhhu.bd.apollo_runtime.load_saved_key", side_effect=Forbidden("Saved Apollo credential unavailable")) as loader:
        with pytest.raises(Forbidden) as exc:
            runtime.run_once(owner, saved["review_id"], expected_digest=saved["digest"])
        
        loader.assert_called_once()
        err_msg = str(exc.value)
        assert "secret" not in err_msg.lower()
        assert "key" not in err_msg.lower() or "credential" in err_msg.lower()
        assert "api_key" not in err_msg.lower()


def test_invalid_team_id_or_email_configuration_raises_validation_error(service, owner):
    with pytest.raises(ApolloStopError):
        ApolloRuntime(service, expected_email=E.sender, team_id="short-id")

    with pytest.raises(ApolloStopError):
        ApolloRuntime(service, expected_email="not-an-email", team_id="5" * 24, send_policy=lambda **kw: True)


def test_credential_failure_prevents_any_http_transport_calls(service, owner):
    reviews = ApolloDraftReviews(service)
    source = service.create(owner, title="Source")["id"]
    saved = reviews.prepare(owner, source_task_id=source, expected=E, provider_draft=payload())

    runtime = ApolloRuntime(service, expected_email=E.sender, team_id="5" * 24, send_policy=lambda **kw: True)

    with patch("buhhu.bd.apollo_runtime.load_saved_key", side_effect=Forbidden("Unavailable")), \
         patch("buhhu.integrations.apollo_mail_transport.ApolloMailTransport._request") as mock_req:
        with pytest.raises(Forbidden):
            runtime.run_once(owner, saved["review_id"], expected_digest=saved["digest"])
        mock_req.assert_not_called()


def test_default_review_server_has_no_executor(service, owner):
    bd = BDService(service.database_url, tasks=service)
    server = ReviewServer(bd)
    try:
        assert server.apollo_executor is None
    finally:
        server.server_close()



@pytest.mark.parametrize('case',['missing','oversized','corrupt'])
def test_actual_loader_failure_paths(case):
 with patch('buhhu.bd.apollo_runtime.APOLLO_KEY_PATH') as path, patch('buhhu.bd.apollo_runtime._transform') as decrypt:
  path.stat.return_value.st_size=70000 if case=='oversized' else 10
  path.read_bytes.return_value=b'protected'
  decrypt.return_value=b'not-json'
  if case=='missing':path.stat.side_effect=FileNotFoundError('private-secret')
  with pytest.raises(Forbidden,match='Saved Apollo credential unavailable') as err:
   load_saved_key(E.sender)
  assert 'private-secret' not in str(err.value)
  if case in ('missing','oversized'):decrypt.assert_not_called()
