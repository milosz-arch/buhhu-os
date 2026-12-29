"""Bounded one-shot Gmail intake into existing Core evidence storage.

No daemon, send, label modification, business classification or checkpoint.
The CLI defaults to profile-only; --stage explicitly enables evidence intake.
"""
from dataclasses import dataclass
import argparse
import json
import os

from ..core import TaskService
from ..bd.inbound_store import InboundStore
from .gmail_oauth import load_gmail_credentials
from .gmail_reader import GmailReader, read_into_store
from .gmail_read_collector import _validate_collection_arguments


@dataclass(frozen=True)
class GmailIntakeResult:
    receipt: object

    def summary(self):
        receipt = self.receipt
        evidence = receipt.ingestion
        holds = len(evidence.rejected_keys) + len(evidence.conflict_fingerprints) + len(evidence.held_keys)
        return {
            'provider': 'gmail',
            'status': 'evidence_staged_with_holds' if holds else 'evidence_staged',
            'inserted': len(evidence.inserted_keys),
            'duplicates': len(evidence.duplicate_keys),
            'parse_rejected': len(evidence.rejected_keys),
            'content_conflicts': len(evidence.conflict_fingerprints),
            'held': len(evidence.held_keys),
            'core_tasks_created': len(evidence.created_task_ids),
            'pages_read': receipt.pages_read,
            'listing_complete': receipt.listing_complete,
            'has_continuation': receipt.next_page_token is not None,
            'business_processed': False,
            'sending_enabled': False,
            'polling_enabled': False,
            'durable_checkpoint_advanced': False,
        }


def stage_gmail_once(store, actor, *, expected_email, query, max_messages=10,
                     max_pages=1, page_token=None, credential_loader=None):
    """Fetch a bounded batch outside DB, then atomically stage raw evidence/tasks.

    The caller retains any continuation in memory via result.receipt. It is not
    proof of business handling and is not emitted into logs by summary(). Owner,
    query and bounds are validated before credential access or provider I/O.
    """
    store.tasks._owner(actor)
    _validate_collection_arguments(page_token, max_pages, max_messages)
    # The reader constructor validates identity/query without connecting.
    GmailReader('configuration-check', expected_email=expected_email, query=query)
    loader = credential_loader or load_gmail_credentials
    credentials = loader(expected_email=expected_email)
    reader = GmailReader(credentials.token, expected_email=expected_email, query=query)
    receipt = read_into_store(reader, store, actor, page_token=page_token,
                              max_pages=max_pages, max_messages=max_messages)
    return GmailIntakeResult(receipt)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Profile check or bounded read-only Gmail evidence intake')
    parser.add_argument('--email', required=True)
    parser.add_argument('--query', help='Explicit Gmail search; required with --stage; never printed')
    parser.add_argument('--stage', action='store_true', help='Fetch RAW and store evidence; no sending or business handling')
    parser.add_argument('--max-messages', type=int, default=10)
    parser.add_argument('--max-pages', type=int, default=1)
    args = parser.parse_args(argv)
    try:
        if not args.stage:
            load_gmail_credentials(expected_email=args.email)
            result = {'provider': 'gmail', 'status': 'saved_identity_verified',
                      'mail_read': False, 'polling_enabled': False}
        else:
            if not os.environ.get('DATABASE_URL'):
                raise ValueError('database_required')
            tasks = TaskService(os.environ['DATABASE_URL'], owner_id=os.environ.get('BUHHU_OWNER_ID', 'buhhu'))
            from ..core import Actor
            result = stage_gmail_once(InboundStore(tasks), Actor(tasks.owner_id, 'human'),
                expected_email=args.email, query=args.query, max_messages=args.max_messages,
                max_pages=args.max_pages).summary()
    except Exception:
        # Provider/DB exceptions can contain tokens, DSNs, subjects or URLs.
        # Never claim rollback if a commit acknowledgement may have been lost.
        print(json.dumps({'provider': 'gmail', 'status': 'intake_not_confirmed',
                          'check_storage_before_retry': True, 'sending_enabled': False}))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
