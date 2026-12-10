"""Adopt the nodes of an asset in the file converted from it (Docs/JointDslGrammar.md 4.2; Joint's JointNodeRecordsPlan.md 3.7).

The converter makes each part of the file from nodes of the asset, and names them from their content: applied as it is,
the file would make new nodes (new objects, new guids) and remove the asset's, which breaks what points at them from
outside (a level sequence's Joint section, another asset's node pointer).

The adopt document is the document the file compiles to, with, on each node, the guid of the asset's node it was made
from. Applied once, Joint matches each node by its guid and only renames it. Then the asset is linked to the file, whose
next apply plans nothing for those nodes.

Where each node came from, without guessing:
1. the pairing that proved the file makes the same graph (compare.py): the manager's fragments in order, the nodes the
   links reach pin by pin, and the fragments of paired nodes in order;
2. the names the converter gave the asset's nodes, which must agree with that pairing.
A node that no link reaches is paired by its order and class only when no other node is like it. Otherwise the file is
written, and the adopt document is not: which node it was made from is not known.

Comment boxes are paired by their text and the nodes they go around. Connectors and reroutes are made again.
"""

import copy

import joint_text as jt

from . import compare as cmp

INSTANCE_KINDS = ("node", "composite")
EDITOR_ONLY = ("comment", "connector", "reroute")


def walk(nodes):
    for node in nodes:
        yield node
        yield from walk(node.get("fragments", []))


def all_nodes(document):
    for graph in document["graphs"]:
        yield from walk(graph["nodes"])


def kind(node):
    return node.get("kind", "node")


def comment_text(node):
    value = node.get("comment")
    return value.get("$text") if isinstance(value, dict) else value


def adopt_document(compiled, original, names, catalog):
    """(document, problems): the compiled document with the guids of the original's nodes it was made from.
    names: the original's node id -> the name the converter gave it. The document is None when there are problems."""
    problems = []

    if len(compiled["graphs"]) != 1 or len(original["graphs"]) != 1:
        # A graph with sub graphs is written in layer 1, with the asset's own ids.
        original_ids = {node["id"] for node in all_nodes(original)}
        pairs = {node["id"]: node["id"] for node in all_nodes(compiled) if node["id"] in original_ids}
    else:
        pairs, by_order, differences = cmp.pair_nodes(compiled, original, catalog)
        problems.extend("not the same graph: " + difference for difference in differences)
        for compiled_id, rival in sorted(by_order.items()):
            if rival:
                problems.append("[%s]: no link reaches it, and another node is like it, so which node of the asset it was made from "
                                "is not known." % compiled_id)
        for original_id, name in sorted(names.items()):
            if name in pairs and pairs[name] != original_id:
                problems.append("[%s]: the converter made it from [%s], and the graphs pair it with [%s]." % (name, original_id, pairs[name]))

    originals = {node["id"]: node for node in all_nodes(original)}
    document = copy.deepcopy(compiled)
    adopted = set()

    for node in all_nodes(document):
        node_kind = kind(node)
        if node_kind in EDITOR_ONLY or node_kind == "manager":
            continue
        original_id = pairs.get(node["id"])
        source = originals.get(original_id) if original_id else None
        if source is None:
            if node_kind in INSTANCE_KINDS or node_kind == "tunnel":
                problems.append("[%s] (%s): no node of the asset was made into it." % (node["id"], cmp.short(node.get("class")) or node_kind))
            continue
        if not source.get("guid"):
            problems.append("[%s]: the asset's node [%s] has no guid in the export." % (node["id"], original_id))
            continue
        node["guid"] = source["guid"]
        adopted.add(original_id)

    for original_id, source in originals.items():
        if kind(source) in INSTANCE_KINDS and original_id not in adopted:
            problems.append("the asset's node [%s] (%s) is not in the file." % (original_id, cmp.short(source.get("class"))))

    adopt_comments(document, original, pairs)
    return (None if problems else document), problems


def adopt_comments(document, original, pairs):
    """A comment box keeps its object (and its size and color) when one comment of the asset has its text and goes around
    the same nodes."""
    def key(node, mapping):
        wraps = tuple(sorted(mapping(item) for item in node.get("wraps", [])))
        return comment_text(node), wraps

    candidates = {}
    for node in all_nodes(original):
        if kind(node) == "comment" and node.get("guid"):
            candidates.setdefault(key(node, lambda item: item), []).append(node)
    claimed = set()
    for node in all_nodes(document):
        if kind(node) != "comment":
            continue
        matches = [match for match in candidates.get(key(node, lambda item: pairs.get(item, "?" + item)), []) if match["id"] not in claimed]
        if len(matches) == 1:
            node["guid"] = matches[0]["guid"]
            claimed.add(matches[0]["id"])


def write_document(document, path):
    with open(path, "w", encoding="utf-8", newline="\n") as file:
        file.write(jt.to_canonical_text(document))
