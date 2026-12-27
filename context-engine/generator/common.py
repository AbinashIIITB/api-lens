import os
import re
from pathlib import Path
from typing import Any, Optional

from extractor.config import SKIP_DIRS
from models.ast_models import EndpointContract, ParameterInfo


def safe_endpoint_slug(method: str, route: str) -> str:
    """Convert `(method, route)` into a deterministic filesystem/identifier slug."""
    cleaned = route.strip("/")
    if not cleaned:
        cleaned = "root"
    cleaned = re.sub(r"[{}<>:]", "", cleaned)
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", cleaned).strip("_").lower()
    if not cleaned:
        cleaned = "root"
    return f"{method.lower()}_{cleaned}"


def sample_value_for_param(param: ParameterInfo) -> Any:
    """Generate a realistic valid sample value respecting extracted type and constraints."""
    if param.example is not None:
        return param.example
    if param.default is not None:
        return param.default

    c = param.constraints or {}
    if c.get("enum"):
        return c["enum"][0]

    t = param.param_type.lower()
    if t == "email":
        return "qa.tester@example.com"
    if t == "url":
        return "https://example.com/resource"
    if t == "uuid":
        return "11111111-1111-4111-8111-111111111111"
    if t == "date":
        return "2026-06-15"
    if t == "datetime":
        return "2026-06-15T10:30:00Z"
    if t == "boolean":
        return True
    if t == "array":
        return ["sample-item"]
    if t == "object":
        return {"key": "value"}

    if t == "integer":
        low = 1
        if "gt" in c:
            low = max(low, int(c["gt"]) + 1)
        if "ge" in c:
            low = max(low, int(c["ge"]))
        if "lt" in c and low >= int(c["lt"]):
            low = int(c["lt"]) - 1
        if "le" in c and low > int(c["le"]):
            low = int(c["le"])
        return low

    if t == "number":
        low_f = 10.5
        if "gt" in c:
            low_f = max(low_f, float(c["gt"]) + 1.0)
        if "ge" in c:
            low_f = max(low_f, float(c["ge"]))
        if "lt" in c and low_f >= float(c["lt"]):
            low_f = float(c["lt"]) - 0.5
        if "le" in c and low_f > float(c["le"]):
            low_f = float(c["le"])
        return round(low_f, 2)

    if t == "string_or_id":
        return "1"

    # Default string respecting min_length / max_length
    base = f"sample_{param.name}" if param.name else "sample_value"
    min_len = int(c.get("min_length", 0) or 0)
    max_len = c.get("max_length")
    if len(base) < min_len:
        base = (base + ("_x" * min_len))[: max(min_len, len(base))]
    if max_len is not None and len(base) > int(max_len):
        base = base[: int(max_len)]
    return base or "a"


def invalid_type_value_for_param(param: ParameterInfo) -> Any:
    """Return a value of the wrong type for negative validation testing."""
    t = param.param_type.lower()
    if t in ("integer", "number"):
        return "not-a-valid-number"
    if t == "boolean":
        return "not-a-boolean"
    if t == "email":
        return "not-an-email"
    if t == "uuid":
        return "not-a-valid-uuid"
    if t == "url":
        return "not-a-valid-url"
    if t in ("date", "datetime"):
        return "not-a-valid-date"
    if t == "array":
        return "not-an-array"
    if t == "object":
        return "not-an-object"
    return {"__invalid_type__": 12345}


