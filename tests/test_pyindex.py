"""test_pyindex.py — imports, inheritance and calls read from the syntax tree.

Each case is a shape the name matching of the extraction loses: an import inside a
function, a name re-exported by a package, a method that comes from a base class, a class
handed over instead of called. Reference: docs/data-contract.md, sections 7.3 and 8.
"""
import os
import sys

import pytest

from conftest import write
from pipeline import prep_data, prep_extra, pyroots
from pipeline.pyindex import PyIndex
from test_truth_python import indexed


@pytest.fixture
def project(tmp_path):
    """project({path: source}) -> the PyIndex of those files."""
    return lambda files: indexed(tmp_path, files, quiet=True)


def edges(index, path):
    """{(caller, file, symbol): extra} of one file."""
    return {(c, target, symbol): extra for c, target, symbol, _, extra in index.calls(path)}


BOOKS = {
    'shop/__init__.py': 'from .books import Book as Volume, lend\n',
    'shop/books.py': '''
        class Book:
            def reserve(self): return self.check()
            def check(self): return True

        def lend(book): return book.reserve()
        ''',
}


def test_an_import_inside_a_function_counts(project):
    index = project({**BOOKS, 'desk.py': '''
        def start():
            from shop.books import Book
            return Book().reserve()
        '''})
    assert index.imports()['desk.py'] == ['shop/books.py']
    assert ('start', 'shop/books.py', 'Book.reserve') in edges(index, 'desk.py')


def test_a_reexported_name_leads_to_the_file_that_declares_it(project):
    index = project({**BOOKS, 'desk.py': '''
        from shop import Volume, lend

        def start():
            return lend(Volume())
        '''})
    assert set(index.imports()['desk.py']) == {'shop/__init__.py', 'shop/books.py'}
    found = edges(index, 'desk.py')
    assert ('start', 'shop/books.py', 'lend') in found
    assert ('start', 'shop/books.py', 'Book') in found


def test_an_inherited_method_is_the_one_of_the_base(project):
    index = project({**BOOKS, 'rare.py': '''
        from shop.books import Book

        class RareBook(Book):
            def check(self): return super().check()
            def show(self): return self.reserve()
        '''})
    found = edges(index, 'rare.py')
    assert ('RareBook.show', 'shop/books.py', 'Book.reserve') in found
    assert ('RareBook.check', 'shop/books.py', 'Book.check') in found
    assert index.find_method('rare.py', 'RareBook', 'reserve')


def test_a_diamond_follows_pythons_own_order(project):
    index = project({'d.py': '''
        class A:
            def who(self): pass
        class B(A): pass
        class C(A):
            def who(self): pass
        class D(B, C): pass
        '''})
    assert [name for _, name in index.mro('d.py', 'D')] == ['D', 'B', 'C', 'A']
    assert index.find_method('d.py', 'D', 'who') == ('d.py', 'C')


def test_a_class_handed_over_is_a_reference(project):
    """`enqueue(Reindex, ...)` runs Reindex somewhere: an edge, but not a call."""
    index = project({
        'jobs.py': 'class Reindex:\n    def execute(self): pass\n',
        'queue.py': 'def enqueue(job, *args): return job\n',
        'desk.py': '''
            from jobs import Reindex
            from queue import enqueue

            def start():
                enqueue(Reindex, 1)
            '''})
    found = edges(index, 'desk.py')
    assert found[('start', 'jobs.py', 'Reindex')] == {'k': 'ref'}
    assert found[('start', 'queue.py', 'enqueue')] == {}


def test_a_type_test_is_not_a_use(project):
    index = project({**BOOKS, 'desk.py': '''
        from shop.books import Book
        def check(x): return isinstance(x, Book)
        '''})
    assert edges(index, 'desk.py') == {}


def test_a_method_the_framework_gives_a_class_leads_to_the_class(project):
    """`Reindex.delay()` is not declared anywhere here; `via` says what was called."""
    index = project({
        'jobs.py': 'from lib import Task\nclass Reindex(Task):\n    def execute(self): pass\n',
        'desk.py': 'from jobs import Reindex\ndef start():\n    Reindex.delay(1)\n'})
    assert edges(index, 'desk.py') == {('start', 'jobs.py', 'Reindex'): {'via': ['delay']}}


