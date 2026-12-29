"""Owner-only persistence of observed identities and routing from that ledger.
No send authority, automatic classification, approval promotion or sequence changes.
Supplied evidence must originate from trusted account-bound transport wiring.
"""
from psycopg.types.json import Jsonb
from ..core import Conflict, InvalidInput
from ..db import connect
from ..integrations.apollo_sent_identity import observe_sent_identity
from .inbound_store import InboundStore

class OutboundIdentityStore:
    def __init__(self, bd):
        self.bd=bd

    def record(self, actor, message_id, *, version, **evidence):
        self.bd._owner(actor)
        observed=observe_sent_identity(**evidence)
        if observed['status']!='identity_observed':
            raise InvalidInput('Outbound identity evidence held')
        expected=evidence['expected']
        with connect(self.bd.database_url) as conn:
            company,message,submitted=self.bd._message(conn,message_id,version=version)
            # Serialize immutable version bindings and provider-identity collisions.
            conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',('outbound-identity-ledger',))
            payload=submitted['payload']
            if payload['sender']!=expected.sender or payload['recipient']!=expected.recipient:
                raise Conflict('Observed envelope differs from Core version')
            entry=dict(mailbox_id=expected.sender,company_id=str(company['id']),
                contact_id=str(message['contact_id']),message_id=str(message['id']),
                message_version=version,recipient=expected.recipient,
                provider_thread_id=observed['gmail_thread_id'],rfc_message_id=observed['rfc_message_id'])
            previous=conn.execute('SELECT * FROM outbound_identity_observations WHERE message_id=%s AND version=%s',(message['id'],version)).fetchone()
            if previous:
                if previous['evidence']!=observed or previous['routing_entry']!=entry:
                    raise Conflict('Immutable outbound identity differs')
                return observed
            collision=conn.execute('SELECT 1 FROM outbound_identity_observations WHERE mailbox_id=%s AND gmail_message_id=%s',(expected.sender,observed['gmail_message_id'])).fetchone()
            if collision:raise Conflict('Provider identity already bound')
            conn.execute('INSERT INTO outbound_identity_observations(message_id,version,mailbox_id,gmail_message_id,evidence,routing_entry) VALUES(%s,%s,%s,%s,%s,%s)',(message['id'],version,expected.sender,observed['gmail_message_id'],Jsonb(observed),Jsonb(entry)))
            self.bd._audit(conn,company['id'],actor,'outbound_identity_observed',None,'observed','Cross-provider identity recorded; no send or business state change',message_id=message['id'],version=version,raw_sha256=observed['raw_sha256'])
            return observed

    def route_reply(self, actor, *, event_key):
        self.bd._owner(actor)
        with connect(self.bd.database_url) as conn:
            rows=conn.execute('SELECT routing_entry FROM outbound_identity_observations ORDER BY message_id,version LIMIT 1001').fetchall()
        if len(rows)>1000:raise InvalidInput('Routing ledger requires bounded selection')
        return InboundStore(self.bd.tasks).propose_reply_route(actor,event_key=event_key,
            outbound_index=[r['routing_entry'] for r in rows])
