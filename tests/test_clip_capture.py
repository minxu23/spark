import re
import threading
import time

import pytest

from core import clip_capture, clips, remote_tasks
from tests.test_reader import _client

IMG = 'attachments/0123456789abcdef.jpg'


@pytest.fixture
def capture(tmp_path, monkeypatch):
    monkeypatch.setenv('SPARK_VAULT', str(tmp_path))
    monkeypatch.setattr(clip_capture, '_JOBS', {})
    # 笔记库变了的通知（vault_events）：conftest 默认不分发
    monkeypatch.setattr(clips, 'download_images', lambda images, root: (len(images), 0))
    monkeypatch.setattr(clip_capture, '_ask', lambda: None)
    return tmp_path


def wait(job):
    for _ in range(300):
        state = clip_capture.status(job['id'])
        if state['done']:
            return state
        time.sleep(.01)
    pytest.fail('剪藏保存未完成')


def payload(title='文章', markdown='中文正文', **article):
    a = dict(url='https://example.com/a', title=title, source='Example', published='', markdown=markdown, images={})
    a.update(article)
    return dict(article=a, note='')


def test_save_uses_phone_layout_and_keeps_existing(capture):
    first = wait(clip_capture.start(payload()))
    assert not first['error'] and first['path'].startswith('Spark/剪藏/') and first['path'].endswith('_文章.md')
    assert '没配好模型' in first['warning']
    text = (capture / first['path']).read_text()
    assert text.startswith('---\ntitle: "文章"\nsource: "Example"\nurl: "https://example.com/a"\nclipped: ')
    assert '- 来源：Example\n' in text and '## 正文\n\n中文正文\n\n[阅读原文](https://example.com/a)\n' in text
    second = wait(clip_capture.start(payload(markdown='另一篇')))
    assert second['path'].endswith('_文章_2.md')
    assert (capture / first['path']).read_text() == text, '同名的不覆盖'
    assert (capture / 'Spark/剪藏/索引.md').exists()
    assert clip_capture.active_count() == 0


def test_summary_title_and_translation(capture, monkeypatch):
    prompts = []

    def ask(prompt, max_tokens=4000, timeout=600, images=None):
        prompts.append(prompt)
        if prompt.startswith('把下面编号的英文段落'):
            return '\n'.join(f'[{n}] 中文{n}' for n in range(5))
        return 'TITLE: 模型起的标题\nTLDR: 一句话\nTAGS: AI芯片\n- 要点'

    monkeypatch.setattr(clip_capture, '_ask', lambda: ask)
    english = '\n\n'.join(['This is an English paragraph about memory stores and attention.'] * 4)
    job = wait(clip_capture.start(payload(title='example.com', markdown=english, titleGuessed=True)))
    assert not job['error'] and job['title'] == '模型起的标题' and job['path'].endswith('_模型起的标题.md')
    text = (capture / job['path']).read_text()
    assert 'tags: ["AI芯片"]\ntldr: "一句话"' in text and '一句话\n\n- 要点' in text
    assert '\n\n> 中文0\n\n' in text, '全英文的逐段翻译'
    assert prompts[0].startswith('这篇没有标题。')


def test_user_edited_title_is_kept(capture, monkeypatch):
    monkeypatch.setattr(clip_capture, '_ask', lambda: lambda p, **kw: 'TITLE: 不用这个\nTLDR: 一句话')
    job = wait(clip_capture.start(payload(title='我改的标题')))
    assert job['path'].endswith('_我改的标题.md')


def test_api_rejects_bad_payload(capture):
    c = _client()
    r = c.post('/read/api/clips', json=payload())
    assert r.status_code == 202
    wait(r.json)
    for bad in ([], {}, payload(url='javascript:alert(1)'), payload(markdown=''), payload(published='昨天'),
                payload(images={'../bad.jpg': 'https://example.com/x'})):
        assert c.post('/read/api/clips', json=bad).status_code == 400, bad
    assert c.get('/read/api/clips/missing').status_code == 404


def test_image_failures_keep_article(capture, monkeypatch):
    monkeypatch.setattr(clips, 'download_images', lambda images, root: (0, 1))
    job = wait(clip_capture.start(payload(images={IMG: 'https://example.com/a.jpg'})))
    assert not job['error'] and '1 张图片' in job['warning']
    assert (capture / job['path']).exists()