def test_names_that_nothing_resolves_make_no_edge(project):
    index = project({**BOOKS, 'desk.py': '''
        def start(thing):
            thing.reserve()
            unknown()
            print(thing)
        '''})
    assert edges(index, 'desk.py') == {}


def test_a_declaration_under_if_or_try_is_a_declaration(project):
    index = project({'compat.py': '''
        try:
            from fast import Encoder
        except ImportError:
            class Encoder:
                def encode(self): pass
        if True:
            def dump(): return Encoder().encode()
        '''})
    result = {'path': 'compat.py', 'functions': [], 'classes': [], 'exports': []}
    prep_data.add_missing_declarations(result, index)
    assert [f['name'] for f in result['functions']] == ['dump']
    assert [(c['name'], c['methods']) for c in result['classes']] == [('Encoder', ['encode'])]


def test_a_file_that_does_not_parse_keeps_the_name_matching(project):
    index = project({'old.py': 'print "python 2"\n', **BOOKS})
    assert 'old.py' not in index.modules
    results = {'old.py': {'path': 'old.py', 'callGraph': [
        {'caller': 'a', 'callee': 'b', 'lineNumber': 3}]}}
    calls, internal, cross = prep_extra.build_calls(
        results, {'old.py': {'methods': set(), 'funcs': {'a', 'b'}, 'classes': set()}}, {'old.py': []}, {'old.py': 0}, index)
    assert calls == {0: {'n': [['a', 'b', 3]], 'x': []}} and (internal, cross) == (1, 0)


def test_the_answer_does_not_depend_on_the_order_of_the_files(project, tmp_path):
    files = {**BOOKS, 'desk.py': 'from shop import lend\ndef start(): lend(1)\n'}
    one = project(files)
    other = PyIndex(str(tmp_path), sorted(files, reverse=True), quiet=True)
    said = [one.calls(p) for p in sorted(files)]
    assert said == [other.calls(p) for p in sorted(files)]
    assert ('start', 'lend') in {(edge[0], edge[2]) for edges in said for edge in edges}


def test_an_inherited_method_verifies_a_hop(project):
    """The build and the freshness gate must say the same of `RareBook.reserve`."""
    index = project({**BOOKS, 'rare.py':
                     'from shop.books import Book\nclass RareBook(Book):\n    pass\n'})
    record = {'p': 'rare.py', 'c': [['RareBook', 2, 3, []]], 'f': []}
    assert prep_data.unverified_symbol('RareBook.reserve', record)
    assert prep_data.unverified_symbol('RareBook.reserve', record, index) is None
    assert prep_data.unverified_symbol('RareBook.burn', record, index)


SHAPES = '''
    class Tool:
        def run(self): pass
        def stop(self): pass
        label = "tool"
    class Saw(Tool):
        def run(self): pass
    '''


def test_an_annotation_with_several_implementations_leaves_a_mention(project):
    """Which `run` is called is not in the source: the class is named, the method is not."""
    index = project({'shapes.py': SHAPES, 'app.py': '''
        from shapes import Tool, Saw
        def start(tool: Tool, saw: Saw):
            tool.run()
            saw.run()
            tool.stop()
            tool.label.upper()
        '''})
    assert edges(index, 'app.py') == {
        ('start', 'shapes.py', 'Tool'): {'k': 'ref', 'via': ['run', 'label.upper']},
        ('start', 'shapes.py', 'Saw.run'): {},
        ('start', 'shapes.py', 'Tool.stop'): {}}
    assert index.ambiguous == {('app.py', 4, 'tool.run'): ['shapes.py:Tool.run',
                                                          'shapes.py:Saw.run']}


def test_an_annotation_does_not_choose_what_a_subclass_sets_again(project):
    index = project({'shapes.py': SHAPES, 'app.py': '''
        from shapes import Tool, Saw
        class Holder:
            part = Tool()
        class Heir(Holder):
            part = Saw()
        def start(holder: Holder, heir: Heir):
            holder.part.run()
            heir.part.run()
        '''})
    assert edges(index, 'app.py') == {
        ('Holder', 'shapes.py', 'Tool'): {}, ('Heir', 'shapes.py', 'Saw'): {},
        ('start', 'app.py', 'Holder'): {'k': 'ref', 'via': ['part.run']},
        ('start', 'shapes.py', 'Saw.run'): {}}
    assert index.ambiguous == {('app.py', 8, 'holder.part'): ['app.py:Holder.part',
                                                            'app.py:Heir.part']}


