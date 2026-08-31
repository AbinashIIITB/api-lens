import re
from pathlib import Path
import tree_sitter
from models.ast_models import DiscoveredEndpoint
from extractor.core import _walk, _node_text

_SPRING_ANNOTATIONS = {
    "GetMapping": "GET",
    "PostMapping": "POST",
    "PutMapping": "PUT",
    "DeleteMapping": "DELETE",
    "PatchMapping": "PATCH",
}

_JAXRS_METHODS = {"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"}

def _discover_java_routes(tree: tree_sitter.Tree, source: bytes, file_path: str) -> list[DiscoveredEndpoint]:
    """Scan a Java AST for Spring Boot and JAX-RS route annotations."""
    endpoints: list[DiscoveredEndpoint] = []
    root = tree.root_node

    class_prefix = ""
    for node in _walk(root):
        if node.type == "class_declaration":
            for child in node.children:
                if child.type == "modifiers":
                    mod_text = _node_text(child, source)
                    m = re.search(r'@RequestMapping\s*\(\s*(?:value\s*=\s*)?["\']([^"\']+)["\']', mod_text)
                    if m:
                        class_prefix = m.group(1).rstrip("/")
                    m2 = re.search(r'@Path\s*\(\s*["\']([^"\']+)["\']\s*\)', mod_text)
                    if m2:
                        class_prefix = m2.group(1).rstrip("/")
            break

    for node in _walk(root):
        if node.type != "method_declaration":
            continue
        for child in node.children:
            if child.type != "modifiers":
                continue
            mod_text = _node_text(child, source)

            for annotation, method in _SPRING_ANNOTATIONS.items():
                pattern = rf'@{annotation}\s*\(\s*(?:value\s*=\s*)?["\']([^"\']+)["\']'
                m = re.search(pattern, mod_text)
                if m:
                    route = class_prefix + "/" + m.group(1).lstrip("/")
                    method_name_node = node.child_by_field_name("name")
                    endpoints.append(DiscoveredEndpoint(
                        method=method,
                        route=route,
                        file_path=file_path,
                        handler_name=_node_text(method_name_node, source) if method_name_node else None,
                        start_line=node.start_point[0] + 1,
                        end_line=node.end_point[0] + 1,
                        framework="spring",
                    ))

            rm = re.search(
                r'@RequestMapping\s*\(.*?value\s*=\s*["\']([^"\']+)["\'].*?method\s*=\s*RequestMethod\.(\w+)',
                mod_text,
                re.DOTALL,
            )
            if rm:
                route = class_prefix + "/" + rm.group(1).lstrip("/")
                method_name_node = node.child_by_field_name("name")
                endpoints.append(DiscoveredEndpoint(
                    method=rm.group(2).upper(),
                    route=route,
                    file_path=file_path,
                    handler_name=_node_text(method_name_node, source) if method_name_node else None,
                    start_line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    framework="spring",
                ))

            for jaxrs_method in _JAXRS_METHODS:
                if re.search(rf'@{jaxrs_method}\b', mod_text):
                    path_match = re.search(r'@Path\s*\(\s*["\']([^"\']+)["\']\s*\)', mod_text)
                    route = class_prefix
                    if path_match:
                        route = class_prefix + "/" + path_match.group(1).lstrip("/")
                    elif not class_prefix:
                        route = "/"
                    method_name_node = node.child_by_field_name("name")
                    endpoints.append(DiscoveredEndpoint(
                        method=jaxrs_method,
                        route=route,
                        file_path=file_path,
                        handler_name=_node_text(method_name_node, source) if method_name_node else None,
                        start_line=node.start_point[0] + 1,
                        end_line=node.end_point[0] + 1,
                        framework="jaxrs",
                    ))
                    break

    return endpoints


def _resolve_java_imports(tree: tree_sitter.Tree, source: bytes, repo: Path) -> dict[str, Path]:
    """
    For a Java file, map imported class names → source file paths in the repo.
    """
    mapping: dict[str, Path] = {}
    root = tree.root_node

    for node in _walk(root):
        if node.type != "import_declaration":
            continue
        text = _node_text(node, source).strip().rstrip(";")
        m = re.match(r"import\s+([\w.]+)", text)
        if not m:
            continue
        fqn = m.group(1)
        class_name = fqn.split(".")[-1]
        rel_path = fqn.replace(".", "/") + ".java"
        for src_root in ("src/main/java", "src", "."):
            candidate = repo / src_root / rel_path
            if candidate.exists():
                mapping[class_name] = candidate
                break

    return mapping