def test_active_job_reported_and_second_rejected(capture, monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def download(images, root):
        entered.set()
        assert release.wait(3)
        return (1, 0)

    monkeypatch.setattr(clips, 'download_images', download)
    job = clip_capture.start(payload(images={IMG: 'https://example.com/a.jpg'}))
    try:
        assert entered.wait(2)
        assert clip_capture.active_count() == 1
        assert _client().get('/api/activity').json['jobs'] >= 1
        with pytest.raises(remote_tasks.TaskError, match='已有一篇'):
            clip_capture.start(payload())
    finally:
        release.set()
        wait(job)
    assert clip_capture.active_count() == 0


def _saved_clip(capture, body, summary=''):
    folder = capture / 'Spark' / '剪藏'
    folder.mkdir(parents=True, exist_ok=True)
    f = folder / '20261109_旧.md'
    f.write_text('---\ntitle: "旧"\nsource: "S"\nurl: "https://example.com/a"\nclipped: 2026-11-09\n---\n\n# 旧\n\n- 来源：S\n\n'
                 + summary + f'## 正文\n\n{body}\n\n[阅读原文](https://example.com/a)\n', encoding='utf-8')
    return f


def _fake_model(prompts):
    def ask(prompt, max_tokens=4000, timeout=600, images=None):
        prompts.append(prompt)
        if prompt.startswith('把下面编号的英文段落'):
            nums = re.findall(r'^\[(\d+)\]', prompt.split('===== 原文 =====')[1], re.M)
            return '\n'.join(f'[{n}] 中文{n}' for n in nums)
        return 'TLDR: 新的一句话\nTAGS: AI芯片\n- 要点'
    return ask


def test_fill_parts_按缺什么分开报(capture):
    """Mac「更多」菜单按它起名：只缺译文是「翻译成中文」，只缺摘要是「补摘要」（core/clip_capture.fill_parts）"""
    english = '\n\n'.join(f'English paragraph number {i} about memory stores and attention layers.' for i in range(4))
    chinese = '\n\n'.join(f'第 {i} 段中文正文，讲记忆存储和注意力层怎么配合。' for i in range(4))
    summary = '## 摘要\n\n已经有的一句话\n\n'
    assert clip_capture.fill_parts(_saved_clip(capture, english, summary).read_text()) == 'translate'
    assert clip_capture.fill_parts(_saved_clip(capture, chinese).read_text()) == 'summary'
    assert clip_capture.fill_parts(_saved_clip(capture, chinese, summary).read_text()) == ''
    item = _client().get('/read/api/items?place=clips').json['items'][0]
    assert item['needs'] is False and 'fill' not in item
    _saved_clip(capture, english, summary)
    item = _client().get('/read/api/items?place=clips').json['items'][0]
    assert item['needs'] is True and item['fill'] == 'translate'


def test_fill_adds_missing_summary_and_translation(capture, monkeypatch):
    prompts = []
    monkeypatch.setattr(clip_capture, '_ask', lambda: _fake_model(prompts))
    english = '\n\n'.join(f'English paragraph number {i} about memory stores and attention layers.' for i in range(4))
    f = _saved_clip(capture, english)
    assert clip_capture.needs_fill(f.read_text()) and clip_capture.fill_parts(f.read_text()) == 'both'
    items = _client().get('/read/api/items?place=clips').json['items']
    assert items[0]['needs'] is True and items[0]['fill'] == 'both'
    r = _client().post('/read/api/clips/fill', json={'paths': ['剪藏/20261109_旧.md']})
    assert r.status_code == 202
    job = wait(r.json)
    assert not job['error'] and not job['warning'], job
    text = f.read_text()
    assert 'tags: ["AI芯片"]\ntldr: "新的一句话"\n---' in text
    assert '## 摘要\n\n新的一句话\n\n- 要点\n\n## 正文' in text
    assert 'English paragraph number 0 about memory stores and attention layers.\n\n> 中文0\n\n' in text
    assert text.endswith('> 中文3\n\n[阅读原文](https://example.com/a)\n')
    assert not clip_capture.needs_fill(text)
    assert '新的一句话' in (capture / 'Spark/剪藏/索引.md').read_text()


def test_resummarize_replaces_old_summary_only(capture, monkeypatch):
    prompts = []
    monkeypatch.setattr(clip_capture, '_ask', lambda: _fake_model(prompts))
    f = _saved_clip(capture, '中文正文。', summary='## 摘要\n\n旧的\n\n- 旧要点\n\n')
    assert not clip_capture.needs_fill(f.read_text())
    job = wait(clip_capture.start_fill({'paths': ['Spark/剪藏/20261109_旧.md'], 'mode': 'resummarize'}))
    text = f.read_text()
    assert not job['error'] and '旧的' not in text and text.count('## 摘要') == 1 and '中文正文。' in text
    assert len(prompts) == 1, '中文的不翻译'


def test_重写摘要_没有摘要时按补摘要走_不用高质量模型不提档(capture, monkeypatch):
    """文件里没有「## 摘要」（没写成过）：点「重写摘要」等于第一次写，用逐条的模型、不提档；有摘要时才用高质量模型、提档。"""
    from core import clip_compose
    body = '字' * clip_compose.GUIDE_MIN_CHARS    # 刚好是简短档；提一档就是标准
    used = []

    def make():
        def ask(prompt, max_tokens=4000, timeout=600, images=None):
            used.append(('逐条', _level_of(prompt)))
            return 'TLDR: 新的一句话\nTAGS: AI芯片\n- 要点'

        def quality(prompt, max_tokens=4000, timeout=600, images=None):
            used.append(('高质量', _level_of(prompt)))
            return 'TLDR: 新的一句话\nTAGS: AI芯片\n- 要点'
        ask.quality = quality
        return ask
    monkeypatch.setattr(clip_capture, '_ask', make)
    rel = 'Spark/剪藏/20261109_旧.md'
    _saved_clip(capture, body)    # 没有摘要
    job = wait(clip_capture.start_fill({'paths': [rel], 'mode': 'resummarize'}))
    assert not job['error'], job
    assert used == [('逐条', '简短')]
    used.clear()
    job = wait(clip_capture.start_fill({'paths': [rel], 'mode': 'resummarize'}))    # 现在有摘要了：真正的重写
    assert not job['error'], job
    assert used == [('高质量', '标准')]


def test_重写摘要_ask没有quality_缺摘要和有摘要都走逐条模型_档位仍按有无摘要(capture, monkeypatch):
    """ask 没有 .quality（没配高质量模型）：缺摘要不提档（简短），有摘要提一档（标准），两次都用同一个逐条模型。"""
    from core import clip_compose
    body = '字' * clip_compose.GUIDE_MIN_CHARS
    used = []

    def make():
        def ask(prompt, max_tokens=4000, timeout=600, images=None):
            used.append(('逐条', _level_of(prompt)))
            return 'TLDR: 新的一句话\nTAGS: AI芯片\n- 要点'
        assert not hasattr(ask, 'quality')
        return ask
    monkeypatch.setattr(clip_capture, '_ask', make)
    rel = 'Spark/剪藏/20261109_旧.md'
    _saved_clip(capture, body)
    job = wait(clip_capture.start_fill({'paths': [rel], 'mode': 'resummarize'}))
    assert not job['error'], job
    assert used == [('逐条', '简短')]
    used.clear()
    job = wait(clip_capture.start_fill({'paths': [rel], 'mode': 'resummarize'}))
    assert not job['error'], job
    assert used == [('逐条', '标准')]


def test_lacks_summary_只认整行的摘要标题():
    from core import clip_compose
    assert clip_compose.lacks_summary('---\n---\n\n# 题\n\n## 正文\n\n字\n')
    assert not clip_compose.lacks_summary('# 题\n\n## 摘要\n\n一句话\n\n## 正文\n')
    assert not clip_compose.lacks_summary('# 题\n\n## 摘要 \r\n\n一句话\n\n## 正文\n')   # 行尾空白、\r 也认
    assert clip_compose.lacks_summary('# 题\n\n#### 摘要解读\n\n## 正文\n')               # 别的标题不算


def test_fill_rejects_bad_requests(capture, monkeypatch):
    _saved_clip(capture, '正文')
    with pytest.raises(remote_tasks.TaskError, match='没配好模型'):
        clip_capture.start_fill({'paths': ['Spark/剪藏/20261109_旧.md']})
    monkeypatch.setattr(clip_capture, '_ask', lambda: _fake_model([]))
    for bad in ({'paths': []}, {'paths': ['output/a.md']}, {'paths': ['Spark/剪藏/没有.md']},
                {'paths': ['Spark/剪藏/20261109_旧.md'], 'mode': 'x'}):
        with pytest.raises(remote_tasks.TaskError):
            clip_capture.start_fill(bad)


def test_ask_falls_back_to_overall_model_on_empty(monkeypatch):
    from core import llm as core_llm, llm_config, settings as core_settings
    monkeypatch.setattr(llm_config, 'resolve', lambda *a, **k: {'backend': 'api', 'api_key': 'k', 'model': 'small', 'api_base': ''})
    monkeypatch.setattr(core_settings, 'get', lambda key, *a: 'big' if key == 'ai.overall_models.api' else None)
    used = []

    def complete(prompt, backend, model='', **kw):
        used.append(model)
        if model == 'small':
            raise core_llm.LLMError('模型返回了空内容（可能是……）')
        return 'TLDR: 好'
    monkeypatch.setattr(core_llm, 'complete', complete)
    assert clip_capture._ask()('题') == 'TLDR: 好' and used == ['small', 'big']


def _quality_ask_with(monkeypatch, quality, overall, small='small'):
    from core import llm as core_llm, llm_config, settings as core_settings
    monkeypatch.setattr(llm_config, 'resolve', lambda *a, **k: {'backend': 'api', 'api_key': 'k', 'model': small, 'api_base': ''})
    vals = {'ai.quality_models.api': quality, 'ai.overall_models.api': overall}
    monkeypatch.setattr(core_settings, 'get', lambda key, *a: vals.get(key))
    used = []
    monkeypatch.setattr(core_llm, 'complete', lambda prompt, backend, model='', **kw: used.append(model) or 'TLDR: 好')
    return clip_capture._ask(), used


def test_ask_quality_model_order(monkeypatch):
    """高质量摘要的模型：quality_models 优先；空的用 overall_models；再空用逐条的（不挂 .quality）。"""
    ask, used = _quality_ask_with(monkeypatch, 'best', 'big')
    ask.quality('题', max_tokens=10, timeout=5, images=None)
    assert used == ['best']
    ask, used = _quality_ask_with(monkeypatch, '', 'big')
    ask.quality('题')
    assert used == ['big']
    ask, used = _quality_ask_with(monkeypatch, '', '')
    assert not hasattr(ask, 'quality')
    ask, used = _quality_ask_with(monkeypatch, '', 'small')    # 取到的跟逐条的一样：不挂
    assert not hasattr(ask, 'quality')
    ask, used = _quality_ask_with(monkeypatch, 'small', 'big')  # 高质量设成跟逐条一样：就用逐条的，不挂
    assert not hasattr(ask, 'quality')
    ask('题')
    assert used == ['small']


def test_ask_quality_falls_back_when_quality_model_fails(monkeypatch, caplog):
    """高质量模型返回空内容、或调用出别的错：退回逐条的模型（空内容时逐条模型还会换总结模型），结果不为空，日志只写模型名。"""
    from core import llm as core_llm
    for err in (core_llm.LLMError('模型返回了空内容（可能是……）'), core_llm.LLMError('401 bad model'), RuntimeError('network down')):
        ask, used = _quality_ask_with(monkeypatch, 'best', 'big')

        def complete(prompt, backend, model='', _err=err, **kw):
            used.append(model)
            if model == 'best':
                raise _err
            return 'TLDR: 好'
        monkeypatch.setattr(core_llm, 'complete', complete)
        caplog.clear()
        with caplog.at_level('WARNING'):
            assert ask.quality('密题目') == 'TLDR: 好'
        assert used == ['best', 'small'], err
        assert any('best' in r.getMessage() for r in caplog.records)
        assert all('密题目' not in r.getMessage() for r in caplog.records)
    # 逐条的模型也空内容：照旧换总结模型
    ask, used = _quality_ask_with(monkeypatch, 'best', 'big')

    def complete2(prompt, backend, model='', **kw):
        used.append(model)
        if model in ('best', 'small'):
            raise core_llm.LLMError('模型返回了空内容（可能是……）')
        return 'TLDR: 好'
    monkeypatch.setattr(core_llm, 'complete', complete2)
    assert ask.quality('题') == 'TLDR: 好' and used == ['best', 'small', 'big']


def test_论文重写摘要不顺带翻译(capture, monkeypatch):
    """论文不自动翻译：重写摘要只换摘要，英文正文原样；点「翻译成中文」（fill）才译。"""
    prompts = []
    monkeypatch.setattr(clip_capture, '_ask', lambda: _fake_model(prompts))
    english = '\n\n'.join(f'English paragraph number {i} about memory stores and attention layers.' for i in range(4))
    f = _saved_clip(capture, english, summary='## 摘要\n\n旧的\n\n- 旧要点\n\n')
    paper = capture / 'Spark/论文/20261109_旧.md'
    paper.parent.mkdir(parents=True)
    paper.write_text(f.read_text(), encoding='utf-8')
    job = wait(clip_capture.start_fill({'paths': ['Spark/论文/20261109_旧.md'], 'mode': 'resummarize'}))
    text = paper.read_text()
    assert not job['error'] and '旧的' not in text and '> 中文' not in text
    assert len(prompts) == 1, '只调一次模型写摘要'
    job = wait(clip_capture.start_fill({'paths': ['Spark/论文/20261109_旧.md'], 'mode': 'fill'}))
    assert '> 中文0' in paper.read_text()


# ---------------------------------------------------------------- 信息文章（Spark/信息跟进/<订阅>/x.md）补摘要、补翻译

ENGLISH = '\n\n'.join(f'English paragraph number {i} about memory stores and attention layers.' for i in range(4))


def _feed(capture, monkeypatch, text, name='20261129_A.md'):
    import json
    from core import settings as core_settings
    monkeypatch.setenv(core_settings.SETTINGS_ENV, str(capture / 'settings' / 'settings.json'))   # 锁不碰 ~/.spark
    d = capture / 'Spark' / '信息跟进' / 'AI Insider'
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(text, encoding='utf-8')
    (d / '.manifest.json').write_text(json.dumps({'entries': {'e1': {
        'entry': {'id': 'e1', 'title': 'A'}, 'ok': True, 'relative_path': name,
        'summary': {'tldr': '旧的', 'body': '', 'topics': []}}}}), encoding='utf-8')
    return d / name


def test_剪藏写法的信息文章补摘要和翻译_跟上处理记录(capture, monkeypatch):
    import json
    monkeypatch.setattr(clip_capture, '_ask', lambda: _fake_model([]))
    f = _feed(capture, monkeypatch, '---\ntitle: "A"\nsource: "AI Insider"\nurl: "https://example.com/a"\n---\n\n# A\n\n'
              f'## 正文\n\n{ENGLISH}\n\n[阅读原文](https://example.com/a)\n')
    r = _client().post('/read/api/clips/fill', json={'paths': ['信息跟进/AI Insider/20261129_A.md']})
    assert r.status_code == 202, r.json
    job = wait(r.json)
    assert not job['error'] and not job['warning'], job
    text = f.read_text()
    assert 'tldr: "新的一句话"' in text and '## 摘要\n\n新的一句话\n\n- 要点\n\n## 正文' in text and '> 中文3' in text
    row = json.loads((f.parent / '.manifest.json').read_text())['entries']['e1']
    assert row['summary'] == {'tldr': '新的一句话', 'body': '- 要点', 'topics': []}
    assert not (f.parent / '索引.md').exists() and not (capture / 'Spark/剪藏/索引.md').exists()


def test_旧写法的信息文章只补翻译_小结不动_不能重写摘要(capture, monkeypatch):
    prompts = []
    monkeypatch.setattr(clip_capture, '_ask', lambda: _fake_model(prompts))
    old = f'# A\n\n- 原文链接：https://example.com/a\n\n## 小结\n\n**一句话**\n\n要点\n\n## 原文\n\n{ENGLISH}\n'
    f = _feed(capture, monkeypatch, old)
    with pytest.raises(remote_tasks.TaskError, match='旧写法'):
        clip_capture.start_fill({'paths': ['Spark/信息跟进/AI Insider/20261129_A.md'], 'mode': 'resummarize'})
    assert f.read_text() == old
    job = wait(clip_capture.start_fill({'paths': ['Spark/信息跟进/AI Insider/20261129_A.md']}))
    assert not job['error'] and not job['warning'], job
    text = f.read_text()
    assert text.startswith('# A\n\n- 原文链接：https://example.com/a\n\n## 小结\n\n**一句话**\n\n要点\n\n## 原文\n\n')
    assert '> 中文0' in text and '> 中文3' in text and '## 摘要' not in text and not text.startswith('---')
    assert all(p.startswith('把下面编号的英文段落') for p in prompts), '只翻译，不写摘要'


def test_旧写法里有一行正文小标题_也按旧写法补(capture, monkeypatch):
    monkeypatch.setattr(clip_capture, '_ask', lambda: _fake_model([]))
    old = f'# A\n\n## 小结\n\n一句话\n\n## 原文\n\n{ENGLISH}\n\n## 读后感\n\n## 正文\n\n抄来的一行\n'
    f = _feed(capture, monkeypatch, old)
    job = wait(clip_capture.start_fill({'paths': ['Spark/信息跟进/AI Insider/20261129_A.md']}))
    assert not job['error'], job
    text = f.read_text()
    assert '## 摘要' not in text and '> 中文0' in text and text.endswith('## 读后感\n\n## 正文\n\n抄来的一行\n')


def test_信息里的简报和总览页不能补(capture, monkeypatch):
    monkeypatch.setattr(clip_capture, '_ask', lambda: _fake_model([]))
    d = capture / 'Spark' / '信息跟进'
    (d / '简报').mkdir(parents=True)
    (d / '简报' / '20261129_简报.md').write_text('# 简报\n', encoding='utf-8')
    (d / 'AI Insider').mkdir()
    (d / 'AI Insider' / 'AI Insider.md').write_text('# AI Insider\n', encoding='utf-8')
    for p in ('Spark/信息跟进/简报/20261129_简报.md', 'Spark/信息跟进/AI Insider/AI Insider.md'):
        with pytest.raises(remote_tasks.TaskError, match='只能补文章'):
            clip_capture.start_fill({'paths': [p]})


# ---------------------------------------------------------------- 摘要档位：剪藏和信息文章同一条规则（clip_compose.summary_level）

def _level_of(prompt):
    if '### 值得记下的原文' in prompt:
        return '详细'
    if '### 这篇在讲什么' in prompt:
        return '标准'
    return '简短' if prompt.startswith('你是资讯编辑。下面是我收藏的一篇文章') else '?'


def test_剪藏和信息文章补摘要和重写摘要走同一个档位(capture, monkeypatch):
    """同一段正文放进剪藏和信息文章：补摘要（fill）按字数定档，重写摘要提一档，两边档位一样。"""
    prompts = []
    monkeypatch.setattr(clip_capture, '_ask', lambda: _fake_model(prompts))
    from core import clip_compose
    got = {}
    for chars in (clip_compose.GUIDE_MIN_CHARS, clip_compose.GUIDE_MIN_CHARS + 1):
        body = '字' * chars
        clip = _saved_clip(capture, body)
        feed = _feed(capture, monkeypatch, '---\ntitle: "A"\nsource: "AI Insider"\nurl: "https://example.com/a"\n---\n\n# A\n\n'
                     f'## 正文\n\n{body}\n\n[阅读原文](https://example.com/a)\n')
        for rel in ('Spark/剪藏/20261109_旧.md', 'Spark/信息跟进/AI Insider/20261129_A.md'):
            for mode in ('fill', 'resummarize'):
                prompts.clear()
                job = wait(clip_capture.start_fill({'paths': [rel], 'mode': mode}))
                assert not job['error'], job
                got[(chars, rel.split('/')[1], mode)] = [_level_of(p) for p in prompts]
        assert '## 摘要' in clip.read_text() and '## 摘要' in feed.read_text()
    n = clip_compose.GUIDE_MIN_CHARS
    assert got == {
        (n, '剪藏', 'fill'): ['简短'], (n, '剪藏', 'resummarize'): ['标准'],
        (n, '信息跟进', 'fill'): ['简短'], (n, '信息跟进', 'resummarize'): ['标准'],
        (n + 1, '剪藏', 'fill'): ['标准'], (n + 1, '剪藏', 'resummarize'): ['详细'],
        (n + 1, '信息跟进', 'fill'): ['标准'], (n + 1, '信息跟进', 'resummarize'): ['详细'],
    }


# 约 4000 字的英文正文，每段后面跟一行「> 中文」译文（已经译过）；文末「[阅读原文]」后面有读后感
_EN_PARAS = [f'Paragraph {i:02d}. Agents now browse, compare and buy on behalf of people, so sites that want to be found '
             f'must publish clean data, stable prices and clear terms that software can read without guessing at all.'
             for i in range(20)]
_ZH_PARAS = [f'第{i}段。代理正在替人浏览、比较和下单，想被找到的网站要发布干净的数据、稳定的价格和软件能读懂的条款，' * 2
             for i in range(20)]
TRANSLATED_BODY = '\n\n'.join(f'{en}\n\n> {zh}' for en, zh in zip(_EN_PARAS, _ZH_PARAS))
REFLECTION = '## 读后感\n\n' + '读完觉得分发机制还没定下来，值得接着看各家怎么做。' * 40


def test_重写摘要定档不算译文和读后感_剪藏和信息文章都是标准档(capture, monkeypatch):
    """约 4000 字的英文剪藏和同样正文的信息文章，每段跟着「> 中文」译文，文末「[阅读原文]」后有读后感：
    重写摘要按英文原文定档（简短，提一档到标准），译文和读后感不把它推成详细。"""
    from core import clip_compose as cc
    english = '\n\n'.join(_EN_PARAS)
    chars = lambda md: cc.level_chars(cc._summary_text({'markdown': md}))   # noqa: E731
    # 用例本身要能区分新旧规则：英文不超过 GUIDE_MIN_CHARS；算上译文、或者算上读后感，都会超过
    assert 3800 <= len(english) <= cc.GUIDE_MIN_CHARS
    assert chars(TRANSLATED_BODY) == len(english)
    assert len(TRANSLATED_BODY) > cc.GUIDE_MIN_CHARS
    assert len(english + '\n\n' + REFLECTION) > cc.GUIDE_MIN_CHARS
    assert not cc.wants_translation_body(TRANSLATED_BODY), '已经译完：重写摘要不再发翻译请求'
    tail = f'## 摘要\n\n旧的\n\n## 正文\n\n{TRANSLATED_BODY}\n\n[阅读原文](https://example.com/a)\n\n{REFLECTION}\n'
    clip = _saved_clip(capture, '')
    clip.write_text(clip.read_text().split('## 正文')[0] + tail, encoding='utf-8')
    feed = _feed(capture, monkeypatch, '---\ntitle: "A"\nsource: "AI Insider"\nurl: "https://example.com/a"\n---\n\n# A\n\n' + tail)
    for f in (clip, feed):
        assert chars(cc.body_of(f.read_text())) == len(english)
    prompts = []
    monkeypatch.setattr(clip_capture, '_ask', lambda: _fake_model(prompts))
    got = {}
    for rel in ('Spark/剪藏/20261109_旧.md', 'Spark/信息跟进/AI Insider/20261129_A.md'):
        prompts.clear()
        job = wait(clip_capture.start_fill({'paths': [rel], 'mode': 'resummarize'}))
        assert not job['error'], job
        got[rel.split('/')[1]] = [_level_of(p) for p in prompts]
    assert got == {'剪藏': ['标准'], '信息跟进': ['标准']}
    for f in (clip, feed):
        text = f.read_text()
        assert '## 摘要' in text and text.endswith(f'[阅读原文](https://example.com/a)\n\n{REFLECTION}\n'), '读后感原样留着'


# ---- 每篇记下摘要、译文各是哪个模型写的（文件头 summary_model、translate_model；顺手改的需求第 5 条）

def _model_named(prompts, summary_model='m-sum', translate_model='m-tr'):
    """假模型：像 _ask() 那样带 reset_model / used_model，摘要和翻译各记一个模型名。"""
    state = {'m': ''}
    inner = _fake_model(prompts)

    def ask(prompt, max_tokens=4000, timeout=600, images=None):
        state['m'] = translate_model if prompt.startswith('把下面编号的英文段落') else summary_model
        return inner(prompt, max_tokens, timeout, images)
    ask.reset_model = lambda: state.update(m='')
    ask.used_model = lambda: state['m']
    return ask


ENGLISH = '\n\n'.join(f'English paragraph number {i} about memory stores and attention layers.' for i in range(4))


def test_ask_记下真正出结果的模型(monkeypatch):
    """逐条的模型空内容、换总结模型成功：记的是总结模型；高质量失败退回逐条：记逐条的；没调用过是空。"""
    from core import llm as core_llm, llm_config, settings as core_settings
    monkeypatch.setattr(llm_config, 'resolve', lambda *a, **k: {'backend': 'api', 'api_key': 'k', 'model': 'small', 'api_base': ''})
    vals = {'ai.quality_models.api': 'best', 'ai.overall_models.api': 'big'}
    monkeypatch.setattr(core_settings, 'get', lambda key, *a: vals.get(key))

    def complete(prompt, backend, model='', **kw):
        if model in ('best', 'small'):
            raise core_llm.LLMError('模型返回了空内容（可能是……）')
        return 'TLDR: 好'
    monkeypatch.setattr(core_llm, 'complete', complete)
    ask = clip_capture._ask()
    assert ask.used_model() == ''
    ask('题')
    assert ask.used_model() == 'big'
    ask.reset_model()
    assert ask.used_model() == ''
    ask.quality('题')
    assert ask.used_model() == 'big'
    vals['ai.quality_models.api'] = 'best'
    monkeypatch.setattr(core_llm, 'complete', lambda prompt, backend, model='', **kw: (_ for _ in ()).throw(RuntimeError('x')) if model == 'best' else 'TLDR: 好')
    ask = clip_capture._ask()
    ask.quality('题')
    assert ask.used_model() == 'small'


def test_新剪藏文件头写摘要和翻译的模型(capture, monkeypatch):
    monkeypatch.setattr(clip_capture, '_ask', lambda: _model_named([]))
    job = wait(clip_capture.start(payload(markdown=ENGLISH)))
    text = (capture / job['path']).read_text()
    head = text.split('\n---\n')[0]
    assert 'summary_model: "m-sum"' in head and 'translate_model: "m-tr"' in head, head
    assert head.index('tldr:') < head.index('summary_model:') < head.index('translate_model:')


def test_中文文章只记摘要的模型(capture, monkeypatch):
    monkeypatch.setattr(clip_capture, '_ask', lambda: _model_named([]))
    job = wait(clip_capture.start(payload(markdown='中文正文。' * 40)))
    head = (capture / job['path']).read_text().split('\n---\n')[0]
    assert 'summary_model: "m-sum"' in head and 'translate_model' not in head


def test_没配模型不写模型行(capture):
    job = wait(clip_capture.start(payload(markdown=ENGLISH)))
    assert 'summary_model' not in (capture / job['path']).read_text()


def test_补摘要补翻译_写模型_重写摘要只换摘要的模型(capture, monkeypatch):
    monkeypatch.setattr(clip_capture, '_ask', lambda: _model_named([]))
    f = _saved_clip(capture, ENGLISH)
    wait(clip_capture.start_fill({'paths': ['Spark/剪藏/20261109_旧.md']}))
    head = f.read_text().split('\n---\n')[0]
    assert 'summary_model: "m-sum"' in head and 'translate_model: "m-tr"' in head
    monkeypatch.setattr(clip_capture, '_ask', lambda: _model_named([], summary_model='m-new'))
    wait(clip_capture.start_fill({'paths': ['Spark/剪藏/20261109_旧.md'], 'mode': 'resummarize'}))
    head = f.read_text().split('\n---\n')[0]
    assert head.count('summary_model:') == 1 and 'summary_model: "m-new"' in head
    assert head.count('translate_model:') == 1 and 'translate_model: "m-tr"' in head, '没有要译的段落：译文的记录不动'


def test_只补翻译_不动摘要的模型(capture, monkeypatch):
    monkeypatch.setattr(clip_capture, '_ask', lambda: _model_named([], translate_model='m-tr2'))
    f = _saved_clip(capture, ENGLISH, summary='## 摘要\n\n已有\n\n')
    f.write_text(f.read_text().replace('clipped: 2026-11-09\n', 'clipped: 2026-11-09\nsummary_model: "old"\n'), encoding='utf-8')
    wait(clip_capture.start_fill({'paths': ['Spark/剪藏/20261109_旧.md']}))
    head = f.read_text().split('\n---\n')[0]
    assert 'summary_model: "old"' in head and 'translate_model: "m-tr2"' in head


def test_with_summary和with_translate_model_只换自己那行():
    from core import clip_compose
    text = ('---\ntitle: "T"\ntags: ["a"]\ntldr: "旧"\nsummary_model: "old"\ntranslate_model: "t1"\n---\n\n# T\n\n## 摘要\n\n旧\n\n## 正文\n\nb\n')
    new = clip_compose.with_summary(text, {'tldr': '新', 'tags': ['b'], 'body': '', 'model': 'new'})
    assert new.count('summary_model:') == 1 and 'summary_model: "new"' in new and 'translate_model: "t1"' in new
    new = clip_compose.with_translate_model(new, 't2')
    assert new.count('translate_model:') == 1 and 'translate_model: "t2"' in new and 'summary_model: "new"' in new
    assert clip_compose.with_translate_model(text, '') == text
    assert clip_compose.with_translate_model('没有文件头', 'x') == '没有文件头'
    # 摘要没带模型（旧调用方）：旧的 summary_model 行也去掉，不留下跟新摘要对不上的记录
    assert 'summary_model' not in clip_compose.with_summary(text, {'tldr': '新', 'tags': ['b'], 'body': ''})
