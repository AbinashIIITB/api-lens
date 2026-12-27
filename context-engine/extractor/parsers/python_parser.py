import re
from pathlib import Path
from typing import Optional
import tree_sitter

from models.ast_models import DiscoveredEndpoint, extract_path_param_names
from extractor.core import _walk, _node_text

_HTTP_METHODS = {"get", "post", "put", "delete", "patch", "options", "head"}


def _join_routes(prefix: str, route: str) -> str:
    """Safely join a router prefix and an endpoint route path."""
    p = (prefix or "").strip()
    r = (route or "").strip()
    if not p:
        return r or "/"
    if not r or r == "/":
        return p if p.startswith("/") else f"/{p}"
    joined = f"{p.rstrip('/')}/{r.lstrip('/')}"
    return joined if joined.startswith("/") else f"/{joined}"


def _extract_string_literal(node: tree_sitter.Node, source: bytes) -> Optional[str]:
    """Return unquoted string content if node is a Python string literal."""
    if node.type == "string":
        text = _node_text(node, source).strip()
        # Handle prefixes like f"", r"", u""
        m = re.match(r"^[furbFURB]*(['\"]{1,3})(.*)\1$", text, re.DOTALL)
        if m:
            return m.group(2)
        return text.strip("\"'")
    return None


def _extract_string_list(node: tree_sitter.Node, source: bytes) -> list[str]:
    """Extract string literals from a list/tuple/set AST node."""
    values: list[str] = []
    if node.type in ("list", "tuple", "set"):
        for child in node.named_children:
            s = _extract_string_literal(child, source)
            if s:
                values.append(s.upper())
    else:
        s = _extract_string_literal(node, source)
        if s:
            values.append(s.upper())
    return values


def _extract_router_prefixes(tree: tree_sitter.Tree, source: bytes) -> dict[str, str]:
    """Find `router = APIRouter(prefix='/...')` or `bp = Blueprint(..., url_prefix='/...')`."""
    prefixes: dict[str, str] = {}
    for node in _walk(tree.root_node):
        if node.type != "assignment":
            continue
        left = node.child_by_field_name("left")
        right = node.child_by_field_name("right")
        if left is None or right is None or right.type != "call":
            continue
        var_name = _node_text(left, source).strip()
        func_node = right.child_by_field_name("function")
        if func_node is None:
            continue
        func_name = _node_text(func_node, source).split(".")[-1]
        if func_name not in ("APIRouter", "Blueprint"):
            continue
        args = right.child_by_field_name("arguments")
        if args is None:
            continue
        for arg in args.named_children:
            if arg.type == "keyword_argument":
                k = arg.child_by_field_name("name")
                v = arg.child_by_field_name("value")
                if k and v and _node_text(k, source) in ("prefix", "url_prefix"):
                    val = _extract_string_literal(v, source)
                    if val:
                        prefixes[var_name] = val
    return prefixes


def _detect_python_framework(tree: tree_sitter.Tree, source: bytes, uses_flask_route: bool) -> str:
    """Detect whether the file uses FastAPI or Flask."""
    src_text = source.decode("utf-8", errors="replace")
    if "from flask" in src_text or "import flask" in src_text:
        return "flask"
    if "fastapi" in src_text or "APIRouter" in src_text:
        return "fastapi"
    return "flask" if uses_flask_route else "fastapi"


def _extract_call_route_info(
    call_node: tree_sitter.Node,
    source: bytes,
) -> Optional[tuple[str, str, str, list[str], str]]:
    """
    Parse decorator call like `@router.get("/items", summary="...")` or `@bp.route("/items", methods=["GET", "POST"])`.
    Returns `(receiver_name, attr_name, route_str, methods, summary)` or None.
    """
    func_node = call_node.child_by_field_name("function")
    if func_node is None or func_node.type != "attribute":
        return None

    obj_node = func_node.child_by_field_name("object")
    attr_node = func_node.child_by_field_name("attribute")
    if obj_node is None or attr_node is None:
        return None

    receiver = _node_text(obj_node, source).strip()
    attr = _node_text(attr_node, source).lower()
    if attr not in _HTTP_METHODS and attr not in ("route", "api_route"):
        return None

    args = call_node.child_by_field_name("arguments")
    if args is None:
        return None

    route_str: Optional[str] = None
    explicit_methods: list[str] = []
    summary = ""

    for idx, arg in enumerate(args.named_children):
        if arg.type == "keyword_argument":
            k_node = arg.child_by_field_name("name")
            v_node = arg.child_by_field_name("value")
            if not k_node or not v_node:
                continue
            k = _node_text(k_node, source)
            if k in ("path", "rule") and route_str is None:
                route_str = _extract_string_literal(v_node, source)
            elif k == "methods":
                explicit_methods = _extract_string_list(v_node, source)
            elif k == "summary":
                summary = _extract_string_literal(v_node, source) or ""
        elif idx == 0 and route_str is None:
            route_str = _extract_string_literal(arg, source)

    if route_str is None:
        return None

    if attr in _HTTP_METHODS:
        methods = [attr.upper()]
    elif explicit_methods:
        methods = explicit_methods
    else:
        methods = ["GET"]

    return receiver, attr, route_str, methods, summary


