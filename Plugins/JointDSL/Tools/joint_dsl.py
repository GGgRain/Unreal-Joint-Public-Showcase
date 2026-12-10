#!/usr/bin/env python3
"""Joint DSL (.jdsl) compiler, 3rd edition. Standard library only. See Docs/JointDslGrammar.md.

A .jdsl file is the source of a Joint manager. It compiles to a joint-text document, which Joint applies like any other.
The compiler is the `jdsl` package next to this file; this module holds the entry points the editor and the tools call.

Commands:
  compile FILE [--emit OUT] [--stdin]      Compile and print (or write) the joint-text document.
  check FILE... [--json] [--stdin]         Compile and validate against the catalog. Files in a `_dsl` folder are
                                           vocabularies: their definitions are checked.
  analyze FILE [--stdin] [--document]      check, plus the definitions of the sources, as JSON (for editors).
  decompile FILE [--out OUT] [--keep-editor]
                                           Write a joint-text document as layer 1 text with the same ids and text keys.
  language-info FILE                       The words of the language and the catalog as the DSL writes it, as JSON.
  compare A B                              Compare two graphs whatever their ids (a .jdsl file or a joint-text document each),
                                           after the normalizations of Docs/JointDslGrammar.md 4.3. Exit 1 when they differ.
  convert DOCUMENT --out FILE [--import VOCABULARY]... [--keys] [--adopt ADOPT_DOCUMENT]
                                           Write a joint-text document in the third edition: calls and forms of the
                                           vocabularies where they match, Joint's own grammar elsewhere. Checked by
                                           compiling it again and comparing (`compare`).
  new ASSET --template NAME [--out FILE]   Write a new .jdsl file from a template (JointScripts/_dsl/_new). --list lists them.
  keys FILE [--stdin] [--write] [--from EXPORT]
                                           The keys of the texts written without one, as Joint gives them (the key in an
                                           export of the asset, else the key derived from the asset, the node id and the
                                           property path), as JSON; --write writes them into the file (`"Hello"#KEY`).

Messages are reported as `file:line:col: severity: message`. Exit codes: 0 = success, 1 = errors in the sources, 3 = environment error.
The editor calls compile_to_files() and the other *_to_file functions through the PythonScriptPlugin.
"""

import argparse
import glob
import hashlib
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import joint_text as jt  # noqa: E402
from jdsl import api, textkeys, writer  # noqa: E402
from jdsl.compiler import DSL_FOLDER, FOUNDATION, KEYWORDS, FileScope, project_root, vocabulary_folders  # noqa: E402
from jdsl.messages import DslError, Messages  # noqa: E402

EXIT_SUCCESS = 0
EXIT_ERRORS = 1
EXIT_ENVIRONMENT = 3

# The version of the machine-readable output (`check --json`, `analyze`, `language-info`).
LANGUAGE_API_VERSION = 3

# The version of the language: raised when the same file can compile to a different document. Joint records it on every
# link to a .jdsl file (UJointDslFormat::FormatVersion) and doesn't apply a file whose link was recorded before
# LANGUAGE_COMPATIBLE_SINCE without review. Source/JointDSL/Private/JointDslFormat.cpp holds the same numbers.
# 2: the 3rd edition (Docs/JointDslGrammar.md); files of the earlier editions don't compile.
LANGUAGE_VERSION = 2
LANGUAGE_COMPATIBLE_SINCE = 2

NEW_FOLDER = "_new"
NEW_ASSET_PLACEHOLDER = "${asset}"
NEW_CHECK_ASSET = "/Game/New/JM_New"


# ---------------------------------------------------------------------------------------------------------------------
# Compile
# ---------------------------------------------------------------------------------------------------------------------

compile_file = api.compile_file
compile_with_compiler = api.compile_with_compiler


def compile_to_text(path, catalog_path=None, source=None):
    document, messages = compile_file(path, catalog_path, source)
    return (jt.to_canonical_text(document) if document is not None else None), messages


def definition_loc(node):
    return node.call_loc or node.loc


