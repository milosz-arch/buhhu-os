"""Independent end-to-end boundaries of offline inbound composition."""
import base64

import pytest

from buhhu.integrations.gmail_event_plan import InboundPlanError
from buhhu.integrations.gmail_raw_adapter import RawAdapterError
from buhhu.integrations.inbound_pipeline import prepare_gmail_batch


def response(identity, raw):
    return dict(id=identity, raw=base64.urlsafe_b64encode(raw).decode('ascii'))


def test_exact_eight_mib_batch_with_real_parser():
    header = b'Subject: fictional\r\n\r\n'
    raw = header + b'x' * (2 * 1024 * 1024 - len(header))
    plan = prepare_gmail_batch('inbox', [response(str(i), raw) for i in range(4)], {})
    assert len(plan.candidates) == 4
    assert not plan.rejected
    assert all(c.event.raw_message == raw for c in plan.candidates)


def test_exact_hundred_messages_with_real_parser():
    plan = prepare_gmail_batch('inbox', [response(str(i), b'Subject: fixture\r\n\r\nbody')
                                        for i in range(100)], {})
    assert len(plan.candidates) == 100


@pytest.mark.parametrize('failure', ['encoding', 'persisted', 'size'])
def test_invalid_complete_batch_never_parses_earlier_clean_mail(monkeypatch, failure):
    def forbidden(raw):
        raise AssertionError('MIME parse ran before whole-batch validation')
    monkeypatch.setattr('buhhu.integrations.inbound_pipeline.parse_inbound_email', forbidden)
    batch = [response('valid', b'Subject: fixture\r\n\r\nbody')]
    persisted = {}
    error = InboundPlanError
    if failure == 'encoding':
        batch.append(dict(id='bad', raw='!invalid'))
        error = RawAdapterError
    elif failure == 'persisted':
        persisted = {'gmail-inbound:invalid': 'a' * 64}
    else:
        batch.extend(response(str(i), b'x' * (2 * 1024 * 1024)) for i in range(4))
    with pytest.raises(error):
        prepare_gmail_batch('inbox', batch, persisted)
