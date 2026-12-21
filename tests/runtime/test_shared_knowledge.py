"""Common knowledge sees authorized visible history with source withdrawals intact."""
import sqlite3
from unittest.mock import Mock

import pytest

from agent import shared_knowledge as sk


@pytest.fixture
def profile(tmp_path, monkeypatch):
    monkeypatch.setenv('MARLOW_HOME', str(tmp_path))
    monkeypatch.setattr(sk, '_notes', lambda h: {'notes': [], 'excluded': [], 'suppressed': []})
    db = sqlite3.connect(tmp_path/'state.db')
    db.executescript('''CREATE TABLE sessions(id TEXT PRIMARY KEY,source TEXT);
    CREATE TABLE messages(session_id TEXT,role TEXT,content TEXT,timestamp REAL,
    active INTEGER DEFAULT 1,compacted INTEGER DEFAULT 0,observed INTEGER DEFAULT 0,
    tool_calls TEXT,tool_name TEXT);''')
    yield tmp_path, db
    db.close()


def add(db, sid, source, text, role='user', **flags):
    db.execute('INSERT OR IGNORE INTO sessions VALUES (?,?)', (sid,source))
    values = {'session_id':sid,'role':role,'content':text,'timestamp':1800000000,**flags}
    db.execute('INSERT INTO messages('+','.join(values)+') VALUES ('+','.join('?' for _ in values)+')', list(values.values()))
    db.commit()


def test_all_channels_and_chinese_text(profile):
    home, db = profile
    for i, source in enumerate(['telegram','teams','feishu','cli','sdk']):
        add(db, str(i),source,f'门店网关复测安排在周五，第{i}项')
    result = sk.search_history(home,'门店网关何时复测',limit=10)
    assert len(result)==5
    assert all('周五' in r['text'] for r in result)
    assert all(set(r)=={'title','text'} for r in result)


@pytest.mark.parametrize('flags', [{'active':0},{'compacted':1,'role':'assistant'},{'observed':1},{'tool_calls':'[]'},{'tool_name':'terminal'},{'role':'tool'},{'role':'system'}])
def test_internal_or_hidden_messages_excluded(profile,flags):
    home,db=profile
    add(db,'hidden','telegram','Dashboard private hidden',**flags)
    assert sk.search_history(home,'Dashboard')==[]


def test_credentials_context_and_exclusion_registry(profile,monkeypatch):
    home,db=profile
    for sid,text in [('secret','Dashboard password is unknown'),('context','<profile-memory-context>Dashboard internal</profile-memory-context>'),('excluded','Dashboard removed'),('suppressed','Dashboard 周五交付')]:
        add(db,sid,'telegram',text)
    monkeypatch.setattr(sk,'_notes',lambda h:{'notes':[],'excluded':['excluded'],'suppressed':[sk.pm._fingerprint('Dashboard 周五交付')]})
    assert sk.search_history(home,'Dashboard')==[]


def test_progress_answer_ranked_before_repeated_questions(profile):
    home,db=profile
    for i in range(12):
        add(db,str(i),'telegram','我想知道 Example Console 的进展')
    add(db,'answer','telegram','Example Console 验收通过，周五交付。',role='assistant')
    rows=sk.search_history(home,'example console 进展',limit=3)
    assert '验收通过' in rows[0]['text']
    assert '可能过时' in rows[0]['title']


def test_long_chinese_report_keeps_matching_tail(profile):
    home,db=profile
    add(db,'tail','telegram','无关内容。'*4000+'门店网关验收地点是星光会议室')
    row=sk.search_history(home,'门店网关验收地点在哪里')[0]
    assert '星光会议室' in row['text'] and len(row['text'])<2500


def test_current_sources_and_history_fail_independently(profile,monkeypatch):
    from agent import personal_docs,personal_okr
    from marlow_cli.config import read_raw_config
    home,db=profile
    add(db,'history','telegram','Dashboard 已交付。')
    monkeypatch.setattr(personal_docs,'docs_snapshot',lambda *a,**kw:('Dashboard 索引资料','v'))
    monkeypatch.setattr(personal_okr,'okr_snapshot',Mock(side_effect=RuntimeError()))
    monkeypatch.setattr(sk,'_notes',lambda h:{'notes':[{'text':'Dashboard 使用蓝色主题'}],'excluded':[],'suppressed':[]})
    records=sk.evidence(home,'Dashboard')
    assert any('索引资料' in r['text'] for r in records)
    assert any('蓝色' in r['text'] for r in records)
    assert any('交付' in r['text'] for r in records)
    assert sum(len(r['text']) for r in records)<=20000


def test_read_only_missing_source_and_database(profile):
    home,db=profile
    add(db,'one','telegram','Dashboard 标题')
    before=(home/'state.db').read_bytes()
    assert sk.search_history(home,'Dashboard')
    assert before==(home/'state.db').read_bytes()
    assert sk.search_history(home/'missing','Dashboard')==[]
    assert not (home/'missing').exists()


def test_compacted_original_user_message_remains_searchable(profile):
    home,db=profile
    add(db,'old','telegram','Dashboard 最初要求周五验收',active=0,compacted=1)
    assert '周五' in sk.search_history(home,'Dashboard')[0]['text']


def test_native_confirmed_rules_scope_and_withdrawal(profile, monkeypatch):
    from types import SimpleNamespace
    from agent import personal_twin
    from marlow_twin import memory_backend
    home, _ = profile
    path=home/'twin.sqlite3'
    conn=sqlite3.connect(path)
    conn.executescript("CREATE TABLE twin_scope(singleton,project,format); INSERT INTO twin_scope VALUES(1,'team',1); CREATE TABLE twin_links(family);")
    conn.close()
    monkeypatch.setattr(personal_twin,'_config',lambda home:SimpleNamespace(database=path,project='team'))
    rule={'project':'team','kind':'procedure','task':'marlow.twin.render','origin':'["验收前", "紧急故障"]','instruction':'先核对设备清单','why':'避免遗漏'}
    rows=[{'family':'native','managed_project':'team','rule':__import__('json').dumps(rule)}]
    monkeypatch.setattr(memory_backend,'revisions',lambda *a,**k:rows)
    before=path.read_bytes()
    result=sk.confirmed_rules(home)
    assert len(result)==1 and '紧急故障' in result[0]['text']
    assert path.read_bytes()==before
    conn=sqlite3.connect(path)
    conn.execute("INSERT INTO twin_links VALUES('native')")
    conn.commit();conn.close()
    assert sk.confirmed_rules(home)==[]


def test_unknown_rule_scope_cannot_publish(profile,monkeypatch):
    from types import SimpleNamespace
    from agent import personal_twin
    home,_=profile
    path=home/'unknown.sqlite3'
    conn=sqlite3.connect(path)
    conn.executescript("CREATE TABLE twin_scope(singleton,project,format); INSERT INTO twin_scope VALUES(1,'another',1);")
    conn.close()
    monkeypatch.setattr(personal_twin,'_config',lambda home:SimpleNamespace(database=path,project='team'))
    assert sk.confirmed_rules(home)==[]
