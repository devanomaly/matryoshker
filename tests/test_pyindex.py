"""test_pyindex.py — imports, inheritance and calls read from the syntax tree.

Each case is a shape the name matching of the extraction loses: an import inside a
function, a name re-exported by a package, a method that comes from a base class, a class
handed over instead of called. Reference: docs/data-contract.md, sections 7.3 and 8.
"""
import textwrap

import pytest

from pipeline import prep_data, prep_extra
from pipeline.pyindex import PyIndex


@pytest.fixture
def project(tmp_path):
    """project({path: source}) -> the PyIndex of those files."""
    def build(files):
        for path, source in files.items():
            target = tmp_path / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(textwrap.dedent(source), encoding='utf-8')
        return PyIndex(str(tmp_path), sorted(files), quiet=True)
    return build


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


def test_a_local_name_hides_the_module_one(project):
    index = project({**BOOKS, 'desk.py': '''
        from shop.books import lend
        def start(lend):
            lend(1)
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


def test_a_file_that_does_not_parse_keeps_the_name_matching(project, tmp_path):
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
