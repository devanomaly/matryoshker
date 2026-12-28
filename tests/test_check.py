"""test_check.py — the freshness gate (docs/data-contract.md, section 10.7)."""
import json
import os
import re
import shutil
import subprocess
import sys

import pytest

from pipeline import check

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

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


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / 'repo'
    (root / 'docs/matryoshker').mkdir(parents=True)
    (root / 'app').mkdir()
    (root / 'app/loans.py').write_text(LOANS, encoding='utf-8')
    (root / 'app/page.vue').write_text('<script>const openDesk = 1</script>', encoding='utf-8')
    return root


def register(repo, status='human-verified', **changes):
    uc = {'name': 'UC-01 Lend', 'actor': 'Member', 'status': status, 'entry_points': [],
          'hops': ['app/loans.py:Loans.open — lends'], 'rules': []}
    uc.update(changes)
    (repo / 'docs/matryoshker/usecases.json').write_text(
        json.dumps([uc]), encoding='utf-8')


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


@pytest.mark.parametrize('citation, why', [
    ('app/gone.py:Loans.open', 'file not found'),
    ('app/loans.py:Loans.close', 'Loans.close is not declared'),
    ('app/loans.py:Desk', 'Desk is not declared'),
    ('app/page.vue:closeDesk', 'closeDesk does not appear'),
])
@pytest.mark.parametrize('status', ['human-verified', 'agent-verified', 'inferred', 'hypothesis'])
def test_a_citation_the_code_no_longer_has_fails(repo, capsys, citation, why, status):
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


def test_an_outdated_frame_is_left_out_and_counted(repo, capsys):
    register(repo, frames=[{'id': 'F1', 'hop': 'app/gone.py:x', 'status': 'outdated'}])
    assert run(repo) == 0
    assert '1 frames marked outdated and not checked' in capsys.readouterr().out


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
    assert 'not in the registry any more' in capsys.readouterr().err


def test_deleting_the_lock_is_no_way_out_when_it_is_required(repo, capsys):
    register(repo)
    assert run(repo) == 0
    assert '--lock: file not found' in str(run(repo, '--require-lock'))
    run(repo, '--seal')
    assert run(repo, '--require-lock') == 0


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
            '# a comment', ' ', 'trail.py ', 'gen*/']
PATHS = ['omit', 'omit/a.py', 'x/omit/a.py', 'x/omit', 'top', 'x/top', 'top/y.py', 'a/b/c.py',
         'x/a/b/c.py', 'deep/a/b.py', 'deep', 'any/x.py', 'q/any/x.py', 'm/n.py', 'm/1/2/n.py',
         'page.vue', 'q1.py', 'q12.py', 'ac.py', 'cc.py', 'zd.py', 'yd.py', 'keep/omit/in.py',
         'keep/no.py', 'keep/yes.py', '#h.py', 'trail.py', 'gen1/a.py', 'gen1', 'src/ok.py',
         'dist/a.js', 'x/node_modules/a.js', 'poetry.lock', 'OMIT/a.py']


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


# ---------------------------------------------------------------------------
# The published map
# ---------------------------------------------------------------------------

