"""gitignore.py — which files the extraction leaves out, answered without Node.

`check.py` has to know what the map was built without, or a citation into an excluded
folder passes the check and is dropped from the map. This module matches paths the way the
extractor does: gitignore patterns, the last one that matches wins, a file inside an
excluded folder cannot be brought back, and upper and lower case are the same.

`DEFAULTS` mirrors the list in extractor/vendor/core/dist/ignore-filter.js; a test compares
the two, and another compares the answers. The `.understandignore` files are the ones the
extractor would read in a clean checkout of the commit (`exclusion_files`).
Reference: docs/data-contract.md, section 10.7.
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

# Where the extractor keeps its data, and with it an exclusion file: the older folder
# when the repository has it, else the other.
DATA_FOLDERS = ('.understand-anything', '.ua')
IGNORE_FILE = '.understandignore'


def compile_pattern(line):
    """(regex, folders only?, brings back?) of one gitignore line, or None for no pattern.

    A pattern for folders only keeps its slash, and a folder is matched with one after its
    path: `**/` means zero or more folders at the end of a pattern as it does in the middle.
    A backslash makes the character after it a plain one, except a slash, which always
    separates folders: a backslash before one is a backslash.
    """
    line = line.rstrip('\r\n')
    while line.endswith(' ') and not line.endswith(ESCAPE + ' '):
        line = line[:-1]
    if not line or line.startswith('#'):
        return None
    negated = line.startswith('!')
    line = line[1:] if negated else line
    folder = line.endswith('/')
    anchored = '/' in (line[:-1] if folder else line)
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
            if char == ESCAPE and line[at + 1:at + 2] not in ('', '/'):
                at += 1
                char = line[at]
            out.append(re.escape(char))
            at += 1
    try:
        return re.compile(''.join(out), re.I), folder, negated
    except re.error:
        return None


def exclusion_files(repo, tracked=None):
    """([exclusion files to apply], [(one left out, why)]), as paths from the repository root.

    `tracked` is what git has there, as {path: whether it is a symbolic link}, or None
    outside git. The answer has to be the one a clean checkout of the commit gives, so
    only what the commit carries counts: a file git does not track is left out, and so
    is one that is a symbolic link or sits behind one, in git or not, because what a link
    leads to is not in the commit. Which data folder is read is decided the same way: by
    what git tracks, and outside git by what is on the disk.
    """
    older = DATA_FOLDERS[0]
    if tracked is None:
        data = older if os.path.isdir(os.path.join(repo, older)) else DATA_FOLDERS[1]
    else:
        data = older if any(p == older or p.startswith(older + '/') for p in tracked) \
            else DATA_FOLDERS[1]
    read = (f'{data}/{IGNORE_FILE}', IGNORE_FILE)
    applied, left_out = [], []
    for name in [f'{folder}/{IGNORE_FILE}' for folder in DATA_FOLDERS] + [IGNORE_FILE]:
        if not os.path.isfile(os.path.join(repo, *name.split('/'))):
            continue
        parts = name.split('/')
        places = ['/'.join(parts[:n]) for n in range(1, len(parts) + 1)]
        if any(os.path.islink(os.path.join(repo, *place.split('/'))) or
               (tracked or {}).get(place) for place in places):
            if name in read:
                left_out.append((name, 'is a symbolic link, or behind one'))
        elif tracked is not None and name not in tracked:
            left_out.append((name, 'is not tracked by git'))
        elif name in read:
            applied.append(name)
    return applied, left_out


def ignore_filter(repo, exclude=(), files=None):
    """The function that says whether the extractor would leave a path out.

    `files` lists the exclusion files to apply (`exclusion_files`); without it they are
    the ones found on the disk, as outside git.
    """
    lines = list(DEFAULTS)
    for name in exclusion_files(repo)[0] if files is None else files:
        with open(os.path.join(repo, *name.split('/')), encoding='utf-8-sig',
                  errors='replace') as fh:
            lines += fh.read().split('\n')
    patterns = [p for p in map(compile_pattern, lines + list(exclude)) if p]
    folders = {'': False}

    def matched(path, is_folder):
        out = False
        for regex, only_folders, negated in patterns:
            if (is_folder or not only_folders) and regex.fullmatch(path + '/' * only_folders):
                out = not negated
        return out

    def folder_ignored(path):
        if path not in folders:
            folders[path] = folder_ignored(path.rpartition('/')[0]) or matched(path, True)
        return folders[path]

    return lambda path: folder_ignored(path.rpartition('/')[0]) or matched(path, False)