def compile_to_files(path, document_out, messages_out, catalog_path=None):
    """For the editor (the JointDSL file format): writes the document (when it compiled), and the messages as JSON with
    "dependencies" (the files the sources imported, absolute) and "sourceMap" (node id -> file, line, col of the line that
    makes it). Returns True on success. The catalog's gameplay tags are not checked here: Joint checks the document's tags
    against the registered ones when it applies it."""
    document, messages, compiler = compile_with_compiler(path, catalog_path or None, check_tags=False)
    text = jt.to_canonical_text(document) if document is not None else None
    if text is not None:
        with open(document_out, "w", encoding="utf-8", newline="") as file:
            file.write(text)
    elif os.path.exists(document_out):
        os.remove(document_out)
    dependencies = []
    source_map = {}
    if compiler is not None:
        main = os.path.normpath(os.path.abspath(path))
        dependencies = sorted(os.path.abspath(file) for file in compiler.files if file != main)
        if document is not None:
            for node_id, node in compiler.nodes.items():
                loc = definition_loc(node)
                if loc is not None and loc.file:
                    source_map[node_id] = {"file": os.path.abspath(loc.file), "line": loc.line, "col": loc.col}
    with open(messages_out, "w", encoding="utf-8", newline="") as file:
        json.dump({"succeeded": text is not None, "messages": messages.items, "dependencies": dependencies,
                   "sourceMap": source_map}, file, ensure_ascii=False, indent=1)
    return text is not None


# ---------------------------------------------------------------------------------------------------------------------
# Decompile
# ---------------------------------------------------------------------------------------------------------------------

def decompile(document, catalog, keep_editor=False):
    return writer.decompile(document, catalog, keep_editor)


def decompile_to_file(document_path, out_path, catalog_path=None):
    """For the editor (a new file from an asset): writes the layer 1 text of a joint-text document. Returns an error
    message, or None when it wrote the file."""
    try:
        document = jt.load_json(document_path, keep_numbers=True)
        catalog = jt.Catalog.load(catalog_path or None, out_path)
        text = decompile(document, catalog)
    except (OSError, ValueError, KeyError) as error:
        return str(error)
    with open(out_path, "w", encoding="utf-8", newline="") as file:
        file.write(text)
    return None


# ---------------------------------------------------------------------------------------------------------------------
# Vocabularies and new files
# ---------------------------------------------------------------------------------------------------------------------

def is_new_template(path):
    parts = os.path.normpath(os.path.abspath(path)).split(os.sep)
    return DSL_FOLDER in parts and NEW_FOLDER in parts


def is_vocabulary(path):
    parts = os.path.normpath(os.path.abspath(path)).split(os.sep)
    return DSL_FOLDER in parts and NEW_FOLDER not in parts


def new_templates(path):
    """{name: file} of the new-file templates: the vocabularies' first, then the project's (JointScripts/_dsl/_new), which
    win on the same name."""
    folders = [os.path.join(folder, NEW_FOLDER) for folder in reversed(vocabulary_folders(path))]
    root = project_root(path)
    if root is not None:
        folders.append(os.path.join(root, "JointScripts", DSL_FOLDER, NEW_FOLDER))
    found = {}
    for folder in folders:
        for file in sorted(glob.glob(os.path.join(folder, "*.jdsl"))):
            found[os.path.splitext(os.path.basename(file))[0]] = os.path.normpath(file)
    return found


def new_file_text(template_file, asset):
    with open(template_file, "r", encoding="utf-8-sig") as file:
        return file.read().replace(NEW_ASSET_PLACEHOLDER, asset)


def template_description(template_file):
    with open(template_file, "r", encoding="utf-8-sig") as file:
        for line in file:
            if line.strip().startswith("#"):
                return line.strip()[1:].strip()
            if line.strip():
                break
    return None


def templates_to_file(origin, result_out):
    """For the editor: writes [{"name", "file", "description"}] of the new-file templates."""
    with open(result_out, "w", encoding="utf-8", newline="") as file:
        json.dump([{"name": name, "file": path, "description": template_description(path) or ""}
                   for name, path in new_templates(origin).items()], file, ensure_ascii=False)


def new_file_to_file(template, asset, out_path, result_out):
    """For the editor: writes a new .jdsl file from a template for the asset. Writes {"error"} (empty when it wrote it)."""
    templates = new_templates(out_path)
    if os.path.exists(out_path):
        error = "%s exists." % out_path
    elif template not in templates:
        error = "no template [%s]. The templates: %s." % (template, ", ".join(templates) or "none")
    else:
        error = ""
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        with open(out_path, "w", encoding="utf-8", newline="") as file:
            file.write(new_file_text(templates[template], asset))
    with open(result_out, "w", encoding="utf-8", newline="") as file:
        json.dump({"error": error}, file, ensure_ascii=False)


