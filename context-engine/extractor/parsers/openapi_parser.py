import os
import json
import logging
from pathlib import Path
from typing import Any, Optional
import yaml

from models.ast_models import DiscoveredEndpoint, extract_path_param_names
from extractor.core import _parse_file, _walk, _node_text
from extractor.config import SKIP_DIRS

logger = logging.getLogger(__name__)

_HTTP_METHODS = {"get", "post", "put", "delete", "patch", "head", "options"}


def _load_spec(spec_path: Path) -> Optional[dict[str, Any]]:
    try:
        raw = spec_path.read_text(errors="replace")
        if spec_path.suffix.lower() in (".yaml", ".yml"):
            spec = yaml.safe_load(raw)
        else:
            spec = json.loads(raw)
        return spec if isinstance(spec, dict) else None
    except Exception:
        logger.exception("Failed to parse OpenAPI spec: %s", spec_path)
        return None


def _resolve_json_pointer(spec: dict[str, Any], ref: str) -> Optional[Any]:
    if not ref.startswith("#/"):
        return None
    parts = ref[2:].split("/")
    cur: Any = spec
    for part in parts:
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def _resolve_refs(spec: dict[str, Any], node: Any, seen: Optional[set[str]] = None, depth: int = 0) -> Any:
    """Recursively resolve local `$ref` pointers inside an OpenAPI schema/operation."""
    if depth > 8:
        return node
    seen = seen or set()

    if isinstance(node, dict):
        if "$ref" in node and isinstance(node["$ref"], str):
            ref = node["$ref"]
            if ref in seen:
                return {"$ref_cycle": ref}
            target = _resolve_json_pointer(spec, ref)
            if target is not None:
                merged = dict(target) if isinstance(target, dict) else target
                if isinstance(merged, dict):
                    for k, v in node.items():
                        if k != "$ref":
                            merged[k] = v
                return _resolve_refs(spec, merged, seen | {ref}, depth + 1)
        return {k: _resolve_refs(spec, v, seen, depth + 1) for k, v in node.items()}

    if isinstance(node, list):
        return [_resolve_refs(spec, item, seen, depth + 1) for item in node]

    return node


def _extract_openapi_operation_metadata(
    spec_path: Path,
    method: str,
    route: str,
) -> Optional[dict[str, Any]]:
    """Return resolved parameters, requestBody schema, security, and responses for an OpenAPI operation."""
    spec = _load_spec(spec_path)
    if not spec:
        return None
    paths = spec.get("paths", {})
    if not isinstance(paths, dict) or route not in paths:
        return None
    path_item = paths[route]
    if not isinstance(path_item, dict):
        return None
    op = path_item.get(method.lower())
    if not isinstance(op, dict):
        return None

    # Merge path-level and operation-level parameters (operation wins on (name, in))
    raw_params: list[dict[str, Any]] = []
    for p in path_item.get("parameters", []) or []:
        resolved_p = _resolve_refs(spec, p)
        if isinstance(resolved_p, dict):
            raw_params.append(resolved_p)
    op_params: dict[tuple[str, str], dict[str, Any]] = {}
    for p in raw_params:
        key = (str(p.get("name", "")), str(p.get("in", "")))
        op_params[key] = p
    for p in op.get("parameters", []) or []:
        resolved_p = _resolve_refs(spec, p)
        if isinstance(resolved_p, dict):
            key = (str(resolved_p.get("name", "")), str(resolved_p.get("in", "")))
            op_params[key] = resolved_p

    # Handle OpenAPI 3 requestBody OR Swagger 2 `in: body` parameter
    request_body = _resolve_refs(spec, op.get("requestBody"))
    body_schema: Optional[dict[str, Any]] = None
    body_required = False
    content_type = "application/json"

    if isinstance(request_body, dict):
        body_required = bool(request_body.get("required", False))
        content = request_body.get("content", {})
        if isinstance(content, dict):
            if "application/json" in content:
                body_schema = content["application/json"].get("schema")
                content_type = "application/json"
            elif content:
                first_ct = next(iter(content))
                content_type = first_ct
                body_schema = content[first_ct].get("schema")
    else:
        for (pname, pin), p in list(op_params.items()):
            if pin == "body":
                body_schema = p.get("schema")
                body_required = bool(p.get("required", True))
                del op_params[(pname, pin)]
                break

    responses = _resolve_refs(spec, op.get("responses", {}))
    security = op.get("security")
    if security is None:
        security = spec.get("security", [])

    return {
        "summary": op.get("summary", ""),
        "description": op.get("description", ""),
        "operation_id": op.get("operationId", ""),
        "parameters": list(op_params.values()),
        "body_schema": body_schema,
        "body_required": body_required,
        "content_type": content_type,
        "responses": responses if isinstance(responses, dict) else {},
        "security": security if isinstance(security, list) else [],
        "spec_path": str(spec_path),
    }


