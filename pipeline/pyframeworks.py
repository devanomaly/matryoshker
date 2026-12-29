"""pyframeworks.py — what frameworks add to Python about who runs a function.

`pyindex.py` reads a call by the rules of the language: a function runs when it is
called. A framework can have it run in two more ways, and every one this pipeline knows
is in this file:

  HANDS_OVER   attributes a task queue's decorator gives a function: `send.delay()`
               has `send` run, there or elsewhere
  ON_COMMIT    Django's `transaction.on_commit(func)`, which calls what it is given

A convention more is a name in one of the two, or a function like those below. Nothing
here reads scopes or bindings: what a name was imported as is asked of the caller.

Reference: docs/data-contract.md, section 8.2.
"""
import ast

# What a queue's decorator adds to a function to have it run, there or elsewhere.
HANDS_OVER = {'delay', 'apply_async', 'apply', 's', 'si', 'signature', 'subtask', 'map',
              'starmap', 'chunks', 'run', 'send', 'send_with_options', 'enqueue',
              'aenqueue', 'defer', 'defer_async', 'schedule', 'call_local', 'kiq',
              'remote', 'spawn', 'submit'}
# Django's own way to say "run this once what I wrote is saved", as the {(module, name)}
# its callee is imported by: `transaction.on_commit(func)` or `on_commit(func)`.
ON_COMMIT = {('django.db', 'transaction'), ('django.db.transaction', 'on_commit')}


def hands_over(attr, function):
    """Whether calling an attribute of a function sends the function to a queue.

    Only a decorator gives a function such an attribute, so one without any has none.
    """
    return attr in HANDS_OVER and bool(getattr(function, 'decorator_list', ()))


def run_later(call, imported_as):
    """The arguments of a call that a framework will call in its turn; None for any
    call that is not one of a framework's.

    `imported_as(node)` gives the {(module, name)} a name was imported by, and nothing
    for any other expression.
    """
    func = call.func
    if isinstance(func, ast.Attribute):
        if func.attr != 'on_commit':
            return None
        func = func.value
    source = imported_as(func)
    if source and source <= ON_COMMIT:
        return call.args[:1] + [k.value for k in call.keywords if k.arg == 'func']
    return None
