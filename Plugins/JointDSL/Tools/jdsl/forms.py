"""`syntax`: the line, operator and value forms of vocabularies (Docs/JointDslGrammar.md 2.3).

    syntax <places> [in <Form>] <Name>: <pattern>
      = <result> [-> <target>]
      [group <Object>(...)]
      [precedence <n>]

A line form's result is a call (of an object or a class); the line's name, its trailing name=value arguments and its
block go to that call. An operator form joins the calls of a condition line. A value form gives a value: a number with
a suffix (`2s`) or a tagged string (`color"#FF8800"`), computed when the file compiles (A10, A11).
"""

import os
import re
from decimal import Decimal, InvalidOperation

from .lexer import Line
from .messages import DslError
from .values import Cursor, V, parse_value

PLACES = ("top", "block", "manager", "operator", "value")
RESERVED_FIRST = {"=", "->", "#", "\"", "@", "$", "(", ")", "[", "]", "{", "}"}
VALUE_TYPES_IN_STRINGS = {"number": r"[-+]?\d+(?:\.\d+)?", "name": r"[A-Za-z_][A-Za-z0-9_]*", "hex2": r"[0-9A-Fa-f]{2}", "hex": r"[0-9A-Fa-f]+"}


class Lit:
    def __init__(self, text, loc):
        self.text, self.loc = text, loc


class Cap:
    def __init__(self, name, type_, many, loc):
        self.name, self.type, self.many, self.loc = name, type_, many, loc


class Opt:
    def __init__(self, items):
        self.items = items


def walk_caps(items):
    """The captures of a pattern, those in [ ] too."""
    for item in items:
        if isinstance(item, Cap):
            yield item
        elif isinstance(item, Opt):
            yield from walk_caps(item.items)


class Form:
    def __init__(self, name, places, scope_in, pattern, result, target, group, precedence, loc, file_scope, doc, tag=None):
        self.name, self.places, self.scope_in, self.pattern = name, places, scope_in, pattern
        self.result, self.target, self.group, self.precedence = result, target, group, precedence
        self.loc, self.file_scope, self.doc, self.tag = loc, file_scope, doc, tag
        self.examples = []

    def captures(self):
        return [cap.name for cap in walk_caps(self.pattern)]

    def first_literal(self):
        return self.pattern[0].text if self.pattern and isinstance(self.pattern[0], Lit) else None


# ---------------------------------------------------------------------------------------------------------------------
# Definition
# ---------------------------------------------------------------------------------------------------------------------

