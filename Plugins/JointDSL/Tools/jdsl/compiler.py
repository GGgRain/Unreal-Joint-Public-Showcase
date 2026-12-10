"""The compiler: .jdsl lines -> the Joint model (layer 1) -> a joint-text document (Docs/JointDslGrammar.md).

Layer 1 statements make nodes, fragments, links and sub graphs. `object` calls and `syntax` forms (layer 2) expand to
layer 1 statements; nothing in here knows dialogue.
"""

import difflib
import os
import re

import joint_text as jt

from .lexer import Line, lex
from .messages import DslError, Loc
from .values import Cursor, V, parse_args, parse_assignments, parse_value
from .textkeys import KeylessText

MANAGER_ID = "manager"
DSL_FOLDER = "_dsl"
FOUNDATION = "JN_Foundation"
EDITOR_CALLS = ("connector", "reroute")
# Words a statement starts with. They can't be ids.
KEYWORDS = {"joint", "import", "const", "override", "object", "syntax", "props", "manager", "assets", "note", "if", "else",
            "for", "slot", "comment", "graph", "start", "in", "out"}
DEFINITION_KEYWORDS = {"import", "const", "override", "object", "syntax", "assets"}
VARIABLE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)((?:\.[A-Za-z_][A-Za-z0-9_]*)*)")
ID_TEXT = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")


def lower_name(name):
    """The part of an auto id a class or object name gives: `DF_Text` -> `df_text`, `/Script/X.DF_Text` -> `df_text`."""
    name = name.rsplit(".", 1)[-1]
    if name.endswith("_C"):
        name = name[:-2]
    return name.lower()


# ---------------------------------------------------------------------------------------------------------------------
# The model
# ---------------------------------------------------------------------------------------------------------------------

class Node:
    """A node or a fragment. kind: node, composite, connector, reroute, comment."""

    def __init__(self, node_id, kind, loc, graph, parent=None):
        self.id, self.kind, self.loc, self.graph, self.parent = node_id, kind, loc, graph, parent
        self.class_name = None   # (name as written, loc, file scope)
        self.class_path = None   # set at emit
        self.props = []          # [(name, bound V, loc)]
        self.fragments = []
        self.layout = None
        self.ed = None
        self.comment = None
        self.subgraph = None     # composite: its Graph
        self.pins = None         # composite: {"in": [...], "out": [...]}
        self.call_loc = None     # where the document makes it (the call of the object whose body made it)
        self.wraps = None        # comment: the top level nodes its box goes around (`note`, `wraps(...)`)
        self.connection = None   # connector: the name of the named link it is made for (`a -> b as "Name"`)

    @property
    def is_top(self):
        return self.parent is None


class Graph:
    def __init__(self, graph_id, owner=None):
        self.id, self.owner = graph_id, owner  # owner: the composite node (None for root)
        self.nodes = []          # top level node ids in order
        self.links = []          # (from, from pin or None, to, to pin or None, loc)
        self.first_flow = None   # (id, loc): the first line of the first paragraph
        self.entry = self.exit = None


class ObjectDef:
    def __init__(self, name, params, rest, body, loc, scope, result_type, doc):
        self.name, self.params, self.rest, self.body, self.loc = name, params, rest, body, loc
        self.scope, self.result_type, self.doc = scope, result_type, doc
        self.has_slot = any_line(body, lambda line: line.tokens[0].is_name("slot"))

    def param_names(self):
        return [param.name for param in self.params] + ([self.rest.name] if self.rest else [])


class Param:
    def __init__(self, name, type_, default, loc):
        self.name, self.type, self.default, self.loc = name, type_, default, loc


def any_line(lines, test):
    return any(test(line) or any_line(line.children, test) for line in lines)


class FileScope:
    """The names a file sees: its own definitions and those of the files it imports (A13: lexical)."""

    def __init__(self, path):
        self.path = path
        self.consts = {}     # name -> (defining FileScope, V)
        self.const_locs = {} # name -> Loc of its name, for the constants this file defines
        self.objects = {}    # name -> ObjectDef
        self.forms = {}      # name -> form (see forms.py)
        self.assets = {}     # type -> folder
        self.imports = []    # FileScopes

    def see(self, other):
        for table in ("consts", "objects", "forms"):
            mine = getattr(self, table)
            for name, value in getattr(other, table).items():
                mine.setdefault(name, value)
        for type_, folder in other.assets.items():
            self.assets.setdefault(type_, folder)


class Ctx:
    """Where statements put what they make. kind: top (nodes of graph), block (fragments of owner), manager (its fragments).

    base: what the ids of unnamed lines start with. wrap: at the top, inside an object call, the node that holds the
    fragments the call makes ({"id", "node"}, 2.1); None at the top of a graph, where each fragment line gets its own node.
    single: the id the one line of a one-line object body takes when it has no name.
    """

    def __init__(self, kind, graph, owner=None, base=None, wrap=None, single=None, body=None):
        self.kind, self.graph, self.owner, self.base, self.wrap, self.single = kind, graph, owner, base, wrap, single
        self.body = body   # in an object body: the call's id, which the unnamed lines under its nodes take too

    def at_top(self):
        return self.kind == "top"

    def with_base(self, base, single=None, wrap=None, body=False):
        return Ctx(self.kind, self.graph, self.owner, base, wrap if wrap is not None else self.wrap, single,
                   self.body if body is False else body)


class Frame:
    """An object call being expanded."""

    def __init__(self, obj, call_id, block, caller_env, caller_scope, loc):
        self.obj, self.id, self.block, self.loc = obj, call_id, block, loc
        self.caller_env, self.caller_scope = caller_env, caller_scope
        self.filled = False
        self.slot_base = call_id


# ---------------------------------------------------------------------------------------------------------------------
# The compiler
# ---------------------------------------------------------------------------------------------------------------------

