"""Convert a joint-text document to the third edition (Docs/JointDslGrammar.md 4.1 step 2, I6).

1. The objects of the vocabularies are expanded to patterns (patterns.py).
2. The fragments of the graph are matched to the patterns, in order; a match is a call, written as a form of the
   vocabulary when one fits. What no pattern matches is written in Joint's own grammar (layer 1).
3. Names come from the content: the first words of a node's text, a participant's tag, and the default names of the
   vocabulary (`style`, `players`) for the nodes its defaults use.
4. The text is compiled again and compared with the document (compare.py). Nodes that differ are written in layer 1,
   then the whole graph when that doesn't help either.
"""

import copy
import json
import re

import joint_text as jt

from . import compare as cmp
from . import writer as wr
from .compiler import FOUNDATION, lower_name
from .forms import Cap, Opt, parse_result_value, walk_caps
from .patterns import MARK, object_variants
from .values import Cursor

WORD = re.compile(r"[A-Za-z][A-Za-z0-9]*")
BARE_PATH = wr.BARE_PATH
BARE_WORD = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")
ID_MARK = MARK + "id" + MARK


def short(path):
    return cmp.short(path)


def plain(value):
    return cmp.plain(value)


# ---------------------------------------------------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------------------------------------------------

class State:
    def __init__(self):
        self.bind = {}       # marker -> JSON value (a list for markers ending in [] or #)
        self.ids = {}        # pattern id -> actual id
        self.names = {}      # actual id -> the name the vocabulary's defaults give it (`style`)
        self.deferred = []   # (pattern id, actual id): references to the pattern's own nodes
        self.slot = None     # the actual fragments the slot holds
        self.links = set()   # indexes of the actual links the pattern makes
        self.index = None    # the position in a repeat being matched: items of [] and # markers are bound by it

    def copy(self):
        other = State()
        other.bind = {key: (list(value) if isinstance(value, list) and (key.endswith("[]") or key.endswith("#")) else value)
                      for key, value in self.bind.items()}
        other.ids = dict(self.ids)
        other.names = dict(self.names)
        other.deferred = list(self.deferred)
        other.slot = self.slot
        other.links = set(self.links)
        other.index = self.index
        return other


def marker_regex(pattern):
    """A regex for a string with markers: a marker is a group, the same marker again a back reference."""
    parts = pattern.split(MARK)
    regex, groups = "", {}
    for index, part in enumerate(parts):
        if index % 2 == 0:
            regex += re.escape(part)
        elif part in groups:
            regex += "(?P=%s)" % groups[part]
        else:
            groups[part] = "g%d" % len(groups)
            regex += "(?P<%s>.*?)" % groups[part]
    return re.compile(regex + r"\Z", re.S), groups


MISSING = object()   # a position of a repeat not bound yet


def bind_marker(state, name, value):
    if name.endswith("[]") or name.endswith("#"):
        items = state.bind.setdefault(name, [])
        if state.index is None:
            items.append(value)
            return True
        # The same repeat seen twice (a property and the links): the items agree by position.
        while len(items) <= state.index:
            items.append(MISSING)
        if items[state.index] is MISSING:
            items[state.index] = value
            return True
        return plain(items[state.index]) == plain(value)
    if name in state.bind:
        return plain(state.bind[name]) == plain(value)
    state.bind[name] = value
    return True


def is_text(value):
    return isinstance(value, dict) and "$text" in value and set(value) <= {"$text", "key", "ns"}


def unify(pattern, actual, state, own):
    if isinstance(pattern, dict):
        if set(pattern) == {"$marker"}:
            return bind_marker(state, pattern["$marker"], actual)
        if set(pattern) == {"$repeat"}:
            if not isinstance(actual, list):
                return False
            outer = state.index
            try:
                for position, item in enumerate(actual):
                    state.index = position
                    if not unify(pattern["$repeat"], item, state, own):
                        return False
            finally:
                state.index = outer
            return True
        if set(pattern) == {"$node"}:
            return isinstance(actual, dict) and set(actual) == {"$node"} and unify_ref(pattern["$node"], actual["$node"], state, own)
        if not isinstance(actual, dict) or is_text(actual) or set(pattern) != set(actual):
            return False
        return all(unify(pattern[key], actual[key], state, own) for key in pattern)
    if isinstance(pattern, list):
        return isinstance(actual, list) and len(pattern) == len(actual) and all(unify(p, a, state, own) for p, a in zip(pattern, actual))
    if isinstance(pattern, str) and not isinstance(pattern, jt.RawNumber) and MARK in pattern:
        text = actual["$text"] if is_text(actual) else actual
        if not isinstance(text, str):
            return False
        regex, groups = marker_regex(pattern)
        match = regex.match(text)
        return bool(match) and all(bind_marker(state, name, match.group(key)) for name, key in groups.items())
    return plain(pattern) == plain(actual)


def unify_ref(pattern_id, actual_id, state, own):
    if pattern_id in own:
        state.deferred.append((pattern_id, actual_id))
        return True
    if MARK in pattern_id:
        if pattern_id.startswith(MARK) and pattern_id.endswith(MARK) and pattern_id.count(MARK) == 2:
            return bind_marker(state, pattern_id.strip(MARK), actual_id)
        return False
    # A name the vocabulary's defaults use (`@style`): the node it names gets that name.
    if state.names.get(actual_id, pattern_id) != pattern_id:
        return False
    state.names[actual_id] = pattern_id
    return True


def pattern_ids(nodes):
    ids = set()

    def walk(node):
        ids.add(node["id"])
        for fragment in node.get("fragments", []):
            walk(fragment)
    for node in nodes:
        walk(node)
    return ids


def match_node(pattern, actual, state, own):
    if pattern.get("$slot") or pattern.get("class") != actual.get("class") or actual.get("kind", "node") != "node":
        return
    state = state.copy()
    state.ids[pattern["id"]] = actual["id"]
    p_props, a_props = pattern.get("props") or {}, actual.get("props") or {}
    if set(p_props) != set(a_props):
        return
    for key in p_props:
        if not unify(p_props[key], a_props[key], state, own):
            return
    for _, after in match_list(pattern.get("fragments", []), actual.get("fragments", []), 0, state, own, full=True):
        yield after