def boundary_mutations_for_param(param: ParameterInfo) -> list[tuple[str, Any, bool]]:
    """
    Return `(label, mutated_value, strict_4xx_expected)` tuples for boundary testing.
    `strict_4xx_expected` is True when explicit AST/OpenAPI constraints guarantee 400/422.
    """
    c = param.constraints or {}
    t = param.param_type.lower()
    mutations: list[tuple[str, Any, bool]] = []

    if "enum" in c and c["enum"]:
        mutations.append(("invalid_enum", "__invalid_enum_choice__", True))

    if "min_length" in c and int(c["min_length"]) > 0:
        min_l = int(c["min_length"])
        mutations.append(("below_min_length", "a" * (min_l - 1), True))

    if "max_length" in c:
        max_l = int(c["max_length"])
        mutations.append(("above_max_length", "x" * (max_l + 1), True))

    if "gt" in c:
        gt_v = c["gt"]
        mutations.append(("equal_to_gt_bound", gt_v, True))
        mutations.append(("below_gt_bound", gt_v - 1, True))

    if "ge" in c:
        mutations.append(("below_ge_bound", c["ge"] - 1, True))

    if "lt" in c:
        lt_v = c["lt"]
        mutations.append(("equal_to_lt_bound", lt_v, True))
        mutations.append(("above_lt_bound", lt_v + 1, True))

    if "le" in c:
        mutations.append(("above_le_bound", c["le"] + 1, True))

    # Add generic boundary probes if no explicit constraint covered them
    if not mutations:
        if t in ("string", "email", "url"):
            mutations.append(("empty_string", "", False))
            mutations.append(("whitespace_only", "   ", False))
            mutations.append(("oversized_string", "x" * 2048, False))
        elif t in ("integer", "number"):
            mutations.append(("zero_value", 0, False))
            mutations.append(("negative_value", -1, False))
            mutations.append(("large_int_overflow_probe", 2**63 - 1, False))

    return mutations


def build_valid_body(contract: EndpointContract) -> dict[str, Any]:
    return {f.name: sample_value_for_param(f) for f in contract.body_fields}


def build_valid_query(contract: EndpointContract) -> dict[str, Any]:
    return {q.name: sample_value_for_param(q) for q in contract.query_params}


def build_valid_path_params(contract: EndpointContract) -> dict[str, Any]:
    return {p.name: sample_value_for_param(p) for p in contract.path_params}


def format_route_template(route: str) -> str:
    """Convert Flask `<int:id>` or Express `:id` to `{id}` template for formatting."""
    r = re.sub(r"<(?:\w+:)?(\w+)>", r"{\1}", route)
    r = re.sub(r":([A-Za-z_]\w*)", r"{\1}", r)
    return r


def find_python_asgi_app(repo_path: Path) -> Optional[tuple[Path, str, str]]:
    """
    Search repo for `app = FastAPI(...)` or `app = Flask(...)`.
    Returns `(sys_path_root, dotted_module, attr_name)` or None.
    """
    candidates: list[Path] = []
    for root, dirs, files in os.walk(repo_path):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and d != "tests")
        for fname in sorted(files):
            if fname.endswith(".py"):
                candidates.append(Path(root) / fname)

    # Prioritize common entrypoints first
    priority_names = ("main.py", "app.py", "server.py", "wsgi.py", "asgi.py")
    candidates.sort(key=lambda p: (0 if p.name in priority_names else 1, len(p.parts), str(p)))

    for py_file in candidates:
        try:
            text = py_file.read_text(errors="replace")
        except Exception:
            continue
        m = re.search(r"^([A-Za-z_]\w*)\s*=\s*(?:FastAPI|Flask)\s*\(", text, re.MULTILINE)
        if not m:
            continue
        attr_name = m.group(1)
        rel = py_file.relative_to(repo_path)
        parts = list(rel.parts)
        sys_root = repo_path
        if parts[0] in ("src",) and not (repo_path / "src" / "__init__.py").exists():
            sys_root = repo_path / "src"
            parts = parts[1:]
        if parts[-1] == "__init__.py":
            mod_parts = parts[:-1]
        else:
            mod_parts = [*parts[:-1], Path(parts[-1]).stem]
        if mod_parts:
            return sys_root, ".".join(mod_parts), attr_name

    return None


def find_express_app_entry(repo_path: Path) -> Optional[Path]:
    """
    Find a JS file that exports an Express app (`module.exports = app` or `export default app`)
    so Jest `supertest(app)` can run in-process when available.
    """
    candidates: list[Path] = []
    for root, dirs, files in os.walk(repo_path):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and d not in ("test", "tests", "__tests__"))
        for fname in sorted(files):
            if fname.endswith((".js", ".cjs")):
                candidates.append(Path(root) / fname)

    priority_names = ("app.js", "server.js", "index.js")
    candidates.sort(key=lambda p: (0 if p.name in priority_names else 1, len(p.parts), str(p)))

    for js_file in candidates:
        try:
            text = js_file.read_text(errors="replace")
        except Exception:
            continue
        if "express" in text and ("module.exports" in text or "exports.app" in text):
            return js_file.resolve()
    return None
