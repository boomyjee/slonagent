"""Регрессии поиска на хосте: медиа в workspace, срок, ленивый вывод и контекст."""
import io
import itertools
import os
from pathlib import Path
from time import monotonic
from types import SimpleNamespace

import pytest

from src.skills.sandbox import SandboxSkill, grep


@pytest.fixture
def sb(tmp_path):
    return SandboxSkill(workspace_dir=str(tmp_path))


@pytest.mark.parametrize('mode', ['files_with_matches', 'count', 'content'])
@pytest.mark.parametrize('multiline', [False, True])
async def test_binary(sb, tmp_path, mode, multiline):
    # NUL в самом конце пробы; расширения заведомо не подсказывают тип.
    (tmp_path / 'binary.txt').write_bytes(b'hit'.ljust(8191) + b'\0hit')
    (tmp_path / 'text.bin').write_bytes(b'hit hit\r\n')
    r = await sb.grep('hit', '/workspace', output_mode=mode, multiline=multiline)
    assert r['skipped'] == {'binary': 1}
    if mode == 'files_with_matches':
        assert r['filenames'] == ['text.bin']
    elif mode == 'count':
        assert r['content'] == 'text.bin:2'
        assert r['numMatches'] == 2
    else:
        assert r['content'].splitlines() == ['text.bin:1:hit hit'] * (2 if multiline else 1)
    r = await sb.grep('hit', '/workspace/binary.txt', output_mode=mode, multiline=multiline)
    assert r['skipped'] == {'binary': 1}
    assert not r['filenames'] and not r.get('content')


@pytest.fixture
def opened(tmp_path, monkeypatch):
    """Файлы 0..4, от новых к старым, и список тех, что поиск открыл."""
    for i in range(5):
        path = tmp_path / str(i)
        path.write_text('yes\n', encoding='utf-8')
        os.utime(path, (1000000000-i, 1000000000-i))
    names = []

    def watch(path, *args, **kwargs):
        names.append(Path(path).name)
        return open(path, *args, **kwargs)

    monkeypatch.setattr(grep, 'open', watch, raising=False)
    return names


@pytest.mark.parametrize('mode', ['files_with_matches', 'count', 'content'])
async def test_pagination_stops_opening_files(sb, opened, mode):
    r = await sb.grep('yes', '/workspace', output_mode=mode, head_limit=1, offset=1)
    assert r['appliedLimit'] == r['appliedOffset'] == 1
    assert opened == ['0', '1', '2']  # пропуск, ответ, один для признака усечения
    if mode == 'files_with_matches':
        assert r['filenames'] == ['1']
    elif mode == 'count':
        assert r['content'] == '1:1' and r['numMatches'] == 1
    else:
        assert r['content'] == '1:1:yes'


async def test_timeout_returns_what_was_found(sb, opened, monkeypatch):
    # Каждый открытый файл «стоит» 20 с: второй открывается вовремя, но дочитать его уже не успеваем.
    monkeypatch.setattr(grep, 'monotonic', lambda: len(opened) * 20)
    r = await sb.grep('yes', '/workspace')
    assert r['filenames'] == ['0'] and opened == ['0', '1']
    assert '1 из 5' in r['timeout']
    opened.clear()
    r = await sb.grep('yes', '/workspace', timeout=200)
    assert len(r['filenames']) == 5 and 'timeout' not in r


async def test_vanished_file_does_not_hide_the_rest(sb, opened, monkeypatch):
    def vanished(**kwargs):
        raise FileNotFoundError

    class Entries(list):
        __enter__ = __exit__ = lambda *args: None

    def scandir(path):
        return Entries(SimpleNamespace(name=e.name, path=e.path, is_dir=e.is_dir, is_file=e.is_file,
                                       stat=vanished if e.name == '0' else e.stat) for e in os.scandir(path))

    monkeypatch.setattr(grep, 'os', SimpleNamespace(**{**vars(os), 'scandir': scandir}))
    r = await sb.grep('yes', '/workspace')
    assert r['filenames'] == ['1', '2', '3', '4']


async def test_streaming_and_overlap(sb, tmp_path, monkeypatch):
    (tmp_path / 'текст').write_bytes('а\r\nБ\rБ\nв\nг'.encode())

    class LinesOnly(io.TextIOWrapper):
        def read(self, size=-1):
            assert size > 0, 'обычный поиск не должен читать файл целиком'
            return super().read(size)

    monkeypatch.setattr(grep, 'open', lambda path, **kwargs: LinesOnly(open(path, 'rb'), **kwargs), raising=False)
    for mode in ('files_with_matches', 'count', 'content'):
        r = await sb.grep('^б$', '/workspace/текст', output_mode=mode, case_insensitive=True,
                          before=1, after=2, head_limit=0)
        if mode == 'files_with_matches':
            assert r['filenames'] == ['текст']
        elif mode == 'count':
            assert r['numMatches'] == 2
        else:
            assert r['content'].splitlines() == [
                'текст:1:а', 'текст:2:Б', 'текст:3:Б', 'текст:4:в',
                'текст:2:Б', 'текст:3:Б', 'текст:4:в', 'текст:5:г',
            ]