@pytest.fixture
def published(repo, tmp_path):
    """Builds the map of the registry as it stands, with the scripts of the pipeline."""
    es = {'results': [{'path': 'app/loans.py', 'language': 'python', 'fileCategory': 'code',
                       'totalLines': 15}]}
    config = {'repo': 'demo', 'commit': '', 'date': '', 'categories': [
        {'id': 'app', 'name': 'App', 'layer': 0, 'color': '#888888'}],
        'rules': [], 'default_category': 'app'}
    for name, value in (('es', es), ('im', {'importMap': {}}), ('config', config)):
        (tmp_path / f'{name}.json').write_text(json.dumps(value), encoding='utf-8')
    html = tmp_path / 'map.html'

    def build():
        ucs = str(repo / 'docs/matryoshker/usecases.json')
        def step(script, out, *args):
            done = subprocess.run([sys.executable, os.path.join(REPO_ROOT, 'pipeline', script),
                                   *args, '--out', str(tmp_path / out)],
                                  capture_output=True, text=True, encoding='utf-8')
            assert done.returncode == 0, done.stderr
        given = ['--es', str(tmp_path / 'es.json'), '--imports', str(tmp_path / 'im.json'),
                 '--config', str(tmp_path / 'config.json'), '--ucs', ucs, '--repo', str(repo)]
        step('prep_data.py', 'data.json', *given)
        step('prep_extra.py', 'extra.json', *given)
        step('inject.py', 'map.html', '--data', str(tmp_path / 'data.json'), '--extra',
             str(tmp_path / 'extra.json'), '--template',
             os.path.join(REPO_ROOT, 'viewer/template.html'))
        return str(html)
    return build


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
def test_a_map_built_from_another_registry_fails(repo, published, capsys, change):
    register(repo, **FULL)
    html = published()
    assert run(repo, '--html', html) == 0
    register(repo, **dict(FULL, **change))
    assert run(repo, '--html', html) == check.STALE_EXIT
    assert 'Rebuild the map' in capsys.readouterr().err


# ---------------------------------------------------------------------------
# In git, in a hook and in CI
# ---------------------------------------------------------------------------

needs_git = pytest.mark.skipif(shutil.which('git') is None, reason='git is not on PATH')


def git(repo, *args):
    done = subprocess.run(['git', '-C', str(repo), '-c', 'user.name=t', '-c', 'user.email=t@t',
                           *args], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


@needs_git
def test_in_a_git_repository_an_untracked_file_does_not_count(repo):
    register(repo, hops=['app/loans.py:desk', 'app/new.py:x'])
    git(repo, 'init', '-q')
    git(repo, 'add', '-A')
    (repo / 'app/new.py').write_text('def x(): pass\n', encoding='utf-8')
    assert run(repo) == check.STALE_EXIT
    git(repo, 'add', '-A')
    assert run(repo) == 0


@needs_git
@pytest.mark.parametrize('name', ['usecases.json', 'usecases.lock.json', 'config.json'])
def test_a_registry_or_a_lock_git_does_not_have_is_refused(repo, name):
    """Elsewhere the commit would come without it, and the check would answer otherwise."""
    register(repo)
    (repo / 'docs/matryoshker/config.json').write_text(json.dumps(
        {'repo': 'd', 'categories': [{'id': 'a', 'name': 'A', 'layer': 0, 'color': '#888888'}],
         'rules': [], 'default_category': 'a'}), encoding='utf-8')
    run(repo, '--seal')
    git(repo, 'init', '-q')
    git(repo, 'add', '-A')
    assert run(repo) == 0
    git(repo, 'rm', '-q', '--cached', f'docs/matryoshker/{name}')
    assert 'not tracked by git' in str(run(repo))


@needs_git
def test_a_link_is_not_a_file_of_the_repository(repo, tmp_path):
    (tmp_path / 'outside').mkdir()
    (tmp_path / 'outside/secret.py').write_text('def key(): pass\n', encoding='utf-8')
    try:
        os.symlink(tmp_path / 'outside/secret.py', repo / 'app/linked.py')
    except OSError:
        pytest.skip('this system does not let the test create a link')
    register(repo, hops=['app/linked.py:key'])
    git(repo, 'init', '-q')
    git(repo, 'add', '-A')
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
    assert 'outside the repository' in str(run(repo))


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
    git(root, 'init', '-q')
    git(root, 'add', '-A')
    flags, inputs = ([], {}) if where == '.' else (['--repo', where], {'repo': where})

    def both(*more, **extra):
        return hook(root, *flags, *more), action(root, **inputs, **extra)

    assert both() == (0, 0)
    assert both('--require-lock', **{'require-lock': 'true'}) == (1, 1)
    assert both('--exclude', 'app/ , "$(id)"', exclude='app/ , "$(id)"') == (3, 3)
    (root / where / 'app/loans.py').unlink()
    assert both() == (3, 3)
