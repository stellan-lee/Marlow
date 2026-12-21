from unittest.mock import Mock
import pytest
from gateway.feishu_team_docs import TeamDocs, _url

URL = 'https://example.feishu.cn/docx/Document123'

@pytest.fixture
def docs(tmp_path, monkeypatch):
    docs = TeamDocs(tmp_path, 'app', 'chat')
    monkeypatch.setattr(docs, '_owner', lambda uid: uid == 'owner')
    monkeypatch.setattr(docs, '_fetch', Mock(return_value=('Report', 'Shared body')))
    return docs

def test_explicit_owner_grants_and_revocation(docs):
    assert docs.command('member', 'hello') is None
    assert '本人' in docs.command('member', '共享文档 ' + URL)
    docs._fetch.assert_not_called()
    assert docs.context('body') == []
    assert '已共享' in docs.command('owner', '共享文档 ' + URL)
    assert docs.context('body')[0]['text'] == 'Shared body'
    assert 'Shared body' not in docs.path.read_text()
    assert '已取消' in docs.command('owner', '取消共享 ' + URL)
    assert docs.context('body') == []

def test_permission_rechecked_each_query_and_scope(docs):
    docs.command('owner', '共享文档 ' + URL)
    assert docs.context('body')
    docs._fetch.side_effect = PermissionError
    assert docs.context('body') == []
    assert TeamDocs(docs.home, 'other', 'chat').context('body') == []
    assert TeamDocs(docs.home, 'app', 'other').context('body') == []

@pytest.mark.parametrize('url', ['http://x.feishu.cn/docx/Document123', 'https://feishu.cn.evil.test/docx/Document123', 'https://x.feishu.cn:443/docx/Document123', 'https://x.feishu.cn/docx/../secret', URL+'?token=secret', 'https://user:pass@x.feishu.cn/docx/Document123'])
def test_reject_urls(url):
    with pytest.raises(ValueError): _url(url)

def test_bot_only_raw_doc_and_wiki(docs, monkeypatch):
    monkeypatch.undo()
    responses = iter([{'node': {'obj_type':'docx','obj_token':'Document123'}}, {'document':{'title':'Live'}}, {'content':'Current body'}])
    docs._get = Mock(side_effect=lambda *a: next(responses))
    assert docs._fetch('https://x.feishu.cn/wiki/WikiNode123') == ('Live', 'Current body')
    assert docs._get.call_args.args == ('/open-apis/docx/v1/documents/Document123/raw_content',)

def test_pinned_account(docs, monkeypatch):
    monkeypatch.undo()
    from agent import personal_docs
    docs._identity = lambda: ('profile', {})
    expected = personal_docs._digest(__import__('json').dumps(['app','owner','profile']))
    monkeypatch.setattr(personal_docs, '_account', lambda p: (expected,'owner'))
    monkeypatch.setattr(personal_docs, '_load', lambda h: {'account':expected})
    assert docs._owner('owner') and not docs._owner('member')
    monkeypatch.setattr(personal_docs, '_load', lambda h: {'account':'changed'})
    assert not docs._owner('owner')

def test_bound_context_and_tail_match(docs):
    docs.command('owner','共享文档 '+URL)
    docs._fetch.return_value = ('Title','x'*20000+'needle here')
    context = docs.context('needle')
    assert 'needle' in context[0]['text']
    assert sum(len(r['text']) for r in context)<=16000

def test_get_enforces_bot_envelope_and_account(docs, monkeypatch):
    from agent import personal_docs
    docs._identity = lambda: ('profile', {})
    cli = Mock(return_value={'ok':True,'identity':'bot','data':{'content':'safe'}})
    monkeypatch.setattr(personal_docs,'_cli',cli)
    assert docs._get('/open-apis/docx/v1/documents/Document123/raw_content') == {'content':'safe'}
    args = cli.call_args.args
    assert args[:4] == ('api','GET','/open-apis/docx/v1/documents/Document123/raw_content','--as')
    assert args[4] == 'bot'
    cli.return_value = {'ok':True,'identity':'user','data':{'content':'private'}}
    with pytest.raises(PermissionError): docs._get('/unused')

def test_changed_cli_app_is_rejected(docs, monkeypatch):
    from agent import personal_docs
    monkeypatch.setattr(docs,'_profile',lambda:'profile')
    monkeypatch.setattr(personal_docs,'_cli',lambda *args: {'appId':'different'})
    with pytest.raises(PermissionError): docs._identity()

def test_symlink_store_rejected(docs, tmp_path):
    docs.path.parent.mkdir()
    target=tmp_path/'other.json'
    target.write_text('[]')
    docs.path.symlink_to(target)
    assert docs.context('anything') == []
    assert '未能完成' in docs.command('owner','共享文档 '+URL)
    assert target.read_text() == '[]'


def test_chinese_question_finds_passage_near_end(docs):
    docs.command("owner", "共享文档 " + URL)
    docs._fetch.return_value = ("门店", "门店网关概要" + "其他事项。" * 8000 + "门店网关验收地点是星光会议室")
    assert "星光会议室" in docs.context("门店网关验收地点在哪里")[0]["text"]
