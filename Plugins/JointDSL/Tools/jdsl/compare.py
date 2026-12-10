"""Compare two joint-text documents as graphs, whatever their ids (Docs/JointDslGrammar.md 4.3, I5, I6).

Both documents are normalized first (4.3):
- the paths through connectors and reroutes become direct links, and editor-only nodes go (comment boxes, layouts, ed values);
- texts lose their keys;
- a speaker fragment moves to the front of its sequence when nothing before it waits;
- properties equal to the class default (when the catalog knows it) are dropped, and so are the properties a node fills
  from its links (category "Internal - Connection": the links are compared).

Then the nodes are paired: the manager fragments in order, the top level nodes by the links from start (pin by pin), and the
fragments of paired nodes in order. What is left is paired by its order and class. The result lists the differences.
"""

import copy
import json

import joint_text as jt
from . import writer as wr

MANAGER_ID = "manager"
SPEAKER_CLASSES = ("DF_SpeakerAndListener",)
SEQUENCE_CLASSES = ("DF_Sequence",)
WAITING_CLASSES = ("DF_Sustain", "DF_ServerClient_WaitSkip", "DF_ServerClient_Vote", "DF_Select")
WAIT_PROPERTIES = ("bWaitUntilFinish", "bWaitUntilLevelSequencerEnds", "bWaitUntilJointEnd")


def short(class_path):
    name = (class_path or "").rsplit(".", 1)[-1]
    return name[:-2] if name.endswith("_C") else name


def plain(value):
    """A value without text keys and with numbers as floats, for comparing."""
    if isinstance(value, dict):
        if "$text" in value and set(value) <= {"$text", "key", "ns"}:
            return value["$text"]
        return {key: plain(item) for key, item in value.items()}
    if isinstance(value, list):
        return [plain(item) for item in value]
    if isinstance(value, jt.RawNumber) or (isinstance(value, (int, float)) and not isinstance(value, bool)):
        number = float(value)
        return round(number, 5)
    return value


class Graph:
    """One graph of a document, normalized."""

    def __init__(self, graph, catalog):
        self.catalog = catalog
        self.nodes = {}       # top level id -> node
        self.order = []       # top level ids in order
        self.manager = None
        self.parent = {}      # fragment id -> top level id
        self.fragments = {}   # any id -> node dict
        kinds = {}
        for node in graph["nodes"]:
            kind = node.get("kind", "node")
            kinds[node["id"]] = (kind, node)
            if kind == "manager":
                self.manager = node
                self.index(node, node["id"])
            elif kind in ("node", "composite", "tunnel"):
                self.nodes[node["id"]] = node
                self.order.append(node["id"])
                self.index(node, node["id"])
        self.links = self.direct_links(graph.get("links", []), kinds)
        for node in self.fragments.values():
            self.normalize(node)

    def index(self, node, top):
        self.fragments[node["id"]] = node
        self.parent[node["id"]] = top
        for fragment in node.get("fragments", []):
            self.index(fragment, top)

    def direct_links(self, links, kinds, names=None):
        """Links with the connectors and reroutes taken out: [(from, pin, to)]. names (a list) gets, for each of them, the
        name of the connectors it goes through, or None."""
        out = {}
        for link in links:
            out.setdefault(link["from"], []).append(link)
        outputs = {}   # connector guid -> the output connector's id
        for node_id, (kind, node) in kinds.items():
            ed = node.get("ed") or {}
            if kind == "connector" and ed.get("Direction") != "EGPD_Input":
                outputs[ed.get("ConnectorGuid")] = node_id

        def ends(node_id, seen, name):
            kind, node = kinds.get(node_id, ("node", None))
            if kind == "reroute":
                return [end for link in out.get(node_id, []) for end in ends(link["to"], seen | {node_id}, name)] if node_id not in seen else []
            if kind == "connector":
                ed = node.get("ed") or {}
                source = node_id if ed.get("Direction") != "EGPD_Input" else outputs.get(ed.get("ConnectorGuid"))
                if source is None or source in seen:
                    return []
                label = ed.get("ConnectorName")
                label = label.get("$text") if isinstance(label, dict) else label
                return [end for link in out.get(source, []) for end in ends(link["to"], seen | {source, node_id}, name or label or "")]
            return [(node_id, name)]

        result = []
        for link in links:
            if kinds.get(link["from"], ("node",))[0] in ("reroute", "connector", "comment"):
                continue
            for to, name in ends(link["to"], set(), None):
                entry = (link["from"], link["fromPin"], to)
                if entry not in result:
                    result.append(entry)
                    if names is not None:
                        names.append(name)
        return result

    def normalize(self, node):
        node.pop("layout", None)
        node.pop("ed", None)
        node.pop("guid", None)
        node.pop("comment", None)
        entry = self.catalog.classes.get(node.get("class")) if self.catalog else None
        props = wr.without_link_filled(self.catalog, node)
        if entry:
            defaults = {prop["name"]: prop["default"] for prop in entry.get("properties", []) if "default" in prop}
            props = {name: value for name, value in props.items() if not (name in defaults and plain(defaults[name]) == plain(value))}
        node["props"] = props
        move_speaker(node)


