"""Body-only HTML for Apollo-managed signatures; no sending or signature mutation.

Callers pass the message paragraphs excluding a manual signature/footer. The
provider-saved complete body, including Apollo signature/opt-out, is a separate
snapshot that must be reviewed; never approve only this input fragment.
"""
from html import escape
from .apollo_sequence_stop import ApolloStopError


def render_body_only(paragraphs):
    if type(paragraphs) is not tuple or not 1<=len(paragraphs)<=100:
        raise ApolloStopError('invalid_body_paragraphs')
    if any(type(p) is not str or not p or len(p)>100000 or any(ord(c)<32 and c not in '\n\t' for c in p) for p in paragraphs):
        raise ApolloStopError('invalid_body_paragraphs')
    if sum(map(len,paragraphs))>100000:raise ApolloStopError('invalid_body_paragraphs')
    return ''.join('<p>'+escape(p,quote=True).replace('\n','<br>')+'</p>' for p in paragraphs)