def define(compiler, line, cursor, scope):
    tokens = list(line.tokens)
    for child in line.children:   # the result and the options can go on the lines under the header
        if child.children:
            raise DslError(child.children[0].loc, "a syntax definition has one level of lines under it.")
        tokens.extend(child.tokens)
    cursor = Cursor(tokens, line.loc, cursor.index)
    override = cursor.peek().is_name("override")
    if override:
        cursor.next()
    cursor.next()  # syntax
    places = [cursor.expect_name("a place: %s" % ", ".join(PLACES))]
    while cursor.peek() is not None and cursor.peek().is_punct(","):
        cursor.next()
        places.append(cursor.expect_name("a place"))
    for place in places:
        if place.value not in PLACES:
            raise DslError(place.loc, "[%s] is not a place of a form. Places: %s." % (place.value, ", ".join(PLACES)))
    place_names = [place.value for place in places]
    scope_in = None
    if cursor.peek() is not None and cursor.peek().is_name("in"):
        cursor.next()
        scope_in = cursor.expect_name("the form or object whose block this form is in").value
    name_tok = cursor.expect_name("the form's name")
    name = name_tok.value
    cursor.expect_punct(":")

    # The pattern runs up to `=`.
    start = cursor.index
    depth = 0
    while not cursor.at_end():
        tok = cursor.peek()
        if tok.is_punct("=") and depth == 0:
            break
        if tok.is_punct("["):
            depth += 1
        elif tok.is_punct("]"):
            depth -= 1
        cursor.next()
    if cursor.at_end():
        raise DslError(name_tok.loc, "a form has a result: `= <result>`.")
    pattern_tokens = tokens[start:cursor.index]
    cursor.next()  # =
    tag = None
    if "value" in place_names and pattern_tokens and pattern_tokens[0].kind == "STRING" and pattern_tokens[0].tag:
        tag = (pattern_tokens[0].tag, pattern_tokens[0].value)
        pattern_tokens = pattern_tokens[1:]
    pattern = parse_pattern(pattern_tokens, 0, len(pattern_tokens), name_tok.loc)[0]
    if not pattern and tag is None:
        raise DslError(name_tok.loc, "a form's pattern is empty.")

    # The result runs up to `->`, `group` or `precedence` at the top level.
    result_start = cursor.index
    depth = 0
    while not cursor.at_end():
        tok = cursor.peek()
        if depth == 0 and (tok.kind == "ARROW" or tok.is_name("group") or tok.is_name("precedence")) and cursor.index > result_start \
                and not (tok.kind == "ARROW" and "value" in place_names):
            break
        if tok.kind == "PUNCT" and tok.value in "([{":
            depth += 1
        elif tok.kind == "PUNCT" and tok.value in ")]}":
            depth -= 1
        cursor.next()
    result = tokens[result_start:cursor.index]
    if not result:
        raise DslError(name_tok.loc, "a form has a result after `=`.")
    target = group = None
    precedence = 0
    while not cursor.at_end():
        tok = cursor.next()
        if tok.kind == "ARROW":
            target = cursor.expect_name("the capture the result links to")
        elif tok.is_name("group"):
            group_tok = cursor.expect_name("the object that holds the lines of this form")
            if cursor.peek() is not None and cursor.peek().is_punct("("):
                from .values import parse_args
                cursor.next()
                group = (group_tok, parse_args(cursor))
            else:
                group = (group_tok, ([], []))
        elif tok.is_name("precedence"):
            number = cursor.next()
            if number.kind != "NUMBER":
                raise DslError(number.loc, "precedence takes a number.")
            precedence = int(float(number.value))
        else:
            raise DslError(tok.loc, "unexpected %r in the syntax definition." % tok.value)

    description, examples = compiler.doc_comment(line.loc)
    form = Form(name, place_names, scope_in, pattern, result, target, group, precedence, name_tok.loc, scope, description, tag)
    form.examples = examples
    check_definition(compiler, form, scope)
    existing = scope.forms.get(name)
    if existing is not None and not override:
        raise DslError(name_tok.loc, "form %s is already defined (%s:%d). To change it, write `override syntax ...`."
                       % (name, os.path.basename(existing.loc.file), existing.loc.line))
    if override and existing is None:
        raise DslError(name_tok.loc, "`override syntax` changes a form that is defined; there is no form %s." % name)
    if override:
        compiler.replace_everywhere("forms", existing, form)
    scope.forms[name] = form


def parse_pattern(tokens, index, end, loc):
    items = []
    while index < end:
        tok = tokens[index]
        if tok.kind == "STRING" and tok.tag is None:
            items.append(Lit(tok.value, tok.loc))
            index += 1
        elif tok.is_punct("["):
            inner, index = parse_pattern(tokens, index + 1, end, tok.loc)
            if index >= end or not tokens[index].is_punct("]"):
                raise DslError(tok.loc, "this '[' of the pattern is not closed.")
            if not inner:
                raise DslError(tok.loc, "[ ] holds a part of the pattern.")
            items.append(Opt(inner))
            index += 1
        elif tok.is_punct("]"):
            return items, index
        elif tok.kind == "NAME" and not tok.value.startswith("$"):
            name, type_, many = tok.value, None, False
            index += 1
            if index < end and tokens[index].is_punct(":") and not tokens[index].space:
                index += 1
                type_, index = read_type(tokens, index, end)
            if index < end and tokens[index].is_op("+") and not tokens[index].space:
                many = True
                index += 1
            items.append(Cap(name, type_, many, tok.loc))
        else:
            raise DslError(tok.loc, "a pattern is made of \"words\", name:type captures and [optional parts]; not %r." % tok.value)
    return items, index


