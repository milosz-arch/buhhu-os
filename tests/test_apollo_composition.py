import pytest
from buhhu.integrations.apollo_composition import render_body_only
from buhhu.integrations.apollo_sequence_stop import ApolloStopError


def test_escapes_body_without_injecting_or_stripping_signature():
    assert render_body_only(('Hello <buyer>\nA & B','Next'))=='<p>Hello &lt;buyer&gt;<br>A &amp; B</p><p>Next</p>'


@pytest.mark.parametrize('value',[[],(),('Hi',None),('',),('bad\x00',)])
def test_bad_body_rejected(value):
    with pytest.raises(ApolloStopError):render_body_only(value)