def check_vocabulary(path, catalog_path=None, source=None):
    """A vocabulary holds definitions; its object bodies are checked where they are called. (Messages, compiler)."""
    messages = Messages()
    compiler = api.new_compiler(path, catalog_path, source, messages)
    if compiler is None:
        return messages, None
    try:
        compiler.import_file(os.path.normpath(os.path.abspath(path)), None)
    except DslError as error:
        messages.report(error)
    except OSError as error:
        messages.error(None, str(error))
    return messages, compiler


# ---------------------------------------------------------------------------------------------------------------------
# Editors
# ---------------------------------------------------------------------------------------------------------------------

def definitions(compiler):
    """What the sources define: nodes (with the line that makes them), objects, forms and constants."""
    result = []
    if compiler is None:
        return result

    def at(loc):
        return {"file": os.path.abspath(loc.file), "line": loc.line, "col": loc.col} if loc is not None and loc.file else None

    for node_id, node in compiler.nodes.items():
        where = at(definition_loc(node))
        if where:
            item = {"kind": "node", "name": node_id, "nodeKind": node.kind}
            if node.class_path or node.class_name:
                item["class"] = node.class_path or node.class_name[0]
            item.update(where)
            result.append(item)
    seen = set()
    for scope in compiler.files.values():
        if not isinstance(scope, FileScope):
            continue
        for name, obj in scope.objects.items():
            if id(obj) in seen:
                continue
            seen.add(id(obj))
            item = {"kind": "object", "name": name, "doc": obj.doc, "examples": getattr(obj, "examples", []),
                    "params": [{"name": p.name, "type": p.type, "default": p.default is not None} for p in obj.params]
                    + ([{"name": obj.rest.name, "type": obj.rest.type, "rest": True}] if obj.rest else []),
                    "makes": obj.result_type, "slot": obj.has_slot}
            item.update(at(obj.loc) or {})
            result.append(item)
        for name, form in scope.forms.items():
            if id(form) in seen:
                continue
            seen.add(id(form))
            item = {"kind": "form", "name": name, "places": form.places, "in": form.scope_in, "doc": form.doc,
                    "examples": form.examples, "first": form.first_literal()}
            item.update(at(form.loc) or {})
            result.append(item)
        for name, loc in scope.const_locs.items():
            item = {"kind": "const", "name": name}
            item.update(at(loc) or {})
            result.append(item)
    return result


def editor_info(compiler, document, path):
    """What editors show of a file beside its messages (API 3): the names written in the sources and what they are, the
    hints at the end of the lines, where each line is (for completion), what the document made, and the line of each node."""
    if compiler is None:
        return {"references": [], "hints": [], "lines": [], "made": {}, "sourceMap": {}}
    path = os.path.abspath(path)

    def at(loc):
        return {"file": os.path.abspath(loc.file), "line": loc.line, "col": loc.col} if loc is not None and loc.file else None

    references, seen = [], set()
    for kind, name, loc, target in compiler.uses:
        key = (kind, name, loc.file, loc.line, loc.col)
        if key in seen:
            continue
        seen.add(key)
        item = {"kind": kind, "name": name}
        item.update(at(loc))
        if kind == "node":
            node = compiler.nodes.get(name)
            target = definition_loc(node) if node is not None else None
            if node is None:
                item["unknown"] = True
        if target is not None:
            item["target"] = at(target)
        references.append(item)

    hints = []
    in_file = lambda loc: loc is not None and loc.file and os.path.abspath(loc.file) == path
    for loc, name in compiler.arg_names:
        if in_file(loc):
            hints.append({"kind": "param", "name": name, "line": loc.line, "col": loc.col})
    for loc, node_id in compiler.auto_ids:
        if in_file(loc):
            hints.append({"kind": "id", "id": node_id, "line": loc.line, "col": loc.col})
    # Where each top level node goes: the links out of it and of its fragments.
    if document is not None:
        for graph in document["graphs"]:
            top_of = {}

            def walk(node, top):
                top_of[node["id"]] = top
                for fragment in node.get("fragments", []):
                    walk(fragment, top)
            for node in graph["nodes"]:
                walk(node, node["id"])
            targets = {}
            for link in graph.get("links", []):
                top = top_of.get(link["from"], link["from"])
                targets.setdefault(top, []).append({"to": link["to"], "pin": link["fromPin"], "from": link["from"]})
            for node in graph["nodes"]:
                made = compiler.nodes.get(node["id"])
                loc = definition_loc(made) if made is not None else None
                if node.get("kind", "node") not in ("node", "composite") or not in_file(loc):
                    continue
                hints.append({"kind": "flow", "id": node["id"], "graph": graph["id"], "line": loc.line,
                              "targets": targets.get(node["id"], [])})

    lines = [{"line": line, "place": place, "parent": parent}
             for (file, line), (place, parent) in sorted(compiler.places.items(), key=lambda item: item[0][1])
             if file and os.path.abspath(file) == path]
    made = {type_: sorted(names) for type_, names in compiler.made_names.items()}
    source_map = {}
    for node_id, node in compiler.nodes.items():
        where = at(definition_loc(node))
        if where:
            source_map[node_id] = where
    return {"references": references, "hints": hints, "lines": lines, "made": made, "sourceMap": source_map}


