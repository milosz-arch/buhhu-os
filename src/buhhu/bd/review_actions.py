"""Trusted-owner bridge from exact UI review context to existing BD decisions.

Not a web endpoint or authentication mechanism. Future HTTP/native UI callers
must authenticate separately and always pass all context fields. No send path,
parallel approval model or authority derived from snapshot text exists here.
"""

from ..core import InvalidInput


def submit_message_review(bd, actor, *, task_id, task_version, message_id,
                          message_version, message_digest, decision, reason):
    bd._owner(actor)
    if any(value is None for value in (task_id, task_version, message_id, message_version, message_digest)):
        raise InvalidInput('Complete review context is required')
    return bd.decide(
        actor, message_id, version=message_version, decision=decision, reason=reason,
        expected_task_id=task_id, expected_task_version=task_version, expected_digest=message_digest,
        expected_action='email.simulate_send',
    )
