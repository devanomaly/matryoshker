"""pyroots.py — the folders of a repository Python may start an import from.

Which file `import kit.core` means depends on the folders that are on the import path when
the program runs, and the source does not say how it is started. This module gathers what
the repository itself says about them, and nothing else:

  python_folders()   the folders that hold Python, and those not inside a package
  declared_roots()   what packaging metadata installs, and pytest's `pythonpath`
  folder_under()     a folder a file or the config names, from the repository root
  run_by_pytest()    whether pytest is what starts a file

The order in which Python then goes through them is `PyIndex.find_module`.

Reference: docs/data-contract.md, section 8.2.
"""
import ast
import configparser
import os
import posixpath
import re

# The files pytest collects or loads by itself.
PYTEST_FILE = re.compile(r'(^|/)(test_[^/]*|[^/]*_test|conftest)\.py$')


def run_by_pytest(path):
    return PYTEST_FILE.search(path) is not None


def python_folders(paths):
    """(every folder with Python under it, the folders an absolute import may start from).

    A folder is one to start from when it holds Python and is not itself inside a package:
    `src/` in a src layout, `services/api/` in a monorepo. They come with the repository
    root first, then by depth; which of them an importer may use is for `find_module` to say.
    """
    packages = {p.rsplit('/', 1)[0] for p in paths if p.endswith('/__init__.py')}
    folders, roots = set(), {''}
    for path in paths:
        parts = path.split('/')[:-1]
        for n in range(1, len(parts) + 1):
            folders.add('/'.join(parts[:n]))
        folder = '/'.join(parts)
        while folder in packages:               # never the repository root itself
            folder = folder.rsplit('/', 1)[0] if '/' in folder else ''
        roots.add(folder)
    return folders, sorted(roots, key=lambda r: (r.count('/') if r else -1, r))


def folder_under(base, name):
    """A folder named in a file that lies in `base`, from the repository root; None when
    it is not inside the repository."""
    if not isinstance(name, str) or name.startswith(('/', '\\')) or ':' in name:
        return None
    path = posixpath.normpath(posixpath.join(base, name.replace('\\', '/')))
    return None if path == '..' or path.startswith('../') else '' if path == '.' else path


def toml_values(text):
    """{(table, key): value text} of a TOML file, read just far enough to find the
    folders a project file names: tables, keys, and values that go on to the next lines."""
    out, table, key, held, fence = {}, '', None, '', None
    for line in text.splitlines():
        line = re.sub(r'\s+#.*$|^#.*$', '', line).strip()
        if key is None:
            header = re.match(r'\[\[?\s*([^\[\]]+?)\s*\]\]?$', line)
            pair = re.match(r'("[^"]*"|\'[^\']*\'|[\w.-]+)\s*=\s*(.*)$', line)
            if header:
                table = header.group(1)
            if not pair or header:
                continue
            key, held = pair.group(1).strip('"\''), pair.group(2)
            fence = held[:3] if held[:3] in ('"""', "'''") else None
        else:
            held += ' ' + line
        if fence and fence not in held[3:]:
            continue                            # a text over several lines is not read
        if fence or held.count('[') + held.count('{') <= held.count(']') + held.count('}'):
            out[table, key] = out.get((table, key), '') + ' ' + held
            key = None
    return out


QUOTED = re.compile(r'"([^"]*)"|\'([^\']*)\'')
# The tables of `pyproject.toml` that make a folder a project to install.
PACKAGERS = ('tool.poetry', 'tool.setuptools', 'tool.hatch', 'tool.flit', 'tool.pdm')


def quoted(text):
    return [a or b for a, b in QUOTED.findall(text or '')]


