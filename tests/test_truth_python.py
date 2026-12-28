"""test_truth_python.py — the call edges of pyindex.py against what Python really runs.

Each case is a small project whose `app.go` is executed for real under a profiler, which
records the functions called straight from it (or from the function a case names). The
index, which executes nothing, has to give the same targets: none missing, none made up.
Where Python decides at run time, the case says so and the index must stay silent.

Reference: docs/data-contract.md, section 8.2.
"""
import importlib
import os
import sys

import pytest

from pipeline.pyindex import PyIndex

TOOLS = '''
def run(): return "run"
def real(): return "real"
def other(): return "other"
'''


def write(root, files):
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')


def executed(root, caller, monkeypatch):
    """{(file, function name)} called from `caller` while `app.go()` runs."""
    monkeypatch.syspath_prepend(str(root))
    monkeypatch.setattr(sys, 'dont_write_bytecode', True)
    before, seen = set(sys.modules), set()

    def watch(frame, event, _arg):
        host = frame.f_back
        while host is not None and host.f_code.co_name.startswith(('<', '_inner')):
            host = host.f_back              # a lambda or a nested function: its host
        if event != 'call' or host is None:
            return
        path, name = frame.f_code.co_filename, frame.f_code.co_name
        if host.f_code.co_name == caller and path.startswith(str(root) + os.sep) \
                and not name.startswith(('<', '_inner')):
            path = os.path.relpath(path, root).replace(os.sep, '/')
            seen.add((path, name, frame.f_code.co_firstlineno))

    app = importlib.import_module('app')
    sys.setprofile(watch)
    try:
        app.go()
    finally:
        sys.setprofile(None)
        for name in set(sys.modules) - before:
            del sys.modules[name]
    return seen


def drawn(root, files, caller):
    """The same set, read off the edges of the index."""
    index = PyIndex(str(root), list(files))
    found = set()
    for path in index.modules:
        for source, target, symbol, _line, extra in index.calls(path):
            if source.split('.')[-1] != caller or extra.get('k') == 'ref':
                continue
            owner, _, name = symbol.rpartition('.')
            module = index.modules[target]
            node = module.classes[owner].methods[name] if owner else module.functions.get(name)
            if node is not None:
                found.add((target, name, node.lineno))
    return found


CASES = {
    'an import, then the name is given another function': {'app.py': '''
from tools import real
def go():
    from tools import run
    run = real
    run()
'''},
    'the call comes before the name changes hands': {'app.py': '''
from tools import real
def go():
    from tools import run
    run()
    run = real
'''},
    'a parameter of a lambda hides the import': {'app.py': '''
from tools import run, real
def go():
    call = lambda run: run()
    return call(real)
''', 'silent': True},
    'the target of a comprehension hides the import': {'app.py': '''
from tools import run, real
def go():
    return [run() for run in (real,)]
''', 'silent': True},
    'the comprehension over, the import is back': {'app.py': '''
from tools import run, real
def go():
    names = [run for run in (real,)]
    run()
'''},
    'the last star import wins': {'app.py': '''
from first import *
from second import *
def go():
    run()
''', 'first.py': 'def run(): pass\n', 'second.py': 'def run(): pass\n'},
    'a star import brings no private name': {'app.py': '''
from tools import run as _run
from first import *
def go():
    _run()
''', 'first.py': 'def _run(): pass\n'},
    'a star import follows __all__': {'app.py': '''
from tools import run
from first import *
def go():
    run()
''', 'first.py': '__all__ = ["other"]\ndef run(): pass\ndef other(): pass\n'},
    'a function declared after the import': {'app.py': '''
from tools import run
def run(): pass
def go():
    run()
'''},
    'an import after the function': {'app.py': '''
def run(): pass
from tools import run
def go():
    run()
'''},
    'a branch that returns does not reach the call': {'app.py': '''
def go(early=False):
    if early:
        from tools import run
        return run
    else:
        from tools import real as run
    run()
'''},
    'both branches name the same thing': {'app.py': '''
def go(one=True):
    if one:
        from tools import run
    else:
        from tools import run
    run()
'''},
    'names swapped in one statement': {'app.py': '''
from tools import run, real
def go():
    a, b = real, run
    b()
'''},
    'a nested function reads the last value of its host': {'app.py': '''
from tools import run, real
def go():
    kept = run
    kept = real
    def _inner():
        kept()
    _inner()
'''},
    'a class body has names of its own': {'app.py': '''
from tools import run, real
class Desk:
    run = real
    def go(self):
        run()
def go():
    Desk().go()
'''},
    'a package that re-exports its submodule': {'app.py': '''
from pkg import api
def go():
    api.go_there()
''', 'pkg/__init__.py': 'from . import api\n', 'pkg/api.py': 'def go_there(): pass\n'},
    'a function that has the name of its module': {'app.py': '''
from pkg import api
def go():
    api()
''', 'pkg/__init__.py': 'from .api import api\n', 'pkg/api.py': 'def api(): pass\n'},
    'two packages that import each other': {'app.py': '''
from one import run
def go():
    run()
''', 'one/__init__.py': 'from .work import run\n', 'one/work.py': 'import two\ndef run(): pass\n',
        'two/__init__.py': 'import one\nfrom one import work\n'},
    'a chain of twelve re-exports': dict(
        {'app.py': 'from s0 import run\ndef go():\n    run()\n', 's12.py': 'def run(): pass\n'},
        **{f's{n}.py': f'from s{n + 1} import run\n' for n in range(12)}),
}