class Compiler:
    def __init__(self, catalog, messages):
        self.catalog = catalog
        self.messages = messages
        self.asset = None
        self.doc_props = []
        self.manager = Node(MANAGER_ID, "manager", None, None)
        self.root = Graph(jt.ROOT_GRAPH_ID)
        self.graphs = [self.root]
        self.nodes = {}              # id -> Node, every node and fragment of every graph
        self.files = {}              # normalized path -> FileScope (each file is read once)
        self.sources = {}            # normalized path -> text that replaces the file (an unsaved editor buffer)
        self.raw = {}                # normalized path -> physical lines
        self.overrides = {}          # (defining file, const name) -> V: `override const`
        self.made_names = {}         # type -> {name}: what the objects with `-> type` made
        self.checks = []             # (type, name, loc): names that must be made by the end
        self.late_defaults = []      # (type, name, loc): a default name that was not made when it was used
        self.derived = {}            # base -> next number for auto ids
        self.reserved = []           # sets of the ids the objects being expanded make by name: auto ids avoid them
        self.main = None
        self.stack = []              # the frames being expanded
        self.parents = []            # (form or object or class name, captures) of the line whose block runs, for `in` and parent.x
        self.following = []          # the lines after the one running, in its block (a form's group takes them)
        self.consumed = 0
        self.paragraph_links = set()  # ids of the links the paragraph rule made (they give way to written ones)
        self.connections = {}        # (graph id, name) -> (out connector id, target end): the named links (`a -> b as "Name"`)
        # For editors (joint_dsl.analyze): what each name written in a source is, and how each line is read.
        self.uses = []               # (kind, name, loc, target loc or None): object, class, form, node, const
        self.places = {}             # (file, line) -> (place, parent name): top, block or manager, and the call above
        self.arg_names = []          # (loc, param name): positional arguments
        self.auto_ids = []           # (loc, id): lines written without a name
        self.class_index = {}
        for path in self.catalog.classes:
            name = path.rsplit(".", 1)[-1]
            for key in {name, name[:-2] if name.endswith("_C") else name}:
                self.class_index.setdefault(key.lower(), []).append(path)

    # --- files ------------------------------------------------------------------------------------------------------

    def compile_file(self, path):
        self.main = os.path.normpath(os.path.abspath(path))
        try:
            lines = self.load_lines(path)
        except OSError as error:
            self.messages.error(None, str(error))
            return None
        if not lines or not lines[0].tokens[0].is_name("joint"):
            self.messages.error(lines[0].loc if lines else Loc(path, 1, 1), "a document starts with `joint <asset path>`.")
            return None
        scope = FileScope(self.main)
        self.files[self.main] = scope
        self.run_block(lines, Ctx("top", self.root), {}, scope, document=True)
        if self.asset is None:
            return None
        return self.emit()

    def load_lines(self, path):
        key = os.path.normpath(os.path.abspath(path))
        text = self.sources.get(key)
        if text is None:
            with open(path, "r", encoding="utf-8-sig") as file:
                text = file.read()
        self.raw[key] = text.replace("\r\n", "\n").split("\n")
        return lex(text, path, self.messages)

    def find_import(self, name, from_file, loc):
        candidates = [os.path.join(os.path.dirname(from_file), name)]
        directory = os.path.dirname(os.path.abspath(from_file))
        while True:
            if os.path.basename(directory) == "JointScripts":
                candidates.append(os.path.join(directory, DSL_FOLDER, name))
                break
            parent = os.path.dirname(directory)
            if parent == directory:
                break
            directory = parent
        if self.catalog.path:
            candidates.append(os.path.join(os.path.dirname(os.path.dirname(self.catalog.path)), DSL_FOLDER, name))
        for folder in vocabulary_folders(from_file):
            candidates.append(os.path.join(folder, name))
        for candidate in candidates:
            if os.path.isfile(candidate):
                return os.path.normpath(os.path.abspath(candidate))
        raise DslError(loc, "import [%s] not found. Looked in: %s" % (name, ", ".join(os.path.normpath(c) for c in candidates)))

    def import_file(self, path, loc):
        scope = self.files.get(path)
        if scope is None:
            scope = FileScope(path)
            self.files[path] = scope
            self.run_block(self.load_lines(path), Ctx("top", self.root), {}, scope, definitions=True)
        elif scope is True:
            raise DslError(loc, "[%s] imports itself (through other files)." % os.path.basename(path))
        return scope

    def doc_comment(self, loc):
        """The `#` lines right above a definition: (description, examples)."""
        raw = self.raw.get(os.path.normpath(os.path.abspath(loc.file)), [])
        lines = []
        index = loc.line - 2
        while index >= 0 and raw[index].strip().startswith("#"):
            lines.insert(0, raw[index].strip()[1:].strip())
            index -= 1
        examples = [line[len("example:"):].strip() for line in lines if line.startswith("example:")]
        return " ".join(line for line in lines if not line.startswith("example:")), examples

    def blank_between(self, previous, line):
        raw = self.raw.get(os.path.normpath(os.path.abspath(line.loc.file)), [])
        return any(not raw[index].strip() for index in range(previous.subtree_last() + 1, line.first) if index < len(raw))

    # --- blocks -----------------------------------------------------------------------------------------------------

    def run_block(self, lines, ctx, env, scope, document=False, definitions=False):
        """Run the lines in ctx. At the top of a graph, the lines of a paragraph follow each other (2.1)."""
        taken = None
        previous = None
        last_exit = None   # the node the next line of the paragraph follows; ("own", id) after a line that links by itself
        flow = ctx.at_top() and not definitions
        open_note = None   # the `note` whose box goes around the lines that follow it in the paragraph
        notes = []
        pending = list(lines)
        while pending:
            line = pending.pop(0)
            first = line.tokens[0] if line.tokens else None
            if line.loc is not None and not self.stack and not definitions:
                self.places.setdefault((line.loc.file, line.loc.line), (ctx.kind, self.parents[-1][0] if self.parents else None))
            try:
                if getattr(line, "expr", None) is not None:
                    from . import forms
                    forms.run_expr(self, line.expr, None, [], line, ctx, env, scope)
                    continue
                if definitions and not (first.kind == "NAME" and first.value in DEFINITION_KEYWORDS):
                    raise DslError(first.loc, "a vocabulary holds only import, const, object, syntax and assets.")
                if first.is_name("else"):
                    if taken is None:
                        raise DslError(first.loc, "`else` follows an `if` block.")
                    self.expect_alone(line, 1, "else")
                    if not taken:
                        self.run_block(line.children, ctx, env, scope)
                    taken = None
                    continue
                taken = None
                if first.is_name("if"):
                    taken = self.run_if(line, ctx, env, scope)
                    continue
                if flow and previous is not None and self.blank_between(previous, line):
                    last_exit = None
                    open_note = None
                if flow:
                    previous = line
                if first.is_name("note"):
                    if not flow:
                        raise DslError(first.loc, "`note` is written at the top of a graph, above the lines its box goes around.")
                    open_note = self.run_note(line, ctx, env, scope)
                    notes.append(open_note)
                    continue
                if flow and first.kind == "ARROW":
                    if last_exit is None:
                        raise DslError(first.loc, "`-> target` links the line above it (in the same paragraph) to target.")
                    if isinstance(last_exit, tuple):
                        raise DslError(first.loc, "[%s] links by itself, so `->` can't link it too." % last_exit[1])
                    arrow_tokens, link_name = self.link_name(line.tokens)
                    self.run_links([last_exit] + self.link_targets(line, 0, env, scope, arrow_tokens), line, ctx, env, scope, link_name)
                    last_exit = None
                    continue
                links_before = self.link_count()
                nodes_before = len(ctx.graph.nodes)
                saved = self.following, self.consumed
                self.following, self.consumed = pending, 0
                try:
                    self.run_line(line, ctx, env, scope, document)
                finally:
                    self.following, self.consumed = saved
                made = [node_id for node_id in ctx.graph.nodes[nodes_before:]
                        if self.nodes[node_id].kind != "comment" and self.nodes[node_id].connection is None]
                if open_note is not None:
                    open_note.wraps.extend(made)
                if flow and made:
                    if last_exit is not None and not isinstance(last_exit, tuple):
                        link = (last_exit, None, made[0], None, line.loc)
                        ctx.graph.links.append(link)
                        self.paragraph_links.add(id(link))
                    if ctx.graph.first_flow is None:
                        ctx.graph.first_flow = (made[0], line.loc)
                    last_exit = ("own", made[-1]) if self.links_out(made, links_before) else made[-1]
            except DslError as error:
                self.messages.report(error)
        for note in notes:
            if not note.wraps:
                self.messages.error(note.loc, "this note goes around nothing: write it right above the lines of its paragraph.")
                continue
            # Named after the first node it goes around, now that it is known: `hello.note`.
            node_id = self.unique_id(note.wraps[0] + ".note")
            ctx.graph.nodes[ctx.graph.nodes.index(note.id)] = node_id
            del self.nodes[note.id]
            note.id = node_id
            self.nodes[node_id] = note

    def run_note(self, line, ctx, env, scope):
        """`note "text"`: a comment box around the nodes the lines after it make, to the end of the paragraph (2.1)."""
        tokens = line.tokens
        if len(tokens) < 2 or tokens[1].kind != "STRING":
            raise DslError(tokens[0].loc, "a note is `note \"text\"`, above the lines it goes around.")
        if line.children:
            raise DslError(line.children[0].loc, "a note has nothing under it: it goes around the lines after it.")
        node_id = self.unique_id("~note")   # named when its paragraph ends
        node = Node(node_id, "comment", line.loc, ctx.graph)
        node.comment = tokens[1].value
        node.call_loc = self.call_loc(line.loc)
        node.wraps = []
        self.read_extras(Cursor(tokens, line.loc, 2), node, env, scope)
        ctx.graph.nodes.append(node_id)
        self.nodes[node_id] = node
        return node

    def unique_id(self, stem):
        candidate, number = stem, 1
        while candidate in self.nodes:
            number += 1
            candidate = "%s-%d" % (stem, number)
        return candidate

    def link_count(self):
        return sum(len(graph.links) for graph in self.graphs)

    def links_out(self, made, links_before):
        """Whether the line made since links_before links where it goes by itself: a link out of its node, or out of a
        pin a fragment always has (a select's Out, a branch's True) or numbers (a randomizer). Those fragments take the
        node's way out. A pin a fragment makes from its properties (a break's "On Break") leaves the way out to the
        paragraph."""
        tops = set(made)
        tree = {}
        stack = [self.nodes[node_id] for node_id in made if node_id in self.nodes]
        while stack:
            node = stack.pop()
            tree[node.id] = node
            stack.extend(node.fragments)
        links = [link for graph in self.graphs for link in graph.links][links_before:]
        for from_id, pin, _, _, _ in links:
            if from_id not in tree:
                continue
            if from_id in tops or pin is None or str(pin).isdigit():
                return True
            if pin in self.static_outputs(tree[from_id]):
                return True
        return False

    def static_outputs(self, node):
        if node.class_name is None:
            return []
        name, loc, scope = node.class_name
        try:
            found = self.class_kind(name, scope, loc)
        except DslError:
            return []
        if found is None:
            return []
        return [pin["name"] for pin in self.catalog.classes[found[0]].get("pins", []) if pin["direction"] == "output"]

    @staticmethod
    def expect_alone(line, count, word):
        if len(line.tokens) > count and not line.tokens[count].is_punct(":"):
            raise DslError(line.tokens[count].loc, "`%s` takes nothing after it." % word)

    def run_line(self, line, ctx, env, scope, document=False):
        """One statement. Returns the top level node ids it made in ctx's graph, in order."""
        tokens = line.tokens
        first = tokens[0]
        cursor = Cursor(tokens, line.loc)

        if first.is_name("joint"):
            if not document or self.asset is not None or ctx.graph is not self.root or ctx.kind != "top":
                raise DslError(first.loc, "`joint` is the first statement of a document, once.")
            cursor.next()
            target = cursor.next()
            if target.kind not in ("PATH", "STRING"):
                raise DslError(target.loc, "expected the asset path, ex) joint /Game/Narrative/JM_Greeting")
            self.asset = target.value
            return []
        if first.is_name("import"):
            cursor.next()
            name = cursor.next()
            if name.kind != "STRING":
                raise DslError(name.loc, "expected a quoted file name, ex) import \"joint-native.jdsl\"")
            path = self.find_import(name.value, line.loc.file, name.loc)
            scope.imports.append(path)
            scope.see(self.import_file(path, name.loc))
            return []
        if first.is_name("override") and len(tokens) > 1 and tokens[1].is_name("const"):
            cursor.next()
            self.define_const(line, cursor, scope, override=True)
            return []
        if first.is_name("const"):
            self.define_const(line, cursor, scope)
            return []
        if first.is_name("object") or (first.is_name("override") and len(tokens) > 1 and tokens[1].is_name("object")):
            self.define_object(line, cursor, scope)
            return []
        if first.is_name("syntax") or (first.is_name("override") and len(tokens) > 1 and tokens[1].is_name("syntax")):
            self.define_form(line, cursor, scope)
            return []
        if first.is_name("assets"):
            self.define_assets(line, cursor, scope)
            return []
        if first.is_name("props"):
            if not document or ctx.kind != "top" or ctx.graph is not self.root or self.stack:
                raise DslError(first.loc, "`props` (the properties of the Joint manager) belongs to the document.")
            cursor.next()
            self.doc_props.extend((name, self.bind(value, env, scope), loc) for name, value, loc in parse_assignments(cursor))
            if not cursor.at_end():
                raise DslError(cursor.peek().loc, "expected Name=value.")
            return []
        if first.is_name("manager") and (len(tokens) == 1 or not tokens[1].is_punct("=")):
            if ctx.kind != "top" or ctx.graph is not self.root:
                raise DslError(first.loc, "`manager` is written at the top of the document.")
            cursor.next()
            self.read_extras(cursor, self.manager, env, scope)
            if self.manager.comment is not None:
                raise DslError(first.loc, "the manager takes only layout(...) and ed {...}. Its properties go in `props`.")
            self.parents.append(("manager", {}))
            try:
                self.run_block(line.children, Ctx("manager", self.root, self.manager, base=ctx.base, body=ctx.body), env, scope)
            finally:
                self.parents.pop()
            return []
        if first.is_name("for"):
            return self.run_for(line, ctx, env, scope)
        if first.is_name("slot") and len(tokens) == 1:
            return self.fill_slot(line, ctx)
        if first.is_name("note"):
            raise DslError(first.loc, "`note` is not ready yet (Docs/JointDslGrammar.md 6, I4).")

        # `[name =] Name(...)`: a node, a fragment, a sub graph or an object call. A condition line (calls joined by
        # operators) is read by the vocabulary's operator forms.
        name_tok, head = self.statement_head(tokens)
        if scope.forms:
            from . import forms
            if forms.operator_tokens(tokens[head:], scope):
                made = forms.run(self, line, ctx, env, scope)
                if made is not None:
                    return made
        if head is not None and head < len(tokens) - 1 and tokens[head].kind == "NAME" and tokens[head + 1].is_punct("(") and not tokens[head + 1].space:
            return self.run_call(line, name_tok, head, ctx, env, scope)
        if head is not None and tokens[head].is_name("comment") and head + 1 < len(tokens) and tokens[head + 1].kind == "STRING":
            return self.run_comment(line, name_tok, head, ctx, env, scope)

        made = self.try_forms(line, ctx, env, scope)
        if made is not None:
            return made

        if (first.is_punct(":") or first.kind == "NAME") and any(tok.kind == "ARROW" for tok in tokens):
            return self.run_link_line(line, ctx, env, scope)

        if head is not None and tokens[head].kind == "NAME" and head + 1 == len(tokens) and not line.children:
            raise DslError(tokens[head].loc, "[%s] is not a statement. To make a node or call an object, write `%s(...)`." % (tokens[head].value, tokens[head].value))
        raise DslError(first.loc, "no statement or form of the imported vocabularies reads this line.", code="unknown-line")

    @staticmethod
    def statement_head(tokens):
        """(the name token of `name = ...` or None, the index after it)."""
        if len(tokens) > 2 and tokens[1].is_punct("=") and tokens[0].kind in ("NAME", "STRING"):
            return tokens[0], 2
        return None, 0

    # --- definitions --------------------------------------------------------------------------------------------------

    def define_const(self, line, cursor, scope, override=False):
        cursor.next()
        name_tok = cursor.expect_name("a constant name")
        cursor.expect_punct("=")
        value = parse_value(cursor)
        if not cursor.at_end():
            raise DslError(cursor.peek().loc, "a constant has one value.")
        name = name_tok.value
        existing = scope.consts.get(name)
        if override:
            if existing is None or existing[0] is scope:
                raise DslError(name_tok.loc, "`override const` changes a constant of an imported vocabulary; no vocabulary defines [%s]." % name)
            self.overrides[(existing[0].path, name)] = (self.bind(value, {}, scope), scope)
            return
        if existing is not None:
            where = "this file" if existing[0] is scope else os.path.basename(existing[0].path)
            raise DslError(name_tok.loc, "[%s] is already a constant of %s. To change a vocabulary's constant, write `override const %s = ...`." % (name, where, name))
        scope.consts[name] = (scope, value)
        scope.const_locs[name] = name_tok.loc

    def define_assets(self, line, cursor, scope):
        cursor.next()
        type_tok = cursor.expect_name("an asset type, ex) assets LevelSequence = /Game/Cinematics")
        cursor.expect_punct("=")
        folder = cursor.next()
        if folder.kind != "PATH" or not cursor.at_end():
            raise DslError(folder.loc, "expected a folder path, ex) assets LevelSequence = /Game/Cinematics")
        if type_tok.value in scope.assets and scope.assets[type_tok.value] != folder.value:
            raise DslError(type_tok.loc, "[%s] already has a folder (%s). A document has one folder per type." % (type_tok.value, scope.assets[type_tok.value]))
        scope.assets[type_tok.value] = folder.value.rstrip("/")

    def define_object(self, line, cursor, scope):
        override = cursor.peek().is_name("override")
        if override:
            cursor.next()
        cursor.next()
        name_tok = cursor.expect_name("an object name")
        name = name_tok.value
        cursor.expect_punct("(")
        params, rest = [], None
        while True:
            tok = cursor.next()
            if tok.is_punct(")"):
                break
            if tok.is_punct(","):
                continue
            is_rest = tok.is_op("*")
            if is_rest:
                tok = cursor.next()
            if tok.kind != "NAME" or tok.value.startswith("$"):
                raise DslError(tok.loc, "expected a parameter name.")
            type_ = None
            default = None
            if cursor.peek() is not None and cursor.peek().is_punct(":"):
                cursor.next()
                type_ = self.parse_type(cursor)
            if cursor.peek() is not None and cursor.peek().is_punct("="):
                cursor.next()
                default = parse_value(cursor)
            if rest is not None:
                raise DslError(tok.loc, "*%s is the last parameter." % rest.name)
            param = Param(tok.value, type_, default, tok.loc)
            if tok.value in ("id",) or tok.value in [p.name for p in params]:
                raise DslError(tok.loc, "[%s] can't be a parameter name here." % tok.value)
            if is_rest:
                rest = param
            else:
                if default is None and params and params[-1].default is not None:
                    raise DslError(tok.loc, "a parameter without a default comes before the ones with defaults.")
                params.append(param)
        result_type = None
        if cursor.peek() is not None and cursor.peek().kind == "ARROW":
            cursor.next()
            result_type = cursor.expect_name("the type the object makes").value
        colon = cursor.next()
        if not colon.is_punct(":") or not cursor.at_end():
            raise DslError(colon.loc, "an object definition ends with ':' and its body under it.")
        if not line.children:
            raise DslError(line.loc, "object %s has no body." % name)
        description, examples = self.doc_comment(line.loc)
        obj = ObjectDef(name, params, rest, line.children, name_tok.loc, scope, result_type, description)
        obj.examples = examples
        existing = scope.objects.get(name)
        if existing is not None and not override:
            raise DslError(name_tok.loc, "object %s is already defined (%s:%d). To change it, write `override object %s(...)`."
                           % (name, os.path.basename(existing.loc.file), existing.loc.line, name))
        if override and existing is None:
            raise DslError(name_tok.loc, "`override object` changes an object that is defined; there is no object %s." % name)
        if override:
            self.replace_everywhere("objects", existing, obj)
        scope.objects[name] = obj
        if result_type is not None:
            self.made_names.setdefault(result_type, set())

    def replace_everywhere(self, table, old, new):
        """An override changes the definition for every file that sees it."""
        for file_scope in self.files.values():
            if isinstance(file_scope, FileScope):
                entries = getattr(file_scope, table)
                for key, value in list(entries.items()):
                    if value is old:
                        entries[key] = new

    def parse_type(self, cursor):
        tok = cursor.expect_name("a type")
        text = tok.value
        if cursor.peek() is not None and cursor.peek().is_op("<"):
            cursor.next()
            inner = [self.parse_type(cursor)]
            while cursor.peek() is not None and cursor.peek().is_punct(","):
                cursor.next()
                inner.append(self.parse_type(cursor))
            closing = cursor.next()
            if not (closing.kind == "OP" and closing.value.startswith(">")):
                raise DslError(closing.loc, "expected '>'.")
            if closing.value != ">":
                # `list<asset<X>>`: the lexer read `>>` as one operator.
                cursor.index -= 1
                cursor.tokens = cursor.tokens[:cursor.index] + [_split_op(closing)] + cursor.tokens[cursor.index + 1:]
                cursor.end = len(cursor.tokens)
            text += "<%s>" % ", ".join(inner)
        return text

    def define_form(self, line, cursor, scope):
        from . import forms
        forms.define(self, line, cursor, scope)

    def try_forms(self, line, ctx, env, scope):
        if not scope.forms:
            return None
        from . import forms
        return forms.run(self, line, ctx, env, scope)

    # --- values ---------------------------------------------------------------------------------------------------------

    def use(self, kind, name, loc, target=None):
        """Record what a name written at loc is (for editors)."""
        if loc is not None and getattr(loc, "file", None):
            self.uses.append((kind, name, loc, target))

    def lookup(self, name, env, scope, loc):
        """The bound value of $name: a parameter or loop variable, else a constant of the file (A13)."""
        if name in env:
            return env[name]
        const = scope.consts.get(name)
        if const is not None:
            defining, value = const
            self.use("const", name, loc, defining.const_locs.get(name))
            override = self.overrides.get((defining.path, name))
            if override is not None:
                return override[0]
            return self.bind(value, {}, defining)
        raise DslError(loc, "unknown name $%s." % name, code="unknown-name", data={"name": name})

    def attribute(self, value, attr, loc):
        if value.kind == "none":
            return value
        if value.kind == "route" and attr in ("from", "to"):
            return value.value[0 if attr == "from" else 1]
        if value.kind == "map":
            for key, item in value.value:
                if key.kind in ("word", "str") and key.value == attr:
                    return item
        return None

    def var_value(self, text, env, scope, loc):
        """$a.b.c: the value of a, then its attributes; the attributes it doesn't have are a part of an id."""
        match = VARIABLE.fullmatch(text)
        if match is None:
            raise DslError(loc, "[%s] is not a name." % text)
        parts = [match.group(1)] + [part for part in match.group(2).split(".") if part]
        # The longest name that is defined (`$text.style.table`), then the attributes of its value.
        count = next((k for k in range(len(parts), 0, -1) if ".".join(parts[:k]) in env or ".".join(parts[:k]) in scope.consts), 1)
        value = self.lookup(".".join(parts[:count]), env, scope, loc)
        attrs = parts[count:]
        while attrs:
            inner = self.attribute(value, attrs[0], loc)
            if inner is None:
                break
            value = inner
            attrs.pop(0)
        if attrs:
            return V("word", self.text_of(value, loc) + "." + ".".join(attrs), loc)
        return value

    def text_of(self, value, loc):
        if value.kind in ("word", "str", "num", "path"):
            return value.value
        if value.kind == "ref":
            return value.value.value
        if value.kind == "bool":
            return "true" if value.value else "false"
        raise DslError(loc, "this value (%s) can't be a part of a name." % value.kind)

    def interpolate(self, text, env, scope, loc):
        """$name in an id, a path or a pin name."""
        if "$" not in text:
            return text
        return VARIABLE.sub(lambda match: self.text_of(self.var_value(match.group(0), env, scope, loc), loc), text)

    def bind(self, value, env, scope):
        """value with its variables replaced, so it can be resolved later without env."""
        kind = value.kind
        if kind == "var":
            return self.var_value("$" + value.value, env, scope, value.loc)
        if kind == "join":
            base = self.lookup(value.value, env, scope, value.loc)
            if base.kind != "path":
                raise DslError(value.loc, "$%s is not a path, so a path can't follow it." % value.value)
            return V("path", base.value.rstrip("/") + self.interpolate(value.extra, env, scope, value.loc), value.loc)
        if kind in ("path", "word") and "$" in value.value:
            return V(kind, self.interpolate(value.value, env, scope, value.loc), value.loc)
        if kind == "ref":
            target = self.bind(value.value, env, scope)
            if target.kind == "ref":
                return target
            if target.kind == "none":
                return target
            if target.kind != "word":
                raise DslError(value.loc, "'@' names a node or a fragment by its id.")
            return V("ref", target, value.loc)
        if kind == "array":
            return V("array", [self.bind(item, env, scope) for item in value.value], value.loc)
        if kind == "map":
            return V("map", [(self.bind(k, env, scope), self.bind(v, env, scope)) for k, v in value.value], value.loc)
        if kind == "object":
            return V("object", value.value, value.loc, [(n, self.bind(v, env, scope), l) for n, v, l in value.extra])
        if kind == "each":
            index_name, variable, source, body = value.value
            items = self.bind(source, env, scope)
            result = []
            for index, (key, item) in enumerate(self.iterate(items, value.loc)):
                inner = dict(env)
                inner[variable] = item
                if index_name:
                    inner[index_name] = key if key is not None else V("num", str(index), value.loc)
                result.append(self.bind(body, inner, scope))
            return V("array", result, value.loc)
        if kind == "route":
            return V("route", (self.bind(value.value[0], env, scope), self.bind(value.value[1], env, scope)), value.loc)
        if kind == "call":
            positional, named = value.extra
            return V("call", value.value, value.loc, ([self.bind(item, env, scope) for item in positional],
                                                        [(n, self.bind(v, env, scope), l) for n, v, l in named]))
        if kind == "num" and value.extra:
            from . import forms
            return forms.suffix_value(self, value, scope)
        if kind == "tagged":
            from . import forms
            return forms.tagged_value(self, value, scope)
        return value

    def iterate(self, value, loc):
        """(key or None, item) of a list or a map."""
        if value.kind == "array":
            return [(None, item) for item in value.value]
        if value.kind == "map":
            return list(value.value)
        if value.kind == "none":
            return []
        raise DslError(loc, "`for` goes over a list or a map, not a %s." % value.kind)

    @staticmethod
    def truthy(value):
        if value is None:
            return False
        if value.kind in ("none", "null"):
            return False
        if value.kind == "bool":
            return value.value
        if value.kind in ("array", "map"):
            return bool(value.value)
        if value.kind == "route":
            return True
        if value.kind in ("str", "word", "path"):
            return value.value != ""
        if value.kind == "num":
            return float(value.value) != 0
        return True

    # --- nodes ----------------------------------------------------------------------------------------------------------

    def derive_id(self, base, name):
        stem = "%s.%s" % (base, lower_name(name)) if base else lower_name(name)
        number = self.derived.get(stem, 1)
        candidate = stem if number == 1 else "%s-%d" % (stem, number)
        while candidate in self.nodes or any(candidate in reserved for reserved in self.reserved):
            number += 1
            candidate = "%s-%d" % (stem, number)
        self.derived[stem] = number + 1
        return candidate

    def check_id(self, node_id, loc):
        if not ID_TEXT.match(node_id) or node_id in KEYWORDS or node_id == MANAGER_ID:
            raise DslError(loc, "[%s] can't be an id. An id is a name: letters, digits, '_', '.', '-', not a keyword." % node_id)
        if node_id in self.nodes:
            other = self.nodes[node_id]
            where = other.call_loc or other.loc
            raise DslError(loc, "[%s] is already the id of a node (%s:%d)." % (node_id, os.path.basename(where.file), where.line))

    def written_id(self, name_tok, env, scope):
        if name_tok is None:
            return None
        return self.interpolate(name_tok.value, env, scope, name_tok.loc)

    def unnamed_id(self, ctx, name):
        """The id of a line without a name: the one line of a one-line object body takes the call's id, the others
        `<base>.<name>` (base: the node the line is under, or the object call it is in)."""
        if ctx.single is not None:
            single, ctx.single = ctx.single, None
            if single not in self.nodes:
                return single
        return self.derive_id(ctx.base, name)

    def class_kind(self, name, scope, loc):
        """(catalog path, is a node class) of a class name, or None when it is not a class."""
        if name.startswith("/"):
            entry = self.catalog.classes.get(name)
            if entry is None:
                raise DslError(loc, "unknown node class [%s]. Export the catalog again if the class is new." % name)
            return name, entry.get("kind") != "fragment"
        matches = self.class_index.get(name.lower(), [])
        if len(matches) > 1:
            raise DslError(loc, "[%s] is the name of several classes (%s). Write the class path." % (name, ", ".join(matches)))
        if not matches:
            return None
        return matches[0], self.catalog.classes[matches[0]].get("kind") != "fragment"

    def place(self, node, ctx, loc):
        """Put a new node or fragment where ctx says. Returns the top level ids made in ctx's graph."""
        is_node = node.kind != "fragment"
        if ctx.kind in ("block", "manager"):
            if is_node:
                raise DslError(loc, "a node is made at the top of a graph, not under another node.")
            node.parent = ctx.owner
            node.graph = ctx.graph
            ctx.owner.fragments.append(node)
            self.nodes[node.id] = node
            return []
        if is_node:
            node.graph = ctx.graph
            ctx.graph.nodes.append(node.id)
            self.nodes[node.id] = node
            return [node.id]
        # A fragment at the top goes into a JN_Foundation node (2.1).
        if ctx.wrap is None:
            raise DslError(loc, "internal: a fragment at the top without its node.")
        wrapper = ctx.wrap.get("node")
        made = []
        if wrapper is None:
            wrap_id = ctx.wrap["id"]
            self.check_id(wrap_id, ctx.wrap.get("loc", loc))
            wrapper = Node(wrap_id, "node", loc, ctx.graph)
            wrapper.class_name = (FOUNDATION, loc, None)
            wrapper.call_loc = self.call_loc(ctx.wrap.get("loc", loc))
            ctx.graph.nodes.append(wrap_id)
            self.nodes[wrap_id] = wrapper
            ctx.wrap["node"] = wrapper
            made = [wrap_id]
        node.parent = wrapper
        node.graph = ctx.graph
        wrapper.fragments.append(node)
        self.nodes[node.id] = node
        return made

    def call_loc(self, loc):
        """Where the document makes something: the outermost call in the document, else loc."""
        return self.stack[0].loc if self.stack else loc

    def run_call(self, line, name_tok, head, ctx, env, scope):
        tokens = line.tokens
        call_tok = tokens[head]
        name = call_tok.value
        cursor = Cursor(tokens, line.loc, head + 2)
        positional, named = parse_args(cursor)
        if name == "graph":
            return self.run_graph(line, name_tok, call_tok, positional, named, cursor, ctx, env, scope)
        obj = scope.objects.get(name)
        if obj is not None:
            self.use("object", name, call_tok.loc, obj.loc)
            return self.call_object(obj, line, name_tok, call_tok, positional, named, cursor, ctx, env, scope)
        if name in EDITOR_CALLS:
            if positional or named:
                raise DslError(call_tok.loc, "%s() takes no arguments." % name)
            return self.run_class(line, name_tok, call_tok, None, name, cursor, ctx, env, scope)
        found = self.class_kind(name, scope, call_tok.loc)
        if found is None:
            names = list(scope.objects) + [path.rsplit(".", 1)[-1] for path in self.catalog.classes]
            lowered = {candidate.lower(): candidate for candidate in names}
            close = [lowered[match] for match in difflib.get_close_matches(name.lower(), list(lowered), n=1, cutoff=0.75)]
            raise DslError(call_tok.loc, "unknown object or class [%s].%s" % (name, " Did you mean %s?" % close[0] if close else ""),
                           code="unknown-object", data={"name": name})
        if positional:
            raise DslError(positional[0].loc, "a class takes its properties by name, ex) %s(Duration=2)." % name)
        self.use("class", found[0], call_tok.loc)
        return self.run_class(line, name_tok, call_tok, found, named, cursor, ctx, env, scope)

    def run_class(self, line, name_tok, call_tok, found, named, cursor, ctx, env, scope):
        node_id = self.make_class_node(name_tok, call_tok, found, named, cursor, ctx, env, scope)
        node = self.nodes[node_id]
        if node.kind in ("node", "fragment"):
            self.run_children(line.children, node, ctx, env, scope, call_tok.value)
        elif line.children:
            raise DslError(line.children[0].loc, "a %s has nothing under it." % node.kind)
        return []

    def make_class_node(self, name_tok, call_tok, found, named, cursor, ctx, env, scope):
        if found is None:
            kind, class_name, is_node = named, None, True   # connector(), reroute()
            named = []
        else:
            kind, class_name, is_node = ("node" if found[1] else "fragment"), found[0], found[1]
        node_id = self.written_id(name_tok, env, scope)
        place_ctx = ctx
        if not is_node and ctx.at_top() and ctx.wrap is None:
            # A fragment line at the top of a graph: its node takes the line's name, the fragment `<name>.<class>`.
            wrap_id = node_id or self.unnamed_id(ctx, FOUNDATION)
            place_ctx = ctx.with_base(ctx.base, wrap={"id": wrap_id, "loc": (name_tok or call_tok).loc})
            node_id = self.derive_id(wrap_id, call_tok.value)
        elif node_id is None:
            node_id = self.unnamed_id(ctx, call_tok.value)
        elif not is_node and ctx.at_top() and node_id == ctx.wrap["id"]:
            node_id = self.derive_id(node_id, call_tok.value)   # the node took the name
        self.check_id(node_id, (name_tok or call_tok).loc)
        node = Node(node_id, kind, call_tok.loc, ctx.graph)
        node.class_name = (class_name, call_tok.loc, scope) if class_name else None
        node.props = [(prop, self.bind(value, env, scope), loc) for prop, value, loc in named]
        node.call_loc = self.call_loc((name_tok or call_tok).loc)
        if name_tok is None and node.kind in ("node", "fragment"):
            self.auto_ids.append((call_tok.loc, node_id))
        self.read_extras(cursor, node, env, scope)
        self.place(node, place_ctx, call_tok.loc)
        return node.id

    def run_children(self, children, node, ctx, env, scope, name, captures=None):
        if not children:
            return
        self.parents.append((name, captures or {}))
        try:
            self.run_block(children, Ctx("block", ctx.graph, node, base=ctx.body or node.id, body=ctx.body), env, scope)
        finally:
            self.parents.pop()

    def call_named(self, call_tok, name_tok, positional, named, block, ctx, env, scope, line, def_scope, scope_name=None, captures=None):
        """A call a form's result makes: an object of the form's vocabulary, or a class. Returns the id it made."""
        name = call_tok.value
        obj = def_scope.objects.get(name) or scope.objects.get(name)
        written = self.written_id(name_tok, env, scope)
        if obj is not None:
            if block and not obj.has_slot:
                raise DslError(block[0].loc, "object %s has no `slot`, so nothing can be written under this line." % obj.name)
            loc = name_tok.loc if name_tok is not None else line.loc
            args = self.bind_args(obj, positional, named, loc, {}, def_scope)
            return self.expand(obj, written, args, block, env, scope, ctx, loc, scope_name, captures)
        found = self.class_kind(name, def_scope, call_tok.loc)
        if found is None:
            raise DslError(call_tok.loc, "form %s calls %s, which is no object or class." % (scope_name, name))
        if positional:
            raise DslError(call_tok.loc, "a class takes its properties by name.")
        fake = Line(line.indent, [], line.loc)
        fake.children = []
        cursor = Cursor([], line.loc)
        before = len(ctx.graph.nodes)
        node_id = self.make_class_node(name_tok, call_tok, found, named, cursor, ctx, env, scope)
        if block:
            self.run_children(block, self.nodes[node_id], ctx, env, scope, scope_name or name, captures)
        return node_id

    def read_extras(self, cursor, node, env, scope):
        """`layout(x, y[, w, h])`, `ed {...}`, `comment "..."` after a node."""
        while not cursor.at_end():
            tok = cursor.next()
            if tok.is_name("layout") and cursor.peek() is not None and cursor.peek().is_punct("("):
                cursor.next()
                numbers, named = parse_args(cursor)
                if named or len(numbers) not in (2, 4) or any(n.kind != "num" for n in numbers):
                    raise DslError(tok.loc, "layout takes 2 or 4 numbers: layout(x, y) or layout(x, y, w, h).")
                node.layout = dict(zip(("x", "y", "w", "h"), (jt.RawNumber(n.value) for n in numbers)))
            elif tok.is_name("ed"):
                value = parse_value(cursor)
                node.ed = self.json_of(self.bind(value, env, scope))
                if not isinstance(node.ed, dict):
                    raise DslError(tok.loc, "ed takes {...}.")
            elif tok.is_name("comment"):
                value = self.bind(parse_value(cursor), env, scope)
                if value.kind != "str":
                    raise DslError(value.loc, "comment takes a string.")
                node.comment = value.value
            elif tok.is_name("wraps") and node.kind == "comment" and cursor.peek() is not None and cursor.peek().is_punct("("):
                cursor.next()
                ids, named = parse_args(cursor)
                if named or any(item.kind != "word" for item in ids):
                    raise DslError(tok.loc, "wraps takes the ids of the nodes the box goes around: wraps(a, b).")
                node.wraps = []
                for item in ids:
                    node_id = self.interpolate(item.value, env, scope, item.loc)
                    self.use("node", node_id, item.loc)
                    node.wraps.append(node_id)
            else:
                raise DslError(tok.loc, "unexpected %r after the node. A node line ends with layout(...), ed {...} or comment \"...\"%s." % (
                    tok.value, ", and a comment box with wraps(...)" if node.kind == "comment" else ""))

    def run_comment(self, line, name_tok, head, ctx, env, scope):
        if ctx.kind != "top":
            raise DslError(line.loc, "a comment box is made at the top of a graph.")
        tokens = line.tokens
        node_id = self.written_id(name_tok, env, scope) or self.derive_id(ctx.base, "box")
        self.check_id(node_id, line.loc)
        node = Node(node_id, "comment", line.loc, ctx.graph)
        node.comment = tokens[head + 1].value
        node.call_loc = self.call_loc(line.loc)
        self.read_extras(Cursor(tokens, line.loc, head + 2), node, env, scope)
        node.graph = ctx.graph
        ctx.graph.nodes.append(node_id)
        self.nodes[node_id] = node
        if line.children:
            raise DslError(line.children[0].loc, "a comment box has nothing under it.")
        return []

    # --- sub graphs -------------------------------------------------------------------------------------------------------

    def run_graph(self, line, name_tok, call_tok, positional, named, cursor, ctx, env, scope):
        if ctx.kind != "top":
            raise DslError(call_tok.loc, "a sub graph is a node: it is made at the top of a graph.")
        if name_tok is None:
            raise DslError(call_tok.loc, "a sub graph has a name: `combat = graph(in=[Start], out=[Won])`.")
        if positional:
            raise DslError(positional[0].loc, "graph takes in=[...], out=[...] and name=\"...\".")
        pins = {"in": [], "out": []}
        graph_name = None
        for key, value, loc in named:
            value = self.bind(value, env, scope)
            if key in pins:
                if value.kind != "array":
                    raise DslError(loc, "%s is a list of pin names, ex) %s=[Start]." % (key, key))
                for item in value.value:
                    pin = self.text_of(item, item.loc)
                    if not pin or "#" in pin or pin in pins[key]:
                        raise DslError(item.loc, "[%s] can't be a pin name here (empty, with '#', or twice)." % pin)
                    pins[key].append(pin)
            elif key == "name":
                graph_name = self.text_of(value, loc)
            else:
                raise DslError(loc, "graph takes in=[...], out=[...] and name=\"...\", not %s." % key)
        node_id = self.written_id(name_tok, env, scope)
        self.check_id(node_id, name_tok.loc)
        node = Node(node_id, "composite", call_tok.loc, ctx.graph)
        node.pins = pins
        node.call_loc = self.call_loc(name_tok.loc)
        self.read_extras(cursor, node, env, scope)
        graph_id = graph_name or node_id
        if any(graph.id == graph_id for graph in self.graphs):
            raise DslError(call_tok.loc, "there is already a graph named [%s]." % graph_id)
        sub = Graph(graph_id, node)
        sub.entry, sub.exit = node_id + ".entry", node_id + ".exit"
        node.subgraph = sub
        self.graphs.append(sub)
        made = self.place(node, ctx, call_tok.loc)
        for tunnel_id, side in ((sub.entry, "entry"), (sub.exit, "exit")):
            self.check_id(tunnel_id, call_tok.loc)
            tunnel = Node(tunnel_id, "tunnel", call_tok.loc, sub)
            tunnel.tunnel = side
            tunnel.call_loc = node.call_loc
            self.nodes[tunnel_id] = tunnel
        self.run_block(line.children, Ctx("top", sub, base=ctx.base), env, scope)
        return made

    # --- links -----------------------------------------------------------------------------------------------------------

    @staticmethod
    def link_name(tokens):
        """The tokens of a link line without its name, and the name: `a -> b as "Hub"` (a named link, made of connectors)."""
        if len(tokens) >= 3 and tokens[-2].is_name("as") and tokens[-1].kind == "STRING" and tokens[-1].tag is None:
            return tokens[:-2], tokens[-1]
        return tokens, None

    def run_link_line(self, line, ctx, env, scope):
        """`a -> b`, `a:Pin -> b:In -> c`, and in a block `:Pin -> target` (from the node above). `as "Name"` at the end names
        the link: it is made of a pair of connectors."""
        tokens, name = self.link_name(line.tokens)
        if line.children:
            raise DslError(line.children[0].loc, "a link line has nothing under it.")
        if tokens[0].is_punct(":"):
            if ctx.kind not in ("block",):
                raise DslError(tokens[0].loc, "`:Pin -> target` is written under the node or fragment the pin is on.")
            pin, index = self.read_pin(tokens, 1, env, scope)
            if index >= len(tokens) or tokens[index].kind != "ARROW":
                raise DslError(tokens[min(index, len(tokens) - 1)].loc, "expected '->' after the pin.")
            ends = [(ctx.owner.id, pin, tokens[0].loc)] + self.link_targets(line, index, env, scope, tokens)
        else:
            ends = []
            index = 0
            while True:
                end, index = self.read_end(tokens, index, env, scope, ctx)
                ends.append(end)
                if index >= len(tokens):
                    break
                if tokens[index].kind != "ARROW":
                    raise DslError(tokens[index].loc, "expected '->' between the ends of a link.")
                index += 1
            if len(ends) < 2:
                raise DslError(line.loc, "a link has two ends: a -> b.")
        self.run_links(ends, line, ctx, env, scope, name)
        return []

    def link_targets(self, line, index, env, scope, tokens=None):
        """The ends after `->` at tokens[index] (the arrow)."""
        tokens = line.tokens if tokens is None else tokens
        ends = []
        while index < len(tokens):
            if tokens[index].kind != "ARROW":
                raise DslError(tokens[index].loc, "expected '->'.")
            end, index = self.read_end(tokens, index + 1, env, scope, None)
            ends.append(end)
        if not ends:
            raise DslError(line.loc, "expected a target after '->'.")
        return ends

    def run_links(self, ends, line, ctx, env, scope, name=None):
        ends = [end if isinstance(end, tuple) else (end, None, line.loc) for end in ends]
        if name is not None:
            if len(ends) != 2:
                raise DslError(name.loc, "a named link has two ends: a -> b as \"Name\".")
            self.run_named_link(ends[0], ends[1], name.value, ctx, name.loc)
            return
        for (from_id, from_pin, _), (to_id, to_pin, loc) in zip(ends, ends[1:]):
            ctx.graph.links.append((from_id, from_pin, to_id, to_pin, loc))

    def run_named_link(self, source, target, name, ctx, loc):
        """`a -> b as "Name"`: a connector the link goes into after a, and the connector of the same guid it comes out of
        before b (one for each name in a graph; every link of the name goes to the same place)."""
        if not name.strip():
            raise DslError(loc, "a named link needs a name.")
        graph = ctx.graph
        guid = jt.deterministic_guid("%s|connector|%s|%s" % (self.asset or "", graph.id, name))
        slug = re.sub(r"[^a-z0-9_]+", "_", name.lower()).strip("_") or "link"
        found = self.connections.get((graph.id, name))
        if found is None:
            out_id = self.unique_id("connector." + slug)
            out = Node(out_id, "connector", loc, graph)
            out.connection = name
            out.call_loc = self.call_loc(loc)
            out.ed = {"ConnectorGuid": guid, "ConnectorName": name}
            graph.nodes.append(out_id)
            self.nodes[out_id] = out
            graph.links.append((out_id, None, target[0], target[1], loc))
            self.connections[(graph.id, name)] = (out_id, target)
        elif (found[1][0], found[1][1]) != (target[0], target[1]):
            raise DslError(loc, "the link [%s] goes to [%s]; here it goes to [%s]. Links of one name go to one place." % (name, found[1][0], target[0]))
        in_id = self.unique_id("connector.%s.in" % slug)
        connector = Node(in_id, "connector", loc, graph)
        connector.connection = name
        connector.call_loc = self.call_loc(loc)
        connector.ed = {"Direction": "EGPD_Input", "ConnectorGuid": guid, "ConnectorName": name}
        graph.nodes.append(in_id)
        self.nodes[in_id] = connector
        graph.links.append((source[0], source[1], in_id, None, loc))

    def read_end(self, tokens, index, env, scope, ctx):
        """(id, pin or None, loc), next index. `start`, and in a sub graph `in` and `out`, are names of the graph's ends."""
        if index >= len(tokens):
            raise DslError(tokens[-1].loc, "expected a node id.")
        tok = tokens[index]
        if tok.kind != "NAME":
            raise DslError(tok.loc, "expected a node id, got %r." % tok.value)
        node_id = self.interpolate(tok.value, env, scope, tok.loc)
        if node_id not in ("start", "in", "out"):
            self.use("node", node_id, tok.loc)
        index += 1
        pin = None
        if index < len(tokens) and tokens[index].is_punct(":") and not tokens[index].space:
            pin, index = self.read_pin(tokens, index + 1, env, scope)
        return (node_id, pin, tok.loc), index

    def read_pin(self, tokens, index, env, scope):
        if index >= len(tokens) or tokens[index].kind not in ("NAME", "STRING", "NUMBER"):
            raise DslError(tokens[index - 1].loc, "expected a pin name after ':'.")
        tok = tokens[index]
        return self.interpolate(tok.value, env, scope, tok.loc) if tok.kind != "NUMBER" else tok.value, index + 1

    # --- control ------------------------------------------------------------------------------------------------------

    def run_if(self, line, ctx, env, scope):
        tokens = line.tokens
        if not tokens[-1].is_punct(":"):
            raise DslError(tokens[-1].loc, "an `if` line ends with ':'.")
        cursor = Cursor(tokens, line.loc, 1, len(tokens) - 1)
        result = self.condition(cursor, env, scope)
        if not cursor.at_end():
            raise DslError(cursor.peek().loc, "unexpected %r in the condition." % cursor.peek().value)
        if result:
            self.run_block(line.children, ctx, env, scope)
        return result

    def condition(self, cursor, env, scope):
        """`a or b`, `a and b`, `not a`, `(a)`, `$x`, `$x == value`, `has(Name)`, `last(Name)`."""
        result = self.condition_and(cursor, env, scope)
        while cursor.peek() is not None and cursor.peek().is_name("or"):
            cursor.next()
            right = self.condition_and(cursor, env, scope)
            result = result or right
        return result

    def condition_and(self, cursor, env, scope):
        result = self.condition_not(cursor, env, scope)
        while cursor.peek() is not None and cursor.peek().is_name("and"):
            cursor.next()
            right = self.condition_not(cursor, env, scope)
            result = result and right
        return result

    def condition_not(self, cursor, env, scope):
        tok = cursor.peek()
        if tok is None:
            raise DslError(cursor.end_loc(), "expected a condition.")
        if tok.is_name("not"):
            cursor.next()
            return not self.condition_not(cursor, env, scope)
        if tok.is_punct("("):
            cursor.next()
            result = self.condition(cursor, env, scope)
            cursor.expect_punct(")")
            return result
        if tok.kind == "NAME" and tok.value in ("has", "last") and cursor.peek(1) is not None and cursor.peek(1).is_punct("("):
            cursor.next()
            cursor.next()
            name = cursor.expect_name("an object or form name").value
            cursor.expect_punct(")")
            return self.block_test(tok.value, name, tok.loc)
        value = self.bind(parse_value(cursor), env, scope)
        if cursor.peek() is not None and cursor.peek().kind == "OP" and cursor.peek().value in ("==", "!="):
            op = cursor.next().value
            other = self.bind(parse_value(cursor), env, scope)
            same = self.json_of(value) == self.json_of(other)
            return same if op == "==" else not same
        return self.truthy(value)

    def block_test(self, test, name, loc):
        """has(Name): a line of the caller's block is a call of Name or a form Name. last(Name): its last line is."""
        frame = self.stack[-1] if self.stack else None
        if frame is None:
            raise DslError(loc, "%s(...) is used in an object body: it looks at the block under the call." % test)
        kinds = [self.line_kind(line, frame.caller_scope, (frame.scope_name, frame.captures)) for line in frame.block]
        if test == "has":
            return name in kinds
        return bool(kinds) and kinds[-1] == name

    def line_kind(self, line, scope, parent=None):
        """The object, class or form a line calls (for has/last), or None."""
        tokens = line.tokens
        if not tokens:
            return "operator" if getattr(line, "expr", None) is not None else None
        _, head = self.statement_head(tokens)
        if head < len(tokens) - 1 and tokens[head].kind == "NAME" and tokens[head + 1].is_punct("("):
            return tokens[head].value
        from . import forms
        return forms.line_form(self, line, scope, parent)

    def run_for(self, line, ctx, env, scope):
        tokens = line.tokens
        cursor = Cursor(tokens, line.loc, 1)
        names = [cursor.expect_name("a loop variable").value]
        if cursor.peek() is not None and cursor.peek().is_punct(","):
            cursor.next()
            names.append(cursor.expect_name("a loop variable").value)
        if not cursor.next().is_name("in"):
            raise DslError(line.loc, "expected `for x in $list:`.")
        source = self.bind(parse_value(cursor), env, scope)
        colon = cursor.next()
        if not colon.is_punct(":") or not cursor.at_end():
            raise DslError(colon.loc, "a `for` line ends with ':'.")
        for index, (key, item) in enumerate(self.iterate(source, line.loc)):
            inner = dict(env)
            if len(names) == 2:
                inner[names[0]] = key if key is not None else V("num", str(index), line.loc)
                inner[names[1]] = item
            else:
                inner[names[0]] = item
            self.run_block(line.children, ctx, inner, scope)
        return []

    # --- objects ---------------------------------------------------------------------------------------------------------

    def call_object(self, obj, line, name_tok, call_tok, positional, named, cursor, ctx, env, scope):
        if not cursor.at_end():
            raise DslError(cursor.peek().loc, "unexpected %r after the call." % cursor.peek().value)
        if any(frame.obj is obj for frame in self.stack):
            raise DslError(call_tok.loc, "object %s calls itself." % obj.name)
        if line.children and not obj.has_slot:
            raise DslError(line.children[0].loc, "object %s has no `slot`, so nothing can be written under it." % obj.name)
        written = self.written_id(name_tok, env, scope)
        args = self.bind_args(obj, positional, named, call_tok.loc, env, scope)
        made = self.expand(obj, written, args, line.children, env, scope, ctx, (name_tok or call_tok).loc,
                           captures={name: value for name, value, _ in named})
        if written is None:
            self.auto_ids.append((call_tok.loc, made))
        return []

    def expand(self, obj, written, args, block, caller_env, caller_scope, ctx, loc, scope_name=None, captures=None, slot_base=None):
        """Run the body of obj with args, its block going to its slot. written: the id the call names (or None)."""
        call_id = written or self.unnamed_id(ctx, obj.name)
        inner_id = call_id
        wrap = ctx.wrap
        if ctx.at_top() and (ctx.wrap is None or (written is not None and written != ctx.wrap["id"])):
            # At the top of a graph, the fragments a line makes go into one node (2.1), which takes the line's name. A named
            # call in an object body is a line of its own; an unnamed one, or `$id = ...`, adds to the node of the call.
            wrap = {"id": call_id, "loc": loc}
            if (self.assigns_id(obj) or self.single_line(obj)) and not self.makes_node(obj, caller_scope):
                inner_id = self.derive_id(call_id, obj.name)
        single = inner_id if self.single_line(obj) else None
        body_ctx = ctx.with_base(inner_id, single=single, wrap=wrap, body=inner_id)
        env = dict(args)
        env["id"] = V("word", inner_id, loc)
        frame = Frame(obj, inner_id, block, caller_env, caller_scope, loc)
        frame.slot_base = slot_base or call_id
        frame.caller_body = ctx.body
        frame.scope_name = scope_name or obj.name
        frame.captures = captures or {}
        self.stack.append(frame)
        self.reserved.append(self.named_ids(obj, inner_id))
        try:
            self.run_block(obj.body, body_ctx, env, obj.scope)
        finally:
            self.stack.pop()
            self.reserved.pop()
        if block and not frame.filled:
            raise DslError(block[0].loc, "object %s didn't take this block (its `slot` was not reached)." % obj.name)
        if obj.result_type is not None:
            self.made_names.setdefault(obj.result_type, set()).add(written or inner_id)
        return inner_id

    @staticmethod
    def named_ids(obj, inner_id):
        """The ids the body makes by name (`$id.wait = ...`)."""
        names = set()

        def visit(lines):
            for line in lines:
                tokens = line.tokens
                if len(tokens) > 1 and tokens[1].is_punct("=") and tokens[0].kind == "NAME" and tokens[0].value.startswith("$id"):
                    names.add(inner_id + tokens[0].value[3:])
                visit(line.children)
        visit(obj.body)
        return names

    @staticmethod
    def single_line(obj):
        """A body of one unnamed call: that line takes the call's id."""
        if len(obj.body) != 1:
            return False
        tokens = obj.body[0].tokens
        return len(tokens) > 1 and tokens[0].kind == "NAME" and tokens[1].is_punct("(")

    @staticmethod
    def assigns_id(obj):
        return any_line(obj.body, lambda line: len(line.tokens) > 1 and line.tokens[0].is_name("$id") and line.tokens[1].is_punct("="))

    def makes_node(self, obj, scope, seen=None):
        """Whether the `$id = X(...)` line of obj's body makes a node (then the call's name is that node)."""
        seen = seen or set()
        result = []

        def visit(lines):
            for line in lines:
                tokens = line.tokens
                head = None
                if len(tokens) > 3 and tokens[0].is_name("$id") and tokens[1].is_punct("=") and tokens[2].kind == "NAME" and tokens[3].is_punct("("):
                    head = tokens[2]
                elif self.single_line(obj) and line is obj.body[0]:
                    head = tokens[0]
                if len(tokens) > 2 and tokens[0].is_name("$id") and tokens[1].is_punct("=") and head is None:
                    result.append(True)   # `$id = <form line>`: the line is a node of its own
                    head = None
                if head is not None:
                    name = head.value
                    if name == "graph" or name in EDITOR_CALLS:
                        result.append(True)
                    elif name in obj.scope.objects:
                        result.append(True)   # a call makes its own node at the top
                    else:
                        try:
                            found = self.class_kind(name, scope, head.loc)
                        except DslError:
                            found = None
                        result.append(bool(found and found[1]))
                visit(line.children)

        visit(obj.body)
        return any(result)

    def fill_slot(self, line, ctx):
        frame = self.stack[-1] if self.stack else None
        if frame is None:
            raise DslError(line.loc, "`slot` is written in an object body.")
        if frame.filled:
            raise DslError(line.loc, "an object has one `slot`.")
        frame.filled = True
        if line.children:
            raise DslError(line.children[0].loc, "`slot` has nothing under it.")
        if not frame.block:
            return []
        # The block runs as the caller wrote it: with the caller's names, outside of this call. Its unnamed lines take
        # their ids from the call (`hello.text`), not from the insides of the object.
        saved = self.stack
        self.stack = saved[:-1]
        self.parents.append((frame.scope_name, frame.captures))
        try:
            self.run_block(frame.block, ctx.with_base(frame.slot_base, body=frame.caller_body), frame.caller_env, frame.caller_scope)
        finally:
            self.stack = saved
            self.parents.pop()
        return []

    def bind_args(self, obj, positional, named, loc, env, scope):
        """{param: bound V} for a call of obj. Defaults are bound in the object's file."""
        args = {}
        params = obj.params
        if len(positional) > len(params) and obj.rest is None:
            raise DslError(positional[len(params)].loc, "%s takes %d argument(s) by position: %s." % (obj.name, len(params), ", ".join(p.name for p in params) or "none"))
        for param, value in zip(params, positional):
            self.arg_names.append((value.loc, param.name))
            args[param.name] = (self.bind(value, env, scope), value.loc)
        if obj.rest is not None:
            extra = positional[len(params):]
            args[obj.rest.name] = (V("array", [self.bind(value, env, scope) for value in extra], loc), loc)
        names = {p.name: p for p in params}
        for name, value, value_loc in named:
            if name not in names:
                close = difflib.get_close_matches(name, list(names), n=1, cutoff=0.6)
                raise DslError(value_loc, "%s has no parameter [%s].%s" % (obj.name, name, " Did you mean [%s]?" % close[0] if close else ""))
            if name in args:
                raise DslError(value_loc, "[%s] is given twice." % name)
            args[name] = (self.bind(value, env, scope), value_loc)
        result = {}
        for param in params:
            if param.name in args:
                value, value_loc = args[param.name]
            elif param.default is not None:
                value, value_loc = self.bind(param.default, {}, obj.scope), loc
                base = (param.type or "").split("<", 1)[0]
                if value.kind == "word" and base in self.made_names and not self.default_is_made(base, value.value):
                    # A default name the document doesn't make (ex, no `players = Players()`): the property is not written.
                    self.late_defaults.append((base, value.value, loc))
                    value = V("none", None, loc)
            else:
                raise DslError(loc, "%s needs [%s]." % (obj.name, param.name), code="missing-argument", data={"object": obj.name, "param": param.name})
            result[param.name] = self.check_type(value, param.type, obj, param, value_loc)
        if obj.rest is not None:
            value, value_loc = args[obj.rest.name]
            if obj.rest.type is not None:
                value = V("array", [self.check_type(item, obj.rest.type, obj, obj.rest, item.loc) for item in value.value], value.loc)
            result[obj.rest.name] = value
        return result

    def default_is_made(self, type_, name):
        return name in self.made_names.get(type_, ())

    def check_type(self, value, type_, obj, param, loc):
        if type_ is None or type_ == "any" or value.kind == "none":
            return value
        base = type_.split("<", 1)[0]
        if base != "list" and value.kind == "array" and len(value.value) == 1:
            value = value.value[0]   # one of a list (`parent.who` of `robot:`)
        what = "%s(%s)" % (obj.name, param.name)
        if base == "list":
            if value.kind != "array":
                value = V("array", [value], value.loc)
            inner = type_[5:-1]
            return V("array", [self.check_type(item, inner, obj, param, item.loc) for item in value.value], value.loc)
        if base == "map":
            if value.kind != "map":
                raise DslError(loc, "%s takes a map {key: value}." % what)
            return value
        if base == "text":
            if value.kind not in ("str",):
                raise DslError(loc, "%s takes a text in quotes." % what)
            return value
        if base == "number":
            if value.kind != "num":
                raise DslError(loc, "%s takes a number." % what)
            return value
        if base == "bool":
            if value.kind != "bool":
                raise DslError(loc, "%s takes true or false." % what)
            return value
        if base == "route":
            if value.kind != "route":
                raise DslError(loc, "%s takes who -> to." % what)
            return value
        if base in ("node", "name", "tag", "enum"):
            if value.kind not in ("word", "str") and not (value.kind == "ref" and base == "node"):
                raise DslError(loc, "%s takes a %s." % (what, base))
            if value.kind == "ref":
                return value.value
            return value
        if base == "asset":
            return self.asset_value(value, type_[6:-1] if "<" in type_ else None, loc, obj.scope, what)
        if base == "actor":
            return value
        if base in self.made_names or base == "participant":
            # A name an object with `-> type` makes (`style`, `participant`): checked when everything is made.
            if value.kind != "word":
                raise DslError(loc, "%s takes the name of a %s." % (what, base))
            self.checks.append((base, value.value, value.loc))
            return value
        return value

    def asset_value(self, value, type_, loc, scope, what):
        """A path, or a short name by the document's `assets` folder of the type (A6)."""
        if value.kind == "path":
            return value
        if value.kind == "word" and type_:
            folder = self.files[self.main].assets.get(type_) if self.main in self.files else None
            if folder is None:
                raise DslError(value.loc, "%s takes a %s asset: write its path, or declare its folder with `assets %s = /Folder`." % (what, type_, type_))
            return V("path", "%s/%s" % (folder, value.value), value.loc)
        if value.kind == "str":
            self.messages.warning(value.loc, "%s takes an asset path; a string in quotes is not read as one." % what)
            return value
        raise DslError(loc, "%s takes an asset path." % what)

    def value_function(self, name, args, loc):
        """A value function a value form's result calls (2.3.3), with computed numbers."""
        if name not in VALUE_FUNCTIONS:
            raise DslError(loc, "[%s] is not a value function. Value functions: %s." % (name, ", ".join(sorted(VALUE_FUNCTIONS))))
        from .forms import to_value
        return V("call", name, loc, ([to_value(arg, loc) for arg in args], []))

    def value_call(self, value, prop):
        """The JSON of a value function: Vector, Rotator, Transform, LinearColor, LinearColor.FromSRGB, Color (2.1)."""
        name = value.value
        positional, named = value.extra
        if name not in VALUE_FUNCTIONS:
            raise DslError(value.loc, "%s(...) is not a value. Value functions: %s." % (name, ", ".join(sorted(VALUE_FUNCTIONS))))
        if named:
            raise DslError(named[0][2], "%s takes its values by position." % name)
        low, high = VALUE_FUNCTIONS[name]
        if not low <= len(positional) <= high:
            raise DslError(value.loc, "%s takes %s values." % (name, low if low == high else "%d to %d" % (low, high)))
        struct = (prop or {}).get("struct") or ""
        if name == "Transform":
            location = self.value_call_or(positional[0], "Vector", value.loc)
            rotation = positional[1] if len(positional) > 1 else V("call", "Rotator", value.loc, ([V("num", "0", value.loc)] * 3, []))
            scale = positional[2] if len(positional) > 2 else V("call", "Vector", value.loc, ([V("num", "1", value.loc)] * 3, []))
            return {"Rotation": self.value_call(self.value_call_or(rotation, "Rotator", value.loc), {"struct": ".Quat"}),
                    "Translation": self.value_call(location, None),
                    "Scale3D": self.value_call(self.value_call_or(scale, "Vector", value.loc), None)}
        numbers = [self.number_of(item) for item in positional]
        if name == "Vector":
            return dict(zip(("X", "Y", "Z"), (jt.RawNumber(number_text(n)) for n in numbers)))
        if name == "Rotator":
            pitch, yaw, roll = numbers
            if struct.endswith(".Quat"):
                return dict(zip(("X", "Y", "Z", "W"), (jt.RawNumber(number_text(n)) for n in rotator_quat(pitch, yaw, roll))))
            return {"Pitch": jt.RawNumber(number_text(pitch)), "Yaw": jt.RawNumber(number_text(yaw)), "Roll": jt.RawNumber(number_text(roll))}
        if name == "LinearColor":
            channels = numbers + [1.0] * (4 - len(numbers))
            return dict(zip(("R", "G", "B", "A"), (jt.RawNumber(number_text(n)) for n in channels)))
        if name == "LinearColor.FromSRGB":
            rgb = [srgb_to_linear(n / 255.0) for n in numbers[:3]]
            alpha = numbers[3] / 255.0 if len(numbers) > 3 else 1.0
            return dict(zip(("R", "G", "B", "A"), (jt.RawNumber(number_text(n)) for n in rgb + [alpha])))
        channels = [int(round(n)) for n in numbers] + [255] * (4 - len(numbers))   # Color: bytes
        return dict(zip(("R", "G", "B", "A"), channels))

    @staticmethod
    def value_call_or(value, name, loc):
        if value.kind == "call":
            return value
        if value.kind == "array":
            return V("call", name, loc, (value.value, []))
        raise DslError(value.loc, "expected %s(...)." % name)

    @staticmethod
    def number_of(value):
        if value.kind != "num":
            raise DslError(value.loc, "expected a number.")
        return float(value.value)

    # --- resolving against the catalog --------------------------------------------------------------------------------

    def resolve_named(self, name, table, loc, what):
        if name in table:
            return name
        lowered = name.lower()
        matches = [path for path in table if path.rsplit(".", 1)[-1].lower() in (lowered, lowered + "_c", "f" + lowered)]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise DslError(loc, "unknown %s [%s]." % (what, name))
        raise DslError(loc, "[%s] is the name of several %ss (%s). Write the path." % (name, what, ", ".join(matches)))

    def asset_folder(self, class_path):
        scope = self.files.get(self.main)
        if not isinstance(scope, FileScope):
            return None
        return scope.assets.get(class_path.rsplit(".", 1)[-1])

    def json_of(self, value):
        """The JSON of a value without a property type (ed {...}, comparisons)."""
        return self.resolve(value, None)

    def resolve(self, value, prop):
        kind = prop.get("type") if prop else None
        if prop and prop.get("fixedSize", 1) > 1 and value.kind == "array":
            element = dict(prop)
            del element["fixedSize"]
            return [self.resolve(item, element) for item in value.value]
        vk = value.kind
        if vk == "null":
            return None
        if vk == "bool":
            return value.value
        if vk == "num":
            return jt.RawNumber(value.value)
        if vk == "str":
            if value.extra and kind == "text":
                text = {"$text": value.value}
                if value.extra.get("ns"):
                    text["ns"] = value.extra["ns"]
                text["key"] = value.extra["key"]
                return text
            if value.extra:
                raise DslError(value.loc, "a text key (#KEY) is written only on text properties.")
            if kind == "text":
                return KeylessText(value.value, value.loc)
            if kind in ("softObject", "object", "softClass", "class") and not value.value.startswith("/") and value.value:
                self.messages.warning(value.loc, "this property takes an asset path; \"%s\" in quotes is not one (A12)." % value.value)
            return value.value
        if vk == "word" and kind in ("softObject", "object", "softClass", "class") and prop.get("class"):
            folder = self.asset_folder(prop["class"])
            if folder is not None:
                return expand_path("%s/%s" % (folder, value.value))   # `assets LevelSequence = /Folder` (A6)
        if vk in ("word", "path"):
            return expand_path(value.value) if vk == "path" and kind not in ("string", "name", "text") else value.value
        if vk == "ref":
            self.use("node", value.value.value, value.value.loc)
            reference = {"$node": value.value.value}
            if kind == "struct" and (prop.get("struct") or "").endswith(".JointNodePointer"):
                return {"Node": reference}
            return reference
        if vk == "array":
            element = prop.get("element") if kind in ("array", "set") else None
            if kind == "gameplayTagContainer":
                element = {"type": "gameplayTag"}
            return [self.resolve(item, element) for item in value.value]
        if vk == "map":
            return self.resolve_map(value, prop if kind == "map" else None)
        if vk == "object":
            return self.resolve_object(value, prop)
        if vk == "route":
            raise DslError(value.loc, "who -> to is a value for an object parameter, not a property.")
        if vk == "call":
            return self.value_call(value, prop)
        if vk == "none":
            return None
        raise DslError(value.loc, "this value can't be written here.")

    def resolve_map(self, value, prop):
        if prop is None:
            result = {}
            for key, item in value.value:
                if key.kind not in ("str", "word", "num"):
                    raise DslError(key.loc, "a key of {...} is a name, a string or a number here.")
                result[key.value] = self.resolve(item, None)
            return result
        key_prop, value_prop = prop.get("key") or {}, prop.get("value") or {}
        resolved = [(self.resolve(key, key_prop), self.resolve(item, value_prop)) for key, item in value.value]
        if all(isinstance(key, str) for key, _ in resolved) and key_prop.get("type") in ("string", "name", "gameplayTag", "enum", None):
            return {key: item for key, item in resolved}
        return [{"key": key, "value": item} for key, item in resolved]

    def resolve_object(self, value, prop):
        kind = prop.get("type") if prop else None
        struct_path = prop.get("struct") if kind == "struct" else None
        if struct_path is None and kind != "instanced":
            try:
                struct_path = self.resolve_named(value.value, self.catalog.structs, value.loc, "struct")
            except DslError:
                struct_path = None
        if struct_path is not None:
            short = struct_path.rsplit(".", 1)[-1].lower()
            if value.value.lower() not in (short, "f" + short) and kind == "struct":
                raise DslError(value.loc, "[%s] is not the struct of this property (%s)." % (value.value, struct_path.rsplit(".", 1)[-1]))
            fields = {field["name"]: field for field in self.catalog.structs.get(struct_path, {}).get("fields", [])}
            return self.resolve_assignments(value.extra, fields, value.value)
        class_path = self.resolve_named(value.value, self.catalog.objects, value.loc, "instanced object class")
        properties = {entry["name"]: entry for entry in self.catalog.objects[class_path].get("properties", [])}
        result = {"$class": class_path}
        result.update(self.resolve_assignments(value.extra, properties, value.value))
        return result

    def resolve_assignments(self, assignments, properties, owner):
        result = {}
        for name, value, loc in assignments:
            if value.kind == "none":
                continue
            prop = properties.get(name)
            if prop is None:
                close = difflib.get_close_matches(name, list(properties), n=1, cutoff=0.6)
                raise DslError(loc, "%s has no editable property [%s].%s" % (owner, name, " Did you mean [%s]?" % close[0] if close else ""),
                               code="unknown-property", data={"owner": owner, "name": name})
            if name in result:
                raise DslError(loc, "[%s] is set twice." % name)
            result[name] = self.resolve(value, prop)
        return result

    # --- emit ----------------------------------------------------------------------------------------------------------

    def node_json(self, node):
        if node.kind in ("connector", "reroute", "comment"):
            result = {"id": node.id, "kind": node.kind}
        elif node.kind == "composite":
            result = {"id": node.id, "kind": "composite", "graph": node.subgraph.id, "pins": node.pins}
        elif node.kind == "tunnel":
            return {"id": node.id, "kind": "tunnel", "tunnel": node.tunnel}
        else:
            name, loc, scope = node.class_name
            if scope is None:
                found = self.class_kind(name, None, loc)
                if found is None:
                    raise DslError(loc, "the catalog has no [%s]." % name)
                path = found[0]
            else:
                path = name
            node.class_path = path
            entry = self.catalog.classes[path]
            result = {"id": node.id, "class": path}
            properties = {prop["name"]: prop for prop in entry.get("properties", [])}
            props = self.resolve_assignments(node.props, properties, path.rsplit(".", 1)[-1])
            if props:
                result["props"] = props
        if node.comment is not None:
            result["comment"] = node.comment
        if node.wraps is not None:
            for wrapped in node.wraps:
                other = self.nodes.get(wrapped)
                if other is None or other.graph is not node.graph or not other.is_top or other.kind == "comment":
                    raise DslError(node.loc, "[%s] goes around [%s], which is not a node at the top of its graph." % (node.id, wrapped))
            result["wraps"] = list(node.wraps)
        if node.ed is not None:
            result["ed"] = node.ed
        if node.layout is not None:
            result["layout"] = node.layout
        fragments = []
        for fragment in node.fragments:
            try:
                fragments.append(self.node_json(fragment))
            except DslError as error:
                self.messages.report(error)
        if fragments:
            result["fragments"] = fragments
        return result

    def pins_of(self, node_id, direction, graph):
        """The pins a node has when it is placed (the catalog's), for links that don't name the pin."""
        if node_id == MANAGER_ID:
            return ["Start"] if direction == "output" else []
        node = self.nodes.get(node_id)
        if node is None:
            return None
        if node.kind == "composite":
            return node.pins["in" if direction == "input" else "out"]
        if node.kind == "tunnel":
            composite = graph.owner
            if node.tunnel == "entry":
                return composite.pins["in"] if direction == "output" else []
            return composite.pins["out"] if direction == "input" else []
        if node.kind in ("connector", "reroute"):
            return ["In"] if direction == "input" else ["Out"]
        if node.class_path is None:
            return None
        return [pin["name"] for pin in self.catalog.classes[node.class_path].get("pins", []) if pin["direction"] == direction]

    def link_end(self, node_id, pin, direction, graph, loc):
        if node_id == "start":
            if graph is not self.root:
                raise DslError(loc, "`start` is the manager's pin; in a sub graph, the way in is `in`.")
            if direction == "input":
                raise DslError(loc, "nothing links into start.")
            node_id = MANAGER_ID
        elif node_id in ("in", "out") and graph.owner is not None:
            if (node_id == "in") != (direction == "output"):
                raise DslError(loc, "`in` is where the sub graph starts (a link goes out of it); `out` is where it ends (links go into it).")
            node_id = graph.entry if node_id == "in" else graph.exit
        elif node_id == MANAGER_ID:
            pass
        elif node_id not in self.nodes:
            raise DslError(loc, "unknown node [%s]." % node_id, code="unknown-node", data={"name": node_id})
        else:
            node = self.nodes[node_id]
            top = node
            while top.parent is not None:
                top = top.parent
            if top.graph is not graph and node.kind != "tunnel":
                raise DslError(loc, "[%s] is in another graph (%s); a link stays in one graph." % (node_id, top.graph.id))
            if direction == "input" and not node.is_top:
                self.messages.warning(loc, "[%s] is a fragment; links go into nodes." % node_id)
        if pin is None:
            pins = self.pins_of(node_id, direction, graph)
            if pins is None or len(pins) != 1:
                raise DslError(loc, "[%s] has %s %s pins; name the pin: `%s:<pin>`." % (
                    node_id, len(pins) if pins else "no default", direction, node_id))
            pin = pins[0]
        return node_id, pin

    def one_link_per_pin(self, resolved):
        """A Joint output pin holds one link: the editor keeps the last one made. A link the paragraph rule makes gives
        way to one the document writes from the same pin (`dodge -> out:Won` elsewhere); two written links are an error."""
        written = {(link["from"], link["fromPin"]) for link, paragraph, _ in resolved if not paragraph}
        kept, seen = [], {}
        for link, paragraph, loc in resolved:
            pin = (link["from"], link["fromPin"])
            if paragraph and pin in written:
                continue
            if pin in seen:
                self.messages.error(loc, "[%s]:%s links to [%s] and to [%s]. An output pin holds one link: link one node, and "
                                    "go on from it." % (link["from"], link["fromPin"], seen[pin], link["to"]),
                                    code="one-link-per-pin")
                continue
            seen[pin] = link["to"]
            kept.append(link)
        return kept

    def emit(self):
        for type_, name, loc in self.checks:
            if name not in self.made_names.get(type_, ()):
                self.messages.error(loc, "[%s] is not a %s: no object that makes a %s is called with that name." % (name, type_, type_),
                                    code="unknown-name", data={"type": type_, "name": name})
        for type_, name, loc in self.late_defaults:
            if name in self.made_names.get(type_, ()):
                self.messages.warning(loc, "[%s] is made after this line, so this line doesn't use it. Make it first (in the `manager` block at the top)." % name)
        manager = {"id": MANAGER_ID, "kind": "manager"}
        for field in ("ed", "layout"):
            if getattr(self.manager, field) is not None:
                manager[field] = getattr(self.manager, field)
        fragments = []
        for fragment in self.manager.fragments:
            try:
                fragments.append(self.node_json(fragment))
            except DslError as error:
                self.messages.report(error)
        if fragments:
            manager["fragments"] = fragments

        graphs = []
        for graph in self.graphs:
            nodes = [manager] if graph is self.root else [self.node_json(self.nodes[graph.entry]), self.node_json(self.nodes[graph.exit])]
            for node_id in graph.nodes:
                try:
                    nodes.append(self.node_json(self.nodes[node_id]))
                except DslError as error:
                    self.messages.report(error)
            graphs.append((graph, nodes))

        result = []
        for graph, nodes in graphs:
            start_name = "start" if graph is self.root else "in"
            starts = [link for link in graph.links if link[0] in (start_name, MANAGER_ID if graph is self.root else graph.entry)]
            links = list(graph.links)
            if not starts and graph.first_flow is not None and (graph is self.root or len(graph.owner.pins["in"]) == 1):
                links.insert(0, (start_name, None, graph.first_flow[0], None, graph.first_flow[1]))
            resolved = []   # (link JSON, made by the paragraph rule, loc)
            for item in links:
                from_id, from_pin, to_id, to_pin, loc = item[:5]
                try:
                    from_id, from_pin = self.link_end(from_id, from_pin, "output", graph, loc)
                    to_id, to_pin = self.link_end(to_id, to_pin, "input", graph, loc)
                    link = {"from": from_id, "fromPin": from_pin, "to": to_id, "toPin": to_pin}
                    if all(link != other for other, _, _ in resolved):
                        resolved.append((link, id(item) in self.paragraph_links, loc))
                except DslError as error:
                    self.messages.report(error)
            result.append({"id": graph.id, "nodes": nodes, "links": self.one_link_per_pin(resolved)})

        document = {"format": jt.FORMAT_NAME, "version": jt.RawNumber(str(jt.FORMAT_VERSION)), "asset": self.asset}
        if self.doc_props:
            props = {}
            for name, value, loc in self.doc_props:
                try:
                    props[name] = self.resolve(value, None)
                except DslError as error:
                    self.messages.report(error)
            document["props"] = props
        document["graphs"] = result
        return document