def read_type(tokens, index, end):
    tok = tokens[index]
    if tok.kind != "NAME":
        raise DslError(tok.loc, "expected a type after ':'.")
    text = tok.value
    index += 1
    if index < end and tokens[index].is_op("<"):
        depth = 0
        while index < end:
            part = tokens[index]
            text += part.value if part.kind != "PUNCT" or part.value != "," else ", "
            if part.kind == "OP":
                depth += part.value.count("<") - part.value.count(">")
            index += 1
            if depth <= 0:
                break
    return text, index


def check_definition(compiler, form, scope):
    first = form.first_literal()
    if first is not None and first in RESERVED_FIRST:
        raise DslError(form.loc, "a form can't start with %r: it belongs to the core." % first)
    if "operator" in form.places and form.places != ["operator"]:
        raise DslError(form.loc, "an operator form has only the place `operator`.")
    if "value" in form.places and form.places != ["value"]:
        raise DslError(form.loc, "a value form has only the place `value`.")
    captures = form.captures()
    if len(set(captures)) != len(captures):
        raise DslError(form.loc, "a capture name repeats in the pattern.")
    if "operator" in form.places:
        literals = [item for item in form.pattern if isinstance(item, Lit)]
        caps = [item for item in form.pattern if isinstance(item, Cap)]
        shape = [isinstance(item, Lit) for item in form.pattern]
        if shape not in ([False, True, False], [True, False]) or len(literals) != 1:
            raise DslError(form.loc, "an operator form is `a \"op\" b` or `\"op\" a`.")
        if any(cap.type is not None for cap in caps):
            raise DslError(form.loc, "the operands of an operator have no type: they are conditions.")
    if "value" in form.places and form.tag is None:
        if not (len(form.pattern) == 2 and isinstance(form.pattern[0], Cap) and form.pattern[0].type == "number"
                and isinstance(form.pattern[1], Lit)):
            raise DslError(form.loc, "a value form is `n:number \"suffix\"` or a tagged string `tag\"...\" ...`.")
    # parent.<name> only in a form with `in`, and only names the parent captures (A9).
    for tok in form.result:
        if tok.kind == "NAME" and tok.value.startswith("parent."):
            if form.scope_in is None:
                raise DslError(tok.loc, "parent.<name> reads the line above, so only a form with `in <Form>` can use it.")
            parent = scope.forms.get(form.scope_in)
            if parent is not None and tok.value[len("parent."):] not in parent.captures():
                raise DslError(tok.loc, "form %s captures no [%s] (it captures: %s)." % (parent.name, tok.value[7:], ", ".join(parent.captures()) or "nothing"))
    if form.target is not None and form.target.value not in captures:
        raise DslError(form.target.loc, "`-> %s` links to a capture of the pattern; there is no [%s]." % (form.target.value, form.target.value))
    # Two forms of one place and scope that start with the same word may read the same line: warn now.
    for other in scope.forms.values():
        if other.name != form.name and other.scope_in == form.scope_in and set(other.places) & set(form.places) \
                and "value" not in form.places and other.first_literal() == first and first is not None \
                and other.file_scope is scope:
            compiler.messages.warning(form.loc, "forms %s and %s both start with %r here; a line that fits both is an error." % (other.name, form.name, first))


# ---------------------------------------------------------------------------------------------------------------------
# Matching lines
# ---------------------------------------------------------------------------------------------------------------------

def tok_text(tok):
    if tok.kind == "STRING":
        return None
    return tok.value


