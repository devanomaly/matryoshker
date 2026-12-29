"""viewer_node.py — the parts of viewer/template.html a test can run without a browser.

The viewer keeps what needs no DOM in blocks between sentinel comments, in top-level
functions and in top-level tables. The tests of the viewer lift that source out with the
helpers below and run it under bare `node`, so a test observes what the page computes
instead of holding a copy of it or matching its text.

Reference: docs/data-contract.md, section 13.
"""
import functools
import json
import re
import subprocess

from conftest import VIEWER_TEMPLATE, skip_without_node_binary

# The data a built page carries, as (opening tag, JSON text, closing tag).
EMBEDDED = re.compile(r'(<script type="application/json" id="data">)(.*?)(</script>)', re.S)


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


def top_level(opening, closing):
    """One top-level declaration of the template: from the line that `opening` (a regular
    expression) starts, to the end of that line when it closes there, else to the first
    line that is exactly `closing` (the template indents everything nested)."""
    page = template()
    start = re.search('^' + opening, page, re.M)
    assert start, f'no line of viewer/template.html starts with {opening}'
    end = page.index('\n', start.end())
    if not page[start.end():end].rstrip().endswith(closing):
        end = page.find(f'\n{closing}\n', end) + len(closing) + 1
        assert end > len(closing) + 1, f'could not find the end of {opening}'
    return page[start.start():end + 1]


def function(name):
    """One top-level function of the template, whatever it takes."""
    return top_level(r'function\s+%s\s*\(' % re.escape(name), '}')


def table(name):
    """One top-level `const <name> = {...};` of the template."""
    return top_level(r'const\s+%s\s*=\s*\{' % re.escape(name), '};')


def node(script):
    """What a script writes to stdout under node, read as JSON."""
    skip_without_node_binary()
    out = subprocess.run(['node', '-'], input=script, capture_output=True, text=True, encoding='utf-8')
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@functools.lru_cache(maxsize=None)
def ui_strings():
    """`UI_STRINGS` as node reads it: {language: {key: text}}, in source order."""
    return node(table('UI_STRINGS') + 'process.stdout.write(JSON.stringify(UI_STRINGS));')
