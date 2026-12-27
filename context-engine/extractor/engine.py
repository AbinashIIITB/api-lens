import json
import logging
import re
from pathlib import Path

from models.ast_models import DiscoveredEndpoint, EndpointContext, extract_path_param_names
from extractor.core import (
    _collect_source_files,
    _parse_file,
    _extract_class_body,
    _extract_function_body,
    _walk,
    _node_text,
)
from extractor.parsers.js_parser import (
    _discover_js_ts_routes,
    _resolve_js_imports,
    _collect_js_router_mounts,
)
from extractor.parsers.python_parser import (
    _discover_python_routes,
    _resolve_python_imports,
    _collect_python_router_mounts,
    _join_routes,
)
from extractor.parsers.openapi_parser import (
    _discover_openapi_routes,
    _find_openapi_specs,
    _extract_openapi_operation_metadata,
)

logger = logging.getLogger(__name__)

CONTEXT_DEPTH = 2


def discover_all_routes(absolute_repo_path: str) -> list[DiscoveredEndpoint]:
    """
    Walk every supported source file under *absolute_repo_path* and
    return every HTTP endpoint found.
    """
    repo = Path(absolute_repo_path)
    if not repo.is_dir():
        raise FileNotFoundError(f"Repository path does not exist: {absolute_repo_path}")

    files = _collect_source_files(repo)
    logger.info("Collected %d source files from %s", len(files), repo)

    all_endpoints: list[DiscoveredEndpoint] = []
    router_mounts: dict[Path, str] = {}

    for fpath in files:
        tree, lang, raw = _parse_file(fpath)
        if tree is None:
            continue

        ext = fpath.suffix.lower()
        try:
            if ext == ".py":
                all_endpoints.extend(_discover_python_routes(tree, raw, str(fpath)))
                router_mounts.update(_collect_python_router_mounts(tree, raw, repo, file_path=fpath))
            elif ext in (".js", ".mjs", ".cjs", ".ts", ".tsx"):
                all_endpoints.extend(_discover_js_ts_routes(tree, raw, str(fpath)))
                router_mounts.update(_collect_js_router_mounts(tree, raw, fpath))
        except Exception:
            logger.exception("Error scanning %s", fpath)

    # Apply router mount prefixes (e.g. app.include_router(router, prefix="/api/v1") or app.use("/api", router))
    if router_mounts:
        for ep in all_endpoints:
            ep_path = Path(ep.file_path).resolve()
            mount_prefix = router_mounts.get(ep_path)
            if mount_prefix and not ep.route.startswith(mount_prefix):
                ep.route = _join_routes(mount_prefix, ep.route)
                ep.path_params = extract_path_param_names(ep.route)

    specs = _find_openapi_specs(repo)
    if specs:
        logger.info("Found %d OpenAPI spec(s): %s", len(specs), [s.name for s in specs])
        existing = {(ep.method, ep.route) for ep in all_endpoints}
        for spec_path in specs:
            try:
                spec_endpoints = _discover_openapi_routes(spec_path, repo, files)
                for ep in spec_endpoints:
                    if (ep.method, ep.route) not in existing:
                        all_endpoints.append(ep)
                        existing.add((ep.method, ep.route))
            except Exception:
                logger.exception("Error scanning OpenAPI spec %s", spec_path)

    all_endpoints.sort(key=lambda e: (e.file_path, e.start_line, e.route, e.method))
    logger.info("Discovered %d endpoints total", len(all_endpoints))
    return all_endpoints


def _symbol_used_in_text(symbol: str, text: str) -> bool:
    return bool(re.search(rf"\b{re.escape(symbol)}\b", text))


def _filter_imports_for_handler(
    import_map: dict[str, Path],
    handler_code: str,
    file_text: str,
) -> dict[str, Path]:
    """Two-pass symbol filtering: keep directly referenced symbols and types of referenced file fields."""
    if not handler_code or len(import_map) <= 3:
        return import_map

    kept: dict[str, Path] = {}
    for sym, p in import_map.items():
        if _symbol_used_in_text(sym, handler_code):
            kept[sym] = p

    # Pass 2: if a variable/field in the file uses an imported type and that variable appears in handler
    for sym, p in import_map.items():
        if sym in kept:
            continue
        field_matches = re.findall(rf"(\w+)\s*[:=]\s*{re.escape(sym)}\b", file_text)
        if any(_symbol_used_in_text(var_name, handler_code) for var_name in field_matches):
            kept[sym] = p

    return kept if kept else import_map