def move_speaker(node):
    """A speaker fragment goes to the front of its sequence when nothing before it waits (4.3)."""
    if short(node.get("class")) in SEQUENCE_CLASSES:
        fragments = node.get("fragments", [])
        for index, fragment in enumerate(fragments):
            if short(fragment.get("class")) in SPEAKER_CLASSES:
                if index and not any(waits(before) for before in fragments[:index]):
                    fragments.insert(0, fragments.pop(index))
                break


def waits(fragment):
    if short(fragment.get("class")) in WAITING_CLASSES:
        return True
    props = fragment.get("props") or {}
    return any(props.get(name) is True for name in WAIT_PROPERTIES)


class Comparer:
    def __init__(self, a, b, catalog):
        self.catalog = catalog
        self.a, self.b = Graph(a, catalog), Graph(b, catalog)
        self.pairs = {}      # a id -> b id
        self.back = {}
        self.differences = []
        # Top level a ids paired by order and class (no link reached them), with whether another node could have been
        # paired instead: a node with the same signature was left on either side.
        self.by_order = {}

    def pair(self, a_id, b_id, where):
        if a_id in self.pairs or b_id in self.back:
            if self.pairs.get(a_id) != b_id:
                self.differences.append("%s: [%s] and [%s] are paired with other nodes already." % (where, a_id, b_id))
            return False
        self.pairs[a_id] = b_id
        self.back[b_id] = a_id
        return True

    def pair_tree(self, a_node, b_node, where):
        if not self.pair(a_node["id"], b_node["id"], where):
            return
        here = "%s > %s" % (where, short(a_node.get("class")) or a_node.get("kind", "node"))
        if short(a_node.get("class")) != short(b_node.get("class")) or a_node.get("kind", "node") != b_node.get("kind", "node"):
            self.differences.append("%s: class %s here, %s there." % (here, short(a_node.get("class")) or a_node.get("kind"),
                                                                    short(b_node.get("class")) or b_node.get("kind")))
            return
        a_fragments, b_fragments = a_node.get("fragments", []), b_node.get("fragments", [])
        if [short(f.get("class")) for f in a_fragments] != [short(f.get("class")) for f in b_fragments]:
            self.differences.append("%s: fragments [%s] here, [%s] there." % (
                here, ", ".join(short(f.get("class")) for f in a_fragments), ", ".join(short(f.get("class")) for f in b_fragments)))
            return
        for a_fragment, b_fragment in zip(a_fragments, b_fragments):
            self.pair_tree(a_fragment, b_fragment, here)

    def run(self):
        a, b = self.a, self.b
        if a.manager is not None and b.manager is not None:
            self.pair_tree(a.manager, b.manager, "manager")
        # Walk the links from start, pairing the targets of paired pins.
        queue = [(MANAGER_ID, MANAGER_ID)]
        seen = set()
        while queue:
            a_from, b_from = queue.pop(0)
            if (a_from, b_from) in seen:
                continue
            seen.add((a_from, b_from))
            a_tree = self.tree_ids(a, a_from)
            for a_source, pin, a_to in a.links:
                if a_source not in a_tree:
                    continue
                b_source = self.pairs.get(a_source)
                b_targets = [to for source, b_pin, to in b.links if source == b_source and b_pin == pin]
                a_targets = [to for source, a_pin, to in a.links if source == a_source and a_pin == pin]
                if len(a_targets) != len(b_targets):
                    continue
                b_to = b_targets[a_targets.index(a_to)]
                if a_to in a.nodes and b_to in b.nodes and a_to not in self.pairs and b_to not in self.back:
                    self.pair_tree(a.nodes[a_to], b.nodes[b_to], "[%s]" % a_to)
                    queue.append((a_to, b_to))
        # What links didn't reach: by order and class.
        rest_b = [node_id for node_id in b.order if node_id not in self.back]
        for a_id in a.order:
            if a_id in self.pairs:
                continue
            signature = self.signature(a.nodes[a_id])
            candidates = [b_id for b_id in rest_b if self.signature(b.nodes[b_id]) == signature]
            match = candidates[0] if candidates else None
            if match is None:
                self.differences.append("[%s] (%s) has no node like it there." % (a_id, signature))
                continue
            rivals = [other for other in a.order if other != a_id and other not in self.pairs and self.signature(a.nodes[other]) == signature]
            self.by_order[a_id] = len(candidates) > 1 or bool(rivals)
            rest_b.remove(match)
            self.pair_tree(a.nodes[a_id], b.nodes[match], "[%s]" % a_id)
        for b_id in rest_b:
            self.differences.append("there: [%s] (%s) has no node like it here." % (b_id, self.signature(b.nodes[b_id])))
        self.compare_props()
        self.compare_links()
        return self.differences

    @staticmethod
    def tree_ids(graph, top):
        if top == MANAGER_ID:
            return {MANAGER_ID}
        return {node_id for node_id, parent in graph.parent.items() if parent == top}

    @staticmethod
    def signature(node):
        def walk(n):
            return short(n.get("class")) + ("(" + ",".join(walk(f) for f in n.get("fragments", [])) + ")" if n.get("fragments") else "")
        return walk(node)

    def mapped(self, value):
        """value of a, with its node references written as b's ids."""
        if isinstance(value, dict):
            if set(value) == {"$node"}:
                return {"$node": self.pairs.get(value["$node"], "?" + str(value["$node"]))}
            return {key: self.mapped(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self.mapped(item) for item in value]
        return value

    def compare_props(self):
        for a_id, b_id in self.pairs.items():
            a_node, b_node = self.a.fragments.get(a_id), self.b.fragments.get(b_id)
            if a_node is None or b_node is None:
                continue
            a_props = plain(self.mapped(a_node.get("props") or {}))
            b_props = plain(b_node.get("props") or {})
            if a_props != b_props:
                for name in sorted(set(a_props) | set(b_props)):
                    if a_props.get(name) != b_props.get(name):
                        self.differences.append("[%s] (%s) %s: %s here, %s there." % (
                            a_id, short(a_node.get("class")), name, json.dumps(a_props.get(name), ensure_ascii=False)[:120],
                            json.dumps(b_props.get(name), ensure_ascii=False)[:120]))

    def compare_links(self):
        a_links = sorted((self.pairs.get(f, "?" + f), p, self.pairs.get(t, "?" + t)) for f, p, t in self.a.links)
        b_links = sorted(self.b.links)
        for link in a_links:
            if link not in b_links:
                self.differences.append("link %s:%s -> %s is only here (%s)." % (link + (self.back.get(link[0], link[0]),)))
        for link in b_links:
            if link not in a_links:
                self.differences.append("link %s:%s -> %s is only there." % link)


def pair_nodes(a, b, catalog=None):
    """(pairs, by_order, differences) for the root graphs of two documents: a id -> b id for every node with an instance
    (top level nodes and fragments, the manager's fragments), and the top level a ids that were paired by order and class,
    with whether that pairing had a rival (True: another node could have been paired instead)."""
    a_root = next(graph for graph in a["graphs"] if graph["id"] == jt.ROOT_GRAPH_ID)
    b_root = next(graph for graph in b["graphs"] if graph["id"] == jt.ROOT_GRAPH_ID)
    comparer = Comparer(copy.deepcopy(a_root), copy.deepcopy(b_root), catalog)
    differences = comparer.run()
    return comparer.pairs, comparer.by_order, differences


def compare(a, b, catalog=None):
    """The differences between two joint-text documents (lists of messages, empty when they are the same graph)."""
    differences = []
    a_graphs = {graph["id"]: graph for graph in a["graphs"]}
    b_graphs = {graph["id"]: graph for graph in b["graphs"]}
    if len(a_graphs) != len(b_graphs):
        differences.append("%d graphs here, %d there." % (len(a_graphs), len(b_graphs)))
    a_root, b_root = a_graphs.get(jt.ROOT_GRAPH_ID), b_graphs.get(jt.ROOT_GRAPH_ID)
    differences.extend(Comparer(copy.deepcopy(a_root), copy.deepcopy(b_root), catalog).run())
    return differences
