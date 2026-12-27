import re
from pathlib import Path
from typing import Optional
import tree_sitter

from models.ast_models import DiscoveredEndpoint, extract_path_param_names
from extractor.core import _walk, _node_text

_JS_HTTP_METHODS = {"get", "post", "put", "delete", "patch", "options", "head", "all"}
_NON_ROUTER_RECEIVERS = {
    "req", "request", "res", "response", "headers", "map", "set",
    "cache", "store", "axios", "fetch", "http", "https", "got",
    "ky", "superagent", "client", "apiclient", "urlsearchparams",
    "searchparams", "params", "query", "config", "env",
}


def _strip_js_quotes(raw_text: str) -> Optional[str]:
    """Return unquoted route string if node text is a string or static template literal."""
    s = raw_text.strip()
    if len(s) >= 2 and s[0] in ("'", '"', "`") and s[-1] == s[0]:
        return s[1:-1]
    return None


def _is_valid_express_route(route_str: Optional[str]) -> bool:
    if not route_str:
        return False
    return route_str.startswith("/") or route_str == "*"


def _find_chained_route_path(obj_node: tree_sitter.Node, source: bytes) -> Optional[str]:
    """Unwrap `router.route('/items').get(h1).post(h2)` to extract `'/items'`."""
    cur = obj_node
    while cur is not None and cur.type == "call_expression":
        fn = cur.child_by_field_name("function")
        if fn is None or fn.type != "member_expression":
            break
        prop = fn.child_by_field_name("property")
        if prop is not None and _node_text(prop, source) == "route":
            args = cur.child_by_field_name("arguments")
            if args and args.named_child_count >= 1:
                route_val = _strip_js_quotes(_node_text(args.named_children[0], source))
                if _is_valid_express_route(route_val):
                    return route_val
            return None
        cur = fn.child_by_field_name("object")
    return None


def _extract_handler_name(args: tree_sitter.Node, source: bytes) -> Optional[str]:
    if args.named_child_count == 0:
        return None
    last_arg = args.named_children[-1]
    if last_arg.type == "identifier":
        return _node_text(last_arg, source)
    if last_arg.type == "member_expression":
        prop = last_arg.child_by_field_name("property")
        if prop is not None:
            return _node_text(prop, source)
    if last_arg.type in ("arrow_function", "function_expression", "function"):
        return f"<anonymous@L{last_arg.start_point[0] + 1}>"
    return None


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

        obj_node = func_node.child_by_field_name("object")
        chained_route = _find_chained_route_path(obj_node, source) if obj_node else None

        if chained_route is not None:
            route_str = chained_route
            last_arg = args.named_children[-1]
            if last_arg.type == "object":
                continue
            handler_name = _extract_handler_name(args, source)
        else:
            if args.named_child_count < 2:
                continue
            receiver_text = _node_text(obj_node, source).lower() if obj_node else ""
            receiver_leaf = receiver_text.split(".")[-1]
            if receiver_leaf in _NON_ROUTER_RECEIVERS:
                continue
            first_arg = args.named_children[0]
            route_str = _strip_js_quotes(_node_text(first_arg, source))
            if not _is_valid_express_route(route_str):
                continue
            last_arg = args.named_children[-1]
            if last_arg.type == "object":
                continue
            handler_name = _extract_handler_name(args, source)

        endpoints.append(
            DiscoveredEndpoint(
                method=method_name.upper(),
                route=route_str,
                file_path=file_path,
                handler_name=handler_name,
                start_line=node.start_point[0] + 1,
                end_line=node.end_point[0] + 1,
                framework="express",
                path_params=extract_path_param_names(route_str),
            )
        )

    return endpoints