async def test_multiline(sb, tmp_path):
    (tmp_path / 'a').write_bytes(b'xx\r\nabc\r\n123\ndef\n')
    pattern = r'abc.*123|def'
    r = await sb.grep(pattern, '/workspace', output_mode='content', multiline=True, context=4)
    assert r['content'] == 'a:2:abc\na:3:123\na:4:def'
    r = await sb.grep(pattern, '/workspace', output_mode='count', multiline=True)
    assert r['numMatches'] == 2
    r = await sb.grep('abc.*123', '/workspace')
    assert not r['filenames'] and 'hint' not in r
    r = await sb.grep(r'abc\n123', '/workspace')
    assert not r['filenames'] and 'multiline' in r['hint']


@pytest.mark.parametrize('multiline', [False, True])
async def test_long_line_is_cut_around_match(sb, tmp_path, multiline):
    (tmp_path / 'a').write_text('short\n' + 'a' * 1000 + 'hit' + 'b' * 1000 + '\nhit' + 'c' * 1000 + '\n' + 'd' * 1000 + 'hit')
    r = await sb.grep('hit', '/workspace', output_mode='content', multiline=multiline)
    assert r['content'].splitlines() == [
        'a:2:…' + 'a' * 250 + 'hit' + 'b' * 247 + '…',
        'a:3:hit' + 'c' * 497 + '…',
        'a:4:…' + 'd' * 497 + 'hit',
    ]


async def test_cut_keeps_every_match_visible(sb, tmp_path):
    (tmp_path / 'a').write_text('a' * 1000 + 'BEGIN\nEND' + 'b' * 1000)
    r = await sb.grep(r'BEGIN\nEND', '/workspace', output_mode='content', multiline=True)
    assert r['content'].splitlines() == ['a:1:…' + 'a' * 495 + 'BEGIN', 'a:2:END' + 'b' * 497 + '…']
    (tmp_path / 'a').write_text('hit1' + 'a' * 2000 + 'hit2')
    r = await sb.grep(r'hit\d', '/workspace', output_mode='content', multiline=True)
    assert ['hit1' in row for row in r['content'].splitlines()] == [True, False]
    assert ['hit2' in row for row in r['content'].splitlines()] == [False, True]


@pytest.mark.parametrize('mode', ['files_with_matches', 'count', 'content'])
@pytest.mark.parametrize('multiline', [False, True])
async def test_timeout_interrupts_a_single_search(sb, tmp_path, mode, multiline):
    (tmp_path / 'a').write_text('a' * 40 + 'b')
    started = monotonic()
    r = await sb.grep('(a|a)+$', '/workspace', output_mode=mode, multiline=multiline, timeout=1)
    assert '0 из 1' in r['timeout'] and monotonic() - started < 2


async def test_timeout_interrupts_counting_and_reading(sb, tmp_path, monkeypatch):
    (tmp_path / 'a').write_text('a' * (32 * 1024 * 1024))
    started = monotonic()
    r = await sb.grep('a', '/workspace', output_mode='count', timeout=1)
    assert '0 из 1' in r['timeout'] and monotonic() - started < 2
    clock = itertools.count()
    monkeypatch.setattr(grep, 'monotonic', lambda: next(clock))
    r = await sb.grep('b', '/workspace', multiline=True, timeout=10)
    assert '0 из 1' in r['timeout']


@pytest.mark.parametrize('pattern', ['f"{e}"', r'f"\{e}"', 'f"[{]e', r'\) {$', '"{e', 'a{2}$', r'\p{Lu}'])
async def test_braces_are_literal_unless_quantifier(sb, tmp_path, pattern):
    (tmp_path / 'hit').write_text('f"{e}"\nif (x) {\nbaa\nЯ', encoding='utf-8')
    (tmp_path / 'miss').write_text('f"x"\nif (x)\nba\n', encoding='utf-8')
    r = await sb.grep(pattern, '/workspace')
    assert r['filenames'] == ['hit']


async def test_row_limit(sb, tmp_path, monkeypatch):
    (tmp_path / 'a').write_text('x\nx\nx\n')
    monkeypatch.setattr(grep, 'MAX_ROWS', 2)
    r = await sb.grep('x', '/workspace', output_mode='content', head_limit=0)
    assert r['content'] == 'a:1:x\na:2:x' and r['appliedLimit'] == 2
