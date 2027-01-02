"""test_check.py — the freshness gate (docs/data-contract.md, section 10.7)."""
import inspect
import json
import os
import re
import shlex
import shutil
import subprocess
import sys

import pytest

import viewer_node
from conftest import REPO_ROOT
from pipeline import check, prep_data, prep_extra
from pipeline.usecases import STATUSES

LOANS = '''class Loans:
    def open(self, book):
        # a comment
        return self.check(book)

    def check(self, book):
        return True


class Rare(Loans):
    pass


def desk():
    return Loans()
'''


def new_repo(root):
    (root / 'docs/matryoshker').mkdir(parents=True)
    (root / 'app').mkdir()
    (root / 'app/loans.py').write_text(LOANS, encoding='utf-8')
    (root / 'app/page.vue').write_text('<script>const openDesk = 1</script>', encoding='utf-8')
    return root


@pytest.fixture
def repo(tmp_path):
    return new_repo(tmp_path / 'repo')


def register(repo, status='human-verified', **changes):
    uc = {'name': 'UC-01 Lend', 'actor': 'Member', 'status': status, 'entry_points': [],
          'hops': ['app/loans.py:Loans.open — lends'], 'rules': []}
    uc.update(changes)
    (repo / 'docs/matryoshker/usecases.json').write_text(
        json.dumps([uc]), encoding='utf-8')


CONFIG = {'repo': 'demo', 'commit': '', 'date': '', 'categories': [
    {'id': 'app', 'name': 'App', 'layer': 0, 'color': '#888888'}],
    'rules': [], 'default_category': 'app'}


def configure(repo, **more):
    """A config where the check looks for one: beside the registry."""
    (repo / 'docs/matryoshker/config.json').write_text(
        json.dumps(dict(CONFIG, **more)), encoding='utf-8')


def seal_of(repo, citation):
    """What the lock file holds for one citation of the registered use-case."""
    lock = json.loads((repo / 'docs/matryoshker/usecases.lock.json').read_text('utf-8'))
    return lock['use_cases']['UC-01 Lend'][citation]


def run(repo, *args):
    """The exit code; what was printed stays in capsys."""
    try:
        check.main(['--repo', str(repo), *args])
    except SystemExit as stop:
        return stop.code
    return 0


def test_a_registry_that_matches_the_code_passes(repo, capsys):
    register(repo, hops=['app/loans.py:Loans.open', 'app/loans.py:desk', 'app/loans.py:Rare.check',
                         'app/page.vue:openDesk', 'app/loans.py'])
    assert run(repo) == 0
    assert '1 use-cases, 5 citations, all current' in capsys.readouterr().out


@pytest.mark.parametrize('status, citation, why', [
    ('hypothesis', 'app/gone.py:Loans.open', 'file not found'),
    ('hypothesis', 'app/loans.py:Loans.close', 'Loans.close not declared'),
    ('hypothesis', 'app/loans.py:Desk', 'Desk not declared'),
    ('hypothesis', 'app/page.vue:closeDesk', 'closeDesk does not appear'),
    ('inferred', 'app/gone.py:Loans.open', 'file not found'),
    ('agent-verified', 'app/gone.py:Loans.open', 'file not found'),
    ('human-verified', 'app/gone.py:Loans.open', 'file not found'),
])
def test_a_citation_the_code_no_longer_has_fails(repo, capsys, status, citation, why):
    """Each way of not being there, and each status but `outdated`: the status takes no
    part in what is looked for, so the two are not multiplied."""
    register(repo, status, hops=['app/loans.py:desk', citation])
    assert run(repo) == check.STALE_EXIT
    assert why in capsys.readouterr().err


def test_frames_and_entry_points_are_citations_too(repo, capsys):
    register(repo, entry_points=['app/loans.py:shut'],
             frames=[{'hop': 'app/gone.py:x', 'note': 'n'}])
    assert run(repo) == check.STALE_EXIT
    err = capsys.readouterr().err
    assert 'entry point [' in err and 'frame [' in err


def test_outdated_is_the_way_out_and_is_reported(repo, capsys):
    register(repo, 'outdated', hops=['app/gone.py:x'])
    assert run(repo) == 0
    assert '1 use-cases marked outdated and not checked' in capsys.readouterr().out


OUTDATED_FRAME = [{'id': 'F1', 'edge': 'entry', 'hop': 'app/loans.py:Loans.open'},
                  {'id': 'F2', 'parent': 'F1', 'edge': 'call', 'hop': 'app/gone.py:x',
                   'status': 'outdated'}]


@pytest.mark.parametrize('status', [s for s in STATUSES if s != 'outdated'])
def test_an_outdated_frame_does_not_excuse_its_citation(repo, capsys, status):
    """Only the whole use-case marked outdated is left out: under every other status the
    citation of a frame has to hold, whatever the frame says of itself."""
    register(repo, status, frames=OUTDATED_FRAME)
    assert run(repo) == check.STALE_EXIT
    assert 'frame [file not found in the extraction]: app/gone.py:x' in capsys.readouterr().err
    assert run(repo, '--seal') == check.STALE_EXIT
    register(repo, 'outdated', frames=OUTDATED_FRAME)
    assert run(repo) == 0
    assert 'frames marked outdated' not in capsys.readouterr().out


def test_the_check_never_writes_to_the_registry(repo):
    register(repo, hops=['app/gone.py:x'])
    before = (repo / 'docs/matryoshker/usecases.json').read_bytes()
    run(repo)
    run(repo, '--seal')
    assert (repo / 'docs/matryoshker/usecases.json').read_bytes() == before


def edit(repo, old, new):
    path = repo / 'app/loans.py'
    text = path.read_text(encoding='utf-8')
    assert old in text
    path.write_text(text.replace(old, new), encoding='utf-8')


def test_sealed_code_that_changes_fails_until_it_is_sealed_again(repo, capsys):
    register(repo)
    assert run(repo, '--seal') == 0 and run(repo) == 0
    edit(repo, 'return self.check(book)', 'return True')
    assert run(repo) == check.STALE_EXIT
    assert 'not the one that was verified' in capsys.readouterr().err
    assert run(repo, '--seal') == 0 and run(repo) == 0


@pytest.mark.parametrize('old, new', [
    ('        return True\n', '        return False\n'),             # another method
    ('class Loans:', 'import os\n\n\nclass Loans:'),                  # moved down the file
    ('        # a comment\n', '        # another\n\n'),               # comments, blank lines
])
def test_a_change_that_is_not_in_the_cited_code_does_not_matter(repo, old, new):
    register(repo)
    run(repo, '--seal')
    edit(repo, old, new)
    assert run(repo) == 0


def test_without_a_lock_changed_code_is_not_asked_about(repo):
    register(repo)
    edit(repo, 'return self.check(book)', 'return True')
    assert run(repo) == 0


def test_a_use_case_verified_after_sealing_has_to_be_sealed(repo, capsys):
    register(repo, 'inferred')
    run(repo, '--seal')
    assert run(repo) == 0
    register(repo, 'human-verified')
    assert run(repo) == check.STALE_EXIT
    assert 'never sealed' in capsys.readouterr().err


def test_a_stale_citation_cannot_be_sealed(repo):
    register(repo, hops=['app/gone.py:x'])
    assert run(repo, '--seal') == check.STALE_EXIT
    assert not (repo / 'docs/matryoshker/usecases.lock.json').exists()


@pytest.mark.parametrize('name', ['usecases.json', 'config.json', 'map.html'])
def test_a_seal_is_never_written_over_one_of_its_inputs(repo, full_map, name):
    folder = repo / 'docs/matryoshker'
    register(repo, **FULL)
    configure(repo)
    shutil.copy(full_map, folder / 'map.html')
    os.link(folder / name, folder / 'alias.json')           # the same file by another name
    before = {path.name: path.read_bytes() for path in folder.iterdir()}
    for lock in (folder / name, folder / '..' / 'matryoshker' / name, folder / 'alias.json'):
        assert 'a seal would replace it' in str(
            run(repo, '--html', str(folder / 'map.html'), '--seal', '--lock', str(lock)))
        assert {path.name: path.read_bytes() for path in folder.iterdir()} == before
    # A lock is written where there is none, and over one that is there, damaged or not.
    for _ in range(2):
        assert run(repo, '--seal') == 0 and run(repo, '--require-lock') == 0
        (folder / 'usecases.lock.json').write_text('{', encoding='utf-8')
    assert run(repo, '--seal') == 0 and run(repo, '--require-lock') == 0
    assert (folder / 'usecases.json').read_bytes() == before['usecases.json']