def _discover_openapi_routes(
    spec_path: Path,
    repo_path: Path,
    source_files: list[Path],
) -> list[DiscoveredEndpoint]:
    """Parse an OpenAPI spec and return endpoints with controller mappings."""
    endpoints: list[DiscoveredEndpoint] = []

    spec = _load_spec(spec_path)
    if spec is None:
        return []

    paths = spec.get("paths", {})
    if not isinstance(paths, dict):
        return []

    operation_index: dict[str, tuple[str, int, int]] = {}
    for fpath in source_files:
        tree, lang, raw_bytes = _parse_file(fpath)
        if tree is None:
            continue
        for node in _walk(tree.root_node):
            if node.type in (
                "method_declaration",
                "function_definition", "async_function_definition",
                "function_declaration", "method_definition",
            ):
                name_node = node.child_by_field_name("name")
                if name_node:
                    fn_name = _node_text(name_node, raw_bytes)
                    operation_index[fn_name] = (
                        str(fpath),
                        node.start_point[0] + 1,
                        node.end_point[0] + 1,
                    )

    for route_path, methods in paths.items():
        if not isinstance(methods, dict):
            continue
        for method, details in methods.items():
            if method.lower() not in _HTTP_METHODS:
                continue
            if not isinstance(details, dict):
                continue

            operation_id = details.get("operationId", "")
            controller_hint = details.get("x-swagger-router-controller", "")
            summary = details.get("summary") or details.get("description") or ""

            file_path = str(spec_path)
            start_line = 0
            end_line = 0
            handler_name = operation_id or None

            if operation_id and operation_id in operation_index:
                file_path, start_line, end_line = operation_index[operation_id]
            elif controller_hint:
                ctrl_simple = controller_hint.split(".")[-1]
                for fpath in source_files:
                    if ctrl_simple.lower() in fpath.stem.lower():
                        file_path = str(fpath)
                        if operation_id:
                            loc = operation_index.get(operation_id)
                            if loc:
                                file_path, start_line, end_line = loc
                        break

            endpoints.append(
                DiscoveredEndpoint(
                    method=method.upper(),
                    route=route_path,
                    file_path=file_path,
                    handler_name=handler_name,
                    start_line=start_line,
                    end_line=end_line,
                    framework="openapi",
                    path_params=extract_path_param_names(route_path),
                    summary=str(summary).strip(),
                )
            )

    return endpoints


def _find_openapi_specs(repo_path: Path) -> list[Path]:
    """Find OpenAPI / Swagger spec files in the repo."""
    specs: list[Path] = []
    spec_names = {
        "openapi.yaml", "openapi.yml", "openapi.json",
        "swagger.yaml", "swagger.yml", "swagger.json",
        "api-spec.yaml", "api-spec.yml", "api-spec.json",
    }
    for root, dirs, files in os.walk(repo_path):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for fname in sorted(files):
            if fname.lower() in spec_names:
                specs.append(Path(root) / fname)
    return specs
