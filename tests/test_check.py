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
    assert '1 marked outdated and not checked' in capsys.readouterr().out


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


def test_a_map_built_from_another_registry_fails(repo, tmp_path, capsys):
    register(repo)
    data = {'files': [{'p': 'app/loans.py'}],
            'ucs': [{'name': 'UC-01 Lend', 'status': 'human-verified',
                     'hops': [{'i': 0, 's': 'Loans.open'}]}]}
    html = tmp_path / 'map.html'
    html.write_text('<script type="application/json" id="data">' + json.dumps(data)
                    + '</script>', encoding='utf-8')
    assert run(repo, '--html', str(html)) == 0
    register(repo, 'inferred')
    assert run(repo, '--html', str(html)) == check.STALE_EXIT
    assert 'Rebuild the map' in capsys.readouterr().err


@pytest.mark.skipif(shutil.which('git') is None, reason='git is not on PATH')
def test_in_a_git_repository_an_untracked_file_does_not_count(repo):
    register(repo, hops=['app/loans.py:desk', 'app/new.py:x'])
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    subprocess.run(['git', '-C', str(repo), 'add', '-A'], check=True)
    (repo / 'app/new.py').write_text('def x(): pass\n', encoding='utf-8')
    assert run(repo) == check.STALE_EXIT
    subprocess.run(['git', '-C', str(repo), 'add', '-A'], check=True)
    assert run(repo) == 0


def test_the_hook_and_the_action_run_the_file_that_exists():
    """Both are entry points of other repositories: nothing here would notice a rename."""
    with open(os.path.join(REPO_ROOT, '.pre-commit-hooks.yaml'), encoding='utf-8') as fh:
        entry = re.search(r'^  entry: (\S+)$', fh.read(), re.M).group(1)
    with open(os.path.join(REPO_ROOT, 'action.yml'), encoding='utf-8') as fh:
        action = fh.read()
    assert entry == 'pipeline/check.py' and entry in action
    path = os.path.join(REPO_ROOT, entry)
    if os.name == 'posix':
        assert os.access(path, os.X_OK), 'pre-commit runs the file directly'
    script = action[action.index('run: |'):]
    assert '${{' not in script, 'an input pasted into the script is a shell injection'
    out = subprocess.run([sys.executable, path, '--help'], capture_output=True, text=True)
    assert out.returncode == 0