def test_only_the_lines_of_code_count_and_a_string_is_code(repo, capsys):
    path = repo / 'app/loans.py'
    path.write_text('def note():\n    return """\n# one\n\n  two  \n"""\n', encoding='utf-8')
    register(repo, hops=['app/loans.py:note'])
    assert run(repo, '--seal') == 0 and run(repo) == 0
    edit(repo, '# one', '# another')
    assert run(repo) == check.STALE_EXIT
    edit(repo, '# another', '# one')
    edit(repo, '\n\n  two', '\n  two')
    assert run(repo) == check.STALE_EXIT


IN_A_METHOD = ('class A:\n    def run(self):\n        if self:\n'
               '            return """SELECT a\nFROM t\n  WHERE b\n"""\n')


@pytest.mark.parametrize('source, old, new', [
    (IN_A_METHOD, '\nFROM t', '\n    FROM t'),                # as deep as the method
    (IN_A_METHOD, '\nFROM t', '\n        FROM t'),
    (IN_A_METHOD, '\n  WHERE b', '\n      WHERE b'),
    (IN_A_METHOD, '\n  WHERE b', '\nWHERE b'),
    (IN_A_METHOD, 'b\n"""', 'b\n    """'),                    # before the closing quotes
    (IN_A_METHOD, 'b\n"""', 'b  \n"""'),
    (IN_A_METHOD, 'a\nFROM', 'a\n\nFROM'),
    (IN_A_METHOD.replace('"""SELECT', 'f"""{self}'), '\nFROM t', '\n    FROM t'),
    (IN_A_METHOD.replace('"""SELECT', 'rb"""SELECT'), '\nFROM t', '\n    FROM t'),
    ("class A:\n    def run(self):\n        return 'a\\\nb'\n", '\nb', '\n    b'),
    ('class A:\n    def run(self):\n        return ("""a\nb""",\n"""c\nd""")\n',
     '\nd', '\n    d'),
], ids=range(11))
def test_the_text_of_a_string_in_an_indented_method_is_never_reindented(repo, source, old, new):
    sealed(repo, source, 'app/loans.py:A.run')
    before = python_value(source)
    edit(repo, old, new)
    assert python_value((repo / 'app/loans.py').read_text(encoding='utf-8')) != before
    assert run(repo) == check.STALE_EXIT


def python_value(source):
    scope = {}
    exec(compile(source, 'cited.py', 'exec'), scope)
    return scope['A']().run()


def test_moving_a_method_in_or_out_keeps_its_seal_and_its_strings(repo):
    """Outer indentation is not code; the lines of a string are not indentation."""
    sealed(repo, IN_A_METHOD, 'app/loans.py:A.run')
    code, quotes, text = IN_A_METHOD.partition('"""')
    deeper = 'if True:\n' + ''.join('    ' + line for line in code.splitlines(True)) + \
        quotes + text
    assert python_value(deeper) == python_value(IN_A_METHOD)
    (repo / 'app/loans.py').write_text(deeper, encoding='utf-8')
    assert run(repo) == 0


@pytest.mark.parametrize('citation', ['app/loans.py:A.run', 'app/loans.py:3', 'app/loans.py',
                                      'app/notes.txt'])
def test_bytes_that_are_not_utf8_are_told_apart(repo, citation):
    source = b'# -*- coding: latin-1 -*-\nclass A:\n    def run(self): return "caf\xe9"\n'
    for name in ('loans.py', 'notes.txt'):
        (repo / 'app' / name).write_bytes(source)
    register(repo, hops=[citation])
    assert run(repo, '--seal') == 0 and run(repo) == 0
    for name in ('loans.py', 'notes.txt'):
        (repo / 'app' / name).write_bytes(source.replace(b'\xe9', b'\xe8'))
    assert run(repo) == check.STALE_EXIT


def test_a_cited_line_is_a_line_of_the_file_and_nothing_else_ends_one(repo):
    """A form feed or a line separator inside a string is text, not the end of a line."""
    path = repo / 'app/loans.py'
    path.write_text('A = "a\x0cb"\nB = 2\nC = 3\n', encoding='utf-8')
    register(repo, hops=['app/loans.py:1-2'])
    assert run(repo, '--seal') == 0 and run(repo) == 0
    path.write_text('A = "a\x1cb"\nB = 2\nC = 3\n', encoding='utf-8')
    assert run(repo) == check.STALE_EXIT
    register(repo, hops=['app/loans.py:4'])
    assert run(repo) == check.STALE_EXIT


def test_an_inherited_method_is_sealed_where_it_is_declared(repo, capsys):
    base, child = repo / 'app/base.py', repo / 'app/child.py'
    base.write_text('class Base:\n    def run(self):\n        return 1\n', encoding='utf-8')
    child.write_text('from app.base import Base\n\n\nclass Child(Base):\n    pass\n',
                     encoding='utf-8')
    register(repo, hops=['app/child.py:Child.run'])
    assert run(repo, '--seal') == 0
    child.write_text(child.read_text(encoding='utf-8') + '\n\nOTHER = 1\n', encoding='utf-8')
    assert run(repo) == 0
    base.write_text('class Base:\n    def run(self):\n        return 2\n', encoding='utf-8')
    assert run(repo) == check.STALE_EXIT
    # The same code, declared by another class: the method Python runs is not the same one.
    base.write_text('class Root:\n    def run(self):\n        return 1\n\n\n'
                    'class Base(Root):\n    pass\n', encoding='utf-8')
    assert run(repo) == check.STALE_EXIT
    assert 'not the one that was verified' in capsys.readouterr().err


@pytest.mark.parametrize('lines, passes', [
    ('2', True), ('2-4', True), ('15', False), ('10-99', False), ('0', False), ('4-2', False)])
def test_a_line_reference_has_to_exist(repo, lines, passes):
    (repo / 'app/loans.py').write_text('\n'.join(f'x{n} = {n}' for n in range(1, 15)) + '\n',
                                       encoding='utf-8')
    register(repo, hops=[f'app/loans.py:{lines}'])
    assert run(repo) == (0 if passes else check.STALE_EXIT)


def test_a_sealed_line_is_that_line_and_not_the_file(repo):
    register(repo, hops=['app/loans.py:4'])
    run(repo, '--seal')
    edit(repo, '        return True\n', '        return False\n')
    assert run(repo) == 0
    edit(repo, 'class Loans:', '# moved down\nclass Loans:')
    assert run(repo) == check.STALE_EXIT


def test_a_file_that_does_not_parse_answers_for_nothing(repo, capsys):
    (repo / 'app/loans.py').write_text('# desk\ndef desk(:\n', encoding='utf-8')
    register(repo, hops=['app/loans.py:desk'])
    assert run(repo) == check.STALE_EXIT
    assert 'does not parse' in capsys.readouterr().err


def test_a_citation_taken_out_after_sealing_is_a_change(repo, capsys):
    register(repo, hops=['app/loans.py:Loans.open', 'app/loans.py:desk'])
    run(repo, '--seal')
    register(repo)
    assert run(repo) == check.STALE_EXIT
    assert 'sealed, and no longer cited' in capsys.readouterr().err


def test_a_sealed_use_case_that_left_the_registry_is_a_change(repo, capsys):
    register(repo)
    run(repo, '--seal')
    (repo / 'docs/matryoshker/usecases.json').write_text('[]', encoding='utf-8')
    assert run(repo) == check.STALE_EXIT
    told = capsys.readouterr().err
    assert 'not in the registry any more' in told and '1 of 1 use-cases' in told