def project_folders(read):
    """(folders a project installs from, folders pytest puts ahead), as its files name them.

    `read(name)` gives the text of a file of the project's folder, '' when it is not
    there. setuptools (`package-dir`, `packages.find.where`, in any of its three files),
    Poetry (`packages`, `from`) and Hatch (`packages`, `sources`) are read. A project file
    with none of those keys stands for `src/` when there is one, else for its own folder:
    that is the None in the first list. pytest's `pythonpath` is the second.
    """
    named, ahead = [], []
    toml = toml_values(read('pyproject.toml'))
    is_project = any(table in ('project', 'build-system') or table.startswith(PACKAGERS)
                     for table, _ in toml)
    named += quoted(toml.get(('tool.setuptools.packages.find', 'where')))
    named += quoted(toml.get(('tool.setuptools.package-dir', '')))
    named += re.findall(r'(?:""|\'\')\s*=\s*["\']([^"\']*)["\']',
                        toml.get(('tool.setuptools', 'package-dir'), ''))
    named += re.findall(r'\bfrom\s*=\s*["\']([^"\']*)["\']',
                        toml.get(('tool.poetry', 'packages'), ''))
    named += quoted(toml.get(('tool.poetry.packages', 'from')))
    named += [posixpath.dirname(package) for package in
              quoted(toml.get(('tool.hatch.build.targets.wheel', 'packages')))]
    for table in ('tool.hatch.build', 'tool.hatch.build.targets.wheel'):
        named += quoted(toml.get((table, 'sources')))
    ahead += [one for text in quoted(toml.get(('tool.pytest.ini_options', 'pythonpath')))
              for one in text.split()]

    for name, section in (('setup.cfg', 'tool:pytest'), ('pytest.ini', 'pytest'),
                          ('tox.ini', 'pytest')):
        ini = configparser.RawConfigParser()
        try:
            ini.read_string(read(name))
        except configparser.Error:
            continue
        ahead += ini.get(section, 'pythonpath', fallback='').split()
        if name == 'setup.cfg':
            is_project = is_project or ini.has_section('metadata') or ini.has_section('options')
            named += ini.get('options.packages.find', 'where', fallback='').split()
            named += [line.partition('=')[2].strip() for line in
                      ini.get('options', 'package_dir', fallback='').splitlines()
                      if not line.partition('=')[0].strip() and '=' in line]

    setup = read('setup.py')
    try:
        calls = [node for node in ast.walk(ast.parse(setup)) if isinstance(node, ast.Call)]
    except (SyntaxError, ValueError):
        calls = []
    for node in calls:
        if getattr(node.func, 'id', getattr(node.func, 'attr', '')) in (
                'find_packages', 'find_namespace_packages'):
            named += [a.value for a in node.args[:1] + [k.value for k in node.keywords
                                                        if k.arg == 'where']
                      if isinstance(a, ast.Constant) and isinstance(a.value, str)]
        for keyword in node.keywords:
            if keyword.arg == 'package_dir' and isinstance(keyword.value, ast.Dict):
                named += [v.value for k, v in zip(keyword.value.keys, keyword.value.values)
                          if isinstance(k, ast.Constant) and k.value == ''
                          and isinstance(v, ast.Constant) and isinstance(v.value, str)]
    return (named or [None]) if is_project or setup.strip() else [], ahead


def declared_roots(repo_root, folders, carried):
    """(installed, {folder: put ahead}): where the project's own files say imports start.

    Packaging metadata makes its packages importable from anywhere once installed, after
    the standard library. pytest's `pythonpath` goes ahead of it, for the code under the
    file that sets it. Only folders that hold Python of the extraction count. `carried`,
    unless None, lists the files that may be read: what is not in the commit says nothing.
    """
    def text_of(folder, name):
        if carried is not None and (f'{folder}/{name}' if folder else name) not in carried:
            return ''
        try:
            with open(os.path.join(repo_root, *folder.split('/'), name), encoding='utf-8',
                      errors='replace') as fh:
                return fh.read()
        except OSError:
            return ''

    installed, ahead = [], {}
    for folder in sorted(set(folders) | {''}):
        named, first = project_folders(lambda name: text_of(folder, name))
        for name in named:
            if name is None:                    # no key says: `src/` when there is one
                src = folder_under(folder, 'src')
                name = 'src' if src in folders else '.'
            root = folder_under(folder, name)
            if (root == '' or root in folders) and root not in installed:
                installed.append(root)
        first = [r for r in (folder_under(folder, name) for name in first)
                 if r == '' or r in folders]
        if first:
            ahead[folder] = first
    return installed, ahead