def _extract_docstring(func_node: tree_sitter.Node, source: bytes) -> str:
    """Return first line of a Python function docstring, if any."""
    body = func_node.child_by_field_name("body")
    if body is None or body.named_child_count == 0:
        return ""
    first_stmt = body.named_children[0]
    if first_stmt.type == "expression_statement" and first_stmt.named_child_count > 0:
        val = first_stmt.named_children[0]
        doc = _extract_string_literal(val, source)
        if doc:
            return doc.strip().splitlines()[0].strip()
    return ""


def _discover_python_routes(tree: tree_sitter.Tree, source: bytes, file_path: str) -> list[DiscoveredEndpoint]:
    """Scan a Python AST for FastAPI and Flask route decorators."""
    endpoints: list[DiscoveredEndpoint] = []
    root = tree.root_node
    router_prefixes = _extract_router_prefixes(tree, source)

    for node in _walk(root):
        if node.type != "decorated_definition":
            continue

        decorators: list[tree_sitter.Node] = []
        func_def: Optional[tree_sitter.Node] = None
        for child in node.children:
            if child.type == "decorator":
                decorators.append(child)
            elif child.type in ("function_definition", "async_function_definition"):
                func_def = child

        if func_def is None:
            continue

        name_node = func_def.child_by_field_name("name")
        func_name = _node_text(name_node, source) if name_node else None
        docstring_summary = _extract_docstring(func_def, source)

        for dec in decorators:
            call_node = None
            for ch in dec.named_children:
                if ch.type == "call":
                    call_node = ch
                    break
            if call_node is None:
                continue

            parsed = _extract_call_route_info(call_node, source)
            if parsed is None:
                continue

            receiver, attr, route_str, methods, dec_summary = parsed
            prefix = router_prefixes.get(receiver, "")
            full_route = _join_routes(prefix, route_str)
            framework = _detect_python_framework(tree, source, uses_flask_route=(attr == "route"))
            summary = dec_summary or docstring_summary

            for method in methods:
                endpoints.append(
                    DiscoveredEndpoint(
                        method=method,
                        route=full_route,
                        file_path=file_path,
                        handler_name=func_name,
                        start_line=node.start_point[0] + 1,
                        end_line=func_def.end_point[0] + 1,
                        framework=framework,
                        path_params=extract_path_param_names(full_route),
                        summary=summary,
                    )
                )

    return endpoints


def _collect_python_router_mounts(
    tree: tree_sitter.Tree,
    source: bytes,
    base_dir: Path,
    file_path: Optional[Path] = None,
) -> dict[Path, str]:
    """
    Detect `app.include_router(users_router, prefix='/api/v1')` or
    `app.register_blueprint(users_bp, url_prefix='/api/v1')`.
    Returns `{resolved_router_file: prefix}`.
    """
    imports = _resolve_python_imports(tree, source, base_dir, file_path=file_path)
    mounts: dict[Path, str] = {}

    for node in _walk(tree.root_node):
        if node.type != "call":
            continue
        func_node = node.child_by_field_name("function")
        if func_node is None or func_node.type != "attribute":
            continue
        attr_node = func_node.child_by_field_name("attribute")
        if attr_node is None:
            continue
        attr_name = _node_text(attr_node, source)
        if attr_name not in ("include_router", "register_blueprint"):
            continue
        args = node.child_by_field_name("arguments")
        if args is None or args.named_child_count == 0:
            continue

        target_sym: Optional[str] = None
        prefix = ""
        for idx, arg in enumerate(args.named_children):
            if arg.type == "keyword_argument":
                k = arg.child_by_field_name("name")
                v = arg.child_by_field_name("value")
                if k and v:
                    k_txt = _node_text(k, source)
                    if k_txt in ("prefix", "url_prefix"):
                        prefix = _extract_string_literal(v, source) or ""
                    elif k_txt in ("router", "blueprint"):
                        target_sym = _node_text(v, source).split(".")[0]
            elif idx == 0 and target_sym is None:
                target_sym = _node_text(arg, source).split(".")[0]

        if target_sym and prefix and target_sym in imports:
            target_path = imports[target_sym]
            if target_path.exists():
                mounts[target_path.resolve()] = prefix

    return mounts


