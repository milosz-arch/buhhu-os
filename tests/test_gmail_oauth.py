import json
from unittest.mock import Mock, patch
import pytest
from buhhu.integrations import gmail_oauth as oauth

@pytest.fixture
def client_file(tmp_path):
    p=tmp_path/'client.json'
    p.write_text(json.dumps({'installed':{'client_id':'fictional.apps.googleusercontent.com','client_secret':'fictional','auth_uri':'https://accounts.google.com/o/oauth2/auth','token_uri':oauth.TOKEN_URI}}))
    return p

@pytest.mark.parametrize('scope',[None,[],['https://mail.google.com/'],[oauth.SCOPE,'extra']])
def test_rejects_unverified_or_broader_scope(scope):
    with pytest.raises(oauth.GmailOAuthError): oauth._check_scope(scope)

@pytest.mark.parametrize('field,value',[('auth_uri',[]),('token_uri','https://evil.invalid'),('client_id','bad'),('client_secret','bad\n')])
def test_rejects_invalid_client(client_file,field,value):
    data=json.loads(client_file.read_text()); data['installed'][field]=value
    client_file.write_text(json.dumps(data))
    with pytest.raises(oauth.GmailOAuthError): oauth._read_config(client_file)

def test_connect_uses_only_readonly_pkce_and_loopback(client_file,tmp_path):
    creds=Mock(granted_scopes=[oauth.SCOPE])
    with patch.object(oauth.InstalledAppFlow,'from_client_config') as factory, patch.object(oauth,'_save',return_value={'ready':True}) as save:
        factory.return_value.run_local_server.return_value=creds
        assert oauth.connect_gmail(client_file,expected_email='owner@company.invalid',path=tmp_path/'token')=={'ready':True}
        assert factory.call_args.kwargs=={'scopes':[oauth.SCOPE],'autogenerate_code_verifier':True}
        kw=factory.return_value.run_local_server.call_args.kwargs
        assert kw['host']==kw['bind_addr']=='127.0.0.1'
        assert kw['port']==0 and kw['authorization_prompt_message'] is None
        assert kw['access_type']=='offline'
        save.assert_called_once()

def test_broader_consent_not_saved(client_file):
    with patch.object(oauth.InstalledAppFlow,'from_client_config') as factory, patch.object(oauth,'_save') as save:
        factory.return_value.run_local_server.return_value.granted_scopes=[oauth.SCOPE,'extra']
        with pytest.raises(oauth.GmailOAuthError): oauth.connect_gmail(client_file,expected_email='owner@company.invalid')
        save.assert_not_called()

def test_wrong_identity_not_saved(tmp_path):
    with patch.object(oauth,'_identity',side_effect=ValueError('mismatch')),patch.object(oauth,'_atomic_write') as write:
        with pytest.raises(ValueError): oauth._save(Mock(), 'owner@company.invalid',tmp_path/'token')
        write.assert_not_called()

def test_storage_is_encrypted_and_bound_to_identity(tmp_path):
    creds=Mock(refresh_token='fictional-refresh')
    creds.to_json.return_value=json.dumps({'token':'fictional-token','scopes':[oauth.SCOPE]})
    with patch.object(oauth,'_identity',return_value='owner@company.invalid'),patch.object(oauth,'_transform',return_value=b'encrypted') as protect,patch.object(oauth,'_atomic_write') as write:
        result=oauth._save(creds,'owner@company.invalid',tmp_path/'token')
        saved=json.loads(protect.call_args.args[0])
        assert saved['mailbox']=='owner@company.invalid'
        assert saved['granted_scope']==oauth.SCOPE
        assert write.call_args.args[1]==b'encrypted'
        assert result['mail_read'] is False

def test_provider_errors_not_printed(client_file,capsys):
    with patch.object(oauth,'connect_gmail',side_effect=Exception('secret callback code')):
        assert oauth.main(['--client-file',str(client_file),'--email','owner@company.invalid'])==2
        assert 'secret' not in capsys.readouterr().out
