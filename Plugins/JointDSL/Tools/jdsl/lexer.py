"""Tokens and lines of a .jdsl file (Docs/JointDslGrammar.md 2.3.5: the lexer and the block rules are fixed).

The lexer doesn't know any vocabulary: every file splits into the same tokens and lines, so editors can color, fold and
place messages without the definitions.
"""

import json
import re

from .messages import DslError, Loc

# A name: ids, classes, words, tags, $variables. Dots and dashes are part of it (`Game.Door`, `$id.seq`, `greet.df_text-2`).
NAME_START = re.compile(r"[A-Za-z_$]")
NAME_CHAR = re.compile(r"[A-Za-z0-9_.$-]")
NUMBER = re.compile(r"\d+(\.\d+)?([eE][+-]?\d+)?")
SUFFIX = re.compile(r"[A-Za-z_]+|%")
KEY = re.compile(r"[A-Za-z0-9_.:-]+")
PUNCTS = set("=:()[]{},@")
OPERATOR_CHARS = set("+-*/<>=!&|~^%?")
# After these, `-2` is a negative number; after a value it is an operator.
BEFORE_NEGATIVE = {"(", "[", "{", ",", "=", ":", "@"}


class Tok:
    """kind: NAME, NUMBER (.suffix: `2s`), STRING (.tag: `color"#FF8800"`), KEY (`#KEY` after a string), PATH, ARROW, OP, PUNCT."""
    __slots__ = ("kind", "value", "loc", "space", "suffix", "tag")

    def __init__(self, kind, value, loc, space, suffix=None, tag=None):
        self.kind, self.value, self.loc, self.space = kind, value, loc, space
        self.suffix, self.tag = suffix, tag

    def __repr__(self):
        return "%s(%r)" % (self.kind, self.value)

    def is_punct(self, char):
        return self.kind == "PUNCT" and self.value == char

    def is_op(self, text):
        return self.kind == "OP" and self.value == text

    def is_name(self, name=None):
        return self.kind == "NAME" and (name is None or self.value == name)

    def text(self):
        """The token as it is written, for literal words of patterns."""
        return self.value


class Line:
    """A logical line and the lines indented under it."""

    def __init__(self, indent, tokens, loc):
        self.indent, self.tokens, self.loc = indent, tokens, loc
        self.children = []
        self.first = self.last = loc.line - 1 if loc else -1  # physical line indexes (0-based) of the logical line

    def subtree_last(self):
        line = self
        while line.children:
            line = line.children[-1]
        return line.last

    def __repr__(self):
        return "Line(%d, %r)" % (self.loc.line if self.loc else 0, self.tokens)


def lex(text, file, messages):
    """The logical lines of text, nested by indentation. Brackets and triple quoted strings go on over several physical lines.
    Errors go to messages; a bad line is skipped so the others are still read."""
    physical = text.replace("\r\n", "\n").split("\n")
    lines = []
    indent_char = None  # " " or "\t": the first indented line decides it for the file (A8)
    index = 0
    while index < len(physical):
        raw = physical[index]
        stripped = raw.lstrip(" \t")
        if not stripped or stripped.startswith("#"):
            index += 1
            continue
        prefix = raw[:len(raw) - len(stripped)]
        if prefix:
            chars = set(prefix)
            if len(chars) > 1:
                messages.error(Loc(file, index + 1, 1), "this line indents with both tabs and spaces. Use one of them in a file.")
            elif indent_char is None:
                indent_char = prefix[0]
            elif prefix[0] != indent_char:
                messages.error(Loc(file, index + 1, 1), "this line indents with %s, the lines above with %s. Use one of them in a file."
                               % ("tabs" if prefix[0] == "\t" else "spaces", "tabs" if indent_char == "\t" else "spaces"))
        tokens = []
        try:
            last = lex_line(physical, index, len(prefix), tokens, file)
        except DslError as error:
            messages.error(error.loc, error.message)
            index = (getattr(error, "line_no", None) or index) + 1
            continue
        if tokens:
            line = Line(len(prefix), tokens, Loc(file, index + 1, len(prefix) + 1))
            line.last = last
            lines.append(line)
        index = last + 1
    return nest(lines, messages)


def nest(lines, messages):
    root = Line(-1, [], None)
    stack = [root]
    for line in lines:
        while stack[-1].indent >= line.indent:
            stack.pop()
        parent = stack[-1]
        if parent.children and parent.children[0].indent != line.indent:
            messages.error(line.loc, "this line is indented differently from the lines it follows.")
        parent.children.append(line)
        stack.append(line)
    return root.children


