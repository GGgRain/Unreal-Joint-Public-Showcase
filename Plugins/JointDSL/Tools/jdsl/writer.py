"""Decompile: a joint-text document -> layer 1 text (Docs/JointDslGrammar.md 1, 4.1 step 1) with the same ids and keys."""

import json
import re

import joint_text as jt

MANAGER_ID = "manager"
ID_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
KEYWORDS = {"joint", "import", "const", "override", "object", "syntax", "props", "manager", "assets", "note", "if", "else",
            "for", "slot", "comment", "graph", "start", "in", "out", "true", "false", "none", "null"}


def json_text(value):
    """Compact JSON that keeps the digits of the numbers."""
    if isinstance(value, jt.RawNumber):
        return str(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, (int, float)):
        return json.dumps(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ", ".join(json_text(item) for item in value) + "]"
    return "{" + ", ".join("%s: %s" % (json.dumps(key, ensure_ascii=False), json_text(item)) for key, item in value.items()) + "}"


def is_node_pointer(prop):
    return bool(prop) and prop.get("type") == "struct" and (prop.get("struct") or "").endswith(".JointNodePointer")


def value_text(value, prop=None):
    """A value as DSL: node references (and node pointers) as @id, texts with their key as "text"#NS:KEY, the rest as JSON."""
    if is_node_pointer(prop) and isinstance(value, dict) and set(value) == {"Node"} and isinstance(value["Node"], dict) \
            and set(value["Node"]) == {"$node"} and ID_PATTERN.match(value["Node"]["$node"]):
        return "@" + value["Node"]["$node"]
    if isinstance(value, dict):
        if set(value) == {"$node"} and isinstance(value["$node"], str) and ID_PATTERN.match(value["$node"]):
            return "@" + value["$node"]
        if "$text" in value and "key" in value and set(value) <= {"$text", "key", "ns"}:
            key = value["key"] if not value.get("ns") else "%s:%s" % (value["ns"], value["key"])
            if re.fullmatch(r"[A-Za-z0-9_.:-]+", key):
                return "%s#%s" % (json.dumps(value["$text"], ensure_ascii=False), key)
        kind = prop.get("type") if prop else None
        if kind == "struct" or kind == "instanced":
            return "{" + ", ".join("%s: %s" % (json.dumps(key, ensure_ascii=False), value_text(item, None)) for key, item in value.items()) + "}"
        return json_text(value)
    if isinstance(value, list):
        element = prop.get("element") if prop and prop.get("type") in ("array", "set") else None
        return "[" + ", ".join(value_text(item, element) for item in value) + "]"
    if isinstance(value, str) and prop and prop.get("type") in ("softObject", "object", "class"):
        return path_text(value)
    return json_text(value)


BARE_PATH = re.compile(r"^/[A-Za-z0-9_./:-]+$")


def path_text(value):
    """An asset or actor path as the DSL writes it: /Game/X for /Game/X.X, /Game/Map:Actor for an actor of a level."""
    if not isinstance(value, str):
        return json_text(value)
    path = value
    match = re.match(r"^(/.*?/)([^/.:]+)\.\2(:PersistentLevel\.(.+))?$", path)
    if match:
        path = match.group(1) + match.group(2) + (":" + match.group(4) if match.group(4) else "")
    return path if BARE_PATH.match(path) else json_text(value)


CONNECTION_CATEGORY = "Internal - Connection"


def link_filled(prop):
    """A property the node fills from its links (Branching's TrueNode, SimpleRandomization's OutputPinNodes): the
    applier ignores it, so documents don't write it; the link says it."""
    return bool(prop) and prop.get("category") == CONNECTION_CATEGORY


def without_link_filled(catalog, node):
    """node's props without the properties its links fill."""
    entry = catalog.classes.get(node.get("class"), {}) if catalog else {}
    filled = {prop["name"] for prop in entry.get("properties", []) if link_filled(prop)}
    return {name: value for name, value in (node.get("props") or {}).items() if name not in filled}


def name_text(name):
    return name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) else json.dumps(name, ensure_ascii=False)


def pin_text(pin):
    return pin if ID_PATTERN.match(pin) or pin.isdigit() else json.dumps(pin, ensure_ascii=False)


def class_names(catalog):
    """class path -> how the DSL writes it: the short name when it is unique, else the path."""
    shorts = {}
    for path in catalog.classes:
        name = path.rsplit(".", 1)[-1]
        shorts.setdefault((name[:-2] if name.endswith("_C") else name).lower(), []).append(path)
    result = {}
    for path in catalog.classes:
        name = path.rsplit(".", 1)[-1]
        short = name[:-2] if name.endswith("_C") else name
        result[path] = short if shorts.get(short.lower()) == [path] else path
    return result