def test_deleting_the_lock_is_no_way_out_when_it_is_required(repo, capsys):
    register(repo)
    assert run(repo) == 0
    assert '--lock: file not found' in str(run(repo, '--require-lock'))
    run(repo, '--seal')
    assert run(repo, '--require-lock') == 0


# ---------------------------------------------------------------------------
# What a name means once the module has run
# ---------------------------------------------------------------------------

def python_has(source, symbol):
    """Whether Python, having run the module, still has a declaration of it under that name."""
    scope = {'__name__': 'cited'}
    exec(compile(source, 'cited.py', 'exec'), scope)
    try:
        found = scope[symbol.split('.')[0]]
        for part in symbol.split('.')[1:]:
            found = inspect.getattr_static(found, part)
    except (KeyError, AttributeError):
        return False
    found = getattr(found, 'fget', None) or getattr(found, '__func__', found)
    found = inspect.unwrap(found)
    return inspect.isclass(found) and found.__module__ == 'cited' or \
        inspect.isfunction(found) and found.__code__.co_filename == 'cited.py'


RUN = 'def run():\n    return 1\n'
A_RUN = 'class A:\n    def run(self):\n        return 1\n'
BASE = 'class Base:\n    def run(self):\n        return 0\n\n\n'
GONE = [
    ('run', RUN + 'del run\n'),
    ('run', RUN + 'run = None\n'),
    ('run', RUN + 'from os.path import join as run\n'),
    ('run', RUN + 'import os as run\n'),
    ('run', RUN + 'run, other = None, 1\n'),
    ('run', 'import io\n\n\n' + RUN + 'with io.StringIO() as run:\n    pass\n'),
    ('run', RUN + '(run := 2)\n'),
    ('run', RUN + 'try:\n    pass\nfinally:\n    del run\n'),
    ('A.run', A_RUN + '    run = None\n'),
    ('A.run', A_RUN + '    del run\n'),
    ('A.run', A_RUN + '    from os.path import join as run\n'),
    ('A.run', A_RUN + 'del A\n'),
    ('A.run', A_RUN + 'A = None\n'),
    ('A', A_RUN + 'A = None\n'),
    ('B.run', BASE + 'class A(Base):\n    def run(self):\n        return 1\n    run = None\n'
              '\n\nclass B(A):\n    pass\n'),
    ('A.run', A_RUN + 'del A.run\n'),
    ('A.run', A_RUN + 'A.run = None\n'),
    ('B.run', BASE + 'class B(Base):\n    pass\n\n\ndel Base.run\n'),
    ('run', 'if False:\n    def run():\n        return 1\n'),
]
KEPT = [
    ('run', RUN),
    ('run', 'import functools\n\n\n' + RUN + 'run = functools.lru_cache(run)\n'),
    ('run', 'import functools\n\n\n@functools.lru_cache\n' + RUN),
    ('run', 'import sys\nif sys.argv:\n    def run():\n        return 1\nelse:\n'
            '    def run():\n        return 2\n'),
    ('run', RUN + 'if not run:\n    run = None\n'),
    ('run', RUN + 'if not run:\n    del run\n'),
    ('run', 'try:\n    from nowhere import run\nexcept ImportError:\n    def run():\n'
            '        return 1\n'),
    ('run', 'run = None\n' + RUN),
    ('run', RUN + 'for run in ():\n    pass\n'),
    ('run', RUN + 'class run:\n    pass\n'),
    ('run', RUN + 'def reset():\n    global run\n    run = None\n'),
    ('run', 'async def run():\n    return 1\n'),
    ('run', RUN + 'from os.path import *\n'),
    ('A.run', A_RUN),
    ('A.run', A_RUN + '    run = staticmethod(run)\n'),
    ('A.run', 'class A:\n    @property\n    def run(self):\n        return 1\n\n'
              '    @run.setter\n    def run(self, value):\n        pass\n'),
    ('A.run', BASE + 'class A(Base):\n    def run(self):\n        return 1\n    del run\n'),
    ('B.run', BASE + 'class A(Base):\n    def run(self):\n        return 1\n    del run\n'
              '\n\nclass B(A):\n    pass\n'),
    ('A', A_RUN + 'A = type(A.__name__, (A,), {})\n'),
    ('A.run', A_RUN + 'if not A:\n    del A.run\n'),
    ('A.run', A_RUN + 'A.run = staticmethod(A.run)\n'),
    ('A.run', BASE + 'class A(Base):\n    def run(self):\n        return 1\n\n\ndel A.run\n'),
]


@pytest.mark.parametrize('symbol, source', GONE, ids=range(len(GONE)))
def test_a_name_python_no_longer_gives_to_the_declaration_fails(repo, capsys, symbol, source):
    assert not python_has(source, symbol)
    (repo / 'app/loans.py').write_text(source, encoding='utf-8')
    register(repo, 'inferred', hops=[f'app/loans.py:{symbol}'])
    assert run(repo) == check.STALE_EXIT
    assert f'{symbol} not declared in app/loans.py' in capsys.readouterr().err


@pytest.mark.parametrize('symbol, source', KEPT, ids=range(len(KEPT)))
def test_a_name_that_may_still_mean_the_declaration_holds(repo, symbol, source):
    assert python_has(source, symbol)
    (repo / 'app/loans.py').write_text(source, encoding='utf-8')
    register(repo, 'inferred', hops=[f'app/loans.py:{symbol}'])
    assert run(repo) == 0


def sealed(repo, source, citation='app/loans.py:run'):
    (repo / 'app/loans.py').write_text(source, encoding='utf-8')
    register(repo, hops=[citation])
    assert run(repo, '--seal') == 0 and run(repo) == 0


@pytest.mark.parametrize('source, old, new', [
    # the getter of a property that has a setter
    ('class A:\n    @property\n    def run(self):\n        return 1\n\n'
     '    @run.setter\n    def run(self, value):\n        pass\n', 'return 1', 'return 2'),
    # each branch that may declare it
    ('import sys\nif sys.argv:\n    def run():\n        return 1\nelse:\n'
     '    def run():\n        return 2\n', 'return 1', 'return 3'),
    ('import sys\nif sys.argv:\n    def run():\n        return 1\nelse:\n'
     '    def run():\n        return 2\n', 'return 2', 'return 3'),
    # what wraps it, and what may replace it
    (RUN + 'run = staticmethod(run)\n', 'staticmethod(run)', 'classmethod(run)'),
    (RUN + 'if not run:\n    run = None\n', 'run = None', 'run = 1'),
    (RUN, 'return 1\n', 'return 1\nif not run:\n    del run\n'),
    # the test that chooses between two declarations, and the one a literal rules out
    ('import sys\nif sys.argv:\n    def run():\n        return 1\nelse:\n'
     '    def run():\n        return 2\n', 'if sys.argv', 'if not sys.argv'),
    ('if True:\n    def run():\n        return 1\nelse:\n    def run():\n        return 2\n',
     'if True', 'if False'),
    (A_RUN, 'return 1\n', 'return 1\n\n\nif not A:\n    A.run = None\n'),
    ('import sys\nmatch sys.argv:\n    case [_]:\n        def run():\n            return 1\n'
     '    case _:\n        def run():\n            return 2\n', 'case [_]', 'case [_, _]'),
    # a statement that starts where the header of its branch ends: at its decorator, and on
    # the line of the header
    ('import sys\nif sys.argv:\n    @staticmethod\n    def run():\n        return 1\n',
     'return 1', 'return 2'),
    (RUN + 'if run: run = max(run,\n                  len)\n', 'len)', 'abs)'),
    # which branch of which statement, when the tests and the declaration read the same
    ('import sys\nif sys.argv:\n    if sys.path:\n        pass\n    else:\n'
     '        def run():\n            return 1\n',
     '    if sys.path:\n        pass\n    else:\n', '    pass\nelse:\n    if sys.path:\n'),
], ids=range(13))
def test_every_declaration_behind_the_name_is_sealed(repo, source, old, new):
    sealed(repo, source, 'app/loans.py:A.run' if 'class A' in source else 'app/loans.py:run')
    edit(repo, old, new)
    assert run(repo) == check.STALE_EXIT


