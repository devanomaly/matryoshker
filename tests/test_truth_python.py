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

from conftest import write
from pipeline import pyindex
from pipeline.pyindex import PyIndex

TOOLS = '''
def run(): return "run"
def real(): return "real"
def other(): return "other"
'''


def indexed(root, files, **options):
    """The PyIndex of {path: source}, once written under `root`."""
    write(root, files)
    return PyIndex(str(root), list(files), **options)


def executed(root, caller, monkeypatch):
    """{(file, function name, first line)} called from `caller` while `app.go()` runs.

    `<module>` is the code a module runs when `go` imports it."""
    monkeypatch.syspath_prepend(str(root))
    monkeypatch.setattr(sys, 'dont_write_bytecode', True)
    before, seen = set(sys.modules), set()

    def watch(frame, event, _arg):
        host = frame.f_back
        while host is not None and host.f_code.co_name != caller \
                and host.f_code.co_name.startswith(('<', '_inner')):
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


def said_to_run(index, path, caller=None):
    """The edges of a file that say something runs: every one but a mention (`k: 'ref'`).

    What else an edge carries (`via`, `on`) does not take it out of a comparison.
    """
    return [edge for edge in index.calls(path)
            if edge[4].get('k') != 'ref' and caller in (None, edge[0])]


def drawn(index, caller):
    """What the index says `caller` runs, as the profiler would name it.

    A class that is called stands for the `__init__` or `__new__` Python enters. A target
    the index names and the file does not declare fails here.
    """
    found = set()
    for path in index.modules:
        for source, target, symbol, _line, _extra in said_to_run(index, path):
            if source.split('.')[-1] != caller:
                continue
            owner, _, name = symbol.rpartition('.')
            module = index.modules[target]
            if not owner and name in module.classes:
                for name in ('__new__', '__init__'):
                    made = index.find_method(target, symbol, name)
                    if made is not None:
                        found.add((made[0], name, first_line(index, made[0], made[1], name)))
            else:
                found.add((target, name, first_line(index, target, owner, name)))
    return found