def match_items(compiler, items, tokens, index, caps):
    """Every way items match tokens from index: (next index, captures)."""
    if not items:
        yield index, caps
        return
    item, rest = items[0], items[1:]
    if isinstance(item, Lit):
        if index < len(tokens) and tok_text(tokens[index]) == item.text:
            yield from match_items(compiler, rest, tokens, index + 1, caps)
        return
    if isinstance(item, Opt):
        for end, inner in match_items(compiler, item.items, tokens, index, caps):
            yield from match_items(compiler, rest, tokens, end, inner)
        yield from match_items(compiler, rest, tokens, index, caps)
        return
    values = []
    position = index
    while True:
        value, position = read_capture(compiler, item, tokens, position)
        if value is None:
            break
        values.append(value)
        if item.many and position < len(tokens) and tokens[position].is_punct(","):
            # Try the longer list first; a shorter one is tried by the loop below.
            position += 1
            continue
        break
    if not values:
        return
    if item.many:
        inner = dict(caps)
        inner[item.name] = V("array", values, values[0].loc)
        yield from match_items(compiler, rest, tokens, position, inner)
    else:
        inner = dict(caps)
        inner[item.name] = values[0]
        yield from match_items(compiler, rest, tokens, position, inner)


def read_capture(compiler, cap, tokens, index):
    if index >= len(tokens):
        return None, index
    tok = tokens[index]
    if tok.kind in ("ARROW", "OP") or (tok.kind == "PUNCT" and tok.value not in "@[{("):
        return None, index
    if tok.kind == "NAME" and tok.value in ("=",):
        return None, index
    # name=value is a trailing argument, not a capture.
    if index + 1 < len(tokens) and tokens[index + 1].is_punct("=") and tok.kind in ("NAME", "STRING"):
        return None, index
    cursor = Cursor(tokens, None, index)
    try:
        value = parse_value(cursor)
    except DslError:
        return None, index
    if not type_fits(cap.type, value):
        return None, index
    return value, cursor.index


def type_fits(type_, value):
    if type_ is None or type_ == "any":
        return True
    base = type_.split("<", 1)[0]
    kind = value.kind
    if kind == "var":
        return True   # checked when the call binds it
    if base == "text":
        return kind == "str"
    if base == "number":
        return kind == "num"
    if base == "bool":
        return kind == "bool"
    if base == "asset":
        return kind in ("path", "word", "join")
    if base in ("list", "map"):
        return kind in ("array", "map", "each")
    if base == "actor":
        return kind in ("path", "word", "join")
    return kind in ("word", "ref")   # node, name, tag, participant and the types objects make


def split_line(compiler, line):
    """(name token or None, the tokens the pattern reads)."""
    name_tok, head = compiler.statement_head(line.tokens)
    return name_tok, line.tokens[head:]


def line_matches(compiler, line, scope, place, parent):
    """[(form, captures, trailing named args)] of the forms that read the whole line, in the tier that wins."""
    _, tokens = split_line(compiler, line)
    if not tokens:
        return []
    scoped, unscoped = [], []
    for form in scope.forms.values():
        if place not in form.places or form.places[0] in ("operator", "value"):
            continue
        if form.scope_in is not None:
            parent_name = parent[0] if parent else None
            group_name = form.group[0].value if form.group else None
            if parent_name != form.scope_in and parent_name != group_name:
                continue
        found = None
        for end, caps in match_items(compiler, form.pattern, tokens, 0, {}):
            trailing = read_trailing(tokens, end)
            if trailing is not None:
                found = (form, caps, trailing)
                break
        if found:
            (scoped if form.scope_in is not None else unscoped).append(found)
    return scoped or unscoped


def read_trailing(tokens, index):
    """The name=value arguments at the end of a line, or None when something else is left."""
    from .values import parse_assignments
    cursor = Cursor(tokens, None, index)
    try:
        assignments = parse_assignments(cursor)
    except DslError:
        return None
    return assignments if cursor.at_end() else None


def place_of(ctx):
    return ctx.kind


def line_form(compiler, line, scope, parent=None):
    """The form that reads a line (for has/last), or None."""
    for place in ("block", "top", "manager"):
        matches = line_matches(compiler, line, scope, place, parent)
        if len(matches) == 1:
            return matches[0][0].name
    if operator_tokens(line.tokens, scope):
        return "operator"
    return None