def check_file(path, catalog_path=None, source=None):
    """The `check` result of one file: {"file", "vocabulary", "ok", "messages"}."""
    return analyze_file(path, catalog_path, source, symbols=False)


def analyze_file(path, catalog_path=None, source=None, symbols=True, with_document=False):
    path = os.path.abspath(path)
    if is_new_template(path):
        if source is None:
            with open(path, "r", encoding="utf-8-sig") as file:
                source = file.read()
        source = source.replace(NEW_ASSET_PLACEHOLDER, NEW_CHECK_ASSET)
    vocabulary = is_vocabulary(path)
    document = None
    if vocabulary:
        messages, compiler = check_vocabulary(path, catalog_path, source)
        ok = not messages.error_count
    else:
        document, messages, compiler = compile_with_compiler(path, catalog_path, source)
        ok = document is not None
    result = {"apiVersion": LANGUAGE_API_VERSION, "file": path, "vocabulary": vocabulary, "ok": ok, "messages": messages.items}
    if symbols:
        result["catalog"] = compiler.catalog.path if compiler else None
        result["definitions"] = definitions(compiler)
        result.update(editor_info(compiler, document, path))
    if symbols and document is not None:
        result["textKeys"] = textkeys.missing_keys(document, path)
    if with_document and document is not None:
        text = jt.to_canonical_text(document)
        result["document"] = json.loads(text)
        result["documentHash"] = hashlib.md5(text.encode("utf-8")).hexdigest()  # as FJointTextSync::HashText
    return result


def language_info(path, catalog_path=None):
    """The words of the language and the catalog as the DSL writes it, for completion and hover in editors."""
    catalog = jt.Catalog.load(catalog_path, path)
    names = writer.class_names(catalog)
    classes = []
    for class_path, entry in catalog.classes.items():
        item = {"name": names[class_path]}
        item.update(entry)
        classes.append(item)

    def short(path_):
        name = path_.rsplit(".", 1)[-1]
        return name[:-2] if name.endswith("_C") else name

    return {
        "apiVersion": LANGUAGE_API_VERSION,
        "catalog": catalog.path,
        "keywords": sorted(KEYWORDS),
        "values": ["true", "false", "null", "none"],
        "defaultNodeClass": FOUNDATION,
        "nodeKinds": catalog.node_kinds,
        "classes": classes,
        "structs": [dict(name=short(p), path=p, **entry) for p, entry in catalog.structs.items()],
        "objects": [dict(name=short(p), path=p, **entry) for p, entry in catalog.objects.items()],
        "enums": catalog.enums,
    }


# ---------------------------------------------------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------------------------------------------------

