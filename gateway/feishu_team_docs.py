"""Explicit group document grants, read afresh using the bound bot identity."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

from agent import personal_docs, personal_memory
from gateway.group_access import _secure_write


def _url(text):
    value = urlsplit(text)
    if (value.scheme != 'https' or not value.hostname
            or not value.hostname.endswith(('.feishu.cn', '.larksuite.com'))
            or value.username or value.password or value.port
            or value.query or value.fragment):
        raise ValueError('Invalid document URL')
    match = re.fullmatch(r'/(docx|wiki)/([A-Za-z0-9_-]{8,128})/?', value.path)
    if not match:
        raise ValueError('Unsupported document URL')
    return f'https://{value.hostname}/{match[1]}/{match[2]}', match[1], match[2]


class TeamDocs:
    def __init__(self, home, app, chat):
        if not app or not chat:
            raise ValueError('Missing team scope')
        self.home, self.app = Path(home), app
        scope = hashlib.sha256(json.dumps([app, chat]).encode()).hexdigest()
        self.path = self.home / 'feishu-team-docs' / (scope + '.json')

    def _profile(self):
        from marlow_cli.config import read_raw_config
        return personal_memory.settings(read_raw_config()).get('lark_profile', '')

    def _identity(self):
        profile = self._profile()
        status = personal_docs._cli('auth', 'status', '--json', *personal_docs._profile_args(profile))
        if status.get('appId') != self.app:
            raise PermissionError('Bot account changed')
        return profile, status

    def _owner(self, uid):
        profile, status = self._identity()
        current, owner = personal_docs._account(profile)
        return (owner == uid and current == personal_docs._load(self.home).get('account')
                and current == personal_docs._digest(json.dumps([self.app, uid, profile])))

    def _read(self):
        if self.path.is_symlink() or self.path.parent.is_symlink():
            raise PermissionError('Invalid document grant path')
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text())
        if not isinstance(data, list) or len(data) > 8:
            raise ValueError('Invalid grants')
        return [_url(value)[0] for value in data]

    def _save(self, urls):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.path.is_symlink() or self.path.parent.is_symlink():
            raise PermissionError('Invalid document grant path')
        _secure_write(self.path, json.dumps(urls, ensure_ascii=False))

    def _get(self, path, params=None):
        profile, _ = self._identity()
        args = ['api', 'GET', path, '--as', 'bot']
        if params:
            args += ['--params', json.dumps(params)]
        result = personal_docs._cli(*args, *personal_docs._profile_args(profile))
        if result.get('ok') is not True or result.get('identity') != 'bot':
            raise PermissionError('Bot cannot read document')
        return result['data']

    def _fetch(self, url):
        _, kind, token = _url(url)
        if kind == 'wiki':
            node = self._get('/open-apis/wiki/v2/spaces/get_node', {'token': token})['node']
            if node.get('obj_type') != 'docx':
                raise ValueError('Only Wiki documents are supported')
            token = node['obj_token']
            if not re.fullmatch(r'[A-Za-z0-9_-]{8,128}', token):
                raise ValueError('Invalid document token')
        document = self._get('/open-apis/docx/v1/documents/' + token)['document']
        body = self._get('/open-apis/docx/v1/documents/' + token + '/raw_content')['content']
        if not isinstance(body, str) or not isinstance(document.get('title'), str):
            raise ValueError('Invalid document response')
        return document['title'], body

    def command(self, uid, text):
        match = re.fullmatch(r'(共享文档|取消共享(?:文档)?)(?:\s+(.+))?', text.strip())
        listing = text.strip() in {'共享文档列表', '查看共享文档'}
        if not match and not listing:
            return None
        try:
            if listing:
                urls = self._read()
                return '\n'.join(urls) if urls else '本群尚未共享团队文档。'
            if not self._owner(uid):
                return '只有已绑定的本人能添加或取消团队文档共享。'
            if not match[2]:
                return '请发送「共享文档 飞书链接」或「取消共享 飞书链接」。'
            url, _, _ = _url(match[2])
            urls = self._read()
            if match[1].startswith('取消'):
                self._save([old for old in urls if old != url])
                return '已取消本群共享，后续回答不再引用该文档。'
            self._fetch(url)
            if url not in urls:
                if len(urls) >= 8:
                    return '本群已共享 8 份文档，请先取消不需要的文档。'
                self._save(urls + [url])
            return '已共享给本群，群成员可以查询这份文档。'
        except Exception:
            return '未能完成共享操作，请检查链接和机器人的文档读取权限。'

    def context(self, query):
        remaining = 16000
        try:
            urls = self._read()
        except Exception:
            return []
        if not urls:
            return []
        terms = personal_memory._terms(query[:160])
        cap = max(2000, remaining // len(urls))

        def read(url):
            try:
                title, body = self._fetch(url)
                # Score overlapping passages, including Chinese bigrams; an
                # early mention of the project need not contain the answer.
                offsets = range(0, max(1, len(body) - cap // 2), cap // 2)
                def score(pos):
                    passage = body[pos:pos + cap].casefold()
                    return sum(term in passage for term in terms)

                start = max(offsets, key=score) if terms and len(body) > cap else 0
                return {"title": title[:200] + " · " + url, "text": body[start:start + cap]}
            except Exception:
                return None

        with ThreadPoolExecutor(max_workers=min(4, len(urls))) as pool:
            return [row for row in pool.map(read, urls) if row]