def _split_op(tok):
    from .lexer import Tok
    loc = Loc(tok.loc.file, tok.loc.line, tok.loc.col + 1)
    return Tok("OP", tok.value[1:], loc, False)


VALUE_FUNCTIONS = {"Vector": (3, 3), "Rotator": (3, 3), "Transform": (1, 3), "LinearColor": (3, 4),
                   "LinearColor.FromSRGB": (3, 4), "Color": (3, 4)}


def number_text(number):
    """Up to 9 significant digits, without a trailing .0: what UE writes for floats."""
    if abs(number) < 5e-10:
        return "0"
    text = format(number, ".9g")
    if "e" in text:
        text = format(number, ".12f").rstrip("0").rstrip(".")
    return text


def rotator_quat(pitch, yaw, roll):
    """FRotator::Quaternion."""
    import math
    half = math.pi / 360.0
    sp, cp = math.sin(pitch * half), math.cos(pitch * half)
    sy, cy = math.sin(yaw * half), math.cos(yaw * half)
    sr, cr = math.sin(roll * half), math.cos(roll * half)
    return (cr * sp * sy - sr * cp * cy, -cr * sp * cy - sr * cp * sy, cr * cp * sy - sr * sp * cy, cr * cp * cy + sr * sp * sy)


def srgb_to_linear(channel):
    return channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4