def test_what_no_longer_stands_behind_the_name_is_not_sealed(repo):
    sealed(repo, 'def run():\n    return 0\n\n\n' + RUN)
    edit(repo, 'return 0', 'return 5')
    assert run(repo) == 0


def test_a_method_cited_by_its_bare_name_is_sealed_with_its_class(repo, capsys):
    """The same code under another class, or outside any, is not the method that was read."""
    sealed(repo, A_RUN)
    (repo / 'app/loans.py').write_text(A_RUN.replace('class A', 'class B'), encoding='utf-8')
    assert run(repo) == check.STALE_EXIT
    assert 'not the one that was verified' in capsys.readouterr().err
    sealed(repo, RUN)
    (repo / 'app/loans.py').write_text(
        'class B:\n    @staticmethod\n    def run():\n        return 1\n', encoding='utf-8')
    assert run(repo) == check.STALE_EXIT
    assert '@' not in seal_of(repo, 'app/loans.py:run')
    sealed(repo, A_RUN)
    assert seal_of(repo, 'app/loans.py:run').endswith('@app/loans.py:A.run')


def test_a_bare_name_that_several_classes_declare_is_ambiguous(repo, capsys):
    source = A_RUN + '\n\n' + A_RUN.replace('class A', 'class B')
    (repo / 'app/loans.py').write_text(source, encoding='utf-8')
    register(repo, 'inferred', hops=['app/loans.py:run'])
    assert run(repo) == check.STALE_EXIT
    assert 'run is a method of A and B in app/loans.py: write the class too' \
        in capsys.readouterr().err
    # a class the module no longer has does not count
    (repo / 'app/loans.py').write_text(source + 'del B\n', encoding='utf-8')
    assert run(repo) == 0


def test_a_deleted_override_lets_the_inherited_method_through(repo, capsys):
    (repo / 'app/base.py').write_text(BASE, encoding='utf-8')
    child = 'from app.base import Base\n\n\nclass A(Base):\n    def run(self):\n' \
            '        return 1\n    del run\n'
    (repo / 'app/loans.py').write_text(child, encoding='utf-8')
    register(repo, hops=['app/loans.py:A.run'])
    assert run(repo, '--seal') == 0
    assert seal_of(repo, 'app/loans.py:A.run').endswith('@app/base.py:Base.run')
    edit(repo, 'return 1', 'return 2')              # the override Python no longer has
    assert run(repo) == 0
    (repo / 'app/base.py').write_text(BASE.replace('return 0', 'return 9'), encoding='utf-8')
    assert run(repo) == check.STALE_EXIT


# ---------------------------------------------------------------------------
# A language this check does not parse
# ---------------------------------------------------------------------------

ONLY_IN_A_COMMENT = [
    ('page.js', '// run was removed\nexport function other() {}\n'),
    ('page.js', 'export function other() {} // run\n'),
    ('page.js', '/* run\n   was here */\nexport function other() {}\n'),
    ('page.js', 'const other = "x"; // run "quoted"\n'),
    ('page.js', 'const other = `one\ntwo`; // run\n'),
    ('page.js', "const other = 'it\\'s'; // run\n"),
    ('page.tsx', 'const other = <p>text</p>; /** run */\n'),
    ('page.go', 'package main\n\n// run does things\nfunc other() {}\n'),
    ('page.java', 'class Other {\n    /* run */ void other() {}\n}\n'),
    ('page.rs', '/// run\nfn other() {}\n'),
    ('page.rb', '# run was removed\ndef other; end\n'),
    ('page.rb', 'def other; end # run\n'),
    ('page.sh', '#!/bin/sh\n# run\nother() { :; }\n'),
    ('page.yml', 'other: 1  # run\n'),
    ('page.pyi', 'def other() -> int: ...  # run\n'),
    ('page.sql', 'SELECT other -- run\nFROM t;\n'),
    ('page.sql', '/* run */ SELECT other FROM t;\n'),
    ('page.html', '<p>other</p><!-- run -->\n'),
    ('page.html', '<p>other</p><!-- <script>function run() {}</script> -->\n'),
    ('page.vue', '<template><!-- run --><p/></template>\n<script>\n// run\n'
                 'const other = 1 /* run */\n</script>\n'),
]
NOT_A_COMMENT = [
    ('page.js', 'const url = "http://x/"; function run() {}\n'),
    ('page.js', "const url = 'http://x/'; function run() {}\n"),
    ('page.js', 'const text = `\n// a line of text ${run()}\n`\n'),
    ('page.js', 'const s = "a\\"// b"; run()\n'),
    ('page.js', 'const re = /\\/\\//; function run() {}\n'),
    ('page.js', 'const x = 1 /* never closed\nfunction run() {}\n'),
    ('page.js', "const s = \"it's\"; const t = 'a // b'; run()\n"),
    ('page.jsx', "const a = <p>Don't</p>; const b = 'x'; function run() {}\n"),
    ('page.go', 'var s = `raw // text`; func run() {}\n'),
    ('page.rb', 'x = "#{run}"\n'),
    ('page.rb', "x = '#'; def run; end\n"),
    ('page.sh', 'echo "$#"; n=${#list}; run\n'),
    ('page.yml', 'url: http://x/#run\n'),
    ('page.sql', "SELECT '--', run FROM t;\n"),
    ('page.sql', 'SELECT a--run\nFROM t;\n'),
    ('page.html', '<a href="//cdn/x">run</a>\n'),
    ('page.vue', '<template><a href="//x">run</a></template>\n'),
    ('page.vue', '<script>\nconst url = "//x"; const run = 1\n</script>\n'),
    ('page.html', '<script>const s = "<!--"; run()</script><!-- x -->\n'),
    ('page.css', '.a { background: url(//x/run.png) }\n'),
    ('page.md', 'See // run\n'),
    ('page.txt', '# run\n'),
]


@pytest.mark.parametrize('name, source', ONLY_IN_A_COMMENT, ids=range(len(ONLY_IN_A_COMMENT)))
def test_a_name_that_is_only_in_a_comment_is_not_in_the_file(repo, capsys, name, source):
    (repo / 'app' / name).write_text(source, encoding='utf-8')
    register(repo, 'inferred', hops=[f'app/{name}:run'])
    assert run(repo) == check.STALE_EXIT
    assert f'run does not appear in app/{name}' in capsys.readouterr().err
    register(repo, 'inferred', hops=[f'app/{name}:other'])
    assert run(repo) == 0


@pytest.mark.parametrize('name, source', NOT_A_COMMENT, ids=range(len(NOT_A_COMMENT)))
def test_what_may_not_be_a_comment_is_left_in(repo, name, source):
    """A check that fails on code that is there is worse than one that misses a comment."""
    (repo / 'app' / name).write_text(source, encoding='utf-8')
    register(repo, 'inferred', hops=[f'app/{name}:run'])
    assert run(repo) == 0


def test_the_summary_says_how_many_citations_were_only_found_as_text(repo, capsys):
    (repo / 'app/page.js').write_text('export function openDesk() {}\n', encoding='utf-8')
    register(repo, 'inferred', hops=['app/loans.py:desk', 'app/page.vue:openDesk',
                                     'app/page.js:openDesk', 'app/page.js', 'app/page.js:1'])
    assert run(repo) == 0
    assert capsys.readouterr().out == (
        'check: 1 use-cases, 5 citations, all current; 2 of them were only found as text, '
        'in a language this check does not parse\n')
    register(repo, 'inferred', hops=['app/loans.py:desk', 'app/page.js', 'app/page.js:1'])
    assert run(repo) == 0
    assert capsys.readouterr().out == 'check: 1 use-cases, 3 citations, all current\n'


# ---------------------------------------------------------------------------
# Which file a citation means
# ---------------------------------------------------------------------------

