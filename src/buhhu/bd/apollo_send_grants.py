"""Explicit exact-review release authorization, with caller-selected expiry.
No default duration or network effects. Revocation cannot undo submitted mail.
"""
from ..core import Conflict,InvalidInput,NotFound,task_uuid,utc_datetime
from ..db import connect
from .service import digest

class ApolloSendGrants:
    def __init__(self,tasks):self.tasks=tasks

    def grant(self,actor,review_id,*,expected_digest,expires_at):
        self.tasks._owner(actor);review_id=task_uuid(review_id)
        expiry=utc_datetime(expires_at)
        if expiry is None:raise InvalidInput('Explicit expiry required')
        with connect(self.tasks.database_url) as conn:
            row=conn.execute('SELECT * FROM apollo_draft_reviews WHERE id=%s FOR UPDATE',(review_id,)).fetchone()
            if not row:raise NotFound('Draft review not found')
            if (row['decision']!='approve' or row['digest']!=expected_digest
                    or digest(row['snapshot'])!=expected_digest):raise Conflict('Exact review not approved')
            if not conn.execute('SELECT %s > clock_timestamp() AS valid',(expiry,)).fetchone()['valid']:
                raise InvalidInput('Future expiry required')
            if conn.execute('SELECT 1 FROM apollo_send_attempts WHERE review_id=%s',(review_id,)).fetchone():
                raise Conflict('Attempt already exists')
            old=conn.execute('SELECT * FROM apollo_send_grants WHERE review_id=%s',(review_id,)).fetchone()
            if old:raise Conflict('Release grant already exists; never reset it')
            conn.execute('INSERT INTO apollo_send_grants(review_id,review_digest,owner_id,expires_at) VALUES(%s,%s,%s,%s)',(review_id,expected_digest,actor.label,expiry))
            self.tasks.using(conn)._event(conn,actor,'apollo_release_granted',None,'authorized','Explicit owner release for exact review until chosen expiry',details={'review_id':str(review_id),'digest':expected_digest,'expires_at':expiry.isoformat()})
            return {'review_id':str(review_id),'expires_at':expiry.isoformat(),'sent':False}

    def get(self,actor,review_id):
        self.tasks._owner(actor);review_id=task_uuid(review_id)
        with connect(self.tasks.database_url) as conn:
            row=conn.execute('SELECT *,expires_at>clock_timestamp() AS valid FROM apollo_send_grants WHERE review_id=%s',(review_id,)).fetchone()
            if not row:return None
            return dict(expires_at=row['expires_at'].isoformat(),revoked=row['revoked_at'] is not None,active=row['valid'] and row['revoked_at'] is None)

    def revoke(self,actor,review_id):
        self.tasks._owner(actor);review_id=task_uuid(review_id)
        with connect(self.tasks.database_url) as conn:
            # Same review lock order as execution and grant creation.
            row=conn.execute('SELECT id FROM apollo_draft_reviews WHERE id=%s FOR UPDATE',(review_id,)).fetchone()
            if not row:raise NotFound('Draft review not found')
            grant=conn.execute('SELECT * FROM apollo_send_grants WHERE review_id=%s FOR UPDATE',(review_id,)).fetchone()
            if not grant:raise NotFound('Release grant not found')
            conn.execute('UPDATE apollo_send_grants SET revoked_at=COALESCE(revoked_at,clock_timestamp()) WHERE review_id=%s',(review_id,))
            attempted=bool(conn.execute('SELECT 1 FROM apollo_send_attempts WHERE review_id=%s',(review_id,)).fetchone())
            self.tasks.using(conn)._event(conn,actor,'apollo_release_revoked','authorized','revoked','Release revoked; already submitted mail cannot be recalled',details={'review_id':str(review_id),'attempt_exists':attempted})
            return {'review_id':str(review_id),'revoked':True,'attempt_exists':attempted,'recall_confirmed':False}