def expand_path(path):
    """`/P/N` is `/P/N.N`; `/Game/Maps/Map:Actor` is `/Game/Maps/Map.Map:PersistentLevel.Actor` (2.1)."""
    if not path.startswith("/") or path.startswith("/Script/"):
        return path
    actor = None
    if ":" in path:
        path, actor = path.split(":", 1)
    last = path.rsplit("/", 1)[-1]
    if "." not in last and last:
        path = "%s.%s" % (path, last)
    if actor is not None:
        if "." in actor or actor.startswith("PersistentLevel"):
            return "%s:%s" % (path, actor)
        return "%s:PersistentLevel.%s" % (path, actor)
    return path


def vocabulary_folders(path):
    """The vocabulary folders of the project's plugins (Plugins/<plugin>/JointScripts/_dsl, also one folder deeper), then
    the one that comes with this compiler (JointDSL/JointScripts/_dsl)."""
    import glob
    found = []
    root = project_root(path)
    if root is not None:
        for pattern in (("Plugins", "*", "JointScripts", DSL_FOLDER), ("Plugins", "*", "*", "JointScripts", DSL_FOLDER)):
            found.extend(sorted(glob.glob(os.path.join(root, *pattern))))
    found.append(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "JointScripts", DSL_FOLDER))
    folders = []
    for folder in found:
        folder = os.path.normpath(folder)
        if os.path.isdir(folder) and folder not in folders:
            folders.append(folder)
    return folders


def project_root(path):
    """The folder with the .uproject above path, or None."""
    directory = os.path.abspath(path) if os.path.isdir(path) else os.path.dirname(os.path.abspath(path))
    while True:
        try:
            if any(name.lower().endswith(".uproject") for name in os.listdir(directory)):
                return directory
        except OSError:
            pass
        parent = os.path.dirname(directory)
        if parent == directory:
            return None
        directory = parent
