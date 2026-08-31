import logging
from pathlib import Path

from models.ast_models import DiscoveredEndpoint, EndpointContext
from extractor.core import (
    _collect_source_files,
    _parse_file,
    _extract_class_body,
    _extract_function_body,
    _walk,
    _node_text,
)
from extractor.parsers.js_parser import _discover_js_ts_routes, _resolve_js_imports
from extractor.parsers.python_parser import _discover_python_routes, _resolve_python_imports
from extractor.parsers.java_parser import _discover_java_routes, _resolve_java_imports
from extractor.parsers.openapi_parser import _discover_openapi_routes, _find_openapi_specs

logger = logging.getLogger(__name__)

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

    for fpath in files:
        tree, lang, raw = _parse_file(fpath)
        if tree is None:
            continue

        ext = fpath.suffix.lower()
        try:
            if ext == ".py":
                all_endpoints.extend(_discover_python_routes(tree, raw, str(fpath)))
            elif ext in (".js", ".mjs", ".cjs", ".ts", ".tsx"):
                all_endpoints.extend(_discover_js_ts_routes(tree, raw, str(fpath)))
            elif ext == ".java":
                all_endpoints.extend(_discover_java_routes(tree, raw, str(fpath)))
        except Exception:
            logger.exception("Error scanning %s", fpath)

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

    all_endpoints.sort(key=lambda e: (e.file_path, e.start_line))
    logger.info("Discovered %d endpoints total", len(all_endpoints))
    return all_endpoints


def extract_endpoint_context(
    absolute_repo_path: str,
    endpoint: DiscoveredEndpoint,
) -> EndpointContext:
    """
    For a single discovered endpoint, extract:
      1. The handler function body.
      2. Imported service-layer code (one level deep).
      3. Imported model / schema definitions.
    """
    repo = Path(absolute_repo_path)
    fpath = Path(endpoint.file_path)
    ctx = EndpointContext(endpoint=endpoint)

    tree, lang, raw = _parse_file(fpath)

    if tree is not None and endpoint.start_line > 0:
        lines = raw.decode("utf-8", errors="replace").splitlines()
        handler_lines = lines[max(0, endpoint.start_line - 1): endpoint.end_line]
        ctx.handler_code = "\n".join(handler_lines)
    elif endpoint.framework == "openapi" and endpoint.handler_name:
        ctx.handler_code, found_fpath = _find_handler_in_repo(repo, endpoint.handler_name)
        if found_fpath:
            endpoint.file_path = str(found_fpath)
            fpath = found_fpath
            tree, lang, raw = _parse_file(found_fpath)

    if tree is None:
        if endpoint.framework == "openapi":
            _enrich_openapi_context(ctx, repo)
        return ctx

    ext = fpath.suffix.lower() if isinstance(fpath, Path) else Path(endpoint.file_path).suffix.lower()
    if ext == ".py":
        import_map = _resolve_python_imports(tree, raw, repo)
    elif ext in (".js", ".mjs", ".cjs", ".ts", ".tsx"):
        import_map = _resolve_js_imports(tree, raw, fpath if isinstance(fpath, Path) else Path(endpoint.file_path))
    elif ext == ".java":
        import_map = _resolve_java_imports(tree, raw, repo)
    else:
        import_map = {}

    ctx.import_map = {k: str(v) for k, v in import_map.items()}

    for symbol, resolved_path in import_map.items():
        resolved = Path(resolved_path)
        lower = symbol.lower()
        body = _extract_class_body(resolved, symbol) or _extract_function_body(resolved, symbol)
        if body is None and resolved.exists():
            try:
                body = "\n".join(resolved.read_text(errors="replace").splitlines()[:150])
            except Exception:
                continue

        if body is None:
            continue

        path_lower = str(resolved).lower()
        if any(kw in lower or kw in path_lower for kw in ("service", "handler", "controller", "repository", "repo", "use_case", "usecase")):
            ctx.service_chunks.append(f"// --- {symbol} from {resolved.name} ---\n{body}")
        elif any(kw in lower or kw in path_lower for kw in ("model", "schema", "entity", "dto", "type", "interface")):
            ctx.model_chunks.append(f"// --- {symbol} from {resolved.name} ---\n{body}")
        else:
            ctx.service_chunks.append(f"// --- {symbol} from {resolved.name} ---\n{body}")

    if endpoint.framework == "openapi":
        _enrich_openapi_context(ctx, repo)

    return ctx


def _find_handler_in_repo(repo: Path, handler_name: str) -> tuple[str, Path | None]:
    for fpath in _collect_source_files(repo):
        body = _extract_function_body(fpath, handler_name)
        if body:
            return body, fpath
    return "", None


def _enrich_openapi_context(ctx: EndpointContext, repo: Path) -> None:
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
                        if class_text not in [c for c in ctx.service_chunks]:
                            ctx.service_chunks.append(f"// --- Full controller from {fname} ---\n{class_text}")

                        import_map = _resolve_java_imports(tree, raw, repo)
                        for symbol, resolved in import_map.items():
                            sym_lower = symbol.lower()
                            resolved_lower = str(resolved).lower()
                            body = _extract_class_body(resolved, symbol)
                            if body is None:
                                continue
                            if any(kw in sym_lower or kw in resolved_lower for kw in ("model", "entity", "dto", "schema")):
                                if body not in [c.split("\n", 1)[-1] if "\n" in c else c for c in ctx.model_chunks]:
                                    ctx.model_chunks.append(f"// --- {symbol} from {resolved.name} ---\n{body}")
                            elif any(kw in sym_lower or kw in resolved_lower for kw in ("data", "repository", "service", "dao")):
                                if body not in [c.split("\n", 1)[-1] if "\n" in c else c for c in ctx.service_chunks]:
                                    ctx.service_chunks.append(f"// --- {symbol} from {resolved.name} ---\n{body}")
                    return
