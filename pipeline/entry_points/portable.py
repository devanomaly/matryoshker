"""portable.py — a Python regular expression rewritten so that JavaScript reads it alike.

A route parser knows what an address must look like as a pattern of Python's `re`; the
viewer tests addresses in a browser. `rewrite` turns the first into text that means the
same to both, or says that it cannot:

    ^obj/(?P<pk>[0-9]+)/$     obj/[0-9]+/              named groups are not needed to match
    (?P<y>\\d{4})              [0-9\\u0660-\\u0669...]{4}  `\\d` is any decimal digit in Python
    (?i)books                 None                     no flag travels with the text

The text uses only what Python's `re` and a JavaScript `RegExp`, with no flag or with `u`,
read the same way: literals, classes of characters of the Basic Multilingual Plane,
non-capturing groups, alternatives, repeats and look-aheads. A character outside that
plane counts as one in Python and may count as two in JavaScript, so a pattern is exact
for addresses that have none.

The pattern is parsed by the parser of `re` itself, so an escape, a class or a verbose
pattern is read exactly as Python reads it. Whatever that parser gives that is not listed
here ends in None rather than in a guess.

Reference: docs/data-contract.md, section 6.5.
"""
import re
from collections import namedtuple

try:                                        # Python 3.11 and later
    from re import _parser as sre
except ImportError:                         # pragma: no cover - Python 3.10
    try:
        import sre_parse as sre
    except ImportError:
        sre = None

# What a pattern becomes: its text, whether it began with `^`, and whether it can match in
# one way only from where it starts (so nothing changes when more text follows it).
Piece = namedtuple('Piece', 'text anchored settled')

# Each decimal digit of the Basic Multilingual Plane is in a run of ten that starts here,
# and these are its white space characters: what `\d` and `\s` mean in a `str` pattern.
DIGIT_RUNS = (0x30, 0x660, 0x6F0, 0x7C0, 0x966, 0x9E6, 0xA66, 0xAE6, 0xB66, 0xBE6, 0xC66,
              0xCE6, 0xD66, 0xDE6, 0xE50, 0xED0, 0xF20, 0x1040, 0x1090, 0x17E0, 0x1810,
              0x1946, 0x19D0, 0x1A80, 0x1A90, 0x1B50, 0x1BB0, 0x1C40, 0x1C50, 0xA620,
              0xA8D0, 0xA900, 0xA9D0, 0xA9F0, 0xAA50, 0xABF0, 0xFF10)
SPACE_RUNS = ((0x9, 0xD), (0x1C, 0x20), (0x85, 0x85), (0xA0, 0xA0), (0x1680, 0x1680),
              (0x2000, 0x200A), (0x2028, 0x2029), (0x202F, 0x202F), (0x205F, 0x205F),
              (0x3000, 0x3000))

ANYTHING = r'[\s\S]'                        # any character at all, in both languages
END = rf'(?!{ANYTHING})'                    # nothing follows
LAST_LINE_END = rf'(?=\n?{END})'            # `$`: the end, or the line break before it

FLAG_IGNORECASE, FLAG_LOCALE, FLAG_MULTILINE, FLAG_DOTALL, FLAG_ASCII = 2, 4, 8, 16, 256
PLAIN = frozenset('abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_'
                  ' !"#%\',/:;<=>@')
SYNTAX = frozenset('\\^$.|?*+()[]{}')
ONE_CHARACTER = ('LITERAL', 'NOT_LITERAL', 'IN', 'ANY', 'CATEGORY')


class NotPortable(Exception):
    """The pattern uses something the two languages do not share."""


def character(code, in_class=False):
    """One literal character, written so that neither language takes it for syntax."""
    if code > 0xFFFF:
        raise NotPortable('a character outside the Basic Multilingual Plane')
    char = chr(code)
    if in_class:
        if char in '\\]^-[|':
            return '\\' + char
        if char in PLAIN or char in '.$?*+(){}':
            return char
    elif char in PLAIN or char in '-&~`':
        return char
    elif char in SYNTAX:
        return '\\' + char
    return f'\\u{code:04x}'


def runs(pairs):
    return ''.join(character(a, True) if a == b else
                   f'{character(a, True)}-{character(b, True)}' for a, b in pairs)


def category(name, ascii_only):
    """(the members of `\\d`, `\\s` or `\\w` as the inside of a class, is it the negated one)."""
    kind = name.replace('CATEGORY_', '').replace('NOT_', '')
    if kind == 'DIGIT':
        inside = '0-9' if ascii_only else runs((s, s + 9) for s in DIGIT_RUNS)
    elif kind == 'SPACE':
        inside = runs(((0x9, 0xD), (0x20, 0x20)) if ascii_only else SPACE_RUNS)
    elif kind == 'WORD' and ascii_only:
        inside = 'A-Za-z0-9_'
    else:                                   # a letter of any alphabet: too many to list
        raise NotPortable(name)
    return inside, '_NOT_' in name


def char_class(items, flags):
    """A `[...]` class."""
    negate = bool(items) and items[0][0].name == 'NEGATE'
    inside, negated = [], []
    for op, arg in items[1:] if negate else items:
        if op.name == 'LITERAL':
            inside.append(character(arg, True))
        elif op.name == 'RANGE':
            inside.append(f'{character(arg[0], True)}-{character(arg[1], True)}')
        elif op.name == 'CATEGORY':
            text, flipped = category(arg.name, flags & FLAG_ASCII)
            (negated if flipped else inside).append(text)
        else:
            raise NotPortable(op.name)
    if negated:
        # `[^\d]` is the digits and `[\s\S]` is everything; a mix of both has no one class
        if len(negated) == 1 and not inside:
            return f'[{"" if negate else "^"}{negated[0]}]'
        if all(text in inside for text in negated) and not negate:
            return ANYTHING
        raise NotPortable('a negated category among other members of a class')
    return f'[{"^" if negate else ""}{"".join(inside)}]'


