import re
from pathlib import Path
import tree_sitter
from models.ast_models import DiscoveredEndpoint
from extractor.core import _walk, _node_text

_JS_HTTP_METHODS = {"get", "post", "put", "delete", "patch", "options", "head", "all"}

def _discover_js_ts_routes(tree: tree_sitter.Tree, source: bytes, file_path: str) -> list[DiscoveredEndpoint]:
    """Scan a JS/TS AST for Express-style route registrations."""
    endpoints: list[DiscoveredEndpoint] = []
    root = tree.root_node

    for node in _walk(root):
        if node.type != "call_expression":
            continue
        func_node = node.child_by_field_name("function")
        if func_node is None or func_node.type != "member_expression":
            continue
        prop = func_node.child_by_field_name("property")
        if prop is None:
            continue
        method_name = _node_text(prop, source).lower()
        if method_name not in _JS_HTTP_METHODS:
            continue

        args = node.child_by_field_name("arguments")
        if args is None or args.named_child_count == 0:
            continue
        first_arg = args.named_children[0]
        route_str = _node_text(first_arg, source).strip("\"'`")

        handler_name = None
        if args.named_child_count >= 2:
            last_arg = args.named_children[-1]
            if last_arg.type == "identifier":
                handler_name = _node_text(last_arg, source)
            elif last_arg.type in ("arrow_function", "function_expression", "function"):
                handler_name = f"<anonymous@L{last_arg.start_point[0]+1}>"

        endpoints.append(DiscoveredEndpoint(
            method=method_name.upper(),
            route=route_str,
            file_path=file_path,
            handler_name=handler_name,
            start_line=node.start_point[0] + 1,
            end_line=node.end_point[0] + 1,
            framework="express",
        ))
    return endpoints

def _resolve_js_imports(tree: tree_sitter.Tree, source: bytes, file_path: Path) -> dict[str, Path]:
    """
    For a JS/TS file, map imported names → absolute file paths.
    """
    mapping: dict[str, Path] = {}
    root = tree.root_node
    base_dir = file_path.parent

    for node in _walk(root):
        if node.type == "import_statement":
            text = _node_text(node, source)
            path_match = re.search(r"""from\s+['"](\.[\w/.\\-]+)['"]""", text)
            if path_match:
                rel = path_match.group(1)
                resolved = _resolve_js_path(base_dir, rel)
                names_match = re.search(r"\{([^}]+)\}", text)
                if names_match:
                    names = [n.strip().split(" as ")[0].strip() for n in names_match.group(1).split(",")]
                    for name in names:
                        mapping[name] = resolved
                default_match = re.search(r"import\s+(\w+)", text)
                if default_match and not names_match:
                    mapping[default_match.group(1)] = resolved

        if node.type == "call_expression":
            func = node.child_by_field_name("function")
            if func and _node_text(func, source) == "require":
                args = node.child_by_field_name("arguments")
                if args and args.named_child_count > 0:
                    path_str = _node_text(args.named_children[0], source).strip("\"'`")
                    if path_str.startswith("."):
                        resolved = _resolve_js_path(base_dir, path_str)
                        parent = node.parent
                        if parent and parent.type in ("variable_declarator", "assignment_expression"):
                            name_node = parent.child_by_field_name("name") or parent.child_by_field_name("left")
                            if name_node:
                                mapping[_node_text(name_node, source)] = resolved

    return mapping

def _resolve_js_path(base: Path, rel: str) -> Path:
    """Resolve a JS relative import path to an absolute file."""
    candidate = (base / rel).resolve()
    for ext in ("", ".ts", ".js", ".tsx", ".jsx", "/index.ts", "/index.js"):
        full = Path(str(candidate) + ext)
        if full.exists():
            return full
    return candidate