def _append_chunk_unique(target: list[str], chunk: str) -> None:
    if chunk not in target:
        target.append(chunk)


def _classify_and_append(ctx: EndpointContext, symbol: str, resolved: Path, body: str) -> None:
    lower = symbol.lower()
    path_lower = str(resolved).lower()
    chunk = f"// --- {symbol} from {resolved.name} ---\n{body}"
    if any(kw in lower or kw in path_lower for kw in ("model", "schema", "entity", "dto", "type", "interface", "validator")):
        _append_chunk_unique(ctx.model_chunks, chunk)
    elif any(kw in lower or kw in path_lower for kw in ("service", "handler", "controller", "repository", "repo", "use_case", "usecase")):
        _append_chunk_unique(ctx.service_chunks, chunk)
    elif "basemodel" in body.lower() or body.lstrip().startswith(("interface ", "type ", "class ")):
        _append_chunk_unique(ctx.model_chunks, chunk)
    else:
        _append_chunk_unique(ctx.service_chunks, chunk)


def extract_endpoint_context(
    absolute_repo_path: str,
    endpoint: DiscoveredEndpoint,
) -> EndpointContext:
    """
    For a single discovered endpoint, extract:
      1. The handler function body.
      2. Imported service-layer code (up to CONTEXT_DEPTH levels deep).
      3. Imported model / schema definitions & OpenAPI metadata.
    """
    repo = Path(absolute_repo_path)
    fpath = Path(endpoint.file_path)
    ctx = EndpointContext(endpoint=endpoint)

    tree, lang, raw = _parse_file(fpath)

    if tree is not None and endpoint.start_line > 0:
        lines = raw.decode("utf-8", errors="replace").splitlines()
        handler_lines = lines[max(0, endpoint.start_line - 1): endpoint.end_line]
        ctx.handler_code = "\n".join(handler_lines)

        # For JS/TS routes like `router.post("/items", createItem)`, append local `createItem` body
        if (
            endpoint.framework == "express"
            and endpoint.handler_name
            and not endpoint.handler_name.startswith("<anonymous")
        ):
            local_body = _extract_function_body(fpath, endpoint.handler_name)
            if local_body and local_body not in ctx.handler_code:
                ctx.handler_code = f"{ctx.handler_code}\n\n{local_body}"

    elif endpoint.framework == "openapi" and endpoint.handler_name:
        ctx.handler_code, found_fpath = _find_handler_in_repo(repo, endpoint.handler_name)
        if found_fpath:
            endpoint.file_path = str(found_fpath)
            fpath = found_fpath
            tree, lang, raw = _parse_file(found_fpath)

    if tree is not None:
        file_text = raw.decode("utf-8", errors="replace")
        ext = fpath.suffix.lower()

        # Also extract same-file model classes / TS interfaces referenced in handler_code
        _collect_local_models(tree, raw, ctx)

        if ext == ".py":
            import_map = _resolve_python_imports(tree, raw, repo, file_path=fpath)
        elif ext in (".js", ".mjs", ".cjs", ".ts", ".tsx"):
            import_map = _resolve_js_imports(tree, raw, fpath)
        else:
            import_map = {}

        filtered_imports = _filter_imports_for_handler(import_map, ctx.handler_code, file_text)
        ctx.import_map = {k: str(v) for k, v in filtered_imports.items()}

        visited: set[tuple[str, str]] = set()
        _resolve_imports_recursive(
            ctx=ctx,
            repo=repo,
            import_map=filtered_imports,
            depth=1,
            visited=visited,
        )

    if endpoint.framework == "openapi":
        _enrich_openapi_context(ctx, repo)

    return ctx