def run(compiler, line, ctx, env, scope):
    """Run line by a form. None when no form reads it."""
    parent = compiler.parents[-1] if compiler.parents else None
    matches = line_matches(compiler, line, scope, place_of(ctx), parent)
    if len(matches) > 1:
        raise DslError(line.loc, "this line fits the forms %s. Write it as a call, or change one of the forms."
                       % " and ".join(match[0].name for match in matches), code="ambiguous-form")
    if matches:
        form, caps, trailing = matches[0]
        compiler.use("form", form.name, line.loc, form.loc)
        if form.group is not None and not (parent and parent[0] == form.group[0].value):
            return run_group(compiler, line, form, ctx, env, scope)
        return run_form(compiler, line, form, caps, trailing, ctx, env, scope, parent)
    if ctx.kind == "block" or ctx.kind == "top":
        tokens = split_line(compiler, line)[1]
        if operator_tokens(tokens, scope):
            return run_condition(compiler, line, ctx, env, scope)
    return None


def run_group(compiler, line, form, ctx, env, scope):
    """The lines of form that follow each other go under one call of the group object."""
    lines = [line]
    following = compiler.following
    while following:
        nxt = following[0]
        matches = line_matches(compiler, nxt, scope, place_of(ctx), compiler.parents[-1] if compiler.parents else None)
        if len(matches) != 1 or matches[0][0] is not form:
            break
        lines.append(following.pop(0))
        compiler.consumed += 1
    group_tok, (positional, named) = form.group
    obj = scope.objects.get(group_tok.value) or form.file_scope.objects.get(group_tok.value)
    if obj is None:
        raise DslError(form.loc, "form %s groups its lines in %s, which no imported vocabulary defines." % (form.name, group_tok.value))
    args = compiler.bind_args(obj, positional, named, line.loc, {}, form.file_scope)
    # The group was not written, so the ids of its lines don't name it: `ask.select`, not `ask.vote.select`.
    return compiler.expand(obj, None, args, lines, env, scope, ctx, line.loc, scope_name=obj.name, slot_base=ctx.base)


def result_call(compiler, form, caps, parent, loc):
    """(name token, positional, named) of the form's result with the captures put in."""
    tokens = form.result
    if not (len(tokens) >= 3 and tokens[0].kind == "NAME" and tokens[1].is_punct("(") and tokens[-1].is_punct(")")):
        raise DslError(form.loc, "the result of a line form is a call: Name(...).")
    cursor = Cursor(tokens, form.loc, 2)
    positional, named = [], []
    while True:
        tok = cursor.peek()
        if tok is None:
            raise DslError(form.loc, "the result's '(' is not closed.")
        if tok.is_punct(")"):
            cursor.next()
            break
        if tok.is_punct(","):
            cursor.next()
            continue
        if tok.kind in ("NAME", "STRING") and cursor.peek(1) is not None and cursor.peek(1).is_punct("="):
            cursor.next()
            cursor.next()
            named.append((tok.value, fill(compiler, form, parse_result_value(cursor), caps, parent), tok.loc))
            continue
        positional.append(fill(compiler, form, parse_result_value(cursor), caps, parent))
    return tokens[0], positional, named


def parse_result_value(cursor):
    value = parse_value(cursor)
    if cursor.peek() is not None and cursor.peek().kind == "ARROW":
        cursor.next()
        return V("route", (value, parse_value(cursor)), value.loc)
    return value


def fill(compiler, form, value, caps, parent):
    kind = value.kind
    if kind == "word":
        if value.value in form.captures():
            return caps.get(value.value, V("none", None, value.loc))
        if value.value.startswith("parent."):
            name = value.value[len("parent."):]
            if not parent or name not in parent[1]:
                raise DslError(value.loc, "the line above captures no [%s]." % name)
            return parent[1][name]
        return value
    if kind == "route":
        source = fill(compiler, form, value.value[0], caps, parent)
        target = fill(compiler, form, value.value[1], caps, parent)
        return V("route", (flat_list(source), flat_list(target)), value.loc)
    if kind == "array":
        return V("array", [fill(compiler, form, item, caps, parent) for item in value.value], value.loc)
    return value