def test_a_file_of_the_same_name_does_not_stand_in_for_a_deleted_one(repo, capsys):
    (repo / 'other').mkdir()
    (repo / 'other/loans.py').write_text(LOANS, encoding='utf-8')
    register(repo)
    assert run(repo) == 0
    (repo / 'app/loans.py').unlink()
    assert run(repo) == check.STALE_EXIT
    assert 'file not found in the extraction; other/loans.py has the same name' \
        in capsys.readouterr().err


def test_a_bare_file_name_is_a_file_at_the_root(repo, capsys):
    """A file of that name in a folder is another file: it never takes the citation over."""
    for path in ('desk.py', 'app/desk.py'):
        (repo / path).write_text(f'def run():\n    return "{path}"\n', encoding='utf-8')
    register(repo, 'inferred', hops=['desk.py:run'])
    assert run(repo) == 0
    (repo / 'desk.py').unlink()
    assert run(repo) == check.STALE_EXIT
    assert 'file not found in the extraction; app/desk.py has the same name' \
        in capsys.readouterr().err
    register(repo, 'inferred', hops=['app/desk.py:run'])
    assert run(repo) == 0


def test_a_prefix_never_hands_a_citation_over_to_another_file(repo, capsys):
    """With a prefix a path may be two files. Then it is none, before one of them goes."""
    for path in ('desk.py', 'app/desk.py'):
        (repo / path).write_text(f'def run():\n    return "{path}"\n', encoding='utf-8')
    configure(repo, hop_path_prefixes=['app'])
    register(repo, 'inferred', hops=['desk.py:run'])
    assert run(repo) == check.STALE_EXIT
    assert 'ambiguous path with hop_path_prefixes: desk.py and app/desk.py exist' \
        in capsys.readouterr().err
    register(repo, 'inferred', hops=['loans.py:desk', 'app/desk.py:run'])
    assert run(repo) == 0


def test_the_explanation_does_not_stand_in_for_the_citation(repo):
    (repo / 'app/next.py').write_text('def go(): pass\n', encoding='utf-8')
    register(repo, hops=['app/loans.py:desk — calls app/next.py:go'],
             entry_points=['http: GET /desk (app/loans.py:desk) — see app/next.py:go'])
    assert run(repo) == 0
    (repo / 'app/loans.py').unlink()
    assert run(repo) == check.STALE_EXIT


def test_a_citation_into_an_excluded_folder_is_not_on_the_map(repo):
    (repo / 'omit').mkdir()
    (repo / 'omit/a.py').write_text('def a(): pass\n', encoding='utf-8')
    register(repo, hops=['omit/a.py:a'])
    assert run(repo) == 0
    assert run(repo, '--exclude', 'x, omit/') == check.STALE_EXIT


PATTERNS = ['omit/', '/top', 'a/b', 'deep/**', '**/any/x.py', 'm/**/n.py', '*.Vue', 'q?.py',
            '[ab]c.py', '[!z]d.py', '!keep/omit/in.py', 'keep/*', '!keep/yes.py', r'\#h.py',
            '# a comment', ' ', 'trail.py ', 'gen*/', 'w/**/', r'esc\/', r'mid\/dle.py']
PATHS = ['omit', 'omit/a.py', 'x/omit/a.py', 'x/omit', 'top', 'x/top', 'top/y.py', 'a/b/c.py',
         'x/a/b/c.py', 'deep/a/b.py', 'deep', 'any/x.py', 'q/any/x.py', 'm/n.py', 'm/1/2/n.py',
         'page.vue', 'q1.py', 'q12.py', 'ac.py', 'cc.py', 'zd.py', 'yd.py', 'keep/omit/in.py',
         'keep/no.py', 'keep/yes.py', '#h.py', 'trail.py', 'gen1/a.py', 'gen1', 'src/ok.py',
         'dist/a.js', 'x/node_modules/a.js', 'poetry.lock', 'OMIT/a.py', 'w/a.py', 'w/x/a.py',
         'x/w/a.py', 'esc/a.py', 'mid/dle.py']
if os.sep == '/':
    PATHS.append('esc\\/a.py')                # a file name holds a backslash only there


@pytest.mark.skipif(shutil.which('node') is None or not os.path.isdir(
    os.path.join(REPO_ROOT, 'extractor/node_modules/ignore')),
    reason='needs Node and the extractor dependencies')
def test_the_check_leaves_out_what_the_extractor_leaves_out(tmp_path):
    from pipeline import gitignore
    (tmp_path / '.understandignore').write_text('ok.py\n!src/ok.py\nyd.py\n', encoding='utf-8')
    script = ("import { createIgnoreFilter, DEFAULT_IGNORE_PATTERNS } from "
              "'./vendor/core/dist/ignore-filter.js';"
              "const [root, patterns, paths] = JSON.parse(process.argv[1]);"
              "const f = createIgnoreFilter(root, patterns);"
              "console.log(JSON.stringify([DEFAULT_IGNORE_PATTERNS, paths.map(f.isIgnored)]))")
    out = subprocess.run(
        ['node', '--input-type=module', '-e', script,
         json.dumps([str(tmp_path), PATTERNS, PATHS])],
        cwd=os.path.join(REPO_ROOT, 'extractor'), capture_output=True, text=True,
        encoding='utf-8')
    assert out.returncode == 0, out.stderr
    defaults, answers = json.loads(out.stdout)
    assert list(gitignore.DEFAULTS) == defaults
    ignored = gitignore.ignore_filter(str(tmp_path), PATTERNS)
    assert {p: ignored(p) for p in PATHS} == dict(zip(PATHS, answers))


def test_outside_git_the_walk_skips_the_folders_the_extractor_skips(repo):
    with open(os.path.join(REPO_ROOT, 'extractor/scan-project.mjs'), encoding='utf-8') as fh:
        listed = re.search(r'HARD_SKIP_DIRS = new Set\(\[(.*?)\]\)', fh.read(), re.S).group(1)
    skipped = re.findall(r"'([^']+)'", listed)
    for folder in (*skipped, '.hive'):
        (repo / 'app' / folder).mkdir()
        (repo / 'app' / folder / 'x.py').write_text('def x(): pass\n', encoding='utf-8')
    # no pattern leaves them out, so only the walk does
    found = check.repo_files(str(repo), ','.join(f'!{folder}/' for folder in skipped))
    assert [f for f in found if f.endswith('/x.py')] == ['app/.hive/x.py']


# ---------------------------------------------------------------------------
# The published map
# ---------------------------------------------------------------------------

def extraction(repo, tmp):
    """What the two build steps that read the registry are given: an extraction of the
    one Python file, a config, the registry and the repository."""
    es = {'results': [{'path': 'app/loans.py', 'language': 'python', 'fileCategory': 'code',
                       'totalLines': 15}]}
    for name, value in (('es', es), ('im', {'importMap': {}}), ('config', CONFIG)):
        (tmp / f'{name}.json').write_text(json.dumps(value), encoding='utf-8')
    return ['--es', str(tmp / 'es.json'), '--imports', str(tmp / 'im.json'),
            '--config', str(tmp / 'config.json'), '--ucs',
            str(repo / 'docs/matryoshker/usecases.json'), '--repo', str(repo)]


def build_map(repo, tmp):
    """Builds the map of the registry as it stands, with the scripts of the pipeline."""
    def step(script, out, *args):
        done = subprocess.run([sys.executable, os.path.join(REPO_ROOT, 'pipeline', script),
                               *args, '--out', str(tmp / out)],
                              capture_output=True, text=True, encoding='utf-8')
        assert done.returncode == 0, done.stderr
    given = extraction(repo, tmp)
    step('prep_data.py', 'data.json', *given)
    step('prep_extra.py', 'extra.json', *given)
    step('inject.py', 'map.html', '--data', str(tmp / 'data.json'), '--extra',
         str(tmp / 'extra.json'), '--template',
         os.path.join(REPO_ROOT, 'viewer/template.html'))
    return str(tmp / 'map.html')


