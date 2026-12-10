"""Text keys written into the source (Docs/JointDslGrammar.md 1.7, "텍스트 키").

A text written without a key gets its key from Joint when the document is applied: the key the text already has, else a key
derived from the asset, the node id and the property path (Joint's JointTextFormat.md, Text). Renaming a node changes that
derived key, and the translations of the text are lost. `keys` writes the key into the source (`"Hello"#KEY`), so the key stays
with the text. The key is the one Joint gives, so writing it changes nothing in the asset:

- the key of the text in an export of the asset (`--from`), when given and the asset has a text at that place;
- else the derived key, the one Joint gave (or will give) a text that came without a key.
"""

import os

import joint_text as jt


class KeylessText(str):
    """A text value written without a key: the string, and the place of its literal (Loc, with `end`)."""

    def __new__(cls, value, loc):
        text = super().__new__(cls, value)
        text.loc = loc
        return text


def package_of(asset):
    """/Game/A/JM_B.JM_B -> /Game/A/JM_B (Joint's FJointTextImportContext::AssetPath)."""
    return asset.split(".", 1)[0]


def derived_key(asset, node_id, path):
    """The key Joint gives a new text without a key (FJointPropertyCodec ImportText)."""
    return jt.deterministic_guid_digits("%s|%s|%s" % (package_of(asset), node_id, path))


def _texts(value, path, out):
    """The texts of a value with their property paths, as Joint's importer names them."""
    if isinstance(value, KeylessText):
        out.append((path, value))
    elif isinstance(value, dict):
        if "$text" in value:
            out.append((path, value))
            return
        if any(key in value for key in ("$table", "$node", "$export")):
            return
        for key, item in value.items():
            if not key.startswith("$"):
                _texts(item, "%s.%s" % (path, key) if path else key, out)
    elif isinstance(value, list):
        pairs = bool(value) and all(isinstance(item, dict) and set(item) == {"key", "value"} for item in value)
        for index, item in enumerate(value):
            place = "%s[%d]" % (path, index)
            if pairs:
                _texts(item["key"], place + ".key", out)
                _texts(item["value"], place, out)
            else:
                _texts(item, place, out)


def text_places(document):
    """(node id, property path, value) of every text of a joint-text document. The manager's properties are "$manager"."""
    found = []

    def add(node_id, props):
        texts = []
        _texts(props or {}, "", texts)
        found.extend((node_id, path, value) for path, value in texts)

    add("$manager", document.get("props"))

    def walk(node):
        add(node["id"], node.get("props"))
        for fragment in node.get("fragments", []):
            walk(fragment)

    for graph in document.get("graphs", []):
        for node in graph.get("nodes", []):
            walk(node)
    return found


def asset_keys(export):
    """{(node id, path): (ns, key)} of the texts with a key in an export of the asset."""
    keys = {}
    for node_id, path, value in text_places(export):
        if isinstance(value, dict) and value.get("key") and not value.get("invariant"):
            keys[(node_id, path)] = (value.get("ns") or "", value["key"])
    return keys


def missing_keys(document, file, export=None):
    """The keys to write into `file`: [{"line", "col", "key", "ns"?, "node", "path"}], at the end of each literal of a text
    without a key. A literal that makes texts at more than one place (a form that uses a parameter twice, a loop) is left out:
    one key would join texts that Joint keys apart."""
    file = os.path.abspath(file)
    known = asset_keys(export) if export else {}
    by_literal = {}
    for node_id, path, value in text_places(document):
        if not isinstance(value, KeylessText) or value.loc is None or value.loc.end is None:
            continue
        if not value.loc.file or os.path.abspath(value.loc.file) != file:
            continue
        by_literal.setdefault(value.loc.end, []).append((node_id, path))
    result = []
    for (line, col), places in sorted(by_literal.items()):
        if len(places) != 1:
            continue
        node_id, path = places[0]
        ns, key = known.get((node_id, path), ("", derived_key(document["asset"], node_id, path)))
        item = {"line": line, "col": col, "key": key, "node": node_id, "path": path}
        if ns:
            item["ns"] = ns
        result.append(item)
    return result


def insert_keys(source, keys):
    """The source with `#KEY` (or `#NS:KEY`) after each literal."""
    lines = source.split("\n")
    for item in sorted(keys, key=lambda entry: (entry["line"], entry["col"]), reverse=True):
        index = item["line"] - 1
        col = item["col"] - 1
        mark = "#" + ("%s:%s" % (item["ns"], item["key"]) if item.get("ns") else item["key"])
        lines[index] = lines[index][:col] + mark + lines[index][col:]
    return "\n".join(lines)