@pytest.mark.parametrize('value, told', [
    ('real', 'tools.py:real'), ('fn', 'fn'), ('None', 'None'),
    ('wrap(self.run)', 'wrap(self.run)')])
def test_a_method_the_object_may_hold_another_value_for_is_a_mention(project, value, told):
    """`self.run = ...` in a method of the class hides its `run` on the object once that
    has run: the call names the method without saying that it runs, nothing is drawn from
    what the method is annotated to return, and the place is on record with the method
    and the value, by its declaration or else as it is written."""
    index = project({'tools.py': 'def real(): pass\ndef wrap(fn): return fn\n', 'app.py': '''
        from tools import real, wrap
        class Made:
            def use(self): pass
        class Mine:
            def __init__(self, fn=None):
                self.run = VALUE
            def run(self) -> Made: pass
        def start():
            return Mine().run().use()
        '''.replace('VALUE', value)})
    found = edges(index, 'app.py')
    assert found['start', 'app.py', 'Mine.run'] == {'k': 'ref', 'via': ['use']}
    assert ('start', 'app.py', 'Made.use') not in found
    assert index.ambiguous['app.py', 10, 'Mine().run'] == ['app.py:Mine.run', told]


def test_a_property_takes_what_an_object_assigns_to_its_name(project):
    """`self.size = run` runs the setter of the property, so the object holds nothing
    that hides it: reading it is drawn as when the object assigns to another name."""
    box = '''
        from tools import run
        class Box:
            def __init__(self):
                self.NAME = run
            @property
            def size(self): return self.kept
            @size.setter
            def size(self, value): self.kept = value
        def start():
            return Box().size()
        '''
    drawn = []
    for name in ('size', 'kept'):
        index = project({'tools.py': 'def run(): pass\n', 'app.py': box.replace('NAME', name)})
        drawn.append(edges(index, 'app.py'))
        assert index.ambiguous == {}
    assert drawn[0] == drawn[1]


QUEUE = {'line.py': '''
    def task(fn):
        fn.delay = lambda *args: fn(*args)
        return fn
    ''', 'jobs.py': '''
    from functools import lru_cache
    from line import task

    @task
    def send(): pass

    @lru_cache
    def price(): pass

    def plain(): pass

    class Book:
        def reserve(self): pass
    '''}


@pytest.mark.parametrize('line, extra', [
    ('plain.__name__.upper()', {'k': 'ref', 'via': ['__name__.upper']}),
    ('plain.__doc__.strip().lower()', {'k': 'ref', 'via': ['__doc__.strip.lower',
                                                           '__doc__.strip']}),
    ('plain.delay()', {'k': 'ref', 'via': ['delay']}),            # nothing gave it a `delay`
    ('price.cache_clear()', {'k': 'ref', 'via': ['cache_clear']}),
    ('send.delay()', {'via': ['delay']}),
    ('send.apply_async(countdown=3)', {'via': ['apply_async']}),
    ('send.s(1).delay()', {'via': ['s.delay', 's']}),
    ('send.si()', {'via': ['si']}),
    ('send.signature((1,))', {'via': ['signature']}),
    ('send.__name__.upper()', {'k': 'ref', 'via': ['__name__.upper']}),
    ('send.delay.__name__.upper()', {'k': 'ref', 'via': ['delay.__name__.upper']}),
    ('plain.__wrapped__.__name__.upper()', {'k': 'ref', 'via': ['__wrapped__.__name__.upper']}),
    ('plain.__call__()', {'via': ['__call__']}),
    ('plain().upper()', {'via': ['upper']}),
    ('plain() + plain.__name__.upper()', {'via': ['__name__.upper']}),
    ('plain.__name__.upper() + plain()', {'via': ['__name__.upper']}),
])
def test_a_call_on_an_attribute_of_a_function_is_a_call_of_the_attribute(project, line, extra):
    """The function is called only when the attribute is known to run it."""
    index = project({**QUEUE, 'desk.py': f'''
        from jobs import send, price, plain
        def start():
            return {line}
        '''})
    name = line.partition('.')[0].partition('(')[0]
    assert edges(index, 'desk.py') == {('start', 'jobs.py', name): extra}