@pytest.fixture
def published(repo, tmp_path):
    return lambda: build_map(repo, tmp_path)


@pytest.fixture(scope='module')
def full_map(tmp_path_factory):
    """The map of a registry that says FULL, built once. What --html compares is what the
    registry said, so the map of one repository answers for another that says the same."""
    tmp = tmp_path_factory.mktemp('full')
    repo = new_repo(tmp / 'repo')
    register(repo, **FULL)
    return build_map(repo, tmp)


@pytest.fixture
def strict(repo, tmp_path, monkeypatch):
    """The exit codes of (prep_data.py --strict, prep_extra.py --strict): the two build
    steps that read the registry, each run alone."""
    given = extraction(repo, tmp_path)

    def step(script):
        monkeypatch.setattr(sys, 'argv', [script.__name__, *given, '--strict', '--out',
                                          str(tmp_path / 'strict.json')])
        try:
            script.main()
        except SystemExit as stop:
            return stop.code
        return 0
    return lambda: (step(prep_data), step(prep_extra))


SHUT = 'app/loans.py:Loans.shut'                 # the file is there, the method is not
STALE = {   # what is wrong: (prep_data.py --strict, prep_extra.py --strict, check.py)
    'a hop, no file': ({'hops': ['app/loans.py:desk', 'app/gone.py:x']}, (3, 0, 3)),
    'a hop, no symbol': ({'hops': ['app/loans.py:desk', SHUT]}, (3, 0, 3)),
    'an entry point, no file': ({'entry_points': ['http: GET /x (app/gone.py:x)']}, (0, 3, 3)),
    'an entry point, no symbol': ({'entry_points': [f'http: GET /x ({SHUT})']}, (0, 3, 3)),
    'an outdated frame, no file': ({'frames': OUTDATED_FRAME}, (3, 0, 3)),
    'a frame, no symbol': ({'frames': [OUTDATED_FRAME[0], dict(OUTDATED_FRAME[1], hop=SHUT,
                                                              status='inferred')]}, (3, 0, 3)),
    # the stack is the build's to draw: the check only asks whether what is cited is there
    'a hop no frame cites': ({'hops': ['app/loans.py:desk'], 'frames': OUTDATED_FRAME[:1]},
                             (3, 0, 0)),
}


@pytest.mark.parametrize('wrong', STALE)
def test_each_gate_fails_on_what_it_promises_and_outdated_is_the_way_out_of_all(
        repo, strict, wrong):
    """A citation that names no file, or a symbol the file does not have, fails the check
    and the step of the strict build that draws it; marking the whole use-case outdated is
    the one way out of both."""
    said, fails = STALE[wrong]
    register(repo, 'inferred', **said)
    assert (*strict(), run(repo)) == fails
    register(repo, 'outdated', **said)
    assert (*strict(), run(repo)) == (0, 0, 0)


def embedded(html):
    with open(html, encoding='utf-8') as fh:
        return json.loads(viewer_node.EMBEDDED.search(fh.read()).group(2))


def test_the_map_keeps_what_broke_and_is_still_the_map_of_this_registry(repo, published):
    """What broke comes from the code, like the proof of a frame: the registry is the same."""
    said = dict(hops=['app/gone.py:x — went away', 'app/loans.py:Loans.shut'],
                entry_points=['http: GET /x (app/gone.py:x)', 'app/loans.py:Loans.shut'],
                frames=[{'id': 'F1', 'edge': 'entry', 'hop': 'app/loans.py:Loans.open'},
                        {'id': 'F2', 'parent': 'F1', 'hop': 'app/nowhere.py:y'},
                        {'id': 'F3', 'parent': 'F1', 'hop': 'app/loans.py:Loans.shut'}])
    register(repo, 'outdated', **said)
    html = published()
    assert embedded(html)['ucs'][0]['broken'] == [
        {'k': 'hop', 'c': 'app/gone.py:x — went away', 'why': 'no_file'},
        {'k': 'hop', 'c': 'app/loans.py:Loans.shut', 'why': 'no_symbol'},
        {'k': 'entry', 'c': 'http: GET /x (app/gone.py:x)', 'why': 'no_file'},
        {'k': 'entry', 'c': 'app/loans.py:Loans.shut', 'why': 'no_symbol'},
        {'k': 'frame', 'c': 'app/nowhere.py:y', 'why': 'no_file'},
        {'k': 'frame', 'c': 'app/loans.py:Loans.shut', 'why': 'no_symbol'}]
    # an entry point whose symbol is not there is kept, and says so
    assert [(e['symbol'], e.get('broken')) for e in embedded(html)['entry_points']] == [
        ('Loans.shut', 'no_symbol')]
    assert run(repo, '--html', html) == 0
    # a citation that does not resolve is still what the registry says: another one that
    # does not resolve either is another registry
    register(repo, 'outdated', **dict(said, hops=['app/other.py:x — went away', said['hops'][1]]))
    assert run(repo, '--html', html) == check.STALE_EXIT
    register(repo, 'outdated', **said)
    edit(repo, '    def check(self', '    def shut(self')           # the code catches up
    assert run(repo, '--html', html) == 0
    # the first hop stands in for an entry point: a symbol that is gone is said there too,
    # and a whole file is not a symbol that is gone
    for hop, broken in (('app/loans.py:Loans.gone', 'no_symbol'), ('app/loans.py', None)):
        register(repo, 'outdated', hops=[hop])
        assert run(repo, '--html', html) == check.STALE_EXIT
        assert [e.get('broken') for e in embedded(published())['entry_points']] == [broken]


def test_a_use_case_with_nothing_broken_has_no_such_key(full_map):
    assert 'broken' not in embedded(full_map)['ucs'][0]


FULL = {'goal': 'lend', 'rules': ['one each'], 'seam_crossing': False,
        'hops': ['app/loans.py:Loans.open — branch: lends', 'app/loans.py:desk — serves'],
        'entry_points': ['http: POST /loans (app/loans.py:Loans)'],
        'frames': [{'id': 'F1', 'hop': 'app/loans.py:Loans.open', 'role': 'r', 'edge': 'entry'},
                   {'id': 'F2', 'parent': 'F1', 'hop': 'app/loans.py:desk', 'edge': 'call'}]}


@pytest.mark.parametrize('change', [
    {'status': 'inferred'}, {'name': 'UC-02 Lend'}, {'actor': 'Clerk'}, {'goal': 'x'},
    {'rules': []}, {'seam_crossing': True}, {'hops': FULL['hops'][:1]},
    {'hops': ['app/loans.py:Loans.open — branch: gives', FULL['hops'][1]]},
    {'hops': ['app/loans.py:Loans.open — seam: lends', FULL['hops'][1]]},
    {'hops': FULL['hops'][::-1]},
    {'frames': FULL['frames'][:1]},
    {'frames': [FULL['frames'][0], dict(FULL['frames'][1], edge='event')]},
    {'entry_points': []}, {'entry_points': ['http: POST /loans (app/loans.py:desk)']},
    {'entry_points': ['http: PUT /loans (app/loans.py:Loans)']},
    {'entry_points': ['cli: POST /loans (app/loans.py:Loans)']},
], ids=lambda change: next(iter(change)))
def test_a_map_built_from_another_registry_fails(repo, full_map, capsys, change):
    register(repo, **FULL)
    assert run(repo, '--html', full_map) == 0
    register(repo, **dict(FULL, **change))
    assert run(repo, '--html', full_map) == check.STALE_EXIT
    assert 'Rebuild the map' in capsys.readouterr().err


def test_a_map_without_digests_is_not_the_map_of_an_empty_registry(
        repo, full_map, published, tmp_path):
    with open(full_map, encoding='utf-8') as fh:
        page = fh.read()
    old = tmp_path / 'old.html'
    old.write_text(re.sub(r',\s*"sum":\s*"\w+"', '', page), encoding='utf-8')
    assert 'sum' not in embedded(old)['ucs'][0]
    (repo / 'docs/matryoshker/usecases.json').write_text('[]', encoding='utf-8')
    assert run(repo, '--html', str(old)) == check.STALE_EXIT
    assert run(repo, '--html', published()) == 0