class Writer:
    """keep_editor also writes the layouts and the editor values (ed) of nodes; without it, applying keeps the asset's.
    Comment boxes, connectors and reroutes always keep theirs, since they are only editor nodes."""

    def __init__(self, document, catalog, keep_editor=False):
        self.document, self.catalog, self.keep_editor = document, catalog, keep_editor
        self.names = class_names(catalog)
        self.graphs = {graph["id"]: graph for graph in document["graphs"]}
        self.composites = {}     # graph id -> composite node
        self.owner_of = {}       # node or fragment id -> (top node id, graph id)
        self.top = {}            # top node id -> node
        for graph in document["graphs"]:
            for node in graph["nodes"]:
                self.top[node["id"]] = node
                if node.get("kind") == "composite":
                    self.composites[node["graph"]] = node
                self.walk(node, node["id"], graph["id"])
        self.links_from = {}     # id -> [link], written in the block of the node or fragment they go out of
        self.top_links = {}      # graph id -> [link] written as lines of the graph
        for graph in document["graphs"]:
            for link in graph.get("links", []):
                source = self.find(link["from"])
                kind = source.get("kind", "node") if source else None
                if source is not None and kind in ("node",) and link["from"] != MANAGER_ID:
                    self.links_from.setdefault(link["from"], []).append(link)
                else:
                    self.top_links.setdefault(graph["id"], []).append(link)

    def walk(self, node, top_id, graph_id):
        self.owner_of[node["id"]] = (top_id, graph_id)
        for fragment in node.get("fragments", []):
            self.walk(fragment, top_id, graph_id)

    def find(self, node_id):
        found = self.owner_of.get(node_id)
        if found is None:
            return None

        def search(node):
            if node["id"] == node_id:
                return node
            for fragment in node.get("fragments", []):
                hit = search(fragment)
                if hit:
                    return hit
            return None
        return search(self.top[found[0]])

    @staticmethod
    def check_id(node_id):
        if not ID_PATTERN.match(node_id) or node_id in KEYWORDS:
            raise ValueError("node id [%s] can't be written in the DSL." % node_id)
        return node_id

    def extras(self, node, editor_only):
        parts = []
        if node.get("comment") and node.get("kind", "node") != "comment":
            parts.append("comment " + json.dumps(node["comment"], ensure_ascii=False))
        if node.get("wraps") and node.get("kind") == "comment":
            parts.append("wraps(%s)" % ", ".join(self.check_id(wrapped) for wrapped in node["wraps"]))
        if node.get("layout") and (editor_only or self.keep_editor):
            layout = node["layout"]
            numbers = [layout["x"], layout["y"]] + ([layout["w"], layout["h"]] if "w" in layout else [])
            parts.append("layout(%s)" % ", ".join(str(number) for number in numbers))
        if node.get("ed") and (editor_only or self.keep_editor):
            parts.append("ed " + json_text(node["ed"]))
        return parts

    def call(self, node):
        entry = self.catalog.classes.get(node.get("class"), {})
        types = {prop["name"]: prop for prop in entry.get("properties", [])}
        props = ["%s=%s" % (name_text(name), value_text(value, types.get(name))) for name, value in without_link_filled(self.catalog, node).items()]
        text = "%s = %s(%s)" % (self.check_id(node["id"]), self.names.get(node["class"], node["class"]), ", ".join(props))
        return " ".join([text] + self.extras(node, False))

    def end_text(self, node_id, pin, direction, graph_id):
        """How a link end is written: `start`, `in`/`out` in a sub graph, `id`, or `id:Pin` when the pin is not the default."""
        composite = self.composites.get(graph_id)
        if node_id == MANAGER_ID and pin == "Start":
            return "start"
        if composite is not None:
            entry, exit_ = self.tunnels(graph_id)
            if node_id in (entry, exit_):
                name = "in" if node_id == entry else "out"
                side = composite["pins"]["in" if name == "in" else "out"]
                return name if len(side) == 1 and side[0] == pin else "%s:%s" % (name, pin_text(pin))
        defaults = self.default_pins(node_id, direction)
        if defaults == [pin]:
            return node_id
        return "%s:%s" % (node_id, pin_text(pin))

    def tunnels(self, graph_id):
        entry = exit_ = None
        for node in self.graphs[graph_id]["nodes"]:
            if node.get("kind") == "tunnel":
                if node.get("tunnel") == "entry":
                    entry = node["id"]
                else:
                    exit_ = node["id"]
        return entry, exit_

    def default_pins(self, node_id, direction):
        node = self.top.get(node_id)
        if node is None:
            return None
        kind = node.get("kind", "node")
        if kind == "composite":
            return node["pins"]["in" if direction == "input" else "out"]
        if kind in ("reroute", "connector"):
            return ["In"] if direction == "input" else ["Out"]
        if kind != "node":
            return None
        entry = self.catalog.classes.get(node.get("class"), {})
        return [pin["name"] for pin in entry.get("pins", []) if pin["direction"] == direction]

    def block_links(self, node_id, graph_id, depth):
        lines = []
        for link in self.links_from.get(node_id, []):
            lines.append("  " * depth + ":%s -> %s" % (pin_text(link["fromPin"]), self.end_text(link["to"], link["toPin"], "input", graph_id)))
        return lines

    def fragment_lines(self, fragment, depth, graph_id):
        lines = []
        if fragment.get("edClass"):
            lines.append("  " * depth + "# edClass %s is kept by the asset; the DSL doesn't set it." % fragment["edClass"])
        lines.append("  " * depth + self.call(fragment))
        for child in fragment.get("fragments", []):
            lines.extend(self.fragment_lines(child, depth + 1, graph_id))
        lines.extend(self.block_links(fragment["id"], graph_id, depth + 1))
        return lines

    def node_lines(self, node, graph_id, depth):
        kind = node.get("kind", "node")
        pad = "  " * depth
        if kind == "node":
            return self.fragment_lines(node, depth, graph_id)
        if kind == "composite":
            args = ["in=[%s]" % ", ".join(pin_text(p) for p in node["pins"].get("in", [])),
                    "out=[%s]" % ", ".join(pin_text(p) for p in node["pins"].get("out", []))]
            if node["graph"] != node["id"]:
                args.append("name=%s" % json.dumps(node["graph"], ensure_ascii=False))
            lines = [pad + " ".join(["%s = graph(%s)" % (self.check_id(node["id"]), ", ".join(args))] + self.extras(node, False))]
            entry, exit_ = self.tunnels(node["graph"])
            if (entry, exit_) != (node["id"] + ".entry", node["id"] + ".exit"):
                raise ValueError("the tunnels of sub graph [%s] are [%s] and [%s]; the DSL names them [%s.entry] and [%s.exit]."
                                 % (node["graph"], entry, exit_, node["id"], node["id"]))
            lines.extend(self.graph_lines(node["graph"], depth + 1))
            return lines
        if kind == "comment":
            return [pad + " ".join(["%s = comment %s" % (self.check_id(node["id"]), json.dumps(node.get("comment", ""), ensure_ascii=False))]
                                   + self.extras(node, True))]
        if kind in ("connector", "reroute"):
            return [pad + " ".join(["%s = %s()" % (self.check_id(node["id"]), kind)] + self.extras(node, True))]
        if kind == "tunnel":
            return []
        raise ValueError("a [%s] node can't be written in the DSL." % kind)

    def graph_lines(self, graph_id, depth):
        lines = []
        pad = "  " * depth
        for node in self.graphs[graph_id]["nodes"]:
            if node.get("kind") == "manager":
                extras = self.extras(node, False)
                if node.get("fragments") or extras:
                    lines.append("")
                    lines.append(" ".join(["manager"] + extras))
                    for fragment in node.get("fragments", []):
                        lines.extend(self.fragment_lines(fragment, 1, graph_id))
                continue
            node_lines = self.node_lines(node, graph_id, depth)
            if node_lines:
                lines.append("")   # each node is its own paragraph: no links but the written ones
                lines.extend(node_lines)
        top = self.top_links.get(graph_id, [])
        if top:
            lines.append("")
            for link in top:
                lines.append(pad + "%s -> %s" % (self.end_text(link["from"], link["fromPin"], "output", graph_id),
                                                  self.end_text(link["to"], link["toPin"], "input", graph_id)))
        return lines


def decompile(document, catalog, keep_editor=False):
    """Layer 1 text for a joint-text document: the same ids, keys and links, so it compiles back to the same graph."""
    writer = Writer(document, catalog, keep_editor)
    out = ["joint " + document["asset"]]
    if document.get("props"):
        out.append("props " + " ".join("%s=%s" % (name_text(name), value_text(value)) for name, value in document["props"].items()))
    root = writer.graphs.get(jt.ROOT_GRAPH_ID)
    if root is None:
        raise ValueError("the document has no root graph.")
    if not any(link["from"] == MANAGER_ID for link in root.get("links", [])):
        # The first paragraph would follow start (2.1); a graph without a start link can't be written yet.
        if any(node.get("kind", "node") in ("node", "composite") for node in root["nodes"]):
            raise ValueError("the graph has no link from start; the DSL links start to its first node.")
    out.extend(writer.graph_lines(jt.ROOT_GRAPH_ID, 0))
    text = "\n".join(out) + "\n"
    while "\n\n\n" in text:
        text = text.replace("\n\n\n", "\n\n")
    return text