def _candidate_python_paths(module_rel: str, search_roots: list[Path]) -> list[Path]:
    """Build candidate `.py` or package `__init__.py` paths across search roots."""
    candidates: list[Path] = []
    rel = Path(*module_rel.split(".")) if module_rel else Path()
    for root in search_roots:
        if module_rel:
            candidates.append(root / f"{rel}.py")
            candidates.append(root / rel / "__init__.py")
        else:
            candidates.append(root / "__init__.py")
    return candidates


def _resolve_existing_module(module_rel: str, search_roots: list[Path]) -> Path:
    candidates = _candidate_python_paths(module_rel, search_roots)
    for cand in candidates:
        if cand.exists() and cand.is_file():
            return cand.resolve()
    return candidates[0] if candidates else search_roots[0]


def _resolve_python_imports(
    tree: tree_sitter.Tree,
    source: bytes,
    base_dir: Path,
    file_path: Optional[Path] = None,
) -> dict[str, Path]:
    """
    For a Python file, map imported symbol names → resolved file paths.
    Supports multiline imports, aliases, relative imports, and nested package roots.
    """
    mapping: dict[str, Path] = {}
    root = tree.root_node

    search_roots: list[Path] = []
    if file_path is not None:
        cur = file_path.resolve().parent
        resolved_base = base_dir.resolve()
        while True:
            if cur not in search_roots:
                search_roots.append(cur)
            if cur == resolved_base or cur == cur.parent:
                break
            cur = cur.parent
    if base_dir.resolve() not in search_roots:
        search_roots.append(base_dir.resolve())
    for extra in (base_dir / "src", base_dir / "app"):
        if extra.is_dir() and extra.resolve() not in search_roots:
            search_roots.append(extra.resolve())

    for node in _walk(root):
        if node.type == "import_from_statement":
            module_name = ""
            rel_dots = 0
            imported_symbols: list[tuple[str, str]] = []  # (orig_name, local_alias)
            seen_import_kw = False

            for child in node.children:
                if child.type == "import":
                    seen_import_kw = True
                    continue

                if not seen_import_kw:
                    if child.type == "relative_import":
                        for rc in child.children:
                            if rc.type == "import_prefix":
                                rel_dots = _node_text(rc, source).count(".")
                            elif rc.type == "dotted_name":
                                module_name = _node_text(rc, source)
                    elif child.type == "import_prefix":
                        rel_dots = _node_text(child, source).count(".")
                    elif child.type == "dotted_name":
                        module_name = _node_text(child, source)
                else:
                    if child.type == "dotted_name":
                        sym = _node_text(child, source)
                        imported_symbols.append((sym, sym))
                    elif child.type == "aliased_import":
                        orig_node = child.child_by_field_name("name") or child.named_children[0]
                        alias_node = child.child_by_field_name("alias")
                        orig = _node_text(orig_node, source)
                        alias = _node_text(alias_node, source) if alias_node else orig
                        imported_symbols.append((orig, alias))

            if rel_dots > 0 and file_path is not None:
                rel_base = file_path.resolve().parent
                for _ in range(rel_dots - 1):
                    rel_base = rel_base.parent
                roots_to_try = [rel_base]
            else:
                roots_to_try = search_roots

            resolved_mod = _resolve_existing_module(module_name, roots_to_try)
            for orig, alias in imported_symbols:
                # Could be `from . import models` where `models` itself is a submodule file
                if orig and resolved_mod.name == "__init__.py":
                    sub_mod_rel = f"{module_name}.{orig}" if module_name else orig
                    sub_cand = _resolve_existing_module(sub_mod_rel, roots_to_try)
                    if sub_cand.exists():
                        mapping[alias] = sub_cand
                        if orig != alias:
                            mapping[orig] = sub_cand
                        continue
                mapping[alias] = resolved_mod
                if orig != alias:
                    mapping[orig] = resolved_mod

        elif node.type == "import_statement":
            for child in node.named_children:
                if child.type == "dotted_name":
                    mod_str = _node_text(child, source)
                    resolved = _resolve_existing_module(mod_str, search_roots)
                    mapping[mod_str.split(".")[-1]] = resolved
                elif child.type == "aliased_import":
                    orig_node = child.child_by_field_name("name") or child.named_children[0]
                    alias_node = child.child_by_field_name("alias")
                    mod_str = _node_text(orig_node, source)
                    alias = _node_text(alias_node, source) if alias_node else mod_str.split(".")[-1]
                    resolved = _resolve_existing_module(mod_str, search_roots)
                    mapping[alias] = resolved

    return mapping
