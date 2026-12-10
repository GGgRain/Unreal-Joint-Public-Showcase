"""Values as they are written (Docs/JointDslGrammar.md 1.7), before they are bound and resolved against the catalog."""

from .messages import DslError


class V:
    """kind and value:
    str (text; extra {"key", "ns"} for `"text"#NS:KEY`), tagged (text; extra: the tag), num (digits; extra: suffix),
    path, word, var (name), join (var name, the path after it), ref (the V after `@`), array (items), map ([(key, value)]),
    object (name; extra: assignments), call (name; extra: (positional, named)), each ((index, variable, source, body)),
    bool, none, null, op ((operator, left, right)) and neg (value) in computed values, route ((from, to)).
    """
    __slots__ = ("kind", "value", "loc", "extra")

    def __init__(self, kind, value, loc, extra=None):
        self.kind, self.value, self.loc, self.extra = kind, value, loc, extra

    def __repr__(self):
        return "V(%s, %r%s)" % (self.kind, self.value, ", %r" % (self.extra,) if self.extra is not None else "")


class Cursor:
    def __init__(self, tokens, loc, start=0, end=None):
        self.tokens, self.loc = tokens, loc
        self.index = start
        self.end = len(tokens) if end is None else end

    def peek(self, offset=0):
        index = self.index + offset
        return self.tokens[index] if index < self.end else None

    def next(self):
        if self.index >= self.end:
            raise DslError(self.end_loc(), "this line ends too early.")
        tok = self.tokens[self.index]
        self.index += 1
        return tok

    def end_loc(self):
        return self.tokens[self.end - 1].loc if self.end else self.loc

    def at_end(self):
        return self.index >= self.end

    def expect_punct(self, char):
        tok = self.next()
        if not tok.is_punct(char):
            raise DslError(tok.loc, "expected '%s', got %r." % (char, tok.value))
        return tok

    def expect_name(self, what="a name"):
        tok = self.next()
        if tok.kind != "NAME":
            raise DslError(tok.loc, "expected %s, got %r." % (what, tok.value))
        return tok

    def rest(self):
        return self.tokens[self.index:self.end]


def parse_value(cursor):
    tok = cursor.next()
    loc = tok.loc

    if tok.kind == "STRING":
        if tok.tag is not None:
            return V("tagged", tok.value, loc, tok.tag)
        value = V("str", tok.value, loc)
        nxt = cursor.peek()
        if nxt is not None and nxt.kind == "KEY":
            cursor.next()
            namespace, _, key = nxt.value.rpartition(":")
            value.extra = {"key": key, "ns": namespace or None}
        return value
    if tok.kind == "NUMBER":
        return V("num", tok.value, loc, tok.suffix)
    if tok.kind == "PATH":
        return V("path", tok.value, loc)
    if tok.is_punct("@"):
        target = cursor.next()
        if target.kind != "NAME" or target.space:
            raise DslError(loc, "expected a node id right after '@'.")
        return V("ref", V("var", target.value[1:], target.loc) if target.value.startswith("$") else V("word", target.value, target.loc), loc)
    if tok.is_punct("["):
        return parse_array(cursor, loc)
    if tok.is_punct("{"):
        return parse_map(cursor, loc)
    if tok.is_punct("("):
        inner = parse_value(cursor)
        cursor.expect_punct(")")
        return inner
    if tok.kind == "NAME":
        if tok.value in ("true", "false"):
            return V("bool", tok.value == "true", loc)
        if tok.value == "null":
            return V("null", None, loc)
        if tok.value == "none":
            return V("none", None, loc)
        nxt = cursor.peek()
        if nxt is not None and not nxt.space:
            if nxt.is_punct("{"):
                cursor.next()
                return V("object", tok.value, loc, parse_assignments(cursor, "}"))
            if nxt.is_punct("("):
                cursor.next()
                return V("call", tok.value, loc, parse_args(cursor))
            if nxt.kind == "PATH" and tok.value.startswith("$"):
                cursor.next()
                return V("join", tok.value[1:], loc, nxt.value)
        if tok.value.startswith("$"):
            return V("var", tok.value[1:], loc)
        return V("word", tok.value, loc)
    raise DslError(loc, "expected a value, got %r." % tok.value)


def parse_array(cursor, loc):
    nxt = cursor.peek()
    if nxt is not None and nxt.is_name("for"):
        cursor.next()
        variable = cursor.expect_name("a loop variable").value
        index_name = None
        if cursor.peek() is not None and cursor.peek().is_punct(","):
            cursor.next()
            index_name, variable = variable, cursor.expect_name("a loop variable").value
        if not cursor.next().is_name("in"):
            raise DslError(loc, "expected 'in'.")
        source = parse_value(cursor)
        cursor.expect_punct(":")
        body = parse_value(cursor)
        cursor.expect_punct("]")
        return V("each", (index_name, variable, source, body), loc)
    items = []
    while True:
        nxt = cursor.peek()
        if nxt is None:
            raise DslError(loc, "this '[' is not closed.")
        if nxt.is_punct("]"):
            cursor.next()
            return V("array", items, loc)
        items.append(parse_value(cursor))
        if cursor.peek() is not None and cursor.peek().is_punct(","):
            cursor.next()


def parse_map(cursor, loc):
    """`{key: value, ...}`: a map, or JSON written as it is (`{"Translation": {"X": 0}}`)."""
    entries = []
    while True:
        nxt = cursor.peek()
        if nxt is None:
            raise DslError(loc, "this '{' is not closed.")
        if nxt.is_punct("}"):
            cursor.next()
            return V("map", entries, loc)
        key = parse_value(cursor)
        cursor.expect_punct(":")
        entries.append((key, parse_value(cursor)))
        if cursor.peek() is not None and cursor.peek().is_punct(","):
            cursor.next()


def parse_assignments(cursor, closing=None):
    """Name=value pairs up to the closing bracket (or the end of the line). Commas are optional. A name with spaces is quoted."""
    assignments = []
    while not cursor.at_end():
        tok = cursor.peek()
        if closing and tok.is_punct(closing):
            cursor.next()
            return assignments
        if tok.is_punct(","):
            cursor.next()
            continue
        if tok.kind not in ("NAME", "STRING") or cursor.peek(1) is None or not cursor.peek(1).is_punct("="):
            if closing:
                raise DslError(tok.loc, "expected Name=value, got %r." % tok.value)
            return assignments
        cursor.next()
        cursor.next()
        assignments.append((tok.value, parse_value(cursor), tok.loc))
    if closing:
        raise DslError(cursor.end_loc(), "expected '%s'." % closing)
    return assignments


def parse_args(cursor):
    """The arguments of a call, after its '(': (positional [V], named [(name, V, loc)]). Named ones come last."""
    positional, named = [], []
    while True:
        tok = cursor.peek()
        if tok is None:
            raise DslError(cursor.end_loc(), "this '(' is not closed.")
        if tok.is_punct(")"):
            cursor.next()
            return positional, named
        if tok.is_punct(","):
            cursor.next()
            continue
        after = cursor.peek(1)
        if tok.kind in ("NAME", "STRING") and tok.tag is None and after is not None and after.is_punct("="):
            cursor.next()
            cursor.next()
            named.append((tok.value, parse_value(cursor), tok.loc))
            continue
        if named:
            raise DslError(tok.loc, "positional arguments come before the named ones.")
        positional.append(parse_value(cursor))


def parse_trailing(cursor):
    """Named arguments at the end of a line (`hello = robot: "Hi" wait=false`)."""
    return parse_assignments(cursor)
