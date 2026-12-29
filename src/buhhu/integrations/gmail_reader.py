"""Identity-bound, GET-only Gmail transport. OAuth provisioning is separate."""
from dataclasses import dataclass
import http.client
import json
from urllib.parse import quote, urlencode

from .gmail_read_collector import collect_gmail_read_batch, _validate_collection_arguments


class GmailReadError(ValueError):
    def __init__(self, code, *, retry_after=None):
        self.code = code
        self.retry_after = retry_after
        super().__init__(code)


def _ascii(value, maximum, *, spaces=False):
    if (type(value) is not str or not 1 <= len(value) <= maximum or not value.isascii()
            or value != value.strip() or any(ord(c) < 32 or ord(c) == 127 for c in value)
            or (not spaces and any(c.isspace() for c in value))):
        raise GmailReadError('invalid_configuration')
    return value


def _email(value):
    value = _ascii(value, 200)
    if value.count('@') != 1 or not all(value.split('@')):
        raise GmailReadError('invalid_mailbox_identity')
    return value


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON field')
        result[key] = value
    return result


class GmailReader:
    def __init__(self, access_token, *, expected_email, query):
        self._token = _ascii(access_token, 8192)
        self.expected_email = _email(expected_email)
        if (type(query) is not str or not query.strip() or len(query) > 2000
                or any(ord(c) < 32 or ord(c) == 127 for c in query)):
            raise GmailReadError('explicit_query_required')
        self.query = query
        self._verified = False

    def _get(self, path, *, limit):
        connection = None
        try:
            connection = http.client.HTTPSConnection('gmail.googleapis.com', timeout=10)
            connection.request('GET', path, headers={'Authorization': 'Bearer ' + self._token,
                                                    'Accept': 'application/json'})
            response = connection.getresponse()
            if response.status != 200:
                code = {401: 'unauthorized', 403: 'forbidden', 404: 'not_found',
                        429: 'rate_limited'}.get(response.status, 'provider_error')
                # Do not expose URLs, response bodies, OAuth details or request IDs.
                retry = response.getheader('Retry-After')
                if type(retry) is not str or len(retry) > 200 or any(ord(c) < 32 or ord(c) == 127 for c in retry):
                    retry = None
                raise GmailReadError(code, retry_after=retry)
            raw = response.read(limit + 1)
            if len(raw) > limit:
                raise GmailReadError('response_too_large')
            try:
                result = json.loads(raw, object_pairs_hook=_unique_object)
            except (ValueError, UnicodeError, RecursionError):
                raise GmailReadError('invalid_response') from None
            if type(result) is not dict:
                raise GmailReadError('invalid_response')
            return result
        except (OSError, http.client.HTTPException):
            raise GmailReadError('connection_failed') from None
        finally:
            if connection is not None:
                connection.close()

    def verify_mailbox(self):
        # Revalidate at the beginning of each batch, including after prior success.
        self._verified = False
        profile = self._get('/gmail/v1/users/me/profile', limit=65536)
        actual = profile.get('emailAddress')
        try:
            actual = _email(actual)
        except GmailReadError:
            raise GmailReadError('mailbox_identity_mismatch') from None
        if actual.casefold() != self.expected_email.casefold():
            raise GmailReadError('mailbox_identity_mismatch')
        self._verified = True
        return actual.casefold()

    def _require_identity(self):
        if not self._verified:
            raise GmailReadError('mailbox_not_verified')

    def verify_mailbox_exact(self):
        """Strict identity boundary: local part exact, domain case insensitive."""
        self._verified = False
        profile = self._get('/gmail/v1/users/me/profile', limit=65536)
        try:
            actual = _email(profile.get('emailAddress'))
            local, domain = actual.split('@')
            expected_local, expected_domain = self.expected_email.split('@')
            if local != expected_local or domain.lower() != expected_domain.lower():
                raise GmailReadError('mailbox_identity_mismatch')
        except (GmailReadError, ValueError, AttributeError):
            raise GmailReadError('mailbox_identity_mismatch') from None
        self._verified = True
        return local + '@' + domain.lower()

    def list_messages(self, *, page_token=None, max_results=100):
        self._require_identity()
        if type(max_results) is not int or not 1 <= max_results <= 100:
            raise GmailReadError('invalid_argument')
        params = {'maxResults': str(max_results), 'q': self.query}
        if page_token is not None:
            params['pageToken'] = _ascii(page_token, 2048, spaces=True)
        return self._get('/gmail/v1/users/me/messages?' + urlencode(params), limit=262144)

    def get_raw_message(self, *, message_id):
        self._require_identity()
        message_id = _ascii(message_id, 200, spaces=True)
        if message_id in ('.', '..'):
            raise GmailReadError('invalid_argument')
        path = '/gmail/v1/users/me/messages/' + quote(message_id, safe='') + '?format=raw'
        result = self._get(path, limit=3 * 1024 * 1024)
        if result.get('id') != message_id:
            raise GmailReadError('message_identity_mismatch')
        return result

    def get_thread_minimal(self, *, thread_id):
        """Message IDs and labels of one known thread; no bodies or headers."""
        self._require_identity()
        thread_id = _ascii(thread_id, 200, spaces=True)
        if thread_id in ('.', '..'):
            raise GmailReadError('invalid_argument')
        path = '/gmail/v1/users/me/threads/' + quote(thread_id, safe='') + '?format=minimal'
        result = self._get(path, limit=262144)
        messages = result.get('messages')
        if result.get('id') != thread_id or type(messages) is not list or not 1 <= len(messages) <= 100:
            raise GmailReadError('thread_identity_mismatch')
        items = []
        for message in messages:
            labels = message.get('labelIds', []) if type(message) is dict else None
            if (type(message) is not dict or message.get('threadId') != thread_id
                    or type(labels) is not list or any(type(v) is not str for v in labels)):
                raise GmailReadError('thread_identity_mismatch')
            items.append(dict(id=_ascii(message.get('id'), 200, spaces=True), labels=tuple(labels)))
        if len({item['id'] for item in items}) != len(items):
            raise GmailReadError('thread_identity_mismatch')
        return items


@dataclass(frozen=True)
class ReadIngestReceipt:
    ingestion: object
    next_page_token: str | None
    pages_read: int
    listing_complete: bool


def read_into_store(reader, store, actor, *, page_token=None, max_pages=3, max_messages=100):
    """Read outside the DB transaction, then atomically stage provider evidence.

    The returned transient page token is NOT an automatically advanced durable
    checkpoint or proof that business reply handling/stop propagation completed.
    """
    store.tasks._owner(actor)  # Unauthorized callers must trigger no provider I/O.
    _validate_collection_arguments(page_token, max_pages, max_messages)
    mailbox_id = reader.verify_mailbox()
    collected = collect_gmail_read_batch(reader, page_token=page_token,
                                         max_pages=max_pages, max_messages=max_messages)
    responses = [dict(id=item.message_id, threadId=item.thread_id, raw=item.raw)
                 for item in collected.messages]
    receipt = store.ingest_gmail_batch(actor, mailbox_id=mailbox_id, responses=responses)
    return ReadIngestReceipt(receipt, collected.next_page_token,
                             collected.pages_read, collected.complete)