def match_list(patterns, actuals, index, state, own, full=False):
    """Every (end, state) where patterns match actuals from index (up to the end of actuals when full)."""
    if not patterns:
        if not full or index == len(actuals):
            yield index, state
        return
    first, rest = patterns[0], patterns[1:]
    if first.get("$slot"):
        for end in range(len(actuals), index - 1, -1):
            inner = state.copy()
            inner.slot = actuals[index:end]
            yield from match_list(rest, actuals, end, inner, own, full)
        return
    if index >= len(actuals):
        return
    for inner in match_node(first, actuals[index], state, own):
        yield from match_list(rest, actuals, index + 1, inner, own, full)


# ---------------------------------------------------------------------------------------------------------------------
# Items: what becomes a line
# ---------------------------------------------------------------------------------------------------------------------

def split_asset(path):
    """(folder, name) of an asset path /Folder/Name.Name, or None."""
    match = re.match(r"^(/.+)/([A-Za-z_][A-Za-z0-9_]*)\.\2$", path)
    return (match.group(1), match.group(2)) if match else None


class Call:
    def __init__(self, variant, state, covered):
        self.variant, self.state, self.covered = variant, state, covered   # covered: the actual nodes it makes
        self.obj = variant.obj
        self.slot = []
        self.name = None
        self.inner = None
        self.elided = False   # a group object whose lines are written in its place
        self.form = None      # (form, captures, trailing) chosen when writing


class ClassLine:
    def __init__(self, node):
        self.node = node
        self.children = []
        self.name = None


