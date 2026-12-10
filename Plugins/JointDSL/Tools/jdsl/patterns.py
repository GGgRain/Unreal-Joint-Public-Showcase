"""Patterns of vocabulary objects, for converting graphs back to calls (Docs/JointDslGrammar.md 4.1 step 2).

An object is expanded with markers in place of its arguments. Every condition of its body that depends on a marker (or on
the block under the call: has/last) is a decision; each path of decisions is one variant. A variant is what the object
makes then, as joint-text JSON with markers in it:

- `{"$marker": "text"}`: the value of a parameter; `"\\x01name\\x01"` inside a string (an id, a pin, a path).
- `{"$repeat": ...}`: a list made by `for x in $list`, each item like the pattern; markers in it end in `[]`.
- `{"$slot": true}`: where the block under the call goes.
"""

import copy

from .compiler import Compiler, Ctx, FileScope, Frame, Graph, Node, MANAGER_ID
from .messages import DslError, Loc, Messages
from .values import V

MARK = "\x01"


def marker_text(name):
    return MARK + name + MARK


class Decided(Exception):
    pass


class Oracle:
    """The answers to the decisions of one expansion; a decision not given yet is False and recorded."""

    def __init__(self, forced):
        self.forced = dict(forced)
        self.path = []

    def ask(self, key):
        for name, answer in self.path:
            if name == key:
                return answer
        answer = self.forced.get(key, False)
        self.path.append((key, answer))
        return answer


# The block of the object a pattern expands: its slot becomes a slot node.
SLOT_BLOCK = [object()]


class Variant:
    def __init__(self, obj, kind, nodes, links, decisions):
        self.obj = obj
        self.kind = kind            # "fragments" or "nodes"
        self.nodes = nodes          # JSON nodes (fragments, or top level nodes), with markers
        self.links = links          # [(from, pin, to, to pin or None, repeat)]
        self.decisions = decisions  # {key: answer}

    def given(self, param):
        return self.decisions.get("given:" + param, False)

    def block_tests(self):
        return {key: answer for key, answer in self.decisions.items() if key.startswith(("has:", "last:"))}

    def truthy_tests(self):
        return {key[len("truthy:"):]: answer for key, answer in self.decisions.items() if key.startswith("truthy:")}