def flat_list(value):
    """A list of names from a capture: one name, a list, or a list with lists in it (`$who -> $crowd:`)."""
    if value.kind == "none":
        return V("array", [], value.loc)
    if value.kind != "array":
        return V("array", [value], value.loc)
    items = []
    for item in value.value:
        items.extend(flat_list(item).value)
    return V("array", items, value.loc)


def run_form(compiler, line, form, caps, trailing, ctx, env, scope, parent):
    name_tok, _ = split_line(compiler, line)
    # The captures that name nodes (a target, the speakers): references for editors.
    types = {cap.name: (cap.type or "").split("<", 1)[0] for cap in walk_caps(form.pattern)}
    for name, value in caps.items():
        if types.get(name) in ("node", "participant") or types.get(name) in compiler.made_names:
            for item in (value.value if value.kind == "array" else [value]):
                if item.kind == "word":
                    compiler.use("node", item.value, item.loc)
    # The captures are the caller's values: bind them where the line is written.
    bound = {name: compiler.bind(value, env, scope) for name, value in caps.items()}
    call_tok, positional, named = result_call(compiler, form, bound, parent, line.loc)
    named = named + [(n, compiler.bind(v, env, scope), l) for n, v, l in trailing]
    target = bound.get(form.target.value) if form.target is not None else None
    links_before = len(ctx.graph.links)
    made_id = compiler.call_named(call_tok, name_tok, positional, named, line.children, ctx, env, scope, line,
                                  form.file_scope, scope_name=form.name, captures=bound)
    if target is not None and target.kind != "none":
        to = compiler.text_of(target, line.loc)
        ctx.graph.links.append((made_id, None, to, None, line.loc))
    return []


# ---------------------------------------------------------------------------------------------------------------------
# Condition lines: calls joined by operator forms
# ---------------------------------------------------------------------------------------------------------------------

def operators(scope):
    binary, prefix = {}, {}
    for form in scope.forms.values():
        if form.places == ["operator"]:
            if isinstance(form.pattern[0], Lit):
                prefix[form.pattern[0].text] = form
            else:
                binary[form.pattern[1].text] = form
    return binary, prefix


def operator_tokens(tokens, scope):
    binary, prefix = operators(scope)
    if not binary and not prefix:
        return False
    depth = 0
    for tok in tokens:
        if tok.kind == "PUNCT" and tok.value in "([{":
            depth += 1
        elif tok.kind == "PUNCT" and tok.value in ")]}":
            depth -= 1
        elif depth == 0 and tok.kind == "OP" and (tok.value in binary or tok.value in prefix):
            return True
    return False


class Expr:
    """A condition: a call (tokens) or an operator form with its operands."""

    def __init__(self, form=None, operands=None, tokens=None, loc=None):
        self.form, self.operands, self.tokens, self.loc = form, operands or [], tokens, loc