def _collect_local_models(tree, raw: bytes, ctx: EndpointContext) -> None:
    """Include Pydantic classes, TS interfaces/types, or Zod/schema constants defined in the same file."""
    if not ctx.handler_code:
        return
    for node in _walk(tree.root_node):
        if node.type in ("class_definition", "interface_declaration", "type_alias_declaration", "enum_declaration"):
            name_node = node.child_by_field_name("name")
            if not name_node:
                continue
            sym = _node_text(name_node, raw)
            if sym and sym != ctx.endpoint.handler_name and _symbol_used_in_text(sym, ctx.handler_code):
                body = _node_text(node, raw)
                if body not in ctx.handler_code:
                    _append_chunk_unique(ctx.model_chunks, f"// --- {sym} (same file) ---\n{body}")
        elif node.type == "variable_declarator":
            name_node = node.child_by_field_name("name")
            val_node = node.child_by_field_name("value")
            if not name_node or not val_node:
                continue
            sym = _node_text(name_node, raw)
            val_txt = _node_text(val_node, raw)
            if (
                sym
                and sym != ctx.endpoint.handler_name
                and ("z.object" in val_txt or "Schema" in sym or "schema" in sym)
                and _symbol_used_in_text(sym, ctx.handler_code)
            ):
                parent = node.parent
                body = _node_text(parent, raw) if parent and parent.type in ("lexical_declaration", "variable_declaration") else _node_text(node, raw)
                if body not in ctx.handler_code:
                    _append_chunk_unique(ctx.model_chunks, f"// --- {sym} (same file) ---\n{body}")


def _resolve_imports_recursive(
    ctx: EndpointContext,
    repo: Path,
    import_map: dict[str, Path],
    depth: int,
    visited: set[tuple[str, str]],
) -> None:
    if depth > CONTEXT_DEPTH:
        return

    for symbol, resolved_path in import_map.items():
        resolved = Path(resolved_path)
        visit_key = (str(resolved), symbol)
        if visit_key in visited or not resolved.exists() or not resolved.is_file():
            continue
        visited.add(visit_key)

        body = _extract_class_body(resolved, symbol) or _extract_function_body(resolved, symbol)
        if body is None:
            try:
                body = "\n".join(resolved.read_text(errors="replace").splitlines()[:150])
            except Exception:
                continue

        if body:
            _classify_and_append(ctx, symbol, resolved, body)

        if depth < CONTEXT_DEPTH:
            sub_tree, _, sub_raw = _parse_file(resolved)
            if sub_tree is None:
                continue
            ext = resolved.suffix.lower()
            if ext == ".py":
                sub_imports = _resolve_python_imports(sub_tree, sub_raw, repo, file_path=resolved)
            elif ext in (".js", ".mjs", ".cjs", ".ts", ".tsx"):
                sub_imports = _resolve_js_imports(sub_tree, sub_raw, resolved)
            else:
                sub_imports = {}

            sub_filtered = _filter_imports_for_handler(sub_imports, body, sub_raw.decode("utf-8", errors="replace"))
            _resolve_imports_recursive(ctx, repo, sub_filtered, depth + 1, visited)


def _find_handler_in_repo(repo: Path, handler_name: str) -> tuple[str, Path | None]:
    for fpath in _collect_source_files(repo):
        body = _extract_function_body(fpath, handler_name)
        if body:
            return body, fpath
    return "", None


def _enrich_openapi_context(ctx: EndpointContext, repo: Path) -> None:
    for spec_path in _find_openapi_specs(repo):
        meta = _extract_openapi_operation_metadata(spec_path, ctx.endpoint.method, ctx.endpoint.route)
        if meta:
            ctx.metadata["openapi"] = meta
            if meta.get("body_schema"):
                _append_chunk_unique(
                    ctx.model_chunks,
                    f"// --- OpenAPI Request Body Schema ({spec_path.name}) ---\n"
                    + json.dumps(meta["body_schema"], indent=2),
                )
            if meta.get("parameters"):
                _append_chunk_unique(
                    ctx.model_chunks,
                    f"// --- OpenAPI Parameters ({spec_path.name}) ---\n"
                    + json.dumps(meta["parameters"], indent=2),
                )
            break

    handler = ctx.endpoint.handler_name
    if not handler:
        return

    source_files = _collect_source_files(repo)
    for fpath in source_files:
        tree, lang, raw = _parse_file(fpath)
        if tree is None:
            continue

        for node in _walk(tree.root_node):
            if node.type in ("class_declaration", "class_definition"):
                class_text = _node_text(node, raw)
                if handler in class_text:
                    fname = fpath.name
                    path_lower = str(fpath).lower()
                    if any(kw in path_lower for kw in ("controller", "resource", "handler", "endpoint", "api")):
                        _append_chunk_unique(ctx.service_chunks, f"// --- Full controller from {fname} ---\n{class_text}")
                    return