def first_line(index, path, owner, name):
    """The line Python gives a function: that of its first decorator, when it has one."""
    module = index.modules[path]
    node = module.classes[owner].methods[name] if owner else module.functions[name]
    return min([node.lineno] + [d.lineno for d in node.decorator_list])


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
    'a nested function handed to another one is run by that one, if at all': {'app.py': '''
from tools import run, real
def later(job): return job()
def go():
    def _inner():
        return real()
    run()
    return later(_inner)
'''},
    'a lambda given to sorted runs there': {'app.py': '''
from tools import run, real
def go():
    kept = lambda: real()
    return sorted([1], key=lambda item: run())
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
    'the first operand of `and` always runs': {'app.py': '''
from tools import run, real
def go(flag=False):
    cb = run
    (cb := real) and flag
    cb()
'''},
    'the test of a conditional expression always runs': {'app.py': '''
from tools import run, real
def go(flag=False):
    cb = run
    size = 1 if (cb := real) and flag else 2
    cb()
'''},
    'both sides of a conditional expression bind the same': {'app.py': '''
from tools import run, real
def go(flag=False):
    cb = run
    (cb := real) if flag else (cb := real)
    cb()
'''},
    'the first two terms of a comparison always run': {'app.py': '''
from tools import run, real
def go(flag=5):
    cb = run
    flag < len((cb := real).__name__) < 2
    cb()
'''},
    'a while loop ends on its test': {'app.py': '''
from tools import run, real
def go(flag=False):
    cb = run
    while (cb := real) and flag:
        pass
    cb()
'''},
    'where the test held, all of an `and` ran': {'app.py': '''
from tools import run, real
def go(flag=True):
    cb = run
    if flag and (cb := real):
        cb()
'''},
    'where the test failed, all of an `or` ran': {'app.py': '''
from tools import run, real
def go(flag=True):
    cb = run
    if not (flag and (cb := real)):
        pass
    else:
        cb()
    if not flag or not (cb := run):
        cb = real
    else:
        cb()
'''},
    'the body of a while loop runs when all of its `and` did': {'app.py': '''
from tools import run, real
def go(flag=True):
    cb = run
    while flag and (cb := real):
        cb()
        break
'''},
    'the message of an assert stays behind': {'app.py': '''
from tools import run, real
def go(flag=True):
    cb = run
    assert flag, (cb := real)
    cb()
'''},
    'a name bound inside a lambda stays there': {'app.py': '''
from tools import run, real
def go():
    cb = run
    call = lambda: ((cb := real), cb())[1]
    call()
    cb()
'''},
    'a conditional expression whose sides agree': {'app.py': '''
from tools import run
import tools
def go(flag=False):
    cb = run if flag else tools.run
    cb()
'''},
    'an attribute of a function is not a call of it': {'app.py': '''
from tools import run, real
def go():
    run()
    return real.__name__.upper()
'''},
    'a task sent through what its decorator gave it': {'app.py': '''
from tools import run
from line import task
@task
def job(): return run()
def go():
    job.delay()
''', 'line.py': '''
def task(fn):
    fn.delay = lambda *args: fn(*args)
    return fn
'''},
    'the object made wins over the annotation of a local name': {'app.py': '''
from shapes import Base, Child
def go():
    obj: Base = Child()
    return obj.run()
'''},
    'the object made wins over the annotation of an attribute': {'app.py': '''
from shapes import Base, Child
class Holder:
    def __init__(self):
        self.part: Base = Child()
def go():
    return Holder().part.run()
'''},
    'the object made wins over the annotation of a class attribute': {'app.py': '''
from shapes import Base, Child
class Holder:
    part: Base = Child()
def go():
    return Holder.part.run()
'''},
    'a class that answers to a protocol': {'app.py': '''
from collections import UserDict
from typing import Protocol
class Runs(Protocol):
    def run(self): ...
class Real(UserDict):
    def run(self): return 1
def go():
    obj: Runs = Real()
    return obj.run()
'''},
    'the default of a field wins over its annotation': {'app.py': '''
from dataclasses import dataclass
from shapes import Base, Child
@dataclass
class Holder:
    part: Base = Child()
def go():
    return Holder().part.run()
'''},
    'a later object replaces the annotated one': {'app.py': '''
from shapes import Base, Child, Other
def go():
    obj: Base = Child()
    obj = Other()
    return obj.run()
'''},
    'an annotation that narrows what a function says it returns': {'app.py': '''
from shapes import Base, Child
def make() -> Base:
    return Child()
def go():
    obj: Child = make()
    return obj.run()
'''},
    'an attribute set to None in the class and to an object in a method': {'app.py': '''
from shapes import Base, Child
class Holder:
    part: Base = None
    def __init__(self):
        self.part = Child()
def go():
    return Holder().part.run()
'''},
    'an annotation with one implementation says where the call goes': {'app.py': '''
from shapes import Lone, Heir
def go():
    def _inner(obj: Lone, heir: Heir):
        return obj.run(), heir.run()
    return _inner(Lone(), Heir())
'''},
    'a name spelled super that a method gave a class': {'app.py': '''
from shapes import Base, Lone
class Mine(Base):
    def go(self):
        super = Lone
        return super().run()
def go():
    return Mine().go()
'''},
    'a name spelled super that the module gave a class': {'app.py': '''
from shapes import Base, Lone
super = Lone
class Mine(Base):
    def go(self):
        return super().run()
def go():
    return Mine().go()
'''},
    'super imported from builtins, under an import of everything': {'app.py': '''
from builtins import super
from shapes import *
class Mine(Base):
    def go(self):
        return super().run()
def go():
    return Mine().go()
'''},
    'a chain of twelve re-exports': dict(
        {'app.py': 'from s0 import run\ndef go():\n    run()\n', 's12.py': 'def run(): pass\n'},
        **{f's{n}.py': f'from s{n + 1} import run\n' for n in range(12)}),
}


SHAPES = '''
class Base:
    def run(self): return "Base"
class Child(Base):
    def run(self): return "Child"
class Other(Base):
    def run(self): return "Other"
class Lone:
    def run(self): return "Lone"
class Heir(Lone):
    def walk(self): return "Heir"
'''


@pytest.mark.parametrize('name', CASES)
def test_the_index_draws_what_python_calls(name, tmp_path, monkeypatch):
    case = dict(CASES[name])
    silent = case.pop('silent', False)      # decided at run time: the index draws nothing
    index = indexed(tmp_path, dict({'tools.py': TOOLS, 'shapes.py': SHAPES}, **case))
    truth = executed(tmp_path, 'go', monkeypatch)
    assert truth, 'the case calls nothing: it proves nothing'
    assert drawn(index, 'go') == (set() if silent else truth)


DIAMOND = '''
class A:
    def go(self): return "A"
class B(A):
    def go(self): return "B"
    def work(self):
        def _inner(): return self.go()
        return super().go()
class C(A):
    def go(self): return "C"
class D(B, C):
    def past(self): return super(B, self).go()
    def named(self): return A.go(self)
    def lost(self): return super(type(self), self).go()
'''


@pytest.mark.parametrize('made, method, target', [
    ('B', 'work', 'A'), ('D', 'work', 'C'), ('D', 'past', 'C'), ('D', 'named', 'A'),
    ('D', 'lost', 'B')])
def test_a_method_is_looked_up_where_the_code_and_the_object_say(
        tmp_path, monkeypatch, made, method, target):
    """`super()`, `super(Class, self)` and `Base.go(self)` each start somewhere else in the
    MRO of the object. The edges that hold for its class, and what `runs` lists, are what
    Python ran; a `super` whose class is not in the source is on record instead."""
    index = indexed(tmp_path, {
        'app.py': DIAMOND + f'\ndef go():\n    return {made}().{method}()\n'})
    assert executed(tmp_path, method, monkeypatch) == {
        ('app.py', 'go', first_line(index, 'app.py', target, 'go'))}
    said = [symbol for source, _, symbol, _, extra in said_to_run(index, 'app.py')
            if source.endswith('.' + method) and ('app.py', made) in extra.get('on', [('app.py', made)])]
    assert said == ([] if method == 'lost' else [f'{target}.go'])
    assert index.runs('app.py', made, method)[1:] == [('app.py', symbol) for symbol in said]
    # what a nested function nobody calls would run is named, and no more
    assert ('B.work', 'B.go', 'ref') in {(source, symbol, extra.get('k'))
                                         for source, _, symbol, _, extra in index.calls('app.py')}
    assert {text: found for (_, _, text), found in index.ambiguous.items()} == {
        'super(type(self), self)': ['app.py:D', 'app.py:B', 'app.py:C', 'app.py:A']}


HELD = '''
from tools import real
class Base:
    def go(self): return "Base"
    def work(self): return self.go()
class Sub(Base):
    def __init__(self):
        self.go = real
    def past(self): return super().go()
    def named(self): return Base.go(self)
class Own:
    def swap(self):
        self.go = real
    def go(self): return "Own"
    def work(self): return self.go()
class Shared:
    def __init__(self):
        self.go = real
    @classmethod
    def go(cls): return "Shared"
    @classmethod
    def drive(cls): return cls.go()
    def both(self): return self.go(), self.drive()
class Apart(Base):
    def patch(self):
        def _inner(self): self.go = real
        class Part:
            def __init__(self): self.go = real
        _inner(Part())
    def reach(self): return self.patch(), self.go()
class Around(Base):
    def patch(self):
        def _inner(): self.go = real
        _inner()
    def round(self): return self.patch(), self.go()
'''


@pytest.mark.parametrize('made, method, runs', [
    ('Base', 'work', ['Base.go']), ('Sub', 'work', []), ('Sub', 'past', ['Base.go']),
    ('Sub', 'named', ['Base.go']), ('Own', 'work', []),
    ('Shared', 'drive', ['Shared.go']), ('Apart', 'reach', ['Apart.patch', 'Base.go']),
    ('Around', 'round', ['Around.patch'])])
def test_a_method_the_object_may_hold_another_value_for_is_not_said_to_run(
        tmp_path, monkeypatch, made, method, runs):
    """`self.go = real` in a method of a class hides its `go` on the object once that has
    run. `self.go()` keeps its edge for the classes that assign nothing and is a mention
    where every class does, `runs` stops there, and each place is on record with the method
    and the value. `super().go()`, `Base.go(self)` and `cls.go()` name the method whatever
    the object holds. A nested function with a `self` of its own assigns to another object,
    and one that reads the `self` of the method to this one. What is said to run on an
    object of a class is among what Python ran."""
    index = indexed(tmp_path, {'tools.py': TOOLS, 'app.py': HELD + (
        f'\ndef go():\n    return {made}().{method}()\n')})
    ran = executed(tmp_path, method, monkeypatch)
    here = ('app.py', made)
    said = [symbol for source, _, symbol, _, extra in said_to_run(index, 'app.py')
            if source.endswith('.' + method) and here in extra.get('on', [here])]
    assert said == runs
    assert {('app.py', name, first_line(index, 'app.py', owner, name))
            for owner, name in (symbol.split('.') for symbol in said)} <= ran
    assert index.runs('app.py', made, method)[1:] == [('app.py', symbol) for symbol in said]
    named = {(source, symbol) for source, _, symbol, _, extra in index.calls('app.py')
             if extra.get('k') == 'ref'}
    assert {('Own.work', 'Own.go'), ('Shared.both', 'Shared.go')} <= named
    assert ('Base.work', 'Base.go') not in named
    assert index.ambiguous == {('app.py', 5, 'self.go'): ['app.py:Sub.go', 'tools.py:real',
                                                          'app.py:Around.go'],
                               ('app.py', 15, 'self.go'): ['app.py:Own.go', 'tools.py:real'],
                               ('app.py', 23, 'self.go'): ['app.py:Shared.go', 'tools.py:real'],
                               ('app.py', 35, 'self.go'): ['app.py:Around.go', 'tools.py:real']}


def test_a_name_set_to_none_stops_the_search_for_an_inherited_method(tmp_path):
    index = indexed(tmp_path, {'app.py': '''
class A:
    def go(self): pass
class B(A):
    go = None
class C(B):
    def work(self): return self.go()
'''})
    assert index.find_method('app.py', 'C', 'go') is None
    assert [e for e in index.calls('app.py') if e[2] == 'A.go'] == []


@pytest.mark.parametrize('own, after, runs', [
    ('def run(self): return "child"', 'del Child.run', 'Base'),
    ('def run(self): return "child"', 'Child.run = None', None),
    ('pass', 'Child.run = None', None)])
def test_a_class_has_the_methods_its_module_leaves_it(tmp_path, monkeypatch, own, after, runs):
    """A statement after a class may delete one of its methods or give the name another
    value. The edges, `runs` and what a citation of the method names all go by what is
    left: the method Python ran, or none."""
    index = indexed(tmp_path, {
        'shapes.py': 'class Base:\n    def run(self): return "base"\n'
                     f'class Child(Base):\n    {own}\n{after}\n',
        'app.py': 'from shapes import Child\ndef go():\n    made = Child()\n'
                  '    return made.run and made.run()\n'})
    found = [('shapes.py', f'{runs}.run')] if runs else []
    assert executed(tmp_path, 'go', monkeypatch) == {
        (path, 'run', first_line(index, path, runs, 'run')) for path, _ in found}
    assert [(path, symbol) for _, path, symbol, _, _ in said_to_run(index, 'app.py')
            if '.' in symbol] == found
    assert index.runs('shapes.py', 'Child', 'run') == found
    cited = pyindex.declaration(index, 'shapes.py', 'Child.run')
    assert ([cited[:2]] if cited else []) == found


@pytest.mark.parametrize('call', ['Child().run()', 'Child.run(Child())'])
def test_a_module_that_changes_a_class_calls_it_as_it_was_until_then(tmp_path, monkeypatch, call):
    """A call a module makes while it is imported runs the method the class had at that
    line, and one made afterwards the method the module left. The class kept is the one
    the module leaves, so the second has its edge and the first has none to a method: the
    place is put on record with the names that have several meanings."""
    lines = ['class Base:', '    def run(self): return "base"',
             'class Child(Base):', '    def run(self): return "child"',
             f'FIRST = {call}', f'def later(): return {call}', 'del Child.run']
    index = indexed(tmp_path, {'shapes.py': '\n'.join(lines) + '\n',
                               'app.py': 'def go():\n    import shapes\n    shapes.later()\n'})
    ran = lambda caller: {line for _, name, line in executed(tmp_path, caller, monkeypatch)
                          if name == 'run'}
    methods = lambda caller: [edge[2:4] for edge in said_to_run(index, 'shapes.py', caller)
                              if '.' in edge[2]]
    assert (ran('<module>'), ran('later')) == ({4}, {2})
    assert (methods('<module>'), methods('later')) == ([], [('Base.run', 6)])
    assert [place[:2] for place in index.ambiguous] == [('shapes.py', 5)]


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
    'a `finally` a `return` reaches before the name changes': ('''
from tools import run, other
def go(flag=True):
    cb = run
    try:
        if flag:
            return
        cb = other
    finally:
        cb()
''', 'cb', ['tools.py:run', 'tools.py:other']),
    'the second operand of `and`': ('''
from tools import run, other
def go(flag=False):
    cb = run
    flag and (cb := other)
    cb()
''', 'cb', ['tools.py:run', 'tools.py:other']),
    'the second operand of `or`': ('''
from tools import run, other
def go(flag=False):
    cb = run
    flag or (cb := other)
    cb()
''', 'cb', ['tools.py:run', 'tools.py:other']),
    'one side of a conditional expression': ('''
from tools import run, other
def go(flag=False):
    cb = run
    (cb := other) if flag else None
    cb()
''', 'cb', ['tools.py:run', 'tools.py:other']),
    'the third term of a comparison': ('''
from tools import run, other
def go(flag=0):
    cb = run
    1 < flag < id(cb := other)
    cb()
''', 'cb', ['tools.py:run', 'tools.py:other']),
    'the condition of a comprehension': ('''
from tools import run, other
def go(items=()):
    cb = run
    [item for item in items if (cb := other)]
    cb()
''', 'cb', ['tools.py:run', 'tools.py:other']),
    'the element of a comprehension': ('''
from tools import run, other
def go(items=(1,)):
    cb = run
    [(cb := other) for item in items]
    cb()
''', 'cb', ['tools.py:run', 'tools.py:other']),
    'an assert, which -O leaves out': ('''
from tools import run, other
def go():
    cb = run
    assert (cb := other)
    cb()
''', 'cb', ['tools.py:run', 'tools.py:other']),
    'the second operand of a while test': ('''
from tools import run, other
def go(flag=False):
    cb = run
    while flag and (cb := other):
        break
    cb()
''', 'cb', ['tools.py:run', 'tools.py:other']),
    'the guard of a case that may not match': ('''
from tools import run, other
def go(flag=1):
    cb = run
    match flag:
        case 0 if (cb := other):
            pass
    cb()
''', 'cb', ['tools.py:run', 'tools.py:other']),
    'a guard that fails leaves what it bound to the next case': ('''
from tools import run, other
def go(flag=1):
    cb = run
    match flag:
        case 1 if (cb := other) and False:
            pass
        case _:
            cb()
''', 'cb', ['tools.py:run', 'tools.py:other']),
    'a name given one of two values': ('''
from tools import run, other
def go(flag=False):
    cb = run if flag else other
    cb()
''', 'cb', ['tools.py:run', 'tools.py:other']),
    'a name given the first operand that holds': ('''
from tools import run, other
def go():
    cb = run or other
    cb()
''', 'cb', ['tools.py:run', 'tools.py:other']),
    'a choice called where it is made': ('''
from tools import run, other
def go(flag=False):
    (run if flag else other)()
''', 'run if flag else other', ['tools.py:run', 'tools.py:other']),
    'a parameter annotated with a class others override': ('''
from shapes import Base, Child
def go():
    def _inner(obj: Base):
        return obj.run()
    return _inner(Child())
''', 'obj.run', ['shapes.py:Base.run', 'shapes.py:Child.run', 'shapes.py:Other.run']),
    'an optional parameter of such a class': ('''
from typing import Optional
from shapes import Base, Other
def go():
    def _inner(obj: Optional[Base] = None, second: "Base | None" = None):
        return obj.run()
    return _inner(Other())
''', 'obj.run', ['shapes.py:Base.run', 'shapes.py:Child.run', 'shapes.py:Other.run']),
    'an attribute known by its annotation alone': ('''
from shapes import Base, Child
class Holder:
    part: Base
    def __init__(self, part):
        self.part = part
    def go(self):
        return self.part.run()
def go():
    return Holder(Child()).go()
''', 'self.part.run', ['shapes.py:Base.run', 'shapes.py:Child.run', 'shapes.py:Other.run']),
    'what a function is annotated to return': ('''
from shapes import Base, Child
def make() -> Base:
    return Child()
def go():
    return make().run()
''', 'make().run', ['shapes.py:Base.run', 'shapes.py:Child.run', 'shapes.py:Other.run']),
    'an attribute given two objects, known by its annotation': ('''
from shapes import Base, Child, Other
class Holder:
    def __init__(self):
        self.part: Base = Child()
    def swap(self):
        self.part = Other()
def go():
    return Holder().part.run()
''', 'Holder().part.run', ['shapes.py:Base.run', 'shapes.py:Child.run', 'shapes.py:Other.run']),
    'a method a sibling class gives the object first': ('''
from shapes import Lone
class Left(Lone):
    pass
class Right(Lone):
    def run(self): return "Right"
class Both(Left, Right):
    pass
def go():
    def _inner(obj: Left):
        return obj.run()
    return _inner(Both())
''', 'obj.run', ['shapes.py:Lone.run', 'app.py:Right.run']),
    'an annotated name with an object in each branch': ('''
from shapes import Base, Child, Other
def go(flag=False):
    obj: Base = Child()
    if flag:
        obj = Other()
    return obj.run()
''', 'obj', ['shapes.py:Child', 'shapes.py:Other']),
    'one inherited method, read on an object of either of two classes': ('''
from shapes import Lone
class Left(Lone):
    pass
class Right(Lone):
    pass
def go(flag=False):
    bound = Left().run if flag else Right().run
    return bound()
''', 'bound', ['app.py:Left.run', 'app.py:Right.run']),
    'a method the object was given another value for': ('''
from shapes import Base
from tools import real
class Mine(Base):
    def __init__(self):
        self.run = real
def go():
    return Mine().run()
''', 'Mine().run', ['app.py:Mine.run', 'tools.py:real']),
    'a method the object is given another value for in code that did not run': ('''
from shapes import Base
from tools import real
class Mine(Base):
    def swap(self):
        self.run = real
def go():
    return Mine().run()
''', 'Mine().run', ['app.py:Mine.run', 'tools.py:real']),
}


def declared(index, target):
    """{(file, name, line)} a report means by `file:function`, `file:Class.method` (the
    method that class finds, its own or an inherited one) or, for `file:Class`, any method
    of that class."""
    path, _, symbol = target.partition(':')
    owner, _, name = symbol.rpartition('.')
    if not owner and symbol in index.modules[path].classes:
        return {(path, method, first_line(index, path, symbol, method))
                for method in index.modules[path].classes[symbol].methods}
    if owner:
        path, owner = index.find_method(path, owner, name)
    return {(path, name, first_line(index, path, owner, name))}


@pytest.mark.parametrize('name', UNDECIDED)
def test_a_name_with_two_meanings_is_not_drawn_as_a_call_and_is_reported(
        name, tmp_path, monkeypatch):
    """No candidate is said to run, the report names them all, and what Python then ran
    and the index does not draw as a call is one of them."""
    text, read, targets = UNDECIDED[name]
    index = indexed(tmp_path, {'app.py': text, 'tools.py': TOOLS, 'shapes.py': SHAPES})
    candidates = set().union(*(declared(index, target) for target in targets))
    shown = drawn(index, 'go')
    assert not shown & candidates
    assert [(n, sorted(t)) for (_, _, n), t in index.ambiguous.items()] == [
        (read, sorted(targets))]
    ran = executed(tmp_path, 'go', monkeypatch)
    assert shown <= ran and ran - shown and ran - shown <= candidates


@pytest.mark.parametrize('text', [
    'import tools\ndef go():\n    global run\n    run = tools.real\nfrom tools import run\n'
    'def use():\n    run()\n',
    'from tools import run, real\ndef use():\n    kept = run\n    def swap():\n'
    '        nonlocal kept\n        kept = real\n    swap()\n    kept()\n',
    'from tools import run\nfrom somewhere_else import *\ndef use():\n    run()\n',
    'from tools import run\ndef use(run):\n    run()\n',
    'def use():\n    with open("x") as run:\n        run()\n',
])
def test_a_name_someone_else_may_change_makes_no_edge(text, tmp_path):
    index = indexed(tmp_path, {'app.py': text, 'tools.py': TOOLS})
    assert said_to_run(index, 'app.py', 'use') == []


@pytest.fixture
def one_call(tmp_path):
    """(index, what it draws for `go`, its own `calls`) of a project with a single call,
    for the checks of this file to be run on an index that was made to lie."""
    index = indexed(tmp_path, {'app.py': 'from tools import run\ndef go():\n    run()\n',
                               'tools.py': TOOLS})
    return index, drawn(index, 'go'), index.calls


@pytest.mark.parametrize('extra', [{}, {'via': ['wrong']}, {'on': ['Wrong']},
                                   {'via': ['wrong'], 'on': ['Wrong']}])
def test_a_made_up_edge_fails_the_comparisons_whatever_it_carries(extra, one_call, monkeypatch):
    index, honest, real = one_call
    false = ('go', 'tools.py', 'other', 1, extra)
    monkeypatch.setattr(index, 'calls', lambda path: real(path) + [false] * (path == 'app.py'))
    assert said_to_run(index, 'app.py', 'go')[1:] == [false]
    assert drawn(index, 'go') - honest == {('tools.py', 'other', 4)}


def test_a_mention_is_all_the_comparisons_leave_out(one_call, monkeypatch):
    index, honest, real = one_call
    mentions = [('go', 'tools.py', 'other', 1, {'k': 'ref'}),
                ('go', 'tools.py', 'real', 1, {'k': 'ref', 'via': ['delay']})]
    monkeypatch.setattr(index, 'calls', lambda path: real(path) + mentions * (path == 'app.py'))
    assert len(said_to_run(index, 'app.py', 'go')) == 1 and drawn(index, 'go') == honest
    ghost = [('go', 'tools.py', 'nothing_of_the_kind', 1, {})]
    monkeypatch.setattr(index, 'calls', lambda path: real(path) + ghost * (path == 'app.py'))
    with pytest.raises(KeyError):
        drawn(index, 'go')


def test_a_repository_whose_root_is_a_package(tmp_path):
    index = indexed(tmp_path, {
        '__init__.py': '', 'a.py': 'from . import b\ndef go(): b.run()\n',
        'b.py': 'def run(): pass\n', 'sub/__init__.py': '', 'sub/c.py': 'import a\n'})
    assert [e[:3] for e in index.calls('a.py')] == [('go', 'b.py', 'run')]
    assert index.imports()['sub/c.py'] == ['a.py']


def test_a_chain_too_long_to_follow_is_counted(tmp_path):
    files = {f's{n}.py': f'from s{n + 1} import run\n' for n in range(200)}
    files.update({'app.py': 'from s0 import run\ndef go():\n    run()\n',
                  's200.py': 'def run(): pass\n'})
    index = indexed(tmp_path, files)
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


# ------------------------------------------------------------ where an import leads

DRIVER = '''
import os, sys
kind, target, name, first, ahead, installed = sys.argv[1:7]
sys.path[0:1] = [first] + [p for p in ahead.split(os.pathsep) if p]
sys.path += [p for p in installed.split(os.pathsep) if p]
try:
    if kind == "module":
        __import__(target)
    else:
        with open(target) as fh:
            exec(compile(fh.read(), target, "exec"), {"__name__": "__main__"})
except ModuleNotFoundError:
    print("")
else:
    print(getattr(sys.modules[name], "__file__", None) or "")
'''


def python_finds(root, importer, name, ahead=(), installed=(), module=None):
    """The project file a fresh Python loads for `name` when it runs `importer`, or None.

    `importer` runs as a script, its folder first on the path; with `module`, a (folder,
    dotted name), it is imported under that name from that folder. `ahead` are folders
    put in front of the standard library (PYTHONPATH, pytest's `pythonpath`) and
    `installed` the ones that come after it, as site-packages does.
    """
    import subprocess
    first = root / module[0] if module else (root / importer).parent
    env = {k: v for k, v in os.environ.items() if not k.startswith('PYTHON')}
    out = subprocess.run(
        [sys.executable, '-c', DRIVER, 'module' if module else 'script',
         module[1] if module else str(root / importer), name, str(first),
         os.pathsep.join(str(root / p) for p in ahead),
         os.pathsep.join(str(root / p) for p in installed)],
        capture_output=True, text=True, env=env, cwd=str(root), check=True).stdout.strip()
    real = os.path.realpath(str(root)) + os.sep
    found = os.path.realpath(out) if out else ''
    return found[len(real):].replace(os.sep, '/') if found.startswith(real) else None


PYPROJECT = '[project]\nname = "sample"\n'
NAMESPACE = {'cli.py': 'import ns.client\n', 'service.py': 'def run(): pass\n',
             'ns/service.py': 'def run(): pass\n', 'ns/client.py': 'from service import run\n'}
LAYOUTS = {
    'a file of that name among the tests is not the standard library': dict(
        files={'tests/json.py': 'def loads(s): return "mock"\n',
               'app.py': 'from json import loads\ndef go():\n    return loads("42")\n'},
        importer='app.py', name='json', leads=None),
    'beside the script it is': dict(
        files={'tests/json.py': '', 'tests/run.py': 'import json\n'},
        importer='tests/run.py', name='json', leads='tests/json.py'),
    'in the folder a package is run from it is too': dict(
        files={'calendar.py': '', 'shop/__init__.py': '', 'shop/views.py': 'import calendar\n'},
        importer='shop/views.py', name='calendar', module=('', 'shop.views'),
        leads='calendar.py'),
    'a module of a package does not take the name from its siblings': dict(
        files={'shop/__init__.py': '', 'shop/email.py': '', 'shop/views.py': 'import email\n'},
        importer='shop/views.py', name='email', module=('', 'shop.views'), leads=None),
    'nor does a folder the importer is not in': dict(
        files={'shop/email.py': '', 'app.py': 'import email\n'},
        importer='app.py', name='email', leads=None),
    'a folder of that name without __init__ does not either': dict(
        files={'json/tool.py': '', 'app.py': 'import json\n'},
        importer='app.py', name='json', leads=None),
    'the nearest folder that holds the importer comes first': dict(
        files={'helpers.py': '', 'tests/helpers.py': '', 'tests/test_a.py': 'import helpers\n'},
        importer='tests/test_a.py', name='helpers', leads='tests/helpers.py'),
    'a script inside a package finds what is beside it': dict(
        files={'tool/__init__.py': '', 'tool/config.py': '', 'extras/config.py': '',
               'tool/check.py': 'import config\nif __name__ == "__main__":\n    pass\n'},
        importer='tool/check.py', name='config', leads='tool/config.py'),
    'unless the folder above its package has the name: run as a module, it finds that': dict(
        files={'tool/__init__.py': '', 'tool/config.py': '', 'config.py': '',
               'tool/check.py': 'import config\nif __name__ == "__main__":\n    pass\n'},
        importer='tool/check.py', name='config', module=('', 'tool.check'), leads=None,
        either=[('', 'config.py'), ('tool', 'tool/config.py')]),
    'a folder with no __init__ and the one above it both have the name': dict(
        files=NAMESPACE, importer='ns/client.py', name='service', module=('', 'ns.client'),
        leads=None, either=[('ns', 'ns/service.py'), ('', 'service.py')]),
    'the same, with the folder the program starts in in the config': dict(
        files=NAMESPACE, importer='ns/client.py', name='service', module=('', 'ns.client'),
        roots=['.'], leads='service.py'),
    'a module of a package that is no script does not look beside it': dict(
        files={'shop/__init__.py': '', 'shop/queue_kit.py': 'import queue_kit\n',
               'shop/tasks.py': 'from queue_kit import task\n'},
        importer='shop/tasks.py', name='queue_kit', module=('', 'shop.tasks'), leads=None),
    'a bare folder of that name does not hide a package further on': dict(
        files={'tests/email/utils.py': '', 'tests/run.py': 'import email.utils\n'},
        importer='tests/run.py', name='email.utils', leads=None),
    'nor one of the project': dict(
        files={'pyproject.toml': PYPROJECT, 'src/kit/__init__.py': '', 'src/kit/core.py': '',
               'tests/kit/core.py': '', 'tests/kit/extra.py': '',
               'tests/run.py': 'import kit.core\n'},
        importer='tests/run.py', name='kit.core', installed=['src'],
        leads='src/kit/core.py'),
    'a package under a folder with no __init__ goes ahead of a bare folder listed first': dict(
        files={'first/company_ns/feature/tool.py': '',
               'second/company_ns/feature/__init__.py': '',
               'second/company_ns/feature/tool.py': '',
               'app.py': 'import company_ns.feature.tool\n'},
        importer='app.py', name='company_ns.feature.tool', roots=['first', 'second'],
        ahead=['first', 'second'], leads='second/company_ns/feature/tool.py'),
    'a package of the project that has the name of a library module': dict(
        files={'calendar/__init__.py': '', 'calendar/models.py': '',
               'tests/test_dates.py': 'import calendar.models\n'},
        importer='tests/test_dates.py', name='calendar.models', ahead=['.'],
        leads='calendar/models.py'),
    'a src layout the project file stands for': dict(
        files={'pyproject.toml': PYPROJECT, 'src/lib_a/__init__.py': '',
               'src/lib_a/core.py': '', 'tests/test_core.py': 'import lib_a.core\n'},
        importer='tests/test_core.py', name='lib_a.core', installed=['src'],
        leads='src/lib_a/core.py'),
    'a src layout nothing stands for': dict(
        files={'src/lib_a/__init__.py': '', 'src/lib_a/core.py': '',
               'tests/test_core.py': 'import lib_a.core\n'},
        importer='tests/test_core.py', name='lib_a.core', leads=None,
        homonyms=[('src', 'src/lib_a/core.py')]),
    'the same, with the folder in the config': dict(
        files={'src/lib_a/__init__.py': '', 'src/lib_a/core.py': '',
               'tests/test_core.py': 'import lib_a.core\n'},
        importer='tests/test_core.py', name='lib_a.core', roots=['src'], ahead=['src'],
        leads='src/lib_a/core.py'),
    'a folder in the config stands ahead of the standard library': dict(
        files={'vendor/json.py': '', 'app.py': 'import json\n'},
        importer='app.py', name='json', roots=['./vendor/'], ahead=['vendor'],
        leads='vendor/json.py'),
    'an installed package does not': dict(
        files={'pyproject.toml': PYPROJECT, 'src/json.py': '', 'src/lib_a.py': '',
               'tests/test_core.py': 'import json, lib_a\n'},
        importer='tests/test_core.py', name='json', installed=['src'], leads=None,
        imports=['src/lib_a.py']),
    'the pythonpath of pytest': dict(
        files={'pytest.ini': '[pytest]\npythonpath = lib other\n', 'lib/helper.py': '',
               'lib/json.py': '', 'tests/test_h.py': 'import helper, json\n'},
        importer='tests/test_h.py', name='helper', ahead=['lib'], leads='lib/helper.py',
        imports=['lib/helper.py', 'lib/json.py']),
    'the pythonpath of pytest is not on the path of the application': dict(
        files={'pytest.ini': '[pytest]\npythonpath = tests\n', 'tests/service.py': '',
               'app.py': 'import service\n'},
        importer='app.py', name='service', leads=None,
        homonyms=[('tests', 'tests/service.py')]),
    'the pythonpath of pytest goes ahead of the standard library': dict(
        files={'pyproject.toml': '[tool.pytest.ini_options]\npythonpath = [\n  "lib",\n]\n',
               'lib/json.py': '', 'tests/test_h.py': 'import json\n'},
        importer='tests/test_h.py', name='json', ahead=['lib'], leads='lib/json.py'),
    'a library of a monorepo, from a service': dict(
        files={'libs/common/setup.py': 'from setuptools import setup\nsetup(name="common")\n',
               'libs/common/common_lib/__init__.py': '', 'services/api/app/__init__.py': '',
               'services/api/app/main.py': 'import common_lib\nfrom app import models\n',
               'services/api/app/models.py': '', 'services/web/app/__init__.py': '',
               'services/web/app/models.py': ''},
        importer='services/api/app/main.py', name='common_lib',
        module=('services/api', 'app.main'), installed=['libs/common'],
        leads='libs/common/common_lib/__init__.py',
        imports=['libs/common/common_lib/__init__.py', 'services/api/app/__init__.py',
                 'services/api/app/models.py']),
    'each service of a monorepo has its own package of that name': dict(
        files={'services/api/app/__init__.py': '', 'services/api/app/models.py': '',
               'services/web/app/__init__.py': '', 'services/web/app/models.py': '',
               'services/web/app/main.py': 'from app import models\n'},
        importer='services/web/app/main.py', name='app.models',
        module=('services/web', 'app.main'), leads='services/web/app/models.py',
        imports=['services/web/app/__init__.py', 'services/web/app/models.py']),
    'the tests of a service import the service': dict(
        files={'services/api/app/__init__.py': '', 'services/api/app/models.py': '',
               'services/api/tests/test_models.py': 'from app import models\n'},
        importer='services/api/tests/test_models.py', name='app.models',
        ahead=['services/api'], leads='services/api/app/models.py',
        imports=['services/api/app/__init__.py', 'services/api/app/models.py']),
}


@pytest.mark.parametrize('name', LAYOUTS)
def test_an_import_leads_where_python_finds_the_module(name, tmp_path):
    case = LAYOUTS[name]
    write(tmp_path, case['files'])
    found = python_finds(tmp_path, case['importer'], case['name'], case.get('ahead', ()),
                         case.get('installed', ()), case.get('module'))
    if 'either' in case:
        # run as a script the same file finds the other one, so the index names both
        other = python_finds(tmp_path, case['importer'], case['name'])
        assert {found, other} == {file for _, file in case['either']} and found != other
        case = dict(case, homonyms=case['either'])
    else:
        assert found == case['leads']
    index = PyIndex(str(tmp_path), [p for p in case['files'] if p.endswith('.py')],
                    quiet=True, roots=case.get('roots', ()))
    assert index.find_module(case['name'], case['importer']) == case['leads']
    assert index.imports()[case['importer']] == case.get(
        'imports', [case['leads']] if case['leads'] else [])
    assert index.unrooted == ({(case['importer'], case['name']): case['homonyms']}
                              if 'homonyms' in case else {})
    if case['leads'] is None:
        assert index.calls(case['importer']) == []


@pytest.mark.parametrize('name', sorted(pyindex.PRELOADED))
def test_no_file_takes_the_name_of_a_module_python_already_has(name, tmp_path):
    index = indexed(tmp_path, {name + '.py': '', 'app.py': f'import {name}\n'}, quiet=True)
    assert python_finds(tmp_path, 'app.py', name) is None
    assert index.find_module(name, 'app.py') is None


FACTORY = {
    'made.py': '''
from shapes import Child
class Meta(type):
    def __call__(cls): return Child()
class ShapeFactory(metaclass=Meta):
    def run(self): return self
class Making:
    def __new__(cls): return Child()
    def run(self): return self
''',
    'app.py': '''
from shapes import Child
from made import Making, ShapeFactory
def go():
    obj: Child = FACTORY()
    return obj.run()
'''}


@pytest.mark.parametrize('factory', ['ShapeFactory', 'Making'])
def test_a_factory_is_not_the_object_it_makes(tmp_path, monkeypatch, factory):
    """The constructor names one class, and the annotation the one that arrives."""
    index = indexed(tmp_path, dict(FACTORY, **{
        'shapes.py': SHAPES, 'app.py': FACTORY['app.py'].replace('FACTORY', factory)}))
    ran = {(path, name) for path, name, _ in executed(tmp_path, 'go', monkeypatch)}
    said = {(path, name) for path, name, _ in drawn(index, 'go')}
    assert ('shapes.py', 'run') in ran & said and said <= ran