def parse_condition(tokens, scope, loc):
    binary, prefix = operators(scope)
    position = [0]

    def peek():
        return tokens[position[0]] if position[0] < len(tokens) else None

    def operand():
        tok = peek()
        if tok is None:
            raise DslError(loc, "the condition ends too early.")
        if tok.kind == "OP" and tok.value in prefix:
            form = prefix[tok.value]
            position[0] += 1
            inner = expression(form.precedence)
            return Expr(form, [inner], loc=tok.loc)
        if tok.is_punct("("):
            position[0] += 1
            inner = expression(0)
            closing = peek()
            if closing is None or not closing.is_punct(")"):
                raise DslError(tok.loc, "this '(' is not closed.")
            position[0] += 1
            return inner
        if tok.kind == "NAME" and position[0] + 1 < len(tokens) and tokens[position[0] + 1].is_punct("("):
            start = position[0]
            depth = 0
            while position[0] < len(tokens):
                part = tokens[position[0]]
                position[0] += 1
                if part.is_punct("("):
                    depth += 1
                elif part.is_punct(")"):
                    depth -= 1
                    if depth == 0:
                        break
            return Expr(tokens=tokens[start:position[0]], loc=tok.loc)
        raise DslError(tok.loc, "a condition is made of calls, ex) IsDay() && !IsLate(); not %r." % tok.value)

    def expression(min_precedence):
        left = operand()
        while True:
            tok = peek()
            if tok is None or tok.kind != "OP" or tok.value not in binary:
                return left
            form = binary[tok.value]
            if form.precedence < min_precedence:
                return left
            position[0] += 1
            right = expression(form.precedence + 1)
            if left.form is form:
                left.operands.append(right)   # a && b && c: one And with three conditions
            else:
                left = Expr(form, [left, right], loc=tok.loc)

    result = expression(0)
    if position[0] != len(tokens):
        raise DslError(tokens[position[0]].loc, "unexpected %r in the condition." % tokens[position[0]].value)
    return result


def run_condition(compiler, line, ctx, env, scope):
    name_tok, tokens = split_line(compiler, line)
    expr = parse_condition(tokens, scope, line.loc)
    if expr.form is None:
        raise DslError(line.loc, "internal: a condition line without an operator.")
    run_expr(compiler, expr, name_tok, line.children, line, ctx, env, scope)
    return []


def expr_lines(expr, line):
    """A condition as lines a block can hold: a call is its own line; an operator is a synthetic line."""
    if expr.form is None:
        synthetic = Line(line.indent, expr.tokens, expr.loc)
        synthetic.first = synthetic.last = line.first
        return synthetic
    synthetic = Line(line.indent, [], expr.loc)
    synthetic.expr = expr
    synthetic.first = synthetic.last = line.first
    return synthetic


def run_expr(compiler, expr, name_tok, block, line, ctx, env, scope):
    """The operator's result call gets the operands (then the block under the line) as its block."""
    form = expr.form
    children = [expr_lines(operand, line) for operand in expr.operands] + list(block)
    call_tok, positional, named = result_call(compiler, form, {}, None, expr.loc)
    caps = set(form.captures())
    positional = [value for value in positional if not (value.kind == "none" or (value.kind == "word" and value.value in caps))]
    compiler.call_named(call_tok, name_tok, positional, named, children, ctx, env, scope, line, form.file_scope, scope_name=form.name)


# ---------------------------------------------------------------------------------------------------------------------
# Value forms: suffixes and tagged strings, computed when the file compiles (A10, A11)
# ---------------------------------------------------------------------------------------------------------------------

def value_forms(scope):
    return [form for form in scope.forms.values() if form.places == ["value"]]


def suffix_value(compiler, value, scope):
    for form in value_forms(scope):
        if form.tag is None and form.pattern[1].text == value.extra:
            return compute(compiler, form, {form.pattern[0].name: Decimal(value.value)}, value.loc)
    raise DslError(value.loc, "no imported vocabulary defines the suffix [%s] (`syntax value`)." % value.extra, code="unknown-suffix")


def tagged_value(compiler, value, scope):
    for form in value_forms(scope):
        if form.tag is not None and form.tag[0] == value.extra:
            regex, names = string_pattern(form)
            match = re.fullmatch(regex, value.value)
            if match is None:
                raise DslError(value.loc, "%s\"%s\" doesn't fit form %s." % (value.extra, value.value, form.name))
            caps = {}
            for name, type_ in names:
                text = match.group(name)
                if text is None:
                    continue
                if type_ == "number":
                    caps[name] = Decimal(text)
                elif type_ == "hex2" or type_ == "hex":
                    caps[name] = Decimal(int(text, 16))
                else:
                    caps[name] = text
            return compute(compiler, form, caps, value.loc)
    raise DslError(value.loc, "no imported vocabulary defines tagged strings %s\"...\" (`syntax value`)." % value.extra, code="unknown-tag")


