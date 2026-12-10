"""Compile entry points."""

import json
import os

import joint_text as jt

from .compiler import Compiler
from .messages import Messages


def new_compiler(path, catalog_path, source, messages, check_tags=True):
    try:
        catalog = jt.Catalog.load(catalog_path, path)
    except (OSError, ValueError) as error:
        messages.error(None, str(error))
        return None
    if not check_tags:
        catalog.gameplay_tags = None
    compiler = Compiler(catalog, messages)
    if source is not None:
        compiler.sources[os.path.normpath(os.path.abspath(path))] = source
    return compiler


def compile_with_compiler(path, catalog_path=None, source=None, check_tags=True):
    """(document or None, Messages, compiler). The document is None when the sources have errors."""
    messages = Messages()
    compiler = new_compiler(path, catalog_path, source, messages, check_tags)
    if compiler is None:
        return None, messages, None
    document = compiler.compile_file(path)
    if document is None or messages.error_count:
        return None, messages, compiler
    # The offline checks of joint_text, told at the line that makes the node.
    report = jt.Report(path)
    jt.Validator(compiler.catalog, report).validate(json.loads(jt.to_canonical_text(document)))
    for message in report.messages:
        segments = message["path"].split("/")
        node_ids = [segment for segment in segments if segment in compiler.nodes]
        loc = None
        if node_ids:
            node = compiler.nodes[node_ids[-1]]
            loc = node.call_loc or node.loc
        severity = message["severity"]
        if "is not a default" in message["message"]:
            severity = "info"  # pins made from properties are known only to the engine's validate (1.5)
        messages.add(severity, loc, "%s: %s" % (message["path"], message["message"]))
    if messages.error_count:
        return None, messages, compiler
    return document, messages, compiler


def compile_file(path, catalog_path=None, source=None):
    document, messages, _ = compile_with_compiler(path, catalog_path, source)
    return document, messages
