import re
from pathlib import Path
import tree_sitter
from models.ast_models import DiscoveredEndpoint
from extractor.core import _walk, _node_text

def _discover_python_routes(tree: tree_sitter.Tree, source: bytes, file_path: str) -> list[DiscoveredEndpoint]:
    """Scan a Python AST for FastAPI / Flask route decorators."""
    endpoints: list[DiscoveredEndpoint] = []
    root = tree.root_node

    for node in _walk(root):
        if node.type not in ("function_definition", "decorated_definition"):
            continue

        decorators: list[tree_sitter.Node] = []
        if node.type == "decorated_definition":
            for child in node.children:
                if child.type == "decorator":
                    decorators.append(child)
            func_def = None
            for child in node.children:
                if child.type in ("function_definition", "async_function_definition"):
                    func_def = child
                    break
            if func_def is None:
                continue
        else:
            continue

        for dec in decorators:
            dec_text = _node_text(dec, source)

            m = re.search(
                r"@\w+\.(get|post|put|delete|patch|options|head)\s*\(\s*[\"']([^\"']+)[\"']",
                dec_text,
                re.IGNORECASE,
            )
            if m:
                method = m.group(1).upper()
                route = m.group(2)
                func_name = _node_text(func_def.child_by_field_name("name"), source) if func_def.child_by_field_name("name") else None
                endpoints.append(DiscoveredEndpoint(
                    method=method,
                    route=route,
                    file_path=file_path,
                    handler_name=func_name,
                    start_line=func_def.start_point[0] + 1,
                    end_line=func_def.end_point[0] + 1,
                    framework="fastapi",
                ))
                continue

            m2 = re.search(
                r"@\w+\.route\s*\(\s*[\"']([^\"']+)[\"']",
                dec_text,
                re.IGNORECASE,
            )
            if m2:
                route = m2.group(1)
                methods_match = re.search(r"methods\s*=\s*\[([^\]]+)\]", dec_text)
                methods = ["GET"]
                if methods_match:
                    methods = [m.strip().strip("\"'").upper() for m in methods_match.group(1).split(",")]
                func_name = _node_text(func_def.child_by_field_name("name"), source) if func_def.child_by_field_name("name") else None
                for method in methods:
                    endpoints.append(DiscoveredEndpoint(
                        method=method,
                        route=route,
                        file_path=file_path,
                        handler_name=func_name,
                        start_line=func_def.start_point[0] + 1,
                        end_line=func_def.end_point[0] + 1,
                        framework="flask",
                    ))

    return endpoints

def _resolve_python_imports(tree: tree_sitter.Tree, source: bytes, base_dir: Path) -> dict[str, Path]:
    """
    For a Python file, map imported names → absolute file paths.
    """
    mapping: dict[str, Path] = {}
    root = tree.root_node

    for node in _walk(root):
        if node.type not in ("import_statement", "import_from_statement"):
            continue
        text = _node_text(node, source)

        m = re.match(r"from\s+([\w.]+)\s+import\s+(.+)", text)
        if m:
            module_path = m.group(1).replace(".", "/")
            names = [n.strip().split(" as ")[0].strip() for n in m.group(2).split(",")]
            candidate = base_dir / f"{module_path}.py"
            if not candidate.exists():
                candidate = base_dir / module_path / "__init__.py"
            for name in names:
                mapping[name] = candidate

        m2 = re.match(r"import\s+([\w.]+)", text)
        if m2 and not m:
            module_path = m2.group(1).replace(".", "/")
            candidate = base_dir / f"{module_path}.py"
            mapping[m2.group(1).split(".")[-1]] = candidate

    return mapping
