"""gitignore.py — which files the extraction leaves out, answered without Node.

`check.py` has to know what the map was built without, or a citation into an excluded
folder passes the check and is dropped from the map. This module matches paths the way the
extractor does: gitignore patterns, the last one that matches wins, a file inside an
excluded folder cannot be brought back, and upper and lower case are the same.

`DEFAULTS` mirrors the list in extractor/vendor/core/dist/ignore-filter.js; a test compares
the two, and another compares the answers. Reference: docs/data-contract.md, section 10.7.
"""
import os
import re

DEFAULTS = ('node_modules/', '.git/', 'vendor/', 'venv/', '.venv/', '__pycache__/', 'dist/',
            'build/', 'out/', 'coverage/', '.next/', '.cache/', '.turbo/', 'target/', 'obj/',
            '*.lock', 'package-lock.json', 'yarn.lock', 'pnpm-lock.yaml', '*.png', '*.jpg',
            '*.jpeg', '*.gif', '*.svg', '*.ico', '*.woff', '*.woff2', '*.ttf', '*.eot',
            '*.mp3', '*.mp4', '*.pdf', '*.zip', '*.tar', '*.gz', '*.min.js', '*.min.css',
            '*.map', '*.generated.*', '.idea/', '.vscode/', 'LICENSE', '.gitignore',
            '.editorconfig', '.prettierrc', '.eslintrc*', '*.log')

ESCAPE = chr(92)


def compile_pattern(line):
    """(regex, folders only?, brings back?) of one gitignore line, or None for no pattern."""
    line = line.rstrip('\r\n')
    while line.endswith(' ') and not line.endswith(ESCAPE + ' '):
        line = line[:-1]
    if not line or line.startswith('#'):
        return None
    negated = line.startswith('!')
    line = line[1:] if negated else line
    folder = line.endswith('/')
    line = line[:-1] if folder else line
    anchored = '/' in line
    line = line[1:] if line.startswith('/') else line
    if not line:
        return None
    out, at = ['' if anchored else '(?:.*/)?'], 0
    while at < len(line):
        char = line[at]
        starts = at == 0 or line[at - 1] == '/'
        if starts and line.startswith('**/', at):
            out.append('(?:.*/)?')
            at += 3
        elif starts and line[at:] == '**':
            out.append('.+')
            at += 2
        elif char == '*':
            out.append('[^/]*')
            while line[at:at + 1] == '*':
                at += 1
        elif char == '?':
            out.append('[^/]')
            at += 1
        elif char == '[' and line.find(']', at + 2) > 0:
            end = line.find(']', at + 2)
            inside = line[at + 1:end]
            inside = '^' + inside[1:] if inside[0] in '!^' else inside
            out.append(f'(?!/)[{inside}]')
            at = end + 1
        else:
            if char == ESCAPE and at + 1 < len(line):
                at += 1
                char = line[at]
            out.append(re.escape(char))
            at += 1
    try:
        return re.compile(''.join(out), re.I), folder, negated
    except re.error:
        return None


def ignore_filter(repo, exclude=()):
    """The function that says whether the extractor would leave a path out."""
    lines = list(DEFAULTS)
    data = '.understand-anything' if os.path.isdir(os.path.join(repo, '.understand-anything')) \
        else '.ua'
    for name in (os.path.join(data, '.understandignore'), '.understandignore'):
        path = os.path.join(repo, name)
        if os.path.isfile(path):
            with open(path, encoding='utf-8', errors='replace') as fh:
                lines += fh.read().split('\n')
    patterns = [p for p in map(compile_pattern, lines + list(exclude)) if p]
    folders = {'': False}

    def matched(path, is_folder):
        out = False
        for regex, only_folders, negated in patterns:
            if (is_folder or not only_folders) and regex.fullmatch(path):
                out = not negated
        return out

    def folder_ignored(path):
        if path not in folders:
            folders[path] = folder_ignored(path.rpartition('/')[0]) or matched(path, True)
        return folders[path]

    return lambda path: folder_ignored(path.rpartition('/')[0]) or matched(path, False)