def run_keys(args, source):
    if args.write and source is not None:
        print("--write writes the file; it can't be used with --stdin.", file=sys.stderr)
        return EXIT_ENVIRONMENT
    document, messages, _ = api.compile_with_compiler(os.path.abspath(args.file), args.catalog, source)
    if messages.items:
        print(messages.format(), file=sys.stderr)
    if document is None:
        return EXIT_ERRORS
    export = None
    if args.export:
        with open(args.export, "r", encoding="utf-8-sig") as file:
            export = json.load(file)
        if export.get("asset") and textkeys.package_of(export["asset"]) != textkeys.package_of(document["asset"]):
            print("%s is an export of %s, not of %s." % (args.export, export["asset"], document["asset"]), file=sys.stderr)
            return EXIT_ENVIRONMENT
    keys = textkeys.missing_keys(document, args.file, export)
    if not args.write:
        print(json.dumps({"apiVersion": LANGUAGE_API_VERSION, "file": os.path.abspath(args.file), "keys": keys}, ensure_ascii=False, indent=1))
        return EXIT_SUCCESS
    if keys:
        with open(args.file, "rb") as file:
            raw = file.read()
        bom = raw.startswith(b"\xef\xbb\xbf")
        text = textkeys.insert_keys(raw.decode("utf-8-sig"), keys)
        with open(args.file, "wb") as file:
            file.write((b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8"))
    print("%s: %d key(s) written" % (args.file, len(keys)))
    return EXIT_SUCCESS


def main(argv=None):
    parser = argparse.ArgumentParser(description="Joint DSL compiler (3rd edition).")
    parser.add_argument("--catalog", help="Path of joint-catalog.json. Found from the source when omitted.")
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("compile")
    p.add_argument("file")
    p.add_argument("--emit")
    p.add_argument("--stdin", action="store_true")
    p = commands.add_parser("check")
    p.add_argument("files", nargs="+")
    p.add_argument("--json", action="store_true")
    p.add_argument("--stdin", action="store_true")
    p = commands.add_parser("analyze")
    p.add_argument("file")
    p.add_argument("--stdin", action="store_true")
    p.add_argument("--document", action="store_true")
    p = commands.add_parser("decompile")
    p.add_argument("file")
    p.add_argument("--out")
    p.add_argument("--keep-editor", action="store_true")
    p = commands.add_parser("language-info")
    p.add_argument("file")
    p = commands.add_parser("compare")
    p.add_argument("a")
    p.add_argument("b")
    p = commands.add_parser("convert")
    p.add_argument("document")
    p.add_argument("--out", required=True)
    p.add_argument("--import", dest="imports", action="append", default=[])
    p.add_argument("--keys", action="store_true")
    p.add_argument("--adopt", metavar="ADOPT_DOCUMENT")
    p = commands.add_parser("new")
    p.add_argument("asset", nargs="?")
    p.add_argument("--template")
    p.add_argument("--out")
    p.add_argument("--list", action="store_true")
    p.add_argument("--from", dest="origin")
    p = commands.add_parser("keys")
    p.add_argument("file")
    p.add_argument("--stdin", action="store_true")
    p.add_argument("--write", action="store_true")
    p.add_argument("--from", dest="export")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    source = None
    if getattr(args, "stdin", False):
        source = sys.stdin.buffer.read().decode("utf-8-sig")
    try:
        if args.command == "compile":
            text, messages = compile_to_text(args.file, args.catalog, source)
            if messages.items:
                print(messages.format(), file=sys.stderr)
            if text is None:
                return EXIT_ERRORS
            if args.emit:
                with open(args.emit, "w", encoding="utf-8", newline="") as file:
                    file.write(text)
            else:
                sys.stdout.write(text)
            return EXIT_SUCCESS
        if args.command == "check":
            if source is not None and len(args.files) != 1:
                print("--stdin reads one file.", file=sys.stderr)
                return EXIT_ENVIRONMENT
            results = [check_file(file, args.catalog, source) for file in args.files]
            if args.json:
                print(json.dumps({"apiVersion": LANGUAGE_API_VERSION, "files": results}, ensure_ascii=False, indent=1))
            else:
                for result in results:
                    for item in result["messages"]:
                        where = "%s:%d:%d" % (item["file"], item["line"], item["col"]) if item["file"] else result["file"]
                        print("%s: %s: %s" % (where, item["severity"], item["message"]))
                    print("%s: %s" % (result["file"], "ok" if result["ok"] else "FAILED"))
            return EXIT_SUCCESS if all(result["ok"] for result in results) else EXIT_ERRORS
        if args.command == "analyze":
            result = analyze_file(args.file, args.catalog, source, with_document=args.document)
            print(json.dumps(result, ensure_ascii=False, indent=1))
            return EXIT_SUCCESS if result["ok"] else EXIT_ERRORS
        if args.command == "decompile":
            document = jt.load_json(args.file, keep_numbers=True)
            catalog = jt.Catalog.load(args.catalog, args.out or args.file)
            text = decompile(document, catalog, args.keep_editor)
            if args.out:
                with open(args.out, "w", encoding="utf-8", newline="") as file:
                    file.write(text)
            else:
                sys.stdout.write(text)
            return EXIT_SUCCESS
        if args.command == "compare":
            from jdsl.compare import compare
            documents = []
            for path in (args.a, args.b):
                if path.lower().endswith(".jdsl"):
                    document, messages = compile_file(path, args.catalog)
                    if document is None:
                        print(messages.format(), file=sys.stderr)
                        return EXIT_ERRORS
                    document = jt.load_json_text(jt.to_canonical_text(document)) if hasattr(jt, "load_json_text") else json.loads(jt.to_canonical_text(document), parse_float=jt.RawNumber, parse_int=jt.RawNumber)
                else:
                    document = jt.load_json(path, keep_numbers=True)
                documents.append(document)
            catalog = jt.Catalog.load(args.catalog, args.a)
            differences = compare(documents[0], documents[1], catalog)
            for difference in differences:
                print(difference)
            print("%d difference(s)." % len(differences))
            return EXIT_SUCCESS if not differences else EXIT_ERRORS
        if args.command == "keys":
            return run_keys(args, source)
        if args.command == "convert":
            from jdsl.convert import convert_document
            document = jt.load_json(args.document, keep_numbers=True)
            catalog = jt.Catalog.load(args.catalog, args.out)
            converted = {}
            # Adopting keeps the asset's text keys in the file, so the translations stay with the texts.
            text, differences = convert_document(document, catalog, os.path.abspath(args.out), args.imports or ["joint-native.jdsl"],
                                                 args.keys or bool(args.adopt), out=converted)
            with open(args.out, "w", encoding="utf-8", newline="") as file:
                file.write(text)
            for difference in differences:
                print(difference)
            print("%s: %s" % (args.out, "same graph" if not differences else "%d difference(s)" % len(differences)))
            if differences:
                return EXIT_ERRORS
            if args.adopt:
                from jdsl.adopt import adopt_document, write_document
                adopt, problems = adopt_document(converted["compiled"], document, converted["names"], catalog)
                for problem in problems:
                    print(problem)
                if adopt is None:
                    print("%s: not written, %d problem(s)." % (args.adopt, len(problems)))
                    return EXIT_ERRORS
                write_document(adopt, args.adopt)
                print("%s: the document with the asset's guids. Apply it once, then link the asset to %s." % (args.adopt, args.out))
            return EXIT_SUCCESS
        if args.command == "new":
            templates = new_templates(args.origin or args.out or os.getcwd())
            if args.list:
                print(json.dumps([{"name": name, "file": path, "description": template_description(path) or ""}
                                  for name, path in templates.items()], ensure_ascii=False, indent=1))
                return EXIT_SUCCESS
            if not args.asset or args.template not in templates:
                print("give the asset and --template, one of: %s." % (", ".join(templates) or "none"), file=sys.stderr)
                return EXIT_ENVIRONMENT
            text = new_file_text(templates[args.template], args.asset)
            if args.out:
                if os.path.exists(args.out):
                    print("%s exists." % args.out, file=sys.stderr)
                    return EXIT_ENVIRONMENT
                os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
                with open(args.out, "w", encoding="utf-8", newline="") as file:
                    file.write(text)
            else:
                sys.stdout.write(text)
            return EXIT_SUCCESS
        if args.command == "language-info":
            print(json.dumps(language_info(args.file, args.catalog), ensure_ascii=False, indent=1))
            return EXIT_SUCCESS
    except (OSError, ValueError) as error:
        print("error: %s" % error, file=sys.stderr)
        return EXIT_ENVIRONMENT
    return EXIT_ENVIRONMENT


if __name__ == "__main__":
    sys.exit(main())
