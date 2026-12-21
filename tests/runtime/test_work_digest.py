"""Sharing accepts work paraphrases and fails closed before any persistence."""

from unittest.mock import Mock

import pytest

from agent.work_digest import summarize

SOURCE = '记一下小松的问题，门店网关重复掉线，周五需要复测'
SUMMARY = '小松反馈门店网关反复断线，计划周五复测。'


@pytest.fixture
def inference(monkeypatch, tmp_path):
    monkeypatch.setenv('MARLOW_HOME', str(tmp_path))
    mock = Mock(side_effect=[
        {'eligible': True, 'summary': SUMMARY, 'evidence': '门店网关重复掉线，周五需要复测'},
        {'approved': True},
    ])
    monkeypatch.setattr('agent.personal_inference.infer_json', mock)
    return mock


def test_shareable_work_issue_has_independent_review_and_no_storage(inference, tmp_path):
    before = set(tmp_path.rglob("*"))
    assert summarize(tmp_path, SOURCE) == SUMMARY
    assert inference.call_count == 2
    assert SUMMARY in inference.call_args.args[1]
    assert set(tmp_path.rglob("*")) == before


@pytest.mark.parametrize('text', [
    '小松的工资预算需要调整，这是保密工作', '项目密码是某个测试值',
    '门店网关周五可以复测吗？', '门店网关可能明天修好',
    '私人项目问题仅限我知道', '项目联系人是 foo@example.test',
    '项目链接 https://example.test/private', '项目联系号码 00000000000',
    '小松绩效不好导致项目延期', '> 转发聊天：项目周五复测',
    'The private project has an issue.', 'The project budget is confidential.',
    'Maybe the gateway is fixed.', '我的家庭最近出了问题', '', None,
])
def test_sensitive_and_nonfactual_input_never_sent(inference, tmp_path, text):
    assert summarize(tmp_path, text) == ''
    inference.assert_not_called()


@pytest.mark.parametrize('result', [
    {'eligible': False, 'summary': '', 'evidence': ''},
    {'eligible': True, 'summary': SUMMARY, 'evidence': '没有这样的原文'},
    {'eligible': True, 'summary': SOURCE, 'evidence': SOURCE[3:]},
    {'eligible': True, 'summary': '门店网关重复掉线，周五需要复测。', 'evidence': SOURCE[3:]},
    {'eligible': True, 'summary': '小松的项目密码是绝密数据', 'evidence': SOURCE[3:]},
    {'eligible': True, 'summary': SUMMARY, 'evidence': ''},
    {'eligible': True, 'summary': '项目已部署' * 150, 'evidence': SOURCE[3:]},
    {'eligible': True, 'summary': None, 'evidence': SOURCE[3:]},
    None,
])
def test_malformed_unsupported_or_raw_output_rejected(inference, tmp_path, result):
    inference.side_effect = [result]
    assert summarize(tmp_path, SOURCE) == ''
    assert inference.call_count == 1


@pytest.mark.parametrize('check', [{'approved': False}, {'approved': 'true'}, None, {}])
def test_reviewer_must_approve(inference, tmp_path, check):
    inference.side_effect = [
        {'eligible': True, 'summary': SUMMARY, 'evidence': SOURCE[3:]}, check,
    ]
    assert summarize(tmp_path, SOURCE) == ''


@pytest.mark.parametrize('stage', [0, 1])
def test_inference_error_is_not_exposed(inference, tmp_path, stage):
    valid = {'eligible': True, 'summary': SUMMARY, 'evidence': SOURCE[3:]}
    inference.side_effect = ([valid] if stage else []) + [RuntimeError('private source')]
    assert summarize(tmp_path, SOURCE) == ''


def test_english_work_record(inference, tmp_path):
    source = 'The gateway task is ready for testing on Friday.'
    summary = 'Gateway testing is planned for Friday.'
    inference.side_effect = [
        {'eligible': True, 'summary': summary, 'evidence': source}, {'approved': True},
    ]
    assert summarize(tmp_path, source) == summary
