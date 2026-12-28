"""viewer_node.py — the parts of viewer/template.html a test can run without a browser.

The viewer keeps what needs no DOM in blocks between sentinel comments and in top-level
functions. The tests of the viewer lift that source out with the helpers below and run it
under bare `node`, so a test observes what the page computes instead of holding a copy of it.

Reference: docs/data-contract.md, section 13.
"""
import json
import re
import subprocess

from conftest import VIEWER_TEMPLATE, skip_without_node_binary


def template():
    with open(VIEWER_TEMPLATE, encoding='utf-8') as fh:
        return fh.read()


def block(name, page=None):
    """The source from `// --- <name>` to `// --- end <name> ---`, of the template or of
    a built page."""
    found = re.search(r'// --- %s\b.*?// --- end %s ---' % (re.escape(name), re.escape(name)),
                      template() if page is None else page, re.S)
    assert found, f'the block "{name}" lost its sentinels'
    return found.group(0) + '\n'


def function(signature):
    """One top-level function of the template: from `function <signature>` to the first
    line that is exactly `}` (the template indents every nested block)."""
    page = template()
    start = page.find('function ' + signature)
    assert start >= 0, f'function {signature} not found in viewer/template.html'
    end = page.find('\n}\n', start)
    assert end > start, f'could not find the end of function {signature}'
    return page[start:end + 3]


def node(folder, script):
    """What a script writes to stdout under node, read as JSON."""
    skip_without_node_binary()
    path = folder / 'run.js'
    path.write_text(script, encoding='utf-8')
    out = subprocess.run(['node', str(path)], capture_output=True, text=True, encoding='utf-8')
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)