@pytest.mark.parametrize('name', CASES)
def test_the_index_draws_what_python_calls(name, tmp_path, monkeypatch):
    case = dict(CASES[name])
    silent = case.pop('silent', False)      # decided at run time: the index draws nothing
    files = dict({'tools.py': TOOLS}, **case)
    write(tmp_path, files)
    truth = executed(tmp_path, 'go', monkeypatch)
    assert truth, 'the case calls nothing: it proves nothing'
    assert drawn(tmp_path, files, 'go') == (set() if silent else truth)


DIAMOND = '''
class A:
    def go(self): return "A"
class B(A):
    def work(self): return super().go()
class C(A):
    def go(self): return "C"
class D(B, C):
    pass
'''


@pytest.mark.parametrize('made, target', [('B()', 'A'), ('D()', 'C')])
def test_super_goes_where_the_object_sends_it(tmp_path, monkeypatch, made, target):
    """Every object whose class has the code contributes its own answer, and says so."""
    files = {'app.py': DIAMOND + f'\ndef go():\n    return {made}.work()\n'}
    write(tmp_path, files)
    lines = files['app.py'].splitlines()
    ran = {lines[line - 2] for _, _, line in executed(tmp_path, 'work', monkeypatch)}
    assert ran == {f'class {target}:' if target == 'A' else f'class {target}(A):'}
    edges = {(symbol, tuple(extra.get('on', ()))) for source, _, symbol, _, extra
             in PyIndex(str(tmp_path), list(files)).calls('app.py') if source == 'B.work'}
    assert edges == {('A.go', ('B',)), ('C.go', ('D',))}


def test_a_name_set_to_none_stops_the_search_for_an_inherited_method(tmp_path):
    files = {'app.py': '''
class A:
    def go(self): pass
class B(A):
    go = None
class C(B):
    def work(self): return self.go()
'''}
    write(tmp_path, files)
    index = PyIndex(str(tmp_path), list(files))
    assert index.find_method('app.py', 'C', 'go') is None
    assert [e for e in index.calls('app.py') if e[2] == 'A.go'] == []


UNDECIDED = {
    'a branch each': ('''
def go(one=True):
    if one:
        from tools import run
    else:
        from tools import real as run
    run()
''', 'run', ['tools.py:run', 'tools.py:real']),
    'an import that may fail': ('''
try:
    from tools import run
except ImportError:
    from tools import other as run
def go():
    run()
''', 'run', ['tools.py:run', 'tools.py:other']),
    'a loop that changes the name for its next turn': ('''
from tools import run, real
def go():
    chosen = run
    for _ in range(2):
        chosen()
        chosen = real
''', 'chosen', ['tools.py:run', 'tools.py:real']),
}


@pytest.mark.parametrize('name', UNDECIDED)
def test_a_name_with_two_meanings_makes_no_edge_and_is_reported(name, tmp_path):
    text, read, targets = UNDECIDED[name]
    files = {'app.py': text, 'tools.py': TOOLS}
    write(tmp_path, files)
    index = PyIndex(str(tmp_path), list(files))
    called = [e for e in index.calls('app.py') if e[0] == 'go' and not e[4]]
    assert called == []
    assert [(n, sorted(t)) for (_, _, n), t in index.ambiguous.items()] == [
        (read, sorted(targets))]


@pytest.mark.parametrize('text', [
    'import tools\ndef go():\n    global run\n    run = tools.real\nfrom tools import run\n'
    'def use():\n    run()\n',
    'from tools import run, real\ndef use():\n    kept = run\n    def swap():\n'
    '        nonlocal kept\n        kept = real\n    swap()\n    kept()\n',
    'from tools import run\nfrom somewhere_else import *\ndef use():\n    run()\n',
    'def use(run):\n    run()\n',
    'def use():\n    with open("x") as run:\n        run()\n',
])
def test_a_name_someone_else_may_change_makes_no_edge(text, tmp_path):
    files = {'app.py': text, 'tools.py': TOOLS}
    write(tmp_path, files)
    index = PyIndex(str(tmp_path), list(files))
    assert [e[2] for e in index.calls('app.py') if e[0] == 'use' and e[1] == 'tools.py'
            and not e[4]] == []


def test_a_repository_whose_root_is_a_package(tmp_path):
    files = {'__init__.py': '', 'a.py': 'from . import b\ndef go(): b.run()\n',
             'b.py': 'def run(): pass\n', 'sub/__init__.py': '', 'sub/c.py': 'import a\n'}
    write(tmp_path, files)
    index = PyIndex(str(tmp_path), list(files))
    assert [e[:3] for e in index.calls('a.py')] == [('go', 'b.py', 'run')]
    assert index.imports()['sub/c.py'] == ['a.py']


def test_a_chain_too_long_to_follow_is_counted(tmp_path):
    files = {f's{n}.py': f'from s{n + 1} import run\n' for n in range(200)}
    files.update({'app.py': 'from s0 import run\ndef go():\n    run()\n',
                  's200.py': 'def run(): pass\n'})
    write(tmp_path, files)
    index = PyIndex(str(tmp_path), list(files))
    assert index.calls('app.py') == [] and index.interrupted > 0


def test_what_was_left_without_an_edge_is_said(capsys):
    from pipeline import prep_extra
    index = PyIndex('.', [], quiet=True)
    prep_extra.report_gaps(index)
    assert capsys.readouterr().err == ''
    index.ambiguous = {('app.py', n, 'run'): ['b.py:run', 'a.py:run'] for n in range(1, 8)}
    index.interrupted = 2
    prep_extra.report_gaps(index)
    said = capsys.readouterr().err
    assert 'calls: 7 names may mean several declarations' in said
    assert 'app.py:1 run (a.py:run or b.py:run)' in said and said.count('app.py:') == 5
    assert '+2' in said and '2 names go through too many modules' in said
