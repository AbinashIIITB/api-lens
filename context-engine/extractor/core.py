import os
from pathlib import Path
from typing import Optional
import tree_sitter

from extractor.config import LANG_MAP, SKIP_DIRS

def _get_parser(lang: tree_sitter.Language) -> tree_sitter.Parser:
    """Create a parser for the given language."""
    parser = tree_sitter.Parser(lang)
    return parser

def _parse_file(file_path: Path) -> tuple[Optional[tree_sitter.Tree], Optional[tree_sitter.Language], bytes]:
    """Parse a source file and return (tree, language, raw_bytes)."""
    ext = file_path.suffix.lower()
    lang = LANG_MAP.get(ext)
    if lang is None:
        return None, None, b""
    raw = file_path.read_bytes()
    parser = _get_parser(lang)
    tree = parser.parse(raw)
    return tree, lang, raw

def _node_text(node: tree_sitter.Node, source: bytes) -> str:
    """Extract the text of a tree-sitter node."""
    return source[node.start_byte:node.end_byte].decode("utf-8", errors="replace")

def _collect_source_files(repo_path: Path) -> list[Path]:
    """Walk the repo and collect every file we can parse."""
    results: list[Path] = []
    for root, dirs, files in os.walk(repo_path):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for fname in files:
            p = Path(root) / fname
            if p.suffix.lower() in LANG_MAP:
                results.append(p)
    return results

def _walk(node: tree_sitter.Node):
    """Depth-first walk yielding every node in the AST."""
    yield node
    for child in node.children:
        yield from _walk(child)

def _extract_function_body(file_path: Path, func_name: str) -> Optional[str]:
    """Given a file and a function/method name, extract its full source."""
    if not file_path.exists():
        return None
    tree, lang, raw = _parse_file(file_path)
    if tree is None:
        return None

    for node in _walk(tree.root_node):
        if node.type in (
            "function_definition", "async_function_definition",    # Python
            "function_declaration", "method_definition",            # JS/TS
            "arrow_function",                                       # JS/TS
            "method_declaration",                                   # Java
        ):
            name_node = node.child_by_field_name("name")
            if name_node and _node_text(name_node, raw) == func_name:
                return _node_text(node, raw)

    # Fallback: search for class methods
    for node in _walk(tree.root_node):
        if node.type in ("class_declaration", "class_definition"):
            for child in _walk(node):
                if child.type in ("method_definition", "function_definition", "method_declaration"):
                    name_node = child.child_by_field_name("name")
                    if name_node and _node_text(name_node, raw) == func_name:
                        return _node_text(child, raw)

    return None

def _extract_class_body(file_path: Path, class_name: str) -> Optional[str]:
    """Extract an entire class definition from a file."""
    if not file_path.exists():
        return None
    tree, lang, raw = _parse_file(file_path)
    if tree is None:
        return None

    for node in _walk(tree.root_node):
        if node.type in ("class_definition", "class_declaration"):
            name_node = node.child_by_field_name("name")
            if name_node and _node_text(name_node, raw) == class_name:
                return _node_text(node, raw)
    return None
