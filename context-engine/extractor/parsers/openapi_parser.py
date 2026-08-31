import os
import json
import logging
from pathlib import Path
import yaml
import tree_sitter

from models.ast_models import DiscoveredEndpoint
from extractor.core import _parse_file, _walk, _node_text
from extractor.config import SKIP_DIRS

logger = logging.getLogger(__name__)

def _discover_openapi_routes(
    spec_path: Path,
    repo_path: Path,
    source_files: list[Path],
) -> list[DiscoveredEndpoint]:
    """Parse an OpenAPI spec and return endpoints with controller mappings."""
    endpoints: list[DiscoveredEndpoint] = []

    try:
        raw = spec_path.read_text(errors="replace")
        if spec_path.suffix.lower() in (".yaml", ".yml"):
            spec = yaml.safe_load(raw)
        else:
            spec = json.loads(raw)
    except Exception:
        logger.exception("Failed to parse OpenAPI spec: %s", spec_path)
        return []

    if not isinstance(spec, dict):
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

    http_methods = {"get", "post", "put", "delete", "patch", "head", "options"}

    for route_path, methods in paths.items():
        if not isinstance(methods, dict):
            continue
        for method, details in methods.items():
            if method.lower() not in http_methods:
                continue
            if not isinstance(details, dict):
                continue

            operation_id = details.get("operationId", "")
            
            controller_hint = details.get("x-swagger-router-controller", "")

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

            endpoints.append(DiscoveredEndpoint(
                method=method.upper(),
                route=route_path,
                file_path=file_path,
                handler_name=handler_name,
                start_line=start_line,
                end_line=end_line,
                framework="openapi",
            ))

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
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for fname in files:
            if fname.lower() in spec_names:
                specs.append(Path(root) / fname)
    return specs
