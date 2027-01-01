"""Поиск в хостовой ФС. Выполняется в процессе агента, не в контейнере."""
import os
from collections import Counter, deque
from itertools import islice
from time import monotonic

import regex


SAMPLE_CHARS = 8192
READ_CHARS = 1024 * 1024
MAX_ROWS = 10_000  # при head_limit=0
MAX_ROW_CHARS = 500


def compile_pattern(pattern, case_insensitive, multiline):
    # regex, а не re: у него есть timeout, и на время поиска он отпускает GIL.
    # Но x{e} для него — нечёткий поиск, поэтому { вне квантификатора экранируем.
    pattern = regex.sub(r'(?s)(\\[pPN]\{[^}]*\}|\\.|\{\d*,?\d*\})|\{', lambda m: m[1] or r'\{', pattern)
    return regex.compile(pattern, (regex.I if case_insensitive else 0) | (regex.M | regex.S if multiline else 0))


def _files(root, exclude, accept, time_left):
    # На Windows DirEntry уже содержит mtime, не нужен отдельный os.stat на каждый файл.
    pending = [root]
    while pending:
        time_left()
        try:
            entries = os.scandir(pending.pop())
        except OSError:
            continue
        with entries:
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        if entry.name not in exclude and not entry.is_junction():
                            pending.append(entry.path)
                    elif accept(entry.name) and entry.is_file(follow_symlinks=False):
                        yield entry.stat(follow_symlinks=False).st_mtime, entry.path
                except OSError:
                    continue


def _with_context(lines, search, before, after):
    # Контекст, в том числе пересекающийся, выдаём для каждого совпадения.
    previous = deque(maxlen=before)
    pending = deque()
    number = 0
    while True:
        line = pending.popleft() if pending else next(lines, None)
        if line is None:
            return
        number += 1
        match = search(line)
        if match:
            for i, text in enumerate(previous, number - len(previous)):
                yield i, text, 0
            yield number, line, match.start()
            if after:
                pending.extend(islice(lines, after - len(pending)))
                for i, text in enumerate(pending, number + 1):
                    yield i, text, 0
        previous.append(line)


def _multiline(text, matches):
    # Не строим splitlines() и не пересчитываем каждый раз строки от начала файла.
    start, number = 0, 1
    end = text.find('\n')
    for match in matches:
        while start < len(text):
            if end == -1:
                end = len(text)
            if end >= match.start():
                yield number, text[start:end], max(0, match.start() - start)
            if end >= match.end():
                break
            start, number = end + 1, number + 1
            end = text.find('\n', start)


def _cut(line, position):
    """Кусок длинной строки вокруг совпадения."""
    if len(line) <= MAX_ROW_CHARS:
        return line
    start = max(0, min(position - MAX_ROW_CHARS // 2, len(line) - MAX_ROW_CHARS))
    end = start + MAX_ROW_CHARS
    return ('…' if start else '') + line[start:end] + ('…' if end < len(line) else '')


def _read(f, time_left):
    chunks = []
    while chunk := f.read(READ_CHARS):
        time_left()
        chunks.append(chunk)
    return ''.join(chunks)


def _search(f, pattern, mode, name, time_left, multiline, before, after, line_numbers):
    """Строки ответа по одному файлу: (строка, число совпадений)."""
    def search(text):
        return pattern.search(text, timeout=time_left())

    def find_all(text):
        return pattern.finditer(text, timeout=time_left())

    # Совпадение в multiline может тянуться через любые строки, поэтому нужен весь текст.
    chunks = [_read(f, time_left)] if multiline else (line.removesuffix('\n') for line in f)
    if mode == 'files_with_matches':
        if any(search(chunk) for chunk in chunks):
            yield name, 0
    elif mode == 'count':
        count = sum(1 for chunk in chunks for _ in find_all(chunk))
        if count:
            yield f'{name}:{count}', count
    else:
        rows = _multiline(chunks[0], find_all(chunks[0])) if multiline else _with_context(chunks, search, before, after)
        for number, line, position in rows:
            time_left()
            yield (f'{name}:{number}:' if line_numbers else f'{name}:') + _cut(line, position), 0


def scan(root, pattern, mode, *, exclude, accept, head_limit, offset, multiline, before, after, line_numbers, timeout):
    deadline = monotonic() + timeout

    def time_left():
        left = deadline - monotonic()
        if left <= 0:
            raise TimeoutError
        return left

    single = os.path.isfile(root)
    files = []
    searched = 0
    skipped = Counter()

    def hits():
        nonlocal searched
        for _, path in files:
            time_left()
            name = os.path.basename(path) if single else os.path.relpath(path, root)
            try:
                with open(path, encoding='utf-8', errors='replace') as f:
                    if '\0' in f.read(SAMPLE_CHARS):
                        skipped['binary'] += 1
                    else:
                        f.seek(0)
                        yield from _search(f, pattern, mode, name.replace(os.sep, '/'), time_left,
                                           multiline, before, after, line_numbers)
            except TimeoutError:  # тоже OSError
                raise
            except OSError:
                skipped['unreadable'] += 1
            searched += 1

    result = {'mode': mode}
    if offset:
        result['appliedOffset'] = offset
    limit = head_limit or MAX_ROWS
    page = []
    total = 0
    try:
        # Новые первыми: если время выйдет, непросмотренным останется старое.
        files = [(0, root)] if single else sorted(_files(root, exclude, accept, time_left), reverse=True)
        for row, count in islice(hits(), offset, None):
            if len(page) == limit:
                result['appliedLimit'] = limit
                break
            page.append(row)
            total += count
    except TimeoutError:
        result['timeout'] = (f'Прервано через {timeout} с, просмотрено файлов: {searched} из {len(files)}, '
                             'новые первыми. Сузь path, glob, type или увеличь timeout.')

    if not page and not multiline and '\\n' in pattern.pattern:
        result['hint'] = 'Поиск идёт построчно: чтобы \\n в шаблоне совпал с переводом строки, нужен multiline=true.'
    if skipped:
        result['skipped'] = dict(skipped)
    if mode == 'files_with_matches':
        return dict(result, filenames=page, numFiles=len(page))
    result.update(content='\n'.join(page), filenames=[])
    if mode == 'count':
        return dict(result, numFiles=len(page), numMatches=total)
    return dict(result, numFiles=0, numLines=len(page))