def _collect_js_router_mounts(
    tree: tree_sitter.Tree,
    source: bytes,
    file_path: Path,
) -> dict[Path, str]:
    """Detect `app.use('/api/users', usersRouter)` and return `{resolved_file: prefix}`."""
    imports = _resolve_js_imports(tree, source, file_path)
    mounts: dict[Path, str] = {}

    for node in _walk(tree.root_node):
        if node.type != "call_expression":
            continue
        func_node = node.child_by_field_name("function")
        if func_node is None or func_node.type != "member_expression":
            continue
        prop = func_node.child_by_field_name("property")
        if prop is None or _node_text(prop, source) != "use":
            continue
        args = node.child_by_field_name("arguments")
        if args is None or args.named_child_count < 2:
            continue
        prefix = _strip_js_quotes(_node_text(args.named_children[0], source))
        if not _is_valid_express_route(prefix):
            continue
        router_arg = args.named_children[-1]
        if router_arg.type == "identifier":
            sym = _node_text(router_arg, source)
            if sym in imports and imports[sym].exists():
                mounts[imports[sym].resolve()] = prefix

    return mounts


def _resolve_js_imports(tree: tree_sitter.Tree, source: bytes, file_path: Path) -> dict[str, Path]:
    """
    For a JS/TS file, map imported names → resolved file paths.
    """
    mapping: dict[str, Path] = {}
    root = tree.root_node
    base_dir = file_path.parent

    for node in _walk(root):
        if node.type == "import_statement":
            text = _node_text(node, source)
            path_match = re.search(r"""from\s+['"](\.[^'"]+)['"]""", text)
            if not path_match:
                continue
            resolved = _resolve_js_path(base_dir, path_match.group(1))

            # Named imports: import { a, b as c } from '...'
            names_match = re.search(r"\{([^}]+)\}", text)
            if names_match:
                for raw_item in names_match.group(1).split(","):
                    part = raw_item.strip()
                    if not part:
                        continue
                    if " as " in part:
                        orig, alias = [p.strip() for p in part.split(" as ", 1)]
                        mapping[alias] = resolved
                        mapping[orig] = resolved
                    else:
                        mapping[part] = resolved

            # Namespace import: import * as ctrl from '...'
            ns_match = re.search(r"\*\s+as\s+(\w+)", text)
            if ns_match:
                mapping[ns_match.group(1)] = resolved

            # Default import: import Foo from '...' or import Foo, { Bar } from '...'
            default_match = re.match(r"import\s+(\w+)(?:\s*,|\s+from)", text)
            if default_match:
                mapping[default_match.group(1)] = resolved

        if node.type == "call_expression":
            func = node.child_by_field_name("function")
            if func and _node_text(func, source) == "require":
                args = node.child_by_field_name("arguments")
                if args and args.named_child_count > 0:
                    path_str = _strip_js_quotes(_node_text(args.named_children[0], source))
                    if path_str and path_str.startswith("."):
                        resolved = _resolve_js_path(base_dir, path_str)
                        parent = node.parent
                        if parent and parent.type in ("variable_declarator", "assignment_expression"):
                            name_node = parent.child_by_field_name("name") or parent.child_by_field_name("left")
                            if name_node:
                                name_txt = _node_text(name_node, source).strip()
                                if name_txt.startswith("{") and name_txt.endswith("}"):
                                    for item in name_txt[1:-1].split(","):
                                        part = item.strip()
                                        if not part:
                                            continue
                                        if ":" in part:
                                            orig, alias = [p.strip() for p in part.split(":", 1)]
                                            mapping[alias] = resolved
                                            mapping[orig] = resolved
                                        else:
                                            mapping[part] = resolved
                                else:
                                    mapping[name_txt] = resolved

    return mapping


def _resolve_js_path(base: Path, rel: str) -> Path:
    """Resolve a JS/TS relative import path to an absolute file."""
    candidate = (base / rel).resolve()
    for ext in ("", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", "/index.ts", "/index.tsx", "/index.js", "/index.mjs"):
        full = Path(str(candidate) + ext)
        if full.exists() and full.is_file():
            return full
    return candidate
