"""Workspace presentation and authenticated query integration checks."""
import copy
from html.parser import HTMLParser
from urllib.parse import urlencode
import pytest
from buhhu.bd.decision_workspace import render_workspace
from buhhu.bd.review_server import render_review_document
from test_action_center_view import _make_valid_snapshot
from test_review_server import fake_server, bootstrap, request, form_for

class Tags(HTMLParser):
    def __init__(self): super().__init__(); self.elements=[]
    def handle_starttag(self,tag,attrs): self.elements.append((tag,dict(attrs)))

def test_language_only_changes_labels_never_email_payload():
    snap=_make_valid_snapshot(); original=copy.deepcopy(snap)
    for lang,label in [('pl','Zatwierdź wersję'),('en','Approve version')]:
        page=render_review_document(snap,{snap['items'][0]['task_id']},'safe',lang=lang,navigation=True)
        assert label in page and 'Hello World' in page and 'Fictional Subject' in page
        assert snap['items'][0]['message']['digest'] in page
        assert f'<html lang="{lang}">' in page
        assert page.index(label)<page.index('<pre class="email-body">')
    assert snap==original

def test_untrusted_content_cannot_add_elements_or_urls():
    snap=_make_valid_snapshot(); i=snap['items'][0]
    bad='</style><script>attack()</script><img src=x onerror=attack()>'
    for k in ('company_name','company_domain','contact_name','reason'): i[k]=bad
    i['message']['body']=bad; i['sources']=[{'reference':'javascript:attack()','note':bad}]
    parser=Tags();parser.feed(render_workspace(snap,navigation=True,query='" autofocus onfocus="attack()'))
    assert not any(tag in ('script','img','iframe','link') for tag,_ in parser.elements)
    assert not any(k.startswith('on') for _,attrs in parser.elements for k in attrs)
    assert not any(v.startswith('javascript:') for _,attrs in parser.elements for k,v in attrs.items() if k in ('src','href'))

def test_full_message_and_full_digest_no_generated_fit_or_integrity_claim():
    snap=_make_valid_snapshot(); snap['items'][0]['message']['body']='Line one\n\n  '+'x'*19000
    page=render_workspace(snap)
    assert snap['items'][0]['message']['body'] in page
    assert 'a'*64 in page and 'Brak zapisanej oceny dopasowania' in page
    assert 'Integralność payloadu potwierdzona' not in page
    assert '<form' not in page

@pytest.mark.parametrize('path',['/?lang=xx','/?lang=en&lang=pl','/?state=send','/?item=wrong','/?q='+('a'*201),'/?q=%00','/?actor=admin'])
def test_bad_presentation_queries_cannot_reach_decisions(fake_server,path):
    server,calls=fake_server;cookie=bootstrap(server)
    assert request(server,path=path,cookie=cookie)[0]==400
    assert calls==[]

def test_search_filters_and_language_stay_authenticated_and_read_only(fake_server):
    server,calls=fake_server
    assert request(server,path='/?lang=en')[0]==403
    cookie=bootstrap(server)
    status,headers,page=request(server,path='/?lang=en&q=ENGINEERING',cookie=cookie)
    assert status==200 and 'Approve version' in page and 'Example Engineering' in page
    assert "default-src 'none'" in headers['Content-Security-Policy']
    assert request(server,path='/?q=missing',cookie=cookie)[2].count('No cases')==0
    assert 'Brak wyników dla podanej frazy.' in request(server,path='/?q=missing',cookie=cookie)[2]
    assert 'action="/decision"' not in request(server,path='/?state=blocked',cookie=cookie)[2]
    assert calls==[]

def test_english_decision_uses_same_payload_and_preserves_language(fake_server):
    server,calls=fake_server;cookie=bootstrap(server);form=form_for(server,cookie)
    status,headers,_=request(server,'POST','/decision?lang=en',data=form,cookie=cookie,origin=server.origin)
    assert status==303 and headers['Location']=='/?lang=en'
    assert calls[0][1]['message_digest']==form['message_digest']
    assert 'Decision recorded.' in request(server,path='/?lang=en',cookie=cookie)[2]

def test_selected_card_cannot_borrow_other_cards_approval():
    snap=_make_valid_snapshot(); other=copy.deepcopy(snap['items'][0]);other['task_id']='00000000-0000-4000-8000-000000000009'
    other['company_name']='Other';snap['items'].append(other)
    page=render_review_document(snap,{snap['items'][0]['task_id']},'safe',selected=other['task_id'])
    assert 'action="/decision"' not in page
