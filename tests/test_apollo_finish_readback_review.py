from unittest.mock import Mock
import pytest
from buhhu.integrations.apollo_finish_readback import ApolloFinishReadback
from buhhu.integrations.apollo_sequence_stop import ApolloStopError


@pytest.mark.parametrize('failure',[ApolloStopError('PRIVATE TOKEN'),ValueError('PRIVATE TOKEN')])
def test_untrusted_transport_errors_are_redacted(failure):
    wire=Mock(side_effect=failure)
    reader=ApolloFinishReadback(wire,expected_account_email='owner@company.invalid',expected_team_id='1'*24,allow_reads=True)
    with pytest.raises(ApolloStopError) as error:
        reader.observe(contact_id='2'*24,contact_email='buyer@company.invalid',sequence_id='3'*24)
    assert str(error.value)=='transport_error'
    wire.assert_called_once()


def test_base_exception_is_not_swallowed():
    reader=ApolloFinishReadback(Mock(side_effect=SystemExit()),expected_account_email='owner@company.invalid',expected_team_id='1'*24,allow_reads=True)
    with pytest.raises(SystemExit):
        reader.observe(contact_id='2'*24,contact_email='buyer@company.invalid',sequence_id='3'*24)