@pytest.mark.parametrize('line, found', [
    ('Book.reserve.__name__.upper()', {'Book.reserve': {'k': 'ref', 'via': ['__name__.upper']}}),
    ('Book.__name__.lower()', {'Book': {'k': 'ref', 'via': ['__name__.lower']}}),
    ('Book().__class__.__name__.lower()', {'Book': {'via': ['__class__.__name__.lower']}}),
    ('Book.objects.all()', {'Book': {'via': ['objects.all']}}),
])
def test_what_python_says_about_a_class_is_not_a_call_of_it(project, line, found):
    index = project({**QUEUE, 'desk.py': f'''
        from jobs import Book
        def start():
            return {line}
        '''})
    assert edges(index, 'desk.py') == {('start', 'jobs.py', symbol): extra
                                       for symbol, extra in found.items()}


def test_the_config_lists_folders_on_the_import_path(tmp_path):
    """`python_roots` reaches the index of every step: the two builders and the gate."""
    import json
    import subprocess
    from pipeline import check, config
    files = {'shared/kit/__init__.py': '', 'shared/kit/base.py': 'class Base:\n    def run(self): pass\n',
             'app/desk.py': 'from kit.base import Base\nclass Desk(Base):\n    pass\n'
                            'def start():\n    return Desk().run()\n'}
    repo = tmp_path / 'repo'
    write(repo, dict(files, **{'docs/matryoshker/usecases.json': json.dumps([{
        'name': 'UC-01 Run', 'actor': 'Member', 'status': 'human-verified', 'entry_points': [],
        'hops': ['app/desk.py:Desk.run'], 'rules': []}])}))
    (tmp_path / 'es.json').write_text(json.dumps({'results': [
        {'path': path, 'functions': [], 'classes': [], 'exports': []} for path in files]}))
    (tmp_path / 'im.json').write_text(json.dumps({'importMap': {}}))
    pipeline = os.path.dirname(check.__file__)

    def build(roots):
        made = {'repo': 'sample'} if roots is None else {'repo': 'sample', 'python_roots': roots}
        (repo / 'docs/matryoshker/config.json').write_text(json.dumps(made))
        said = ''
        for step in ('prep_data', 'prep_extra'):
            ran = subprocess.run(
                [sys.executable, os.path.join(pipeline, step + '.py'), '--es', 'es.json',
                 '--imports', 'im.json', '--config', 'repo/docs/matryoshker/config.json',
                 '--repo', 'repo', '--out', step + '.json'],
                cwd=tmp_path, capture_output=True, text=True, encoding='utf-8')
            assert ran.returncode == 0, ran.stderr
            said += ran.stderr
        data = json.loads((tmp_path / 'prep_data.json').read_text(encoding='utf-8'))
        extra = json.loads((tmp_path / 'prep_extra.json').read_text(encoding='utf-8'))
        try:
            check.main(['--repo', str(repo)])
            fresh = True
        except SystemExit as stop:
            fresh = not stop.code
        return data['imports'], extra['calls'].get('2', {}).get('x', []), said, fresh

    imports, calls, said, fresh = build(['shared'])
    assert imports == [[2, 1]] and ['start', 1, 'Base.run', 5, {'on': [[2, 'Desk']]}] in calls and fresh
    assert 'python_roots' not in said
    imports, calls, said, fresh = build(None)
    assert imports == [] and calls == [] and not fresh
    assert said.count('imports: 1 imports name a module the repository has in a folder that '
                      'may not be on the import path of the file, so they have no edge: '
                      'app/desk.py kit.base (shared/kit/base.py); where Python looks depends on '
                      'how the program is started: list the folder in "python_roots" of the '
                      'config (shared)') == 1
    for outside in ('/etc', '../next', 'src/../../next', 'C:/next', ''):
        (tmp_path / 'bad.json').write_text(
            json.dumps({'repo': 'sample', 'python_roots': [outside]}))
        with pytest.raises(SystemExit, match=r'python_roots\[0\] must be a folder inside'):
            config.load_config(str(tmp_path / 'bad.json'))
    (tmp_path / 'bad.json').write_text(json.dumps({'repo': 'sample', 'python_roots': 'vendor'}))
    with pytest.raises(SystemExit, match='"python_roots" must be an array'):
        config.load_config(str(tmp_path / 'bad.json'))