class Converter:
    def __init__(self, document, catalog, scope, keep_keys=False):
        self.document, self.catalog, self.scope = document, catalog, scope
        self.keep_keys = keep_keys
        self.imports = []
        self.variants = object_variants(catalog, scope)
        # Objects of a file imported later are nearer to the document: they win a tie (Show over Cinematic).
        files = []
        for obj in scope.objects.values():
            path = getattr(obj.scope, "path", None)
            if path not in files:
                files.append(path)
        self.nearness = {name: files.index(getattr(obj.scope, "path", None)) for name, obj in scope.objects.items()}
        self.by_class = {}
        for variants in self.variants.values():
            for variant in variants:
                if variant.nodes and not variant.nodes[0].get("$slot"):
                    self.by_class.setdefault((variant.kind, variant.nodes[0].get("class")), []).append(variant)
        self.graph = next(graph for graph in document["graphs"] if graph["id"] == jt.ROOT_GRAPH_ID)
        kinds = {node["id"]: (node.get("kind", "node"), node) for node in self.graph["nodes"]}
        link_names = []
        self.links = cmp.Graph.direct_links(None, self.graph.get("links", []), kinds, link_names)
        # Links through connectors are written with their names (`a -> b as "Name"`): no call or form takes them.
        self.named = {index: name for index, name in enumerate(link_names) if name}   # a connector without a name: a plain link
        self.index = {}
        for node in self.graph["nodes"]:
            self.walk_index(node, node["id"])
        self.default_names = {}   # actual id -> default name
        self.names = {}           # actual id -> written name
        self.taken = {}           # written name -> actual id
        self.consumed = set()     # links that calls make
        self.layer1 = set()       # top ids written without calls
        self.asset_plan = {}      # asset type -> folder of its `assets` line
        self.const_plan = {}      # actor path -> const name

    def walk_index(self, node, top):
        cmp.move_speaker(node)
        props = wr.without_link_filled(self.catalog, node)
        if props:
            node["props"] = props
        else:
            node.pop("props", None)
        self.index[node["id"]] = (node, top)
        for fragment in node.get("fragments", []):
            self.walk_index(fragment, top)

    # --- matching ----------------------------------------------------------------------------------------------------

    def candidates(self, fragments, index, parent):
        for variant in self.by_class.get(("fragments", fragments[index].get("class")), []):
            own = pattern_ids(variant.nodes)
            for end, state in match_list(variant.nodes, fragments, index, State(), own):
                state = self.finish(variant, state, own)
                if state is None:
                    continue
                call = Call(variant, state, fragments[index:end])
                before = self.snapshot()
                if state.slot is not None:
                    call.slot = self.convert_list(state.slot, self.slot_parent(call, parent))
                if self.block_tests_hold(call):
                    yield end, call
                else:
                    self.restore(before)

    def finish(self, variant, state, own):
        """What a match leaves for its end: references to its own nodes, its links, the conditions it assumed."""
        for pattern_id, actual_id in state.deferred:
            if state.ids.get(pattern_id) != actual_id:
                return None
        for actual_id, name in state.names.items():
            if self.default_names.get(actual_id, name) != name:
                return None
            if self.taken.get(name, actual_id) != actual_id:
                return None
            if any(other != actual_id and given == name for other, given in self.default_names.items()):
                return None
        for from_id, pin, to, _, repeat in variant.links:
            source = state.ids.get(from_id)
            if source is None:
                return None
            matched = 0
            for index, (a_from, a_pin, a_to) in enumerate(self.links):
                if a_from != source or index in state.links or index in self.consumed or index in self.named:
                    continue
                trial = state.copy()
                if repeat:
                    trial.index = int(a_pin) if str(a_pin).isdigit() else matched
                if pin is None:
                    if a_pin not in self.default_outputs(source):
                        continue
                elif not unify(pin, a_pin, trial, set()):
                    continue
                if to in own:
                    if state.ids.get(to) != a_to:
                        continue
                elif not unify_ref(to, a_to, trial, set()):
                    continue
                trial.index = None
                trial.links.add(index)
                state = trial
                matched += 1
                if not repeat:
                    break
            if not matched:
                return None
        if any(item is MISSING for key, items in state.bind.items() if key.endswith(("[]", "#")) for item in items):
            return None
        params = {param.name: param for param in variant.obj.params}
        for marker, answer in variant.truthy_tests().items():
            if marker not in state.bind and marker + "[]" not in state.bind and marker in params:
                if (params[marker].type or "") == "bool":
                    # A flag the expansion only tests: its answer is its value (wait=false).
                    state.bind[marker] = answer
                    continue
            value = state.bind.get(marker, state.bind.get(marker + "[]"))
            if bool(plain(value)) != answer:
                return None
        for param in variant.obj.params:
            if variant.given(param.name) and param.type != "route" and param.name not in state.bind and param.name + "[]" not in state.bind:
                return None
        return state

    def default_outputs(self, actual_id):
        node = self.index.get(actual_id, (None,))[0]
        entry = self.catalog.classes.get(node.get("class"), {}) if node else {}
        return [pin["name"] for pin in entry.get("pins", []) if pin["direction"] == "output"] or ["Out"]

    def slot_parent(self, call, parent):
        form = self.form_for(call, None, parent)
        return form[0].name if form else call.obj.name

    def block_tests_hold(self, call):
        kinds = self.kinds(call.slot, self.slot_parent(call, None))
        for key, answer in call.variant.block_tests().items():
            test, name = key.split(":", 1)
            value = name in kinds if test == "has" else bool(kinds) and kinds[-1] == name
            if value != answer:
                return False
        return True

    def kinds(self, items, parent):
        result = []
        for item in items:
            if isinstance(item, Call):
                if item.elided:
                    result.extend(self.kinds(item.slot, item.obj.name))
                else:
                    form = self.form_for(item, "block", parent)
                    result.append(form[0].name if form else item.obj.name)
            else:
                result.append(short(item.node.get("class")))
        return result

    def convert_list(self, fragments, parent, layer1=False):
        items = []
        index = 0
        while index < len(fragments):
            best = None
            if not layer1:
                before = self.snapshot()
                for end, call in self.candidates(fragments, index, parent):
                    score = (-(end - index), self.cost(call), -self.nearness.get(call.obj.name, 0))
                    if best is None or score < best[0]:
                        best = (score, end, call, self.snapshot())
                    self.restore(before)
            if best is not None:
                _, end, call, after = best
                self.restore(after)
                self.commit(call)
                self.group(call, parent)
                items.append(call)
                index = end
                continue
            line = ClassLine(fragments[index])
            line.children = self.convert_list(fragments[index].get("fragments", []), short(fragments[index].get("class")), layer1)
            items.append(line)
            index += 1
        return items

    def snapshot(self):
        """The state that converting a block changes: a candidate that loses must leave none of it."""
        return dict(self.default_names), set(self.consumed)

    def restore(self, state):
        self.default_names, self.consumed = dict(state[0]), set(state[1])

    def cost(self, call):
        given = sum(1 for param in call.obj.params if call.variant.given(param.name))
        return given + 3 * self.count_lines(call.slot)

    def count_lines(self, items):
        return sum(self.count_lines(item.slot) if isinstance(item, Call) and item.elided else 1 for item in items)

    def commit(self, call):
        for actual_id, name in call.state.names.items():
            self.default_names[actual_id] = name
        self.consumed |= call.state.links

    def group(self, call, parent):
        """A group object (Vote) whose block holds only lines of its form is written as those lines."""
        for form in self.scope.forms.values():
            if form.group is None or form.group[0].value != call.obj.name:
                continue
            if any(call.variant.given(param.name) for param in call.obj.params):
                continue
            if form.scope_in is not None and parent != form.scope_in:
                continue
            if call.slot and all(isinstance(item, Call) and (self.form_for(item, "block", call.obj.name) or (None,))[0] is form
                                 for item in call.slot):
                call.elided = True

    def match_top(self, node):
        """The best call of an object that makes nodes, for a top level node, or None."""
        best = None
        before = self.snapshot()
        for variant in self.by_class.get(("nodes", node.get("class")), []):
            own = pattern_ids(variant.nodes)
            states = list(match_node(variant.nodes[0], node, State(), own))
            for pattern in variant.nodes[1:]:
                # The other nodes of the pattern are the targets of its links.
                grown = []
                for state in states:
                    for from_id, pin, to, _, _ in variant.links:
                        if to != pattern["id"] or from_id not in state.ids:
                            continue
                        source = state.ids[from_id]
                        for a_from, a_pin, a_to in self.links:
                            if a_from == source and (pin is None and a_pin in self.default_outputs(source) or pin == a_pin):
                                target = self.index.get(a_to, (None,))[0]
                                if target is not None and self.index[a_to][1] == a_to and a_to not in self.layer1:
                                    grown.extend(match_node(pattern, target, state, own))
                states = grown
            for state in states:
                state = self.finish(variant, state, own)
                if state is None:
                    continue
                covered = [self.index[state.ids[p["id"]]][0] for p in variant.nodes]
                call = Call(variant, state, covered)
                if state.slot is not None:
                    call.slot = self.convert_list(state.slot, self.slot_parent(call, None))
                after = self.snapshot()
                self.restore(before)
                if not self.block_tests_hold(call):
                    continue
                score = (-len(covered), self.cost(call), -self.nearness.get(call.obj.name, 0))
                if best is None or score < best[0]:
                    best = (score, call, after)
        if best is None:
            return None
        self.restore(best[2])
        return best[1]

    # --- forms -------------------------------------------------------------------------------------------------------

    def form_for(self, call, place, parent):
        """(form, captures, trailing) to write call with, or None."""
        cache = call.__dict__.setdefault("_forms", {})
        key = (place, parent)
        if key not in cache:
            cache[key] = None
            for form in self.scope.forms.values():
                if form.places[0] in ("operator", "value") or (place is not None and place not in form.places):
                    continue
                if form.scope_in is not None:
                    group = form.group[0].value if form.group else None
                    if parent not in (form.scope_in, group):
                        continue
                found = self.form_captures(form, call)
                if found is not None:
                    cache[key] = (form,) + found
                    break
        return cache[key]

    def form_captures(self, form, call):
        tokens = form.result
        if not tokens or tokens[0].value != call.obj.name:
            return None
        cursor = Cursor(tokens, form.loc, 2)
        args = []
        while cursor.peek() is not None and not cursor.peek().is_punct(")"):
            tok = cursor.peek()
            if tok.is_punct(","):
                cursor.next()
                continue
            name = None
            if tok.kind in ("NAME", "STRING") and cursor.peek(1) is not None and cursor.peek(1).is_punct("="):
                name = tok.value
                cursor.next()
                cursor.next()
            args.append((name, parse_result_value(cursor)))
        params = call.obj.params
        caps = {cap.name: cap for cap in walk_caps(form.pattern)}
        covered, captures = set(), {}
        for index, (name, expr) in enumerate(args):
            param = next((p for p in params if p.name == name), None) if name else (params[index] if index < len(params) else None)
            if param is None:
                return None
            covered.add(param.name)
            value = self.arg_value(call, param)
            if expr.kind == "route":
                sides = value if value is not None else ([], [])
                for side, items in zip(expr.value, sides):
                    if side.kind != "word" or side.value not in caps:
                        return None
                    if items:
                        captures[side.value] = (caps[side.value].type, items)
            elif expr.kind == "word" and expr.value in caps:
                if value is not None:
                    captures[expr.value] = (caps[expr.value].type, value)
            elif expr.kind == "word" and expr.value.startswith("parent.") and value is None:
                pass   # the form takes it from the line it is in; the graph does not show it (Emote's who)
            else:
                return None
        trailing = [p.name for p in params if call.variant.given(p.name) and p.name not in covered]
        if any(p.type == "route" for p in params if p.name in trailing):
            return None
        target_link = None
        if form.target is not None:
            target_link = self.form_target(call)
            if target_link is not None:
                captures[form.target.value] = ("node", target_link[1])
        if not pattern_fits(form.pattern, captures):
            return None
        return captures, trailing, target_link

    def form_target(self, call):
        main = call.state.ids.get(ID_MARK)
        for index, (a_from, pin, to) in enumerate(self.links):
            if a_from == main and index not in self.consumed and index not in self.named and pin in self.default_outputs(main):
                return index, to
        return None

    def arg_value(self, call, param):
        """A param's value in a match: JSON, a list, (from, to) of a route, or None for its default."""
        if not call.variant.given(param.name) and param.default is not None:
            return None
        bind = call.state.bind
        if param.type == "route":
            return (bind.get("route.from[]", []), bind.get("route.to[]", []))
        if param.name + "[]" in bind:
            return bind[param.name + "[]"]
        return bind.get(param.name)

    # --- the whole graph -------------------------------------------------------------------------------------------

    def convert(self):
        self.manager = next((node for node in self.graph["nodes"] if node.get("kind") == "manager"), None)
        self.manager_items = self.convert_list(self.manager.get("fragments", []), "manager") if self.manager else []
        self.tops = []   # (top id, item): item is a Call (node or wrapped fragments), a ClassLine, or ("editor", node)
        self.top_of = {}   # node id -> the top id of the item that writes it (a call covers several nodes)
        covered = set()
        for node in self.graph["nodes"]:
            kind = node.get("kind", "node")
            if kind == "manager" or node["id"] in covered:
                continue
            if kind == "comment":
                self.tops.append((node["id"], ("comment", node)))
                continue
            if kind != "node":
                continue   # connectors and reroutes: their paths are links now (A4)
            layer1 = node["id"] in self.layer1
            # Both ways are tried from the same state: matching commits the calls of the blocks it converts.
            before = self.snapshot()
            call = None if layer1 else self.match_top(node)
            saved = self.snapshot()
            self.restore(before)
            # The other way: the node's fragments as lines; one call alone is written at the top (2.1).
            line = ClassLine(node)
            line.children = self.convert_list(node.get("fragments", []), short(node.get("class")), layer1)
            wrapped = (not layer1 and short(node.get("class")) == short(FOUNDATION) and not node.get("props") and not node.get("comment")
                       and len(line.children) == 1 and isinstance(line.children[0], Call) and not line.children[0].elided)
            line_cost = self.cost(line.children[0]) if wrapped else 3 * self.count_lines(line.children) + 1
            if call is not None and (len(call.covered) > 1 or self.cost(call) <= line_cost):
                self.default_names, self.consumed = saved
                self.commit(call)
                covered.update(n["id"] for n in call.covered)
                for covered_node in call.covered:
                    self.top_of[covered_node["id"]] = node["id"]
                self.tops.append((node["id"], call))
            elif wrapped:
                line.children[0].wrapper = node
                self.tops.append((node["id"], line.children[0]))
            else:
                self.tops.append((node["id"], line))
        self.assign_names()
        return self.write()

    # --- names -------------------------------------------------------------------------------------------------------

    def take(self, wanted, actual_id):
        base = re.sub(r"[^A-Za-z0-9_]", "_", wanted or "node").strip("_").lower() or "node"
        if not re.match(r"[A-Za-z_]", base):
            base = "n" + base
        name, number = base, 2
        while (name in self.taken and self.taken[name] != actual_id) or name in wr.KEYWORDS:
            name = "%s%d" % (base, number)
            number += 1
        self.taken[name] = actual_id
        self.names[actual_id] = name
        return name

    def first_text(self, node):
        text = (node.get("props") or {}).get("Text")
        if is_text(text):
            return text["$text"]
        if isinstance(text, str):
            return text
        for fragment in node.get("fragments", []):
            found = self.first_text(fragment)
            if found:
                return found
        return None

    def content_name(self, node, fallback):
        text = self.first_text(node) if node else None
        if text:
            words = [word.lower() for word in WORD.findall(re.sub(r"<[^>]*>", " ", text))][:2]
            if words:
                return "_".join(words)
        return fallback

    def references(self):
        """The actual ids something refers to: node references in properties, and the links not made by calls."""
        refs = set()

        def walk(value):
            if isinstance(value, dict):
                if set(value) == {"$node"}:
                    refs.add(value["$node"])
                for item in value.values():
                    walk(item)
            elif isinstance(value, list):
                for item in value:
                    walk(item)
        for node, _ in self.index.values():
            walk(node.get("props") or {})
        # A call whose form ends in `-> target` writes its link there (`- "Soup" -> soup`): it needs no name for it.
        targeted = {form.result[0].value for form in self.scope.forms.values() if form.result and form.target is not None}
        takes = set()

        def walk_items(items):
            for item in items:
                if isinstance(item, Call):
                    if item.obj.name in targeted:
                        target = self.form_target(item)
                        if target is not None:
                            takes.add(target[0])
                    walk_items(item.slot)
                elif isinstance(item, ClassLine):
                    walk_items(item.children)
        walk_items(self.manager_items)
        walk_items([item for _, item in self.tops if not isinstance(item, tuple)])
        for index, (a_from, _, a_to) in enumerate(self.links):
            if index not in self.consumed and index not in takes:
                refs.add(a_from)
        return refs

    def assign_names(self):
        refs = self.references()
        for actual_id, name in self.default_names.items():
            self.taken[name] = actual_id
            self.names[actual_id] = name
        # Manager items: the made names (participants by their tag), and what is referred to.
        for item in self.manager_items:
            self.name_item(item, refs, manager=True)
        for top_id, item in self.tops:
            if isinstance(item, tuple):
                continue
            node = self.index[top_id][0]
            name = self.names.get(top_id) or self.take(self.content_name(node, self.fallback_name(item)), top_id)
            item.name = name
            self.names[top_id] = name
            if isinstance(item, Call):
                item.inner = self.inner_id(item, name)
                self.map_call(item)
                for slot_item in self.flat(item.slot):
                    self.name_item(slot_item, refs)
            else:
                for child in item.children:
                    self.name_item(child, refs)

    def fallback_name(self, item):
        return lower_name(item.obj.name) if isinstance(item, Call) else short(item.node.get("class")).lower().replace("df_", "").replace("jn_", "")

    def flat(self, items):
        for item in items:
            if isinstance(item, Call) and item.elided:
                yield from self.flat(item.slot)
            else:
                yield item

    def inner_id(self, call, name):
        """The id $id is in the call (as the compiler gives it)."""
        wrapper = getattr(call, "wrapper", None)
        if call.variant.kind == "nodes" or wrapper is None:
            return name
        compiler_obj = call.obj
        from .compiler import Compiler
        assigns = Compiler.assigns_id(compiler_obj)
        single = Compiler.single_line(compiler_obj)
        if assigns or single:
            return "%s.%s" % (name, lower_name(compiler_obj.name))
        return name

    def map_call(self, call):
        """The new ids of the nodes a call makes, from its pattern ids."""
        for pattern_id, actual_id in call.state.ids.items():
            if MARK + "id" + MARK in pattern_id and actual_id not in self.names:
                self.names[actual_id] = pattern_id.replace(ID_MARK, call.inner)
        wrapper = getattr(call, "wrapper", None)
        if wrapper is not None:
            self.names[wrapper["id"]] = call.name

    def name_item(self, item, refs, manager=False):
        if isinstance(item, Call):
            if item.elided:
                for inner in item.slot:
                    self.name_item(inner, refs, manager)
                return
            ids = {actual for pattern, actual in item.state.ids.items() if ID_MARK in pattern}
            main = item.state.ids.get(ID_MARK)
            needs = item.obj.result_type is not None or bool(ids & refs) or main in self.default_names
            if needs:
                if main in self.names and main in self.default_names:
                    item.name = self.names[main]
                else:
                    wanted = self.made_name(item) if item.obj.result_type else lower_name(item.obj.name)
                    item.name = self.take(wanted, main)
                item.inner = item.name
                self.map_call(item)
            for slot_item in self.flat(item.slot):
                self.name_item(slot_item, refs, manager)
        else:
            if item.node["id"] in refs or item.node["id"] in self.default_names:
                item.name = self.names.get(item.node["id"]) or self.take(lower_name(short(item.node.get("class"))).replace("df_", ""), item.node["id"])
            for child in item.children:
                self.name_item(child, refs, manager)

    def made_name(self, call):
        bind = call.state.bind
        if call.obj.result_type == "participant":
            tag = next((value for value in bind.values() if isinstance(value, str) and "." in value and not value.startswith("/")), None)
            if tag:
                parts = tag.split(".")
                last = parts[-1]
                return (parts[-2] + last) if last.isdigit() and len(parts) > 1 else last
        for value in bind.values():
            if isinstance(value, str) and value.startswith("/"):
                return re.sub(r"^(DT|DA|BP|LS|AM|JM)_", "", value.rsplit("/", 1)[-1].split(".")[0])
        return call.obj.result_type or lower_name(call.obj.name)

    # --- writing -----------------------------------------------------------------------------------------------------

    def new_id(self, actual_id):
        return self.names.get(actual_id, actual_id)

    def json_for(self, value):
        """A JSON value with node references renamed and text keys dropped (unless kept)."""
        if isinstance(value, dict):
            if set(value) == {"$node"}:
                return {"$node": self.new_id(value["$node"])}
            if is_text(value) and not self.keep_keys:
                return value["$text"]
            return {key: self.json_for(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self.json_for(item) for item in value]
        return value

    def text_literal(self, value):
        if is_text(value):
            text = wr.json_text(value["$text"])
            if self.keep_keys and value.get("key"):
                key = value["key"] if not value.get("ns") else "%s:%s" % (value["ns"], value["key"])
                text += "#" + key
            return text
        return wr.json_text(value if isinstance(value, str) else str(value))

    @staticmethod
    def path_text(value):
        return wr.path_text(value)

    def value_text(self, value, type_):
        base = (type_ or "any").split("<", 1)[0]
        if value is None:
            return "none"
        if base == "list":
            inner = type_[5:-1]
            items = value if isinstance(value, list) else [value]
            return "[" + ", ".join(self.value_text(item, inner) for item in items) + "]"
        if isinstance(value, list) and base not in ("any",):
            return ", ".join(self.value_text(item, type_) for item in value)
        if base == "text":
            return self.text_literal(value)
        if base == "number":
            return str(value)
        if base == "bool":
            return "true" if value is True else "false" if value is False else wr.json_text(value)
        if base == "asset" and isinstance(value, str):
            split = split_asset(value)
            if split and self.asset_plan.get(type_[6:-1] if "<" in type_ else None) == split[0]:
                return split[1]
        if base in ("actor", "asset") and isinstance(value, str) and value in self.const_plan:
            return "$" + self.const_plan[value]
        if base in ("asset", "actor"):
            return self.path_text(value)
        if base in ("tag", "name", "enum"):
            return value if isinstance(value, str) and BARE_WORD.match(value) else wr.json_text(value)
        if base == "any":
            return wr.value_text(self.json_for(value))
        # node, participant and the types objects make: ids
        if isinstance(value, dict) and set(value) == {"$node"}:
            value = value["$node"]
        return self.new_id(value) if isinstance(value, str) else wr.json_text(value)

    def call_text(self, call, place, parent):
        """The line of a call, and the parent its block is in."""
        prefix = "%s = " % call.name if call.name else ""
        form = self.form_for(call, place, parent)
        if form is not None:
            form_def, captures, trailing, target_link = form
            if target_link is not None:
                self.consumed.add(target_link[0])
            text = self.form_text(form_def, captures)
            extra = ["%s=%s" % (wr.name_text(name), self.param_text(call, name)) for name in trailing]
            return prefix + " ".join([text] + extra), form_def.name
        params = call.obj.params
        args = []
        positional = True   # the leading params, while each is given, are written by position
        for param in params:
            value = self.arg_value(call, param)
            given = call.variant.given(param.name) or param.default is None
            if not given:
                positional = False
                continue
            text = self.value_text(value, param.type)
            args.append(text if positional else "%s=%s" % (wr.name_text(param.name), text))
        if call.obj.rest is not None:
            items = call.state.bind.get(call.obj.rest.name + "[]") or call.state.bind.get(call.obj.rest.name) or []
            if not isinstance(items, list):
                items = [items]
            args.extend(self.value_text(item, call.obj.rest.type) for item in items)
        return prefix + "%s(%s)" % (call.obj.name, ", ".join(args)), call.obj.name

    def param_text(self, call, name):
        param = next(p for p in call.obj.params if p.name == name)
        return self.value_text(self.arg_value(call, param), param.type)

    def form_text(self, form, captures):
        parts = []

        def render(items):
            for item in items:
                if isinstance(item, Opt):
                    names = [cap.name for cap in walk_caps(item.items)]
                    if names and all(name in captures for name in names):
                        render(item.items)
                elif isinstance(item, Cap):
                    type_, value = captures[item.name]
                    parts.append(self.value_text(value, type_))
                else:
                    parts.append(item.text)
        render(form.pattern)
        text = ""
        for part in parts:
            if not text:
                text = part
            elif part in (":", ","):
                text += part
            else:
                text += " " + part
        return text

    def class_text(self, node):
        entry = self.catalog.classes.get(node.get("class"), {})
        types = {prop["name"]: prop for prop in entry.get("properties", [])}
        props = []
        for name, value in (node.get("props") or {}).items():
            value = self.json_for(value)
            props.append("%s=%s" % (wr.name_text(name), wr.value_text(value, types.get(name))))
        names = wr.class_names(self.catalog)
        text = "%s(%s)" % (names.get(node["class"], node["class"]), ", ".join(props))
        if node.get("comment"):
            text += " comment " + wr.json_text(node["comment"])
        return text

    def item_lines(self, item, depth, place, parent):
        pad = "  " * depth
        if isinstance(item, Call):
            if item.elided:
                lines = []
                for inner in item.slot:
                    lines.extend(self.item_lines(inner, depth, place, item.obj.name))
                return lines
            text, block_parent = self.call_text(item, place, parent)
            lines = [pad + text]
            for inner in item.slot:
                lines.extend(self.item_lines(inner, depth + 1, "block", block_parent))
            lines.extend(self.block_links([n["id"] for n in self.walk_nodes(item.covered)], depth + 1, from_call=True))
            return lines
        node = item.node
        lines = [pad + ("%s = " % item.name if item.name else "") + self.class_text(node)]
        for child in item.children:
            lines.extend(self.item_lines(child, depth + 1, "block", short(node.get("class"))))
        lines.extend(self.block_links([node["id"]], depth + 1))
        return lines

    def walk_nodes(self, nodes):
        for node in nodes:
            yield node
            yield from self.walk_nodes(node.get("fragments", []))

    def block_links(self, ids, depth, from_call=False):
        """Links out of a fragment written in its block (`:Pin -> target`). A call's own nodes are not written: their
        links go at the top (`id:Pin -> target`)."""
        if from_call:
            return []
        lines = []
        for index, (a_from, pin, a_to) in enumerate(self.links):
            if a_from in ids and index not in self.consumed and a_from in self.index and self.index[a_from][1] != a_from:
                self.consumed.add(index)
                lines.append("  " * depth + ":%s -> %s%s" % (wr.pin_text(pin), self.new_id(a_to), self.link_name_text(index)))
        return lines

    def plan_shorthands(self):
        """`assets Type = /Folder` for a folder two or more assets of a type come from, and `const` for an actor or
        an asset of no named type written twice or more."""
        assets, actors = {}, {}

        def walk(item):
            if isinstance(item, Call):
                for param in item.obj.params:
                    type_ = param.type or ""
                    base = type_.split("<", 1)[0]
                    if base not in ("asset", "actor"):
                        continue
                    value = self.arg_value(item, param)
                    for one in value if isinstance(value, list) else [value]:
                        if not isinstance(one, str):
                            continue
                        if base == "actor" or (base == "asset" and "<" not in type_ and split_asset(one)):
                            actors[one] = actors.get(one, 0) + 1
                        elif "<" in type_ and split_asset(one):
                            folders = assets.setdefault(type_[6:-1], {})
                            folder = split_asset(one)[0]
                            folders[folder] = folders.get(folder, 0) + 1
                for inner in item.slot:
                    walk(inner)
            elif isinstance(item, ClassLine):
                for child in item.children:
                    walk(child)

        for item in self.manager_items:
            walk(item)
        for _, item in self.tops:
            walk(item)
        self.asset_plan = {}
        for type_, folders in assets.items():
            folder, count = max(folders.items(), key=lambda pair: pair[1])
            if count >= 2 and BARE_PATH.match(folder):
                self.asset_plan[type_] = folder
        self.const_plan = {}
        for path, count in actors.items():
            if count < 2:
                continue
            actor = re.split(r"[:.]", path)[-1]
            base = lower_name(re.sub(r"_C_\d+$", "", actor).split("_")[-1]) or "value"
            name, number = base, 2
            while name in self.const_plan.values() or name in self.scope.consts:
                name, number = "%s%d" % (base, number), number + 1
            self.const_plan[path] = name

    def write(self):
        self.plan_shorthands()
        out = ["joint " + self.document["asset"]]
        for path in self.imports:
            out.append('import "%s"' % path)
        for type_, folder in sorted(self.asset_plan.items()):
            out.append("assets %s = %s" % (type_, folder))
        if self.const_plan:
            out.append("")
            for path, name in self.const_plan.items():
                out.append("const %s = %s" % (name, self.path_text(path)))
        if self.document.get("props"):
            out.append("props " + " ".join("%s=%s" % (wr.name_text(k), wr.value_text(self.json_for(v))) for k, v in self.document["props"].items()))
        if self.manager_items:
            out.append("")
            out.append("manager")
            for item in self.manager_items:
                out.extend(self.item_lines(item, 1, "manager", "manager"))
        # Top level: paragraphs that follow the links from start.
        tops = {top_id: item for top_id, item in self.tops}
        blocks = {}
        for top_id, item in self.tops:
            if not isinstance(item, tuple):
                blocks[top_id] = self.item_lines(item, 0, "top", None)
        chains = self.paragraphs(tops)
        # A comment box around the end of a paragraph is a note above it (2.1); the others are written as they are.
        notes = {}
        for top_id, item in self.tops:
            if not isinstance(item, tuple):
                continue
            node = item[1]
            place = self.note_place(node, chains, tops)
            if place is not None:
                notes.setdefault(place, []).append("note " + wr.json_text(node.get("comment", "")))
                continue
            text = "%s = comment %s" % (self.take(node["id"].lower().replace("comment_", "note_"), node["id"]), wr.json_text(node.get("comment", "")))
            if node.get("wraps"):
                text += " wraps(%s)" % ", ".join(self.new_id(wrapped) for wrapped in node["wraps"])
            layout = node.get("layout")
            if layout:
                numbers = [layout["x"], layout["y"]] + ([layout["w"], layout["h"]] if "w" in layout else [])
                text += " layout(%s)" % ", ".join(str(n) for n in numbers)
            if node.get("ed"):
                text += " ed " + wr.json_text(node["ed"])
            blocks[top_id] = [text]
        for chain, exits in chains:
            out.append("")
            for top_id in chain:
                out.extend(notes.pop(top_id, []))
                out.extend(blocks.pop(top_id))
            out.extend(exits)
        for top_id, lines in blocks.items():
            out.append("")
            out.extend(lines)
        rest = []
        for index, (a_from, pin, a_to) in enumerate(self.links):
            if index in self.consumed:
                continue
            source = "start" if a_from == "manager" else self.new_id(a_from)
            if a_from != "manager" and pin not in ("Out",) or (a_from != "manager" and self.index.get(a_from, (None, None))[1] != a_from):
                source += ":" + wr.pin_text(pin)
            rest.append("%s -> %s%s" % (source, self.new_id(a_to), self.link_name_text(index)))
        if rest:
            out.append("")
            out.extend(rest)
        return "\n".join(out) + "\n"

    def note_place(self, comment, chains, tops):
        """The top id a comment box can be written above as a note: its nodes are the lines of a paragraph from there to
        its end. None when it goes around anything else."""
        wraps = comment.get("wraps")
        if not wraps:
            return None
        items = []
        for wrapped in wraps:
            top_id = self.top_of.get(wrapped, wrapped)
            if top_id not in tops or isinstance(tops[top_id], tuple):
                return None
            if top_id not in items:
                items.append(top_id)
        # Every node the lines write, and no other.
        written = set()
        for top_id in items:
            item = tops[top_id]
            written.add(top_id)
            if isinstance(item, Call):
                written.update(self.index[n["id"]][1] for n in item.covered if n["id"] in self.index)
        if written != set(wraps):
            return None
        for chain, _ in chains:
            if items[0] in chain and chain[chain.index(items[0]):] == items:
                return items[0]
        return None

    def link_name_text(self, index):
        """` as "Name"` for a link through connectors."""
        name = self.named.get(index)
        return "" if name is None else " as %s" % json.dumps(name, ensure_ascii=False)

    def paragraphs(self, tops):
        """[(top ids in a paragraph, lines after it)]: consecutive lines are linked by the paragraph rule (2.1)."""
        nodes = [top_id for top_id, item in self.tops if not isinstance(item, tuple)]
        out_links = {}
        for index, (a_from, pin, a_to) in enumerate(self.links):
            if index not in self.consumed and index not in self.named:
                out_links.setdefault(a_from, []).append((index, pin, a_to))
        start = [(index, a_to) for index, pin, a_to in out_links.get("manager", []) if pin == "Start"]
        follows = {}
        for top_id in nodes:
            if self.links_itself(top_id, tops[top_id]):
                continue
            outs = [(index, a_to) for index, pin, a_to in out_links.get(top_id, []) if pin == "Out" and a_to in tops]
            if len(outs) == 1:
                follows[top_id] = outs[0]
        has_before = {a_to for _, a_to in follows.values()}
        done, chains = set(), []
        roots = [a_to for _, a_to in start[:1]] + [top_id for top_id in nodes if top_id not in has_before] + nodes
        if len(start) == 1:
            self.consumed.add(start[0][0])
        for root in roots:
            if root in done or root not in tops:
                continue
            chain = [root]
            done.add(root)
            exits = []
            while chain[-1] in follows:
                index, target = follows[chain[-1]]
                if target in done:
                    exits.append("-> %s" % self.new_id(target))
                    self.consumed.add(index)
                    break
                self.consumed.add(index)
                chain.append(target)
                done.add(target)
            chains.append((chain, exits))
        return chains

    def links_itself(self, top_id, item):
        """Whether the line links where it goes by itself: then the paragraph doesn't go on after it (2.1)."""
        covered = []
        if isinstance(item, Call):
            covered = list(self.walk_nodes(item.covered))
            if getattr(item, "wrapper", None) is not None:
                covered.append(item.wrapper)
        else:
            covered = list(self.walk_nodes([item.node]))
        ids = {node["id"] for node in covered}
        for index, (a_from, pin, a_to) in enumerate(self.links):
            if a_from not in ids or a_from == top_id:
                continue
            if index in self.consumed or self.index.get(a_from, (None, None))[1] != a_from:
                if pin.isdigit() or pin in self.static_outputs(a_from):
                    return True
        return False

    def static_outputs(self, actual_id):
        node = self.index.get(actual_id, (None,))[0]
        entry = self.catalog.classes.get(node.get("class"), {}) if node else {}
        return [pin["name"] for pin in entry.get("pins", []) if pin["direction"] == "output"]


def pattern_fits(items, captures):
    """Whether the captures fill the form: every capture outside [ ] is there, and a [ ] part is whole or empty."""
    for item in items:
        if isinstance(item, Cap) and item.name not in captures:
            return False
        if isinstance(item, Opt):
            names = [cap.name for cap in walk_caps(item.items)]
            present = [name for name in names if name in captures]
            if present and len(present) != len(names):
                return False
    return True


# ---------------------------------------------------------------------------------------------------------------------
# Entry
# ---------------------------------------------------------------------------------------------------------------------

def convert_document(document, catalog, path, imports, keep_keys=False, attempts=4, out=None):
    """(text, differences): the third edition text of a document, for the file at path that imports imports.
    out (a dict), when given, gets "compiled" (the document the text compiles to) and "names" (the document's node id ->
    the name the converter gave it), for adopting the asset's nodes (adopt.py)."""
    if out is None:
        out = {}
    from . import api
    from .messages import Messages

    header = "joint %s\n%s" % (document["asset"], "".join('import "%s"\n' % name for name in imports))
    messages = Messages()
    compiler = api.new_compiler(path, catalog.path, header, messages, check_tags=False)
    compiler.compile_file(path)
    if messages.error_count:
        raise ValueError("the vocabularies don't compile: " + messages.format())
    scope = compiler.files[compiler.main]
    if len(document["graphs"]) != 1:
        # Sub graphs: the document is written in layer 1, and checked like any other result.
        text = wr.decompile(document, catalog)
        compiled, compiled_messages = api.compile_file(path, catalog.path, text)
        if compiled is None:
            return text, ["does not compile: " + compiled_messages.format()]
        out["compiled"], out["names"] = json_round(compiled), {}
        return text, cmp.compare(out["compiled"], document, catalog)
    layer1 = set()
    for _ in range(attempts):
        converter = Converter(copy.deepcopy(document), catalog, scope, keep_keys)
        converter.imports = imports
        converter.layer1 = set(layer1)
        text = converter.convert()
        compiled, compiled_messages = api.compile_file(path, catalog.path, text)
        if compiled is None:
            differences = ["does not compile: " + compiled_messages.format()]
            bad = {top for top, _ in converter.tops if not isinstance(_, tuple)
                   and any(converter.names.get(top, "") and ("%s" % converter.names.get(top)) in line for line in differences)}
            # An error names a line, ex) one that fits two forms: the paragraph line it is in names its top level node.
            bad |= tops_at_lines(converter, text, compiled_messages.format())
            if not bad or bad <= layer1:
                break
            layer1 |= bad
            continue
        out["compiled"], out["names"] = json_round(compiled), dict(converter.names)
        differences = cmp.compare(out["compiled"], document, catalog)
        if not differences:
            return text, []
        bad = set()
        for difference in differences:
            for top_id, item in converter.tops:
                name = converter.names.get(top_id)
                if name and ("[%s" % name) in difference:
                    bad.add(top_id)
        if not bad or bad <= layer1:
            break
        layer1 |= bad
    return text, differences


def tops_at_lines(converter, text, messages):
    """The top level nodes whose lines the messages (file:line:column: error) point at: the nearest `name =` line at or above."""
    lines = text.split("\n")
    by_name = {converter.names.get(top): top for top, item in converter.tops if not isinstance(item, tuple)}
    found = set()
    for match in re.finditer(r":(\d+):\d+: error", messages):
        for index in range(min(int(match.group(1)), len(lines)) - 1, -1, -1):
            head = re.match(r"([A-Za-z_][A-Za-z0-9_.]*) =", lines[index])
            if head and head.group(1) in by_name:
                found.add(by_name[head.group(1)])
                break
    return found


def json_round(document):
    import json
    return json.loads(jt.to_canonical_text(document), parse_float=jt.RawNumber, parse_int=jt.RawNumber)