def lex_line(physical, line_no, col, tokens, file):
    """Tokens of the logical line that starts at physical[line_no]. Returns the index of its last physical line."""
    source = physical[line_no]
    depth = 0
    start = Loc(file, line_no + 1, col + 1)

    def add(kind, value, loc, space, end, **extra):
        tok = Tok(kind, value, loc, space, **extra)
        loc.end = (line_no + 1, end + 1)
        tokens.append(tok)
        return tok

    try:
        while True:
            space = True
            while col < len(source):
                char = source[col]
                loc = Loc(file, line_no + 1, col + 1)
                if char in " \t":
                    space = True
                    col += 1
                    continue

                if char == "#":
                    if tokens and not space and tokens[-1].kind == "STRING":
                        match = KEY.match(source, col + 1)
                        if not match:
                            raise DslError(loc, "expected a text key after '#'.")
                        add("KEY", match.group(0), loc, False, match.end())
                        col = match.end()
                        space = False
                        continue
                    break  # a comment

                if char == '"':
                    tag = None
                    if tokens and not space and tokens[-1].kind == "NAME":
                        tag = tokens.pop()  # `color"#FF8800"`: a tagged string
                        loc = tag.loc
                    if source.startswith('"""', col):
                        end = source.find('"""', col + 3)
                        if end >= 0:
                            value = source[col + 3:end]
                            col = end + 3
                        else:
                            parts = [source[col + 3:]]
                            while True:
                                line_no += 1
                                if line_no >= len(physical):
                                    raise DslError(loc, "this \"\"\" string is not closed.")
                                source = physical[line_no]
                                end = source.find('"""')
                                if end >= 0:
                                    parts.append(source[:end])
                                    col = end + 3
                                    break
                                parts.append(source)
                            value = "\n".join(parts)
                    else:
                        end = col + 1
                        while end < len(source) and source[end] != '"':
                            end += 2 if source[end] == "\\" else 1
                        if end >= len(source):
                            raise DslError(loc, "this string is not closed.")
                        try:
                            value = json.loads(source[col:end + 1])
                        except ValueError as error:
                            raise DslError(loc, "invalid string: %s" % error)
                        col = end + 1
                    add("STRING", value, loc, tag.space if tag else space, col, tag=tag.value if tag else None)
                    space = False
                    continue

                if source.startswith("->", col):
                    add("ARROW", "->", loc, space, col + 2)
                    col += 2
                    space = False
                    continue

                previous = tokens[-1] if tokens else None
                negative = (char == "-" and col + 1 < len(source) and source[col + 1].isdigit()
                            and (previous is None or previous.kind in ("ARROW", "OP")
                                 or (previous.kind == "PUNCT" and previous.value in BEFORE_NEGATIVE)))
                if char.isdigit() or negative:
                    match = NUMBER.match(source, col + 1 if negative else col)
                    end = match.end()
                    suffix = SUFFIX.match(source, end)
                    suffix_text = None
                    if suffix:
                        suffix_text = suffix.group(0)
                        end = suffix.end()
                    add("NUMBER", source[col:match.end()], loc, space, end, suffix=suffix_text)
                    col = end
                    space = False
                    continue

                if char == "/" and col + 1 < len(source) and (NAME_CHAR.match(source[col + 1]) or source[col + 1] == "/"):
                    end = col
                    while end < len(source) and source[end] not in " \t,)]}#":
                        end += 1
                    add("PATH", source[col:end], loc, space, end)
                    col = end
                    space = False
                    continue

                if NAME_START.match(char):
                    end = col + 1
                    while end < len(source) and NAME_CHAR.match(source[end]) and not source.startswith("->", end):
                        end += 1
                    add("NAME", source[col:end], loc, space, end)
                    col = end
                    space = False
                    continue

                if char == "=":
                    if source.startswith("==", col):
                        add("OP", "==", loc, space, col + 2)
                        col += 2
                    else:
                        add("PUNCT", "=", loc, space, col + 1)
                        col += 1
                    space = False
                    continue

                if char in OPERATOR_CHARS:
                    # A run of operator characters is one token, so vocabularies can define operators (`&&`, `!`, `+`).
                    end = col
                    while end < len(source) and source[end] in OPERATOR_CHARS and not source.startswith("->", end):
                        if source[end] == "=" and not (end == col + 1 and source[col] in "!<>"):
                            break
                        if source[end] == "-" and end > col and end + 1 < len(source) and source[end + 1].isdigit():
                            break
                        end += 1
                    add("OP", source[col:end], loc, space, end)
                    col = end
                    space = False
                    continue

                if char in PUNCTS:
                    if char in "([{":
                        depth += 1
                    elif char in ")]}":
                        depth -= 1
                    add("PUNCT", char, loc, space, col + 1)
                    col += 1
                    space = False
                    continue

                raise DslError(loc, "unexpected character %r." % char)

            if depth > 0 and line_no + 1 < len(physical):
                line_no += 1
                source = physical[line_no]
                col = 0
                continue
            break
        if depth > 0:
            raise DslError(start, "a bracket of this line is not closed.")
    except DslError as error:
        error.line_no = line_no
        raise
    return line_no