# ---------------------------------------------------------------------------
# In git, in a hook and in CI
# ---------------------------------------------------------------------------

needs_git = pytest.mark.skipif(shutil.which('git') is None, reason='git is not on PATH')


def git(repo, *args):
    done = subprocess.run(['git', '-C', str(repo), '-c', 'user.name=t', '-c', 'user.email=t@t',
                           *args], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def track(repo):
    """Makes the folder a git repository that has every file there in its index."""
    git(repo, 'init', '-q')
    git(repo, 'add', '-A')


@needs_git
def test_in_a_git_repository_an_untracked_file_does_not_count(repo):
    register(repo, hops=['app/loans.py:desk', 'app/new.py:x'])
    track(repo)
    (repo / 'app/new.py').write_text('def x(): pass\n', encoding='utf-8')
    assert run(repo) == check.STALE_EXIT
    git(repo, 'add', '-A')
    assert run(repo) == 0


@needs_git
@pytest.mark.parametrize('name', ['usecases.json', 'usecases.lock.json', 'config.json'])
def test_a_registry_or_a_lock_git_does_not_have_is_refused(tmp_path, repo, name):
    """Elsewhere the commit would come without it, and the check would answer otherwise."""
    register(repo)
    configure(repo)
    run(repo, '--seal')
    track(repo)
    assert run(repo) == 0
    git(repo, 'rm', '-q', '--cached', f'docs/matryoshker/{name}')
    assert 'not tracked by git' in str(run(repo))
    # A link in its place, tracked, to a file that is not: git has the link alone.
    kept = repo / 'docs/matryoshker' / name
    kept.replace(kept.with_name('local-' + name))
    try:
        os.symlink('local-' + name, kept)
    except OSError:
        pytest.skip('this system does not let the test create a link')
    git(repo, 'add', f'docs/matryoshker/{name}')
    assert f'{name} is a symbolic link' in str(run(repo))
    if os.name == 'posix':
        assert (committing(repo), action(clean_checkout(repo, tmp_path / 'clean'))) == (1, 1)


@needs_git
def test_a_link_is_not_a_file_of_the_repository(repo, tmp_path):
    (tmp_path / 'outside').mkdir()
    (tmp_path / 'outside/secret.py').write_text('def key(): pass\n', encoding='utf-8')
    try:
        os.symlink(tmp_path / 'outside/secret.py', repo / 'app/linked.py')
    except OSError:
        pytest.skip('this system does not let the test create a link')
    register(repo, hops=['app/linked.py:key'])
    track(repo)
    assert run(repo) == check.STALE_EXIT
    # A folder that becomes a link after its files were committed.
    register(repo, hops=['lib/secret.py:key'])
    (repo / 'lib').mkdir()
    (repo / 'lib/secret.py').write_text('def key(): pass\n', encoding='utf-8')
    git(repo, 'add', '-A')
    assert run(repo) == 0
    shutil.rmtree(repo / 'lib')
    os.symlink(tmp_path / 'outside', repo / 'lib')
    assert run(repo) == check.STALE_EXIT
    registry = repo / 'docs/matryoshker/usecases.json'
    registry.replace(tmp_path / 'outside/usecases.json')
    os.symlink(tmp_path / 'outside/usecases.json', registry)
    assert 'is a symbolic link' in str(run(repo))


def hook(repo, *args):
    """The entry of .pre-commit-hooks.yaml, run the way pre-commit does: from the root."""
    with open(os.path.join(REPO_ROOT, '.pre-commit-hooks.yaml'), encoding='utf-8') as fh:
        entry = re.search(r'^  entry: (\S+)$', fh.read(), re.M).group(1)
    path = os.path.join(REPO_ROOT, entry)
    command = [path] if os.name == 'posix' else [sys.executable, path]
    return subprocess.run([*command, *args], cwd=repo, capture_output=True, text=True).returncode


def action(root, **inputs):
    """The script of action.yml, with the inputs a workflow gives and the declared defaults."""
    with open(os.path.join(REPO_ROOT, 'action.yml'), encoding='utf-8') as fh:
        text = fh.read()
    script = text[text.index('run: |') + 6:]
    assert '${{' not in script, 'an input pasted into the script is a shell injection'
    defaults = dict(re.findall(r"^  ([\w-]+):\n    description:.*\n    default: '?([^'\n]*)'?$",
                               text, re.M))
    given = re.findall(r'^        (MTK_\w+): \$\{\{ inputs\.([\w-]+) \}\}$', text, re.M)
    assert {name for _, name in given} == set(defaults) and set(inputs) <= set(defaults)
    env = dict(os.environ, GITHUB_ACTION_PATH=REPO_ROOT,
               **{var: inputs.get(name, defaults[name]) for var, name in given})
    return subprocess.run(['bash', '-e', '-o', 'pipefail', '-c', script], cwd=root, env=env,
                          capture_output=True, text=True).returncode


@needs_git
@pytest.mark.skipif(os.name != 'posix', reason='the action runs in bash')
@pytest.mark.parametrize('where', ['.', 'service'])
def test_the_hook_and_the_action_answer_the_same(tmp_path, repo, where):
    root = tmp_path / 'work'
    shutil.copytree(repo, root / where)
    register(root / where)
    track(root)
    flags, inputs = ([], {}) if where == '.' else (['--repo', where], {'repo': where})

    def both(*more, **extra):
        return hook(root, *flags, *more), action(root, **inputs, **extra)

    assert both() == (0, 0)
    assert both('--require-lock', **{'require-lock': 'true'}) == (1, 1)
    assert both('--exclude', 'app/ , "$(id)"', exclude='app/ , "$(id)"') == (3, 3)
    # a config and a lock kept somewhere else: the citation needs the one, the seal is the other
    config, lock = f'{where}/kept/map.json', f'{where}/kept/seal.json'
    (root / where / 'kept').mkdir()
    (root / config).write_text(json.dumps(dict(CONFIG, hop_path_prefixes=['app'])),
                               encoding='utf-8')
    register(root / where, hops=['loans.py:Loans.open'])
    git(root, 'add', '-A')
    assert both() == (3, 3)
    assert hook(root, *flags, '--config', config, '--lock', lock, '--seal') == 0
    git(root, 'add', '-A')
    assert both('--config', config, '--lock', lock, '--require-lock', config=config, lock=lock,
                **{'require-lock': 'true'}) == (0, 0)
    register(root / where)
    (root / where / 'app/loans.py').unlink()
    assert both() == (3, 3)


def committing(repo, *args):
    """The exit code of the hook inside a real `git commit`, started the way pre-commit
    starts a `language: script` hook: the entry itself, from the root, with git's own
    environment around it. Files git does not track are still there."""
    with open(os.path.join(REPO_ROOT, '.pre-commit-hooks.yaml'), encoding='utf-8') as fh:
        entry = re.search(r'^  entry: (\S+)$', fh.read(), re.M).group(1)
    code = repo / '.git/hook-exit'
    script = repo / '.git/hooks/pre-commit'
    script.write_text('#!/bin/sh\n%s\necho $? > %s\nexit "$(cat %s)"\n' % (
        shlex.join([os.path.join(REPO_ROOT, entry), *args]), shlex.quote(str(code)),
        shlex.quote(str(code))), encoding='utf-8')
    script.chmod(0o755)
    done = subprocess.run(['git', '-C', str(repo), '-c', 'user.name=t', '-c', 'user.email=t@t',
                           'commit', '-q', '--allow-empty', '-m', 'try'],
                          capture_output=True, text=True)
    hooked = int(code.read_text(encoding='utf-8'))
    assert (done.returncode == 0) == (hooked == 0), done.stderr
    return hooked


def clean_checkout(repo, to):
    """What a runner checks out: the files of the index and nothing else."""
    shutil.rmtree(to, ignore_errors=True)
    git(repo, 'checkout-index', '-a', f'--prefix={to}{os.sep}')
    return to


LOCAL = {                        # exclusion files and folders a commit would not carry
    'a root file': {'.understandignore': 'app/loans.py\n'},
    'a file of the data folder': {'.ua/.understandignore': 'app/\n'},
    'a file of the older data folder': {'.understand-anything/.understandignore': 'app/\n'},
    'both': {'.understandignore': 'loans.py\n', '.ua/.understandignore': 'app/\n'},
}


@needs_git
@pytest.mark.skipif(os.name != 'posix', reason='the action and the hook run in a POSIX shell')
@pytest.mark.parametrize('local', LOCAL)
def test_an_exclusion_file_git_does_not_have_changes_no_answer(tmp_path, repo, local):
    """The commit is checked the same in the work tree it was made in and anywhere else."""
    register(repo, 'inferred', hops=['app/loans.py:desk'])
    track(repo)
    for path, text in LOCAL[local].items():
        (repo / path).parent.mkdir(exist_ok=True)
        (repo / path).write_text(text, encoding='utf-8')
    done = subprocess.run([sys.executable, os.path.join(REPO_ROOT, 'pipeline/check.py')],
                          cwd=repo, capture_output=True, text=True)
    assert done.returncode == 0
    for path in LOCAL[local]:
        assert f'check: {path} is not tracked by git, so it is not applied' in done.stderr
    assert (committing(repo), action(clean_checkout(repo, tmp_path / 'clean'))) == (0, 0)
    git(repo, 'add', '-A')                           # now the commit carries them
    assert (committing(repo), action(clean_checkout(repo, tmp_path / 'clean'))) == (3, 3)


@needs_git
@pytest.mark.skipif(os.name != 'posix', reason='the action and the hook run in a POSIX shell')
def test_the_data_folder_is_the_one_git_has(tmp_path, repo):
    """An older data folder that only exists here does not hide the tracked exclusions."""
    register(repo, 'inferred', hops=['app/loans.py:desk'])
    (repo / '.ua').mkdir()
    (repo / '.ua/.understandignore').write_text('app/\n', encoding='utf-8')
    track(repo)
    (repo / '.understand-anything').mkdir()
    (repo / '.understand-anything/graph.json').write_text('{}', encoding='utf-8')
    assert (committing(repo), action(clean_checkout(repo, tmp_path / 'clean'))) == (3, 3)
    git(repo, 'add', '-A')                           # tracked: the extractor reads that one
    assert (committing(repo), action(clean_checkout(repo, tmp_path / 'clean'))) == (0, 0)


@needs_git
@pytest.mark.parametrize('linked', ['.understandignore', '.ua/.understandignore', '.ua'])
def test_an_exclusion_file_behind_a_link_is_not_applied(tmp_path, repo, capsys, linked):
    """Tracked or not, in git or not: what a link leads to is not the repository's."""
    outside = tmp_path / 'outside'
    (outside / '.ua').mkdir(parents=True)
    for path in (outside / '.understandignore', outside / '.ua/.understandignore'):
        path.write_text('app/\n', encoding='utf-8')
    register(repo, 'inferred', hops=['app/loans.py:desk'])
    (repo / linked).parent.mkdir(exist_ok=True)
    try:
        os.symlink(outside / linked, repo / linked)
    except OSError:
        pytest.skip('this system does not let the test create a link')
    name = linked if linked.endswith('ignore') else '.ua/.understandignore'
    assert run(repo) == 0                            # outside git
    assert f'check: {name} is a symbolic link, or behind one, so it is not applied' \
        in capsys.readouterr().err
    track(repo)
    assert run(repo) == 0
    assert f'check: {name} is ' in capsys.readouterr().err
    if os.name == 'posix':
        assert action(clean_checkout(repo, tmp_path / 'clean')) == 0


def test_outside_git_an_exclusion_file_is_applied(repo, capsys):
    register(repo, 'inferred', hops=['app/loans.py:desk'])
    (repo / '.understandignore').write_text('app/\n', encoding='utf-8')
    assert run(repo) == check.STALE_EXIT
    assert 'not applied' not in capsys.readouterr().err


@needs_git
@pytest.mark.skipif(os.name != 'posix', reason='the action and the hook run in a POSIX shell')
def test_a_file_the_commit_takes_out_is_gone_for_the_hook_and_for_the_action(tmp_path, repo):
    register(repo, 'inferred', hops=['app/loans.py:desk'])
    track(repo)
    assert (committing(repo), action(clean_checkout(repo, tmp_path / 'clean'))) == (0, 0)
    git(repo, 'rm', '-q', '--cached', 'app/loans.py')        # still on the disk
    assert (committing(repo), action(clean_checkout(repo, tmp_path / 'clean'))) == (3, 3)


@needs_git
@pytest.mark.skipif(shutil.which('pre-commit') is None, reason='pre-commit is not installed')
def test_pre_commit_itself_runs_the_hook_of_this_checkout(tmp_path, repo):
    """`pre-commit try-repo` reads .pre-commit-hooks.yaml here and runs the hook there."""
    if not os.path.exists(os.path.join(REPO_ROOT, '.git')):
        pytest.skip('this copy of the repository is not a git checkout')
    register(repo, 'inferred', hops=['app/loans.py:desk'])
    track(repo)
    git(repo, 'commit', '-q', '-m', 'one')
    (repo / '.understandignore').write_text('app/\n', encoding='utf-8')

    def pre_commit():
        done = subprocess.run(
            ['pre-commit', 'try-repo', REPO_ROOT, 'matryoshker-check', '--all-files',
             '--verbose'], cwd=repo, capture_output=True, text=True,
            env=dict(os.environ, PRE_COMMIT_HOME=str(tmp_path / 'home')))
        return done.returncode, done.stdout + done.stderr

    code, said = pre_commit()
    assert code == 0, said
    assert '.understandignore is not tracked by git, so it is not applied' in said
    git(repo, 'rm', '-q', 'app/loans.py')
    code, said = pre_commit()
    assert code == 1 and 'file not found in the extraction' in said, said



@needs_git
def test_packaging_metadata_git_does_not_have_changes_no_answer(repo):
    """It says where an import leads, and so which class an inherited method comes from."""
    (repo / 'lib/src/kit').mkdir(parents=True)
    (repo / 'lib/src/kit/__init__.py').write_text('', encoding='utf-8')
    (repo / 'lib/src/kit/base.py').write_text('class Base:\n    def run(self): pass\n',
                                              encoding='utf-8')
    (repo / 'app/child.py').write_text('from kit.base import Base\n\n\nclass Child(Base):\n'
                                       '    pass\n', encoding='utf-8')
    register(repo, hops=['app/child.py:Child.run'])
    track(repo)
    assert run(repo) == check.STALE_EXIT
    (repo / 'lib/pyproject.toml').write_text(
        '[build-system]\nrequires = ["setuptools"]\n\n[project]\nname = "kit"\n', encoding='utf-8')
    assert run(repo) == check.STALE_EXIT
    git(repo, 'add', '-A')
    assert run(repo) == 0


# The ignore file: a byte-order mark is not part of its first pattern.
def test_an_exclusion_file_with_a_byte_order_mark_leaves_out_its_first_pattern(repo):
    register(repo, 'inferred', hops=['app/loans.py:desk'])
    for mark in (b'', b'\xef\xbb\xbf'):
        (repo / '.understandignore').write_bytes(mark + b'app/\r\n')
        assert run(repo) == check.STALE_EXIT


# action.yml: an input that starts with a dash is a value, not an option.
@pytest.mark.skipif(os.name != 'posix', reason='the action runs in bash')
def test_the_action_takes_an_input_that_starts_with_a_dash(tmp_path, repo):
    (repo / '-draft.py').write_text('print("draft")\n', encoding='utf-8')
    register(repo, 'inferred', hops=['-draft.py'])
    assert action(repo) == 0
    assert (action(repo, exclude='-draft.py'), action(repo, exclude='/-draft.py')) == (3, 3)
    shutil.copytree(repo, tmp_path / '-service')
    assert action(tmp_path, repo='-service') == 0
