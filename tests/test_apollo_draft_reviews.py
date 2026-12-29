import pytest
from buhhu.bd.apollo_draft_reviews import ApolloDraftReviews
from buhhu.core import Conflict,Forbidden,Actor
from test_apollo_draft_check import E,payload

def test_saved_review_decision_and_fresh_provider_check(service,owner):
 source=service.create(owner,title='Provider draft context')['id']
 reviews=ApolloDraftReviews(service)
 saved=reviews.prepare(owner,source_task_id=source,expected=E,provider_draft=payload())
 assert saved['snapshot']['expectation']['body_html']==E.body_html
 assert saved['snapshot']['action']=='apollo.review_draft'
 with pytest.raises(Conflict):reviews.check_current(owner,saved['review_id'],provider_draft=payload())
 with pytest.raises(Conflict):reviews.decide(owner,saved['review_id'],expected_digest='a'*64,decision='approve',reason='Fixture')
 reviews.decide(owner,saved['review_id'],expected_digest=saved['digest'],decision='approve',reason='Exact fixture')
 assert reviews.check_current(owner,saved['review_id'],provider_draft=payload())['snapshot_matches']
 changed=payload();changed['emailer_message']['body_html']+='changed'
 with pytest.raises(Conflict):reviews.check_current(owner,saved['review_id'],provider_draft=changed)
 with pytest.raises(Conflict):reviews.decide(owner,saved['review_id'],expected_digest=saved['digest'],decision='approve',reason='Replay')
 assert reviews.get(owner,saved['review_id'])['send_authorized'] is False

def test_owner_only(service):
 with pytest.raises(Forbidden):ApolloDraftReviews(service).prepare(Actor('other','human'),source_task_id='bad',expected=E,provider_draft=payload())