def emit(items, flags):
    """The text of a sequence of parsed items."""
    out = []
    for op, arg in items:
        name = op.name
        if name == 'LITERAL':
            out.append(character(arg))
        elif name == 'NOT_LITERAL':
            out.append(f'[^{character(arg, True)}]')
        elif name == 'ANY':
            out.append(ANYTHING if flags & FLAG_DOTALL else r'[^\n]')
        elif name == 'IN':
            out.append(char_class(arg, flags))
        elif name == 'CATEGORY':
            out.append(char_class([(op, arg)], flags))
        elif name == 'BRANCH':
            out.append('(?:' + '|'.join(emit(branch, flags) for branch in arg[1]) + ')')
        elif name == 'SUBPATTERN':
            _, add, remove, inner = arg
            if remove or add & ~(FLAG_DOTALL | FLAG_ASCII):
                raise NotPortable('a flag set for a group')
            out.append(f'(?:{emit(inner, flags | add)})')
        elif name in ('MAX_REPEAT', 'MIN_REPEAT'):
            low, high, inner = arg
            inner = list(inner)
            if any(o.name in ('AT', 'ASSERT', 'ASSERT_NOT') for o, _ in inner):
                raise NotPortable('a repeated assertion')
            body = emit(inner, flags)
            if len(inner) != 1 or inner[0][0].name not in ONE_CHARACTER + ('SUBPATTERN', 'BRANCH'):
                body = f'(?:{body})'
            endless = high == sre.MAXREPEAT
            count = {(0, 1): '?', (0, None): '*', (1, None): '+'}.get(
                (low, None if endless else high)) or (
                f'{{{low},}}' if endless else f'{{{low}}}' if low == high else f'{{{low},{high}}}')
            out.append(body + count + ('?' if name == 'MIN_REPEAT' else ''))
        elif name == 'AT' and arg.name == 'AT_END':
            out.append(LAST_LINE_END)
        elif name == 'AT' and arg.name == 'AT_END_STRING':
            out.append(END)
        elif name in ('ASSERT', 'ASSERT_NOT') and arg[0] == 1:
            out.append(f'(?{"=" if name == "ASSERT" else "!"}{emit(arg[1], flags)})')
        else:
            # a back-reference, a look-behind, `\b`, `^` away from the start, an atomic group
            raise NotPortable(name if name != 'AT' else arg.name)
    return ''.join(out)


def flat(items):
    """The items of a sequence with those of its plain groups in their place."""
    for op, arg in items:
        if op.name == 'SUBPATTERN' and not arg[1] and not arg[2]:
            yield from flat(arg[3])
        else:
            yield op, arg


def settled(items, flags):
    """Whether the sequence can match in one way only from a given start.

    True when every repeat is of one character and what comes right after it is a literal
    that the repeated character cannot be: `[0-9]+/` and `[^/]+/`, not `.+/` nor `a|ab`.
    """
    items = list(flat(items))
    for at, (op, arg) in enumerate(items):
        name = op.name
        if name in ONE_CHARACTER or name in ('AT', 'ASSERT', 'ASSERT_NOT'):
            continue
        if name not in ('MAX_REPEAT', 'MIN_REPEAT'):
            return False
        low, high, inner = arg
        inner = list(inner)
        if len(inner) != 1 or inner[0][0].name not in ONE_CHARACTER:
            return False
        if low == high:
            continue
        after = items[at + 1] if at + 1 < len(items) else None
        if after is None or after[0].name != 'LITERAL' or after[1] > 0xFFFF \
                or re.fullmatch(emit(inner, flags), chr(after[1])):
            return False
    return True


def rewrite(pattern, whole=False):
    """The Piece of a pattern of Python's `re`, or None when it has no portable form.

    A `^` at the start is taken off and reported. With `whole`, the pattern is one that
    must take the text to its end, and a `$` that closes it is taken off as well.
    """
    if sre is None:
        return None
    try:
        tree = sre.parse(pattern)
        flags = tree.state.flags
        if flags & (FLAG_IGNORECASE | FLAG_LOCALE | FLAG_MULTILINE):
            raise NotPortable('a flag for the whole pattern')
        items, anchored = list(tree), False
        while items and items[0][0].name == 'AT' and \
                items[0][1].name in ('AT_BEGINNING', 'AT_BEGINNING_STRING'):
            items, anchored = items[1:], True
        if whole and items and items[-1][0].name == 'AT' and \
                items[-1][1].name in ('AT_END', 'AT_END_STRING'):
            items = items[:-1]
        text = emit(items, flags)
        re.compile(text)
        return Piece(text, anchored, settled(items, flags))
    except (NotPortable, re.error, RecursionError, OverflowError, AttributeError, TypeError,
            ValueError, IndexError):
        return None


def literal(text):
    """The pattern that matches exactly `text`, or None."""
    try:
        return ''.join(character(ord(char)) for char in text)
    except NotPortable:
        return None


def once(text, group):
    """`text` matched once and for all, the way a prefix is matched before what it leads
    to is tried: a look-ahead finds the match and a reference to it takes the same text.
    `group` is the number of that group in the whole pattern."""
    return f'(?=({text}))\\{group}(?:)'