class PatternCompiler(Compiler):
    """A compiler that expands objects with markers instead of arguments."""

    def __init__(self, catalog):
        super().__init__(catalog, Messages())
        self.oracle = None
        self.repeat_links = 0

    # --- markers ---------------------------------------------------------------------------------------------------

    def check_id(self, node_id, loc):
        if node_id in self.nodes:
            raise DslError(loc, "[%s] twice." % node_id)

    def text_of(self, value, loc):
        if value.kind == "marker":
            return marker_text(value.value)
        return super().text_of(value, loc)

    def attribute(self, value, attr, loc):
        if value.kind == "marker":
            return V("marker", value.value + "." + attr, loc, value.extra)
        return super().attribute(value, attr, loc)

    def truthy(self, value):
        if value is not None and value.kind == "marker":
            return self.oracle.ask("truthy:" + value.value)
        return Compiler.truthy(value)

    def bind(self, value, env, scope):
        if value.kind == "ref":
            target = self.bind(value.value, env, scope)
            if target.kind == "marker":
                return V("ref", V("word", marker_text(target.value), value.loc), value.loc)
        if value.kind == "each":
            index_name, variable, source, body = value.value
            items = self.bind(source, env, scope)
            if items.kind == "marker":
                inner = dict(env)
                inner[variable] = V("marker", items.value + "[]", value.loc)
                if index_name:
                    inner[index_name] = V("marker", items.value + "#", value.loc)
                return V("array", [self.bind(body, inner, scope)], value.loc, "repeat")
        if value.kind == "marker":
            return value
        if value.kind == "array" and value.extra == "repeat":
            return value
        return super().bind(value, env, scope)

    def default_is_made(self, type_, name):
        return self.oracle.ask("made:" + name)

    def check_type(self, value, type_, obj, param, loc):
        if value.kind == "marker":
            return value
        return super().check_type(value, type_, obj, param, loc)

    def block_test(self, test, name, loc):
        if self.stack and self.stack[-1].block is not SLOT_BLOCK:
            return super().block_test(test, name, loc)
        return self.oracle.ask("%s:%s" % (test, name))

    def fill_slot(self, line, ctx):
        frame = self.stack[-1]
        if frame.block is not SLOT_BLOCK:
            # An object the pattern calls with a block of its own: the block is part of the pattern.
            return super().fill_slot(line, ctx)
        if frame.filled:
            raise DslError(line.loc, "an object has one `slot`.")
        frame.filled = True
        node = Node(marker_text("slot"), "slot", line.loc, ctx.graph)
        if ctx.kind in ("block", "manager"):
            node.parent = ctx.owner
            ctx.owner.fragments.append(node)
        else:
            ctx.graph.nodes.append(node.id)
        self.nodes[node.id] = node
        return []

    def run_for(self, line, ctx, env, scope):
        from .values import Cursor, parse_value
        cursor = Cursor(line.tokens, line.loc, 1)
        names = [cursor.expect_name().value]
        if cursor.peek() is not None and cursor.peek().is_punct(","):
            cursor.next()
            names.append(cursor.expect_name().value)
        cursor.next()  # in
        source = self.bind(parse_value(cursor), env, scope)
        if source.kind != "marker":
            return super().run_for(line, ctx, env, scope)
        inner = dict(env)
        if len(names) == 2:
            inner[names[0]] = V("marker", source.value + "#", line.loc)
            inner[names[1]] = V("marker", source.value + "[]", line.loc)
        else:
            inner[names[0]] = V("marker", source.value + "[]", line.loc)
        before = len(ctx.graph.links)
        self.repeat_links += 1
        try:
            self.run_block(line.children, ctx, inner, scope)
        finally:
            self.repeat_links -= 1
        ctx.graph.links[before:] = [link + ("repeat",) for link in ctx.graph.links[before:]]
        return []

    def resolve(self, value, prop):
        if value.kind == "marker":
            return {"$marker": value.value}
        if value.kind == "array" and value.extra == "repeat":
            element = prop.get("element") if prop and prop.get("type") in ("array", "set") else None
            return {"$repeat": self.resolve(value.value[0], element)}
        return super().resolve(value, prop)

    def node_json(self, node):
        if node.kind == "slot":
            return {"id": node.id, "$slot": True}
        return super().node_json(node)

    def asset_value(self, value, type_, loc, scope, what):
        return value if value.kind in ("marker", "path", "word") else super().asset_value(value, type_, loc, scope, what)

    # --- expanding ---------------------------------------------------------------------------------------------------

    def variants(self, obj, scope, limit=256):
        """Every variant of obj (deduplicated)."""
        found = []
        seen = set()
        queue = [{}]
        runs = 0
        while queue and runs < limit:
            forced = queue.pop(0)
            runs += 1
            self.oracle = Oracle(forced)
            try:
                variant = self.expand_once(obj, scope)
            except DslError:
                variant = None
            path = self.oracle.path
            for index, (key, answer) in enumerate(path):
                if key in forced or answer:
                    continue
                branch = dict(path[:index])
                branch[key] = True
                queue.append(branch)
            if variant is None:
                continue
            # Variants that make the same nodes under other block tests stay apart: the tests are what a block is
            # checked against (no wait: the block has a Choice, or it ends with Wait).
            signature = repr((variant.nodes, variant.links, sorted(variant.block_tests().items())))
            if signature in seen:
                continue
            seen.add(signature)
            found.append(variant)
        return found

    def reset(self):
        self.nodes = {}
        self.root = Graph("root")
        self.graphs = [self.root]
        self.manager = Node(MANAGER_ID, "manager", None, None)
        self.derived = {}
        self.reserved = []
        self.stack = []
        self.parents = []
        self.checks = []
        self.late_defaults = []
        self.made_names = {type_: set() for type_ in self.made_names}
        self.paragraph_links = set()

    def expand_once(self, obj, scope):
        self.reset()
        loc = obj.loc
        args = {}
        for param in obj.params:
            if param.default is not None and not self.oracle.ask("given:" + param.name):
                value = self.bind(param.default, {}, obj.scope)
                base = (param.type or "").split("<", 1)[0]
                if value.kind == "word" and base in self.made_names and not self.default_is_made(base, value.value):
                    value = V("none", None, loc)
                args[param.name] = value
            else:
                args[param.name] = V("marker", param.name, loc, param.type)
        if obj.rest is not None:
            args[obj.rest.name] = V("marker", obj.rest.name, loc, obj.rest.type)
        makes_node = self.makes_node(obj, scope)
        call_id = marker_text("id")
        block = SLOT_BLOCK if obj.has_slot else []
        if makes_node:
            ctx = Ctx("top", self.root, base=None)
        else:
            owner = Node(marker_text("owner"), "fragment", loc, self.root)
            self.nodes[owner.id] = owner
            ctx = Ctx("block", self.root, owner, base=owner.id)
        self.expand(obj, call_id, args, block, {}, scope, ctx, loc)
        if makes_node:
            nodes = [self.node_json(self.nodes[node_id]) for node_id in self.root.nodes]
            kind = "nodes"
        else:
            nodes = [self.node_json(fragment) for fragment in ctx.owner.fragments]
            kind = "fragments"
        links = []
        for link in self.root.links:
            # A link written twice (the paragraph rule and an explicit one) is one link, as when compiled.
            item = (link[0], link[1], link[2], link[3], len(link) > 5 and link[5] == "repeat")
            if item not in links:
                links.append(item)
        return Variant(obj, kind, nodes, links, dict(self.oracle.path))


def object_variants(catalog, scope):
    """{object name: [Variant]} for the objects a file scope sees."""
    compiler = PatternCompiler(catalog)
    compiler.made_names = {obj.result_type: set() for obj in scope.objects.values() if obj.result_type}
    compiler.made_names.setdefault("participant", set())
    compiler.files = {scope.path: scope}
    compiler.main = scope.path
    result = {}
    for name, obj in scope.objects.items():
        try:
            result[name] = compiler.variants(obj, scope)
        except (DslError, RecursionError):
            result[name] = []
    return result