PROJECT_FILES = [
    ('pyproject.toml', '[project]\nname = "sample"\n', [None], []),
    ('pyproject.toml', '[tool.ruff]\nline-length = 100\n', [], []),
    ('pyproject.toml', '[tool.setuptools.packages.find]\nwhere = ["lib"]  # not src\n', ['lib'], []),
    ('pyproject.toml', '[tool.setuptools]\npackage-dir = {"" = "lib", "extra" = "more/extra"}\n',
     ['lib'], []),
    ('pyproject.toml', "[tool.setuptools.package-dir]\n'' = 'lib'\n", ['lib'], []),
    ('pyproject.toml', '[tool.poetry]\nname = "sample"\npackages = [\n'
                       '  { include = "kit", from = "lib" },\n  { include = "more" },\n]\n',
     ['lib'], []),
    ('pyproject.toml', '[[tool.poetry.packages]]\ninclude = "kit"\nfrom = "lib"\n', ['lib'], []),
    ('pyproject.toml', '[tool.hatch.build.targets.wheel]\npackages = ["lib/kit"]\n', ['lib'], []),
    ('pyproject.toml', '[tool.pytest.ini_options]\npythonpath = [\n  "lib",  # first\n'
                       '  "other",\n]\ntestpaths = ["tests"]\n', [], ['lib', 'other']),
    ('pyproject.toml', '[tool.pytest.ini_options]\npythonpath = "lib other"\n', [],
     ['lib', 'other']),
    ('pyproject.toml', '[project]\nname = "sample"\ndescription = """\n'
                       '[tool.setuptools.packages.find]\nwhere = ["wrong"]\n"""\n', [None], []),
    ('setup.cfg', '[metadata]\nname = sample\n', [None], []),
    ('setup.cfg', '[flake8]\nmax-line-length = 100\n', [], []),
    ('setup.cfg', '[options]\npackage_dir =\n    = lib\npackages = find:\n\n'
                  '[options.packages.find]\nwhere = lib\n\n[tool:pytest]\npythonpath = tests\n',
     ['lib', 'lib'], ['tests']),
    ('setup.py', 'from setuptools import setup\nsetup(name="sample")\n', [None], []),
    ('setup.py', 'import setuptools\nsetuptools.setup(package_dir={"": "lib"},\n'
                 '    packages=setuptools.find_packages(where="lib"))\n', ['lib', 'lib'], []),
    ('setup.py', 'from setuptools import setup, find_packages\n'
                 'setup(packages=find_packages("lib"))\n', ['lib'], []),
    ('pytest.ini', '[pytest]\npythonpath = lib other\n', [], ['lib', 'other']),
    ('tox.ini', '[tox]\nenvlist = py\n\n[pytest]\npythonpath =\n    lib\n', [], ['lib']),
]


@pytest.mark.parametrize('name, text, installs, ahead', PROJECT_FILES)
def test_the_folders_a_project_file_names(name, text, installs, ahead):
    if name.endswith('.toml') and sys.version_info >= (3, 11):
        import tomllib                                  # the case is TOML to Python too
        tomllib.loads(text)
    assert pyroots.project_folders(lambda asked: text if asked == name else '') == (
        installs, ahead)


@pytest.mark.parametrize('name, text, installs, ahead', [
    case for case in PROJECT_FILES if case[2] == ['lib'] or case[2] == ['lib', 'lib']])
def test_what_a_project_file_installs_is_importable_from_its_tests(
        tmp_path, name, text, installs, ahead):
    write(tmp_path, {name: text})
    index = indexed(tmp_path, {
        'lib/kit/__init__.py': '', 'lib/kit/core.py': 'def run(): pass\n',
        'tests/test_core.py': 'from kit.core import run\ndef test_it():\n    run()\n'}, quiet=True)
    assert index.imports()['tests/test_core.py'] == ['lib/kit/core.py']
    assert edges(index, 'tests/test_core.py') == {('test_it', 'lib/kit/core.py', 'run'): {}}
    assert index.unrooted == {}