def string_pattern(form):
    names = []

    def build(items):
        parts = []
        for item in items:
            if isinstance(item, Lit):
                parts.append(r"\s*" + re.escape(item.text))
            elif isinstance(item, Opt):
                parts.append("(?:%s)?" % build(item.items))
            else:
                type_ = item.type or "name"
                if type_ not in VALUE_TYPES_IN_STRINGS:
                    raise DslError(item.loc, "in a tagged string a capture is a number, name, hex2 or hex.")
                names.append((item.name, type_))
                parts.append(r"\s*(?P<%s>%s)" % (item.name, VALUE_TYPES_IN_STRINGS[type_]))
        return "".join(parts)

    regex = re.escape(form.tag[1]) + build(form.pattern) + r"\s*"
    return regex, names


def compute(compiler, form, caps, loc):
    """The result of a value form: arithmetic on numbers (A10), or a value function of the core with the results."""
    tokens = form.result
    position = [0]

    def peek():
        return tokens[position[0]] if position[0] < len(tokens) else None

    def atom():
        tok = peek()
        if tok is None:
            raise DslError(form.loc, "the result ends too early.")
        position[0] += 1
        if tok.kind == "NUMBER":
            return Decimal(tok.value)
        if tok.is_punct("("):
            value = sum_()
            closing = peek()
            if closing is None or not closing.is_punct(")"):
                raise DslError(tok.loc, "this '(' is not closed.")
            position[0] += 1
            return value
        if tok.is_op("-"):
            return -atom()
        if tok.kind == "NAME":
            if peek() is not None and peek().is_punct("(") and not peek().space:
                position[0] += 1
                args = []
                while True:
                    nxt = peek()
                    if nxt is None:
                        raise DslError(tok.loc, "this '(' is not closed.")
                    if nxt.is_punct(")"):
                        position[0] += 1
                        break
                    if nxt.is_punct(","):
                        position[0] += 1
                        continue
                    args.append(sum_())
                return compiler.value_function(tok.value, args, loc)
            if tok.value in caps:
                return caps[tok.value]
            if tok.value in form.captures():
                return None   # an optional part that was not written
            raise DslError(tok.loc, "[%s] is not a capture of form %s." % (tok.value, form.name))
        raise DslError(tok.loc, "a value form computes with numbers, + - * / and ( ); not %r." % tok.value)

    def product():
        value = atom()
        while peek() is not None and peek().kind == "OP" and peek().value in ("*", "/"):
            op = tokens[position[0]].value
            position[0] += 1
            right = atom()
            value = arith(op, value, right)
        return value

    def sum_():
        value = product()
        while peek() is not None and peek().kind == "OP" and peek().value in ("+", "-"):
            op = tokens[position[0]].value
            position[0] += 1
            right = product()
            value = arith(op, value, right)
        return value

    def arith(op, left, right):
        if not isinstance(left, Decimal) or not isinstance(right, Decimal):
            raise DslError(loc, "only numbers are computed in a value form.")
        try:
            if op == "*":
                return left * right
            if op == "/":
                return left / right
            if op == "+":
                return left + right
            return left - right
        except (InvalidOperation, ZeroDivisionError):
            raise DslError(loc, "this value can't be computed (division by zero?).")

    result = sum_()
    if position[0] != len(tokens):
        raise DslError(tokens[position[0]].loc, "unexpected %r in the result of form %s." % (tokens[position[0]].value, form.name))
    return to_value(result, loc)


def to_value(result, loc):
    if isinstance(result, V):
        return result
    if isinstance(result, Decimal):
        return V("num", number_text(result), loc)
    if isinstance(result, str):
        return V("word", result, loc)
    if result is None:
        return V("none", None, loc)
    raise DslError(loc, "this result is not a value.")


def number_text(number):
    if number == number.to_integral_value():
        return str(int(number))
    text = format(number.normalize(), "f")
    return text
