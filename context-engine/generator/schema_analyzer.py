import ast
import re
from typing import Any, Optional
import tree_sitter

from extractor.config import PY_LANGUAGE, TS_LANGUAGE
from extractor.core import _node_text, _walk
from models.ast_models import (
    EndpointContext,
    EndpointContract,
    ParameterInfo,
    extract_path_param_names,
)

_SKIP_PYTHON_PARAM_NAMES = {
    "self", "cls", "request", "req", "response", "resp",
    "background_tasks", "db", "session", "conn",
}
_SKIP_PYTHON_PARAM_TYPES = {
    "Request", "Response", "WebSocket", "BackgroundTasks",
    "Session", "AsyncSession", "HTTPConnection",
}
_AUTH_KEYWORDS = (
    "auth", "current_user", "bearer", "oauth", "token", "jwt",
    "api_key", "apikey", "verify_user", "require_user", "protect",
    "permission", "security",
)


def _normalize_type_name(raw_type: str) -> tuple[str, bool, list[Any]]:
    """
    Map Python/TS/OpenAPI type annotation string to `(normalized_type, is_optional, enum_values)`.
    """
    t = (raw_type or "").strip()
    if not t:
        return "string", False, []

    is_optional = False
    if "| None" in t or "None |" in t or t.startswith("Optional[") or t.endswith(" | undefined") or t.endswith(" | null"):
        is_optional = True
        t = re.sub(r"\bOptional\[(.*)\]$", r"\1", t).strip()
        t = re.sub(r"\|\s*(None|undefined|null)", "", t)
        t = re.sub(r"(None|undefined|null)\s*\|", "", t).strip()

    # Annotated[T, ...]
    ann_match = re.match(r"Annotated\[([^,]+),", t)
    if ann_match:
        t = ann_match.group(1).strip()

    # Literal['a', 'b'] or TS union 'a' | 'b'
    lit_match = re.match(r"Literal\[(.*)\]$", t)
    if lit_match:
        vals = [v.strip().strip("\"'") for v in lit_match.group(1).split(",") if v.strip()]
        return "string", is_optional, vals
    if "|" in t and ("'" in t or '"' in t):
        vals = [v.strip().strip("\"'") for v in t.split("|") if v.strip()]
        return "string", is_optional, vals

    low = t.lower()
    if "emailstr" in low or low == "email":
        return "email", is_optional, []
    if "httpurl" in low or "anyurl" in low or low in ("url", "uri"):
        return "url", is_optional, []
    if "uuid" in low:
        return "uuid", is_optional, []
    if "datetime" in low:
        return "datetime", is_optional, []
    if low == "date" or low.endswith(".date"):
        return "date", is_optional, []
    if low.startswith(("list[", "sequence[", "set[")) or low.endswith("[]") or "array<" in low:
        return "array", is_optional, []
    if low.startswith(("dict[", "mapping[")) or low in ("dict", "object", "record", "any"):
        return "object", is_optional, []
    if low in ("int", "integer", "positiveint", "nonnegativeint", "int32", "int64"):
        return "integer", is_optional, []
    if low in ("float", "number", "decimal", "double"):
        return "number", is_optional, []
    if low in ("bool", "boolean"):
        return "boolean", is_optional, []
    if low in ("str", "string", "constr"):
        return "string", is_optional, []
    return t, is_optional, []


def _parse_literal_value(raw: str) -> Any:
    raw = raw.strip()
    try:
        return ast.literal_eval(raw)
    except Exception:
        return raw


def _extract_python_field_constraints(call_text: str) -> tuple[dict[str, Any], Any]:
    """Parse `Field(min_length=3, ge=0, default='abc')` or `Query(...)` call args."""
    constraints: dict[str, Any] = {}
    default: Any = None
    has_default = False

    try:
        tree = ast.parse(call_text, mode="eval")
        if isinstance(tree.body, ast.Call):
            if tree.body.args:
                arg0 = tree.body.args[0]
                if not (isinstance(arg0, ast.Constant) and arg0.value is Ellipsis):
                    default = ast.literal_eval(arg0)
                    has_default = True
            for kw in tree.body.keywords:
                if kw.arg is None:
                    continue
                try:
                    val = ast.literal_eval(kw.value)
                except Exception:
                    continue
                if kw.arg == "default":
                    if val is not Ellipsis:
                        default = val
                        has_default = True
                elif kw.arg in ("min_length", "max_length", "gt", "ge", "lt", "le", "pattern", "regex"):
                    constraints[kw.arg] = val
    except Exception:
        pass

    return constraints, (default if has_default else ...)


def _strip_chunk_headers(chunks: list[str]) -> str:
    """Remove synthetic `// --- ... ---` chunk separator headers before Python AST parsing."""
    cleaned_lines: list[str] = []
    for chunk in chunks:
        if not chunk:
            continue
        for line in chunk.splitlines():
            if line.startswith("// --- "):
                continue
            cleaned_lines.append(line)
        cleaned_lines.append("")
    return "\n".join(cleaned_lines)


def _extract_pydantic_models(chunks: list[str]) -> dict[str, list[ParameterInfo]]:
    """Parse Python classes (Pydantic BaseModel / dataclasses) from code chunks."""
    models: dict[str, list[ParameterInfo]] = {}
    combined = _strip_chunk_headers(chunks)
    if not combined.strip():
        return models

    raw = combined.encode("utf-8", errors="replace")
    tree = tree_sitter.Parser(PY_LANGUAGE).parse(raw)

    for node in _walk(tree.root_node):
        if node.type != "class_definition":
            continue
        name_node = node.child_by_field_name("name")
        body_node = node.child_by_field_name("body")
        if not name_node or not body_node:
            continue
        cls_name = _node_text(name_node, raw)
        fields: list[ParameterInfo] = []

        for stmt in body_node.named_children:
            inner = stmt
            if stmt.type == "expression_statement" and stmt.named_child_count > 0:
                inner = stmt.named_children[0]
            if inner.type != "assignment":
                continue

            left = inner.child_by_field_name("left")
            type_node = inner.child_by_field_name("type")
            right = inner.child_by_field_name("right")
            if left is None:
                continue
            fname = _node_text(left, raw).strip()
            if not fname or fname.startswith("_") or fname in ("model_config", "Config"):
                continue

            raw_type = _node_text(type_node, raw) if type_node else "str"
            norm_type, is_opt, enum_vals = _normalize_type_name(raw_type)
            constraints: dict[str, Any] = {}
            if enum_vals:
                constraints["enum"] = enum_vals

            required = not is_opt
            default_val: Any = None

            if right is not None:
                right_text = _node_text(right, raw).strip()
                if right_text.startswith(("Field(", "Query(", "Path(", "Body(")):
                    c_dict, d_val = _extract_python_field_constraints(right_text)
                    constraints.update(c_dict)
                    if d_val is not Ellipsis:
                        default_val = d_val
                        required = False
                else:
                    default_val = _parse_literal_value(right_text)
                    if default_val is None:
                        is_opt = True
                    required = False

            fields.append(
                ParameterInfo(
                    name=fname,
                    location="body",
                    param_type=norm_type,
                    required=required,
                    default=default_val,
                    constraints=constraints,
                )
            )

        if fields:
            models[cls_name] = fields

    return models


def _parse_python_contract(ctx: EndpointContext, contract: EndpointContract) -> None:
    path_names = extract_path_param_names(ctx.endpoint.route)
    all_code_chunks = [ctx.handler_code, *ctx.model_chunks, *ctx.service_chunks]
    models = _extract_pydantic_models(all_code_chunks)

    raw = (ctx.handler_code or "").encode("utf-8", errors="replace")
    tree = tree_sitter.Parser(PY_LANGUAGE).parse(raw)

    # Decorator metadata: status_code, dependencies
    for node in _walk(tree.root_node):
        if node.type == "decorator":
            dec_txt = _node_text(node, raw)
            sc_match = re.search(r"status_code\s*=\s*(?:status\.HTTP_(\d{3})|(\d{3}))", dec_txt)
            if sc_match:
                code = int(sc_match.group(1) or sc_match.group(2))
                if code not in contract.success_status_codes:
                    contract.success_status_codes = [code]
            if any(kw in dec_txt.lower() for kw in _AUTH_KEYWORDS):
                contract.auth_required = True
                if "bearer" not in contract.auth_schemes:
                    contract.auth_schemes.append("bearer")

    # Find handler function parameters
    func_node = None
    for node in _walk(tree.root_node):
        if node.type in ("function_definition", "async_function_definition"):
            func_node = node
            break

    extracted_path_names: set[str] = set()
    if func_node is not None:
        params_node = func_node.child_by_field_name("parameters")
        if params_node is not None:
            for p in params_node.named_children:
                if p.type in ("list_splat_pattern", "dictionary_splat_pattern"):
                    continue
                p_name = ""
                p_type_raw = ""
                p_default_raw = ""

                if p.type == "identifier":
                    p_name = _node_text(p, raw)
                elif p.type == "typed_parameter":
                    for ch in p.children:
                        if ch.type == "identifier":
                            p_name = _node_text(ch, raw)
                        elif ch.type == "type":
                            p_type_raw = _node_text(ch, raw)
                elif p.type == "default_parameter":
                    n = p.child_by_field_name("name")
                    v = p.child_by_field_name("value")
                    p_name = _node_text(n, raw) if n else ""
                    p_default_raw = _node_text(v, raw) if v else ""
                elif p.type == "typed_default_parameter":
                    n = p.child_by_field_name("name")
                    t = p.child_by_field_name("type")
                    v = p.child_by_field_name("value")
                    p_name = _node_text(n, raw) if n else ""
                    p_type_raw = _node_text(t, raw) if t else ""
                    p_default_raw = _node_text(v, raw) if v else ""

                if not p_name or p_name in _SKIP_PYTHON_PARAM_NAMES:
                    continue

                if p_default_raw and "Depends(" in p_default_raw:
                    if any(kw in (p_name + p_default_raw + p_type_raw).lower() for kw in _AUTH_KEYWORDS):
                        contract.auth_required = True
                        contract.auth_schemes.append("bearer")
                    continue

                if p_type_raw in _SKIP_PYTHON_PARAM_TYPES or any(st in p_type_raw for st in _SKIP_PYTHON_PARAM_TYPES):
                    continue

                if "Depends(" in p_type_raw and any(kw in (p_name + p_type_raw).lower() for kw in _AUTH_KEYWORDS):
                    contract.auth_required = True
                    contract.auth_schemes.append("bearer")
                    continue

                norm_type, is_opt, enum_vals = _normalize_type_name(p_type_raw)

                # Check if parameter type matches a Pydantic model / Body schema
                clean_model_name = re.sub(r"^Optional\[(.*)\]$", r"\1", p_type_raw.strip())
                if clean_model_name in models:
                    contract.body_model_name = clean_model_name
                    contract.body_fields.extend(models[clean_model_name])
                    contract.body_required = any(f.required for f in models[clean_model_name]) or not is_opt
                    continue

                if p_name in path_names:
                    extracted_path_names.add(p_name)
                    contract.path_params.append(
                        ParameterInfo(
                            name=p_name,
                            location="path",
                            param_type=norm_type,
                            required=True,
                        )
                    )
                    continue

                if "Header(" in p_default_raw or "Header(" in p_type_raw:
                    if "authorization" in p_name.lower() or "api_key" in p_name.lower():
                        contract.auth_required = True
                    contract.header_params.append(
                        ParameterInfo(
                            name=p_name,
                            location="header",
                            param_type=norm_type,
                            required=not is_opt and ("= None" not in p_default_raw),
                        )
                    )
                    continue

                if "Body(" in p_default_raw or "Body(" in p_type_raw:
                    constraints: dict[str, Any] = {}
                    if "Body(" in p_default_raw:
                        c_dict, d_val = _extract_python_field_constraints(p_default_raw)
                        constraints.update(c_dict)
                    contract.body_fields.append(
                        ParameterInfo(
                            name=p_name,
                            location="body",
                            param_type=norm_type,
                            required=not is_opt,
                            constraints=constraints,
                        )
                    )
                    contract.body_required = True
                    continue

                # Otherwise treat as query param (FastAPI scalar params default to query)
                constraints = {}
                default_val: Any = None
                required = not is_opt
                if p_default_raw:
                    if p_default_raw.startswith(("Query(", "Path(")):
                        c_dict, d_val = _extract_python_field_constraints(p_default_raw)
                        constraints.update(c_dict)
                        if d_val is not Ellipsis:
                            default_val = d_val
                            required = False
                    else:
                        default_val = _parse_literal_value(p_default_raw)
                        required = False
                if enum_vals:
                    constraints["enum"] = enum_vals

                contract.query_params.append(
                    ParameterInfo(
                        name=p_name,
                        location="query",
                        param_type=norm_type,
                        required=required,
                        default=default_val,
                        constraints=constraints,
                    )
                )

    # Ensure every route path param is represented (e.g. Flask `<int:user_id>` or untyped params)
    for pname in path_names:
        if pname not in extracted_path_names:
            inferred_type = "string"
            if f"<int:{pname}>" in ctx.endpoint.route:
                inferred_type = "integer"
            elif f"<float:{pname}>" in ctx.endpoint.route:
                inferred_type = "number"
            elif f"<uuid:{pname}>" in ctx.endpoint.route:
                inferred_type = "uuid"
            contract.path_params.append(
                ParameterInfo(name=pname, location="path", param_type=inferred_type, required=True)
            )

    # Scan handler + service chunks for HTTP status codes & auth references
    combined_logic = "\n".join([ctx.handler_code, *ctx.service_chunks])
    if any(kw in combined_logic.lower() for kw in ("httpbearer", "oauth2passwordbearer", "get_current_user", "verify_token", "401", "403")):
        if "401" in combined_logic or "403" in combined_logic or any(kw in combined_logic.lower() for kw in ("httpbearer", "oauth2", "get_current_user")):
            contract.auth_required = True
            if "bearer" not in contract.auth_schemes:
                contract.auth_schemes.append("bearer")

    for m in re.finditer(r"status_code\s*=\s*(?:status\.HTTP_(\d{3})|(\d{3}))", combined_logic):
        code = int(m.group(1) or m.group(2))
        if 400 <= code < 500 and code not in contract.error_status_codes:
            contract.error_status_codes.append(code)
    for m in re.finditer(r"\bHTTP_(\d{3})\b", combined_logic):
        code = int(m.group(1))
        if 200 <= code < 300 and code not in contract.success_status_codes:
            contract.success_status_codes.append(code)
        elif 400 <= code < 500 and code not in contract.error_status_codes:
            contract.error_status_codes.append(code)


def _extract_ts_interfaces(chunks: list[str]) -> dict[str, list[ParameterInfo]]:
    """Parse TypeScript interfaces/type objects and Zod schemas from chunks."""
    models: dict[str, list[ParameterInfo]] = {}
    combined = _strip_chunk_headers(chunks)
    if not combined.strip():
        return models

    raw = combined.encode("utf-8", errors="replace")
    tree = tree_sitter.Parser(TS_LANGUAGE).parse(raw)

    for node in _walk(tree.root_node):
        if node.type == "interface_declaration":
            name_node = node.child_by_field_name("name")
            body_node = node.child_by_field_name("body")
            if not name_node or not body_node:
                continue
            cls_name = _node_text(name_node, raw)
            fields: list[ParameterInfo] = []
            for prop in body_node.named_children:
                if prop.type != "property_signature":
                    continue
                prop_text = _node_text(prop, raw).strip().rstrip(";")
                m = re.match(r"(\w+)(\?)?\s*:\s*(.+)", prop_text)
                if not m:
                    continue
                fname, opt_mark, raw_type = m.group(1), m.group(2), m.group(3)
                norm_type, is_opt, enum_vals = _normalize_type_name(raw_type)
                constraints: dict[str, Any] = {}
                if enum_vals:
                    constraints["enum"] = enum_vals
                fields.append(
                    ParameterInfo(
                        name=fname,
                        location="body",
                        param_type=norm_type,
                        required=(opt_mark is None and not is_opt),
                        constraints=constraints,
                    )
                )
            if fields:
                models[cls_name] = fields

    # Parse simple Zod objects: `const CreateItemSchema = z.object({ name: z.string().min(2), count: z.number().optional() })`
    for m in re.finditer(r"(?:const|let|var)\s+(\w+)\s*=\s*z\.object\s*\(\s*\{([^}]+)\}\s*\)", combined, re.DOTALL):
        schema_name = m.group(1)
        body_block = m.group(2)
        fields: list[ParameterInfo] = []
        for field_m in re.finditer(r"(\w+)\s*:\s*z\.([^\n,]+)", body_block):
            fname = field_m.group(1)
            chain = field_m.group(2)
            ptype = "string"
            if "number(" in chain:
                ptype = "integer" if ".int(" in chain else "number"
            elif "boolean(" in chain:
                ptype = "boolean"
            elif "array(" in chain:
                ptype = "array"
            elif "email(" in chain:
                ptype = "email"
            elif "uuid(" in chain:
                ptype = "uuid"
            elif "url(" in chain:
                ptype = "url"
            constraints: dict[str, Any] = {}
            min_m = re.search(r"\.min\((\d+)\)", chain)
            max_m = re.search(r"\.max\((\d+)\)", chain)
            if min_m:
                constraints["min_length" if ptype == "string" else "ge"] = int(min_m.group(1))
            if max_m:
                constraints["max_length" if ptype == "string" else "le"] = int(max_m.group(1))
            fields.append(
                ParameterInfo(
                    name=fname,
                    location="body",
                    param_type=ptype,
                    required=".optional(" not in chain,
                    constraints=constraints,
                )
            )
        if fields:
            models[schema_name] = fields

    return models


def _extract_js_destructured_keys(combined: str, source_obj: str) -> list[tuple[str, bool]]:
    """
    Use tree-sitter TS AST to extract `(field_name, has_default)` from
    `const { a, b = 1, c: alias } = req.body` (or `req.query`).
    """
    raw = combined.encode("utf-8", errors="replace")
    tree = tree_sitter.Parser(TS_LANGUAGE).parse(raw)
    found: list[tuple[str, bool]] = []
    seen: set[str] = set()

    for node in _walk(tree.root_node):
        if node.type != "variable_declarator":
            continue
        name_node = node.child_by_field_name("name")
        val_node = node.child_by_field_name("value")
        if name_node is None or val_node is None or name_node.type != "object_pattern":
            continue
        val_text = _node_text(val_node, raw)
        if not re.search(rf"\b(?:req|request)\.{re.escape(source_obj)}\b", val_text):
            continue
        for child in name_node.named_children:
            key_name = ""
            has_default = False
            if child.type == "shorthand_property_identifier_pattern":
                key_name = _node_text(child, raw)
            elif child.type == "object_assignment_pattern":
                left = child.child_by_field_name("left")
                if left:
                    key_name = _node_text(left, raw)
                has_default = True
            elif child.type == "pair_pattern":
                key_node = child.child_by_field_name("key")
                val_p = child.child_by_field_name("value")
                if key_node:
                    key_name = _node_text(key_node, raw)
                if val_p and val_p.type == "assignment_pattern":
                    has_default = True
            key_name = key_name.strip()
            if key_name and key_name not in seen:
                seen.add(key_name)
                found.append((key_name, has_default))

    return found


def _parse_js_contract(ctx: EndpointContext, contract: EndpointContract) -> None:
    path_names = extract_path_param_names(ctx.endpoint.route)
    for pname in path_names:
        inferred = "integer" if pname.lower() in ("id", "userid", "itemid", "petid", "orderid") or pname.lower().endswith("id") else "string"
        # Express params are URL strings, keep "string" unless strongly numeric hint
        contract.path_params.append(
            ParameterInfo(name=pname, location="path", param_type="string" if inferred == "string" else "string_or_id", required=True)
        )

    combined = _strip_chunk_headers([ctx.handler_code, *ctx.model_chunks, *ctx.service_chunks])
    ts_models = _extract_ts_interfaces([ctx.handler_code, *ctx.model_chunks, *ctx.service_chunks])

    # Auth detection: middleware in route call or authorization header / 401 checks
    route_line = ctx.handler_code.splitlines()[0] if ctx.handler_code else ""
    if any(kw in route_line.lower() for kw in _AUTH_KEYWORDS) or any(
        kw in combined.lower() for kw in ("headers.authorization", "headers['authorization']", "headers['x-api-key']", "jwt.verify", "status(401)", "status(403)")
    ):
        contract.auth_required = True
        contract.auth_schemes.append("bearer")

    # Query params: AST destructuring + `req.query.foo`
    seen_query: set[str] = set()
    for qname, _has_def in _extract_js_destructured_keys(combined, "query"):
        seen_query.add(qname)
        contract.query_params.append(ParameterInfo(name=qname, location="query", param_type="string", required=False))
    for m in re.finditer(r"(?:req|request)\.query\.(\w+)", combined):
        qname = m.group(1)
        if qname not in seen_query:
            seen_query.add(qname)
            contract.query_params.append(ParameterInfo(name=qname, location="query", param_type="string", required=False))

    # Check if TS interface or Zod schema is referenced in handler/model chunks
    matched_model_fields: list[ParameterInfo] = []
    for mname, mfields in ts_models.items():
        if re.search(rf"\b{re.escape(mname)}\b", combined):
            contract.body_model_name = mname
            matched_model_fields = mfields
            break

    # Body fields from AST destructuring + `req.body.c`
    seen_body: dict[str, ParameterInfo] = {f.name: f for f in matched_model_fields}
    for bname, has_default in _extract_js_destructured_keys(combined, "body"):
        if bname not in seen_body:
            seen_body[bname] = ParameterInfo(
                name=bname,
                location="body",
                param_type=_guess_type_from_name(bname),
                required=not has_default,
            )
    for m in re.finditer(r"(?:req|request)\.body\.(\w+)", combined):
        bname = m.group(1)
        if bname and bname not in seen_body:
            seen_body[bname] = ParameterInfo(
                name=bname,
                location="body",
                param_type=_guess_type_from_name(bname),
                required=bool(re.search(rf"!\s*{re.escape(bname)}\b|!\s*(?:req|request)\.body\.{re.escape(bname)}\b", combined)),
            )

    # Mark required if handler has `if (!field)` guard
    for bname, info in seen_body.items():
        if re.search(rf"if\s*\([^)]*!\s*(?:(?:req|request)\.body\.)?{re.escape(bname)}\b", combined):
            info.required = True

    if seen_body:
        contract.body_fields = list(seen_body.values())
        contract.body_required = any(f.required for f in contract.body_fields)

    # Status codes
    for m in re.finditer(r"\.(?:status|sendStatus)\(\s*(\d{3})\s*\)", combined):
        code = int(m.group(1))
        if 200 <= code < 300:
            if contract.success_status_codes == [200] and code != 200:
                contract.success_status_codes = [code]
            elif code not in contract.success_status_codes:
                contract.success_status_codes.append(code)
        elif 400 <= code < 500 and code not in contract.error_status_codes:
            contract.error_status_codes.append(code)


def _guess_type_from_name(name: str) -> str:
    low = name.lower()
    if "email" in low:
        return "email"
    if "url" in low or "website" in low:
        return "url"
    if low in ("age", "count", "quantity", "qty", "limit", "offset", "page", "stock") or low.endswith(("_count", "_id")):
        return "integer"
    if low in ("price", "amount", "total", "rating", "score"):
        return "number"
    if low.startswith(("is_", "has_", "can_", "active", "enabled")) or low in ("active", "enabled", "verified"):
        return "boolean"
    if low.endswith(("s", "list", "items", "tags")) and low not in ("status", "address", "pass", "class"):
        return "string"
    return "string"


def _openapi_schema_to_param_type(schema: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    t = str(schema.get("type", "string")).lower()
    fmt = str(schema.get("format", "")).lower()
    constraints: dict[str, Any] = {}
    for src_k, dst_k in (
        ("minLength", "min_length"),
        ("maxLength", "max_length"),
        ("minimum", "ge"),
        ("maximum", "le"),
        ("pattern", "pattern"),
        ("enum", "enum"),
    ):
        if src_k in schema:
            constraints[dst_k] = schema[src_k]

    if fmt == "email":
        return "email", constraints
    if fmt == "uuid":
        return "uuid", constraints
    if fmt in ("uri", "url"):
        return "url", constraints
    if fmt == "date":
        return "date", constraints
    if fmt == "date-time":
        return "datetime", constraints
    if t in ("integer", "number", "boolean", "array", "object", "string"):
        return t, constraints
    return "string", constraints


def _parse_openapi_contract(ctx: EndpointContext, contract: EndpointContract) -> None:
    meta = ctx.metadata.get("openapi", {})
    if not meta:
        for pname in extract_path_param_names(ctx.endpoint.route):
            contract.path_params.append(ParameterInfo(name=pname, location="path", param_type="string", required=True))
        return

    contract.content_type = meta.get("content_type", "application/json")
    contract.body_required = bool(meta.get("body_required", False))
    if meta.get("security"):
        contract.auth_required = True
        for sec in meta["security"]:
            if isinstance(sec, dict):
                contract.auth_schemes.extend(list(sec.keys()))

    seen_path: set[str] = set()
    for p in meta.get("parameters", []):
        if not isinstance(p, dict):
            continue
        pname = str(p.get("name", ""))
        loc = str(p.get("in", "query"))
        schema = p.get("schema") if isinstance(p.get("schema"), dict) else p
        ptype, constraints = _openapi_schema_to_param_type(schema if isinstance(schema, dict) else {})
        info = ParameterInfo(
            name=pname,
            location=loc,
            param_type=ptype,
            required=bool(p.get("required", loc == "path")),
            default=schema.get("default") if isinstance(schema, dict) else None,
            constraints=constraints,
            example=p.get("example"),
        )
        if loc == "path":
            seen_path.add(pname)
            contract.path_params.append(info)
        elif loc == "header":
            contract.header_params.append(info)
        else:
            contract.query_params.append(info)

    for pname in extract_path_param_names(ctx.endpoint.route):
        if pname not in seen_path:
            contract.path_params.append(ParameterInfo(name=pname, location="path", param_type="string", required=True))

    body_schema = meta.get("body_schema")
    if isinstance(body_schema, dict):
        props = body_schema.get("properties", {})
        req_set = set(body_schema.get("required", []) or [])
        if isinstance(props, dict):
            for fname, fschema in props.items():
                if not isinstance(fschema, dict):
                    continue
                ptype, constraints = _openapi_schema_to_param_type(fschema)
                contract.body_fields.append(
                    ParameterInfo(
                        name=fname,
                        location="body",
                        param_type=ptype,
                        required=fname in req_set,
                        default=fschema.get("default"),
                        constraints=constraints,
                        example=fschema.get("example"),
                    )
                )

    responses = meta.get("responses", {})
    if isinstance(responses, dict) and responses:
        succ = [int(k) for k in responses if str(k).isdigit() and 200 <= int(k) < 300]
        errs = [int(k) for k in responses if str(k).isdigit() and 400 <= int(k) < 500]
        if succ:
            contract.success_status_codes = sorted(succ)
        if errs:
            contract.error_status_codes = sorted(errs)


def analyze_endpoint_contract(ctx: EndpointContext) -> EndpointContract:
    """
    Build a deterministic structured EndpointContract from AST-extracted
    EndpointContext (Python/FastAPI/Flask, JS/TS/Express, or OpenAPI).
    """
    ep = ctx.endpoint
    default_success = [201] if ep.method == "POST" else [200]
    contract = EndpointContract(
        method=ep.method.upper(),
        route=ep.route,
        framework=ep.framework,
        handler_name=ep.handler_name,
        success_status_codes=default_success,
    )

    if ep.framework in ("fastapi", "flask") or ep.file_path.endswith(".py"):
        _parse_python_contract(ctx, contract)
    elif ep.framework == "express" or ep.file_path.endswith((".js", ".mjs", ".cjs", ".ts", ".tsx")):
        _parse_js_contract(ctx, contract)
    elif ep.framework == "openapi":
        _parse_openapi_contract(ctx, contract)
    else:
        for pname in extract_path_param_names(ep.route):
            contract.path_params.append(ParameterInfo(name=pname, location="path", param_type="string", required=True))

    return contract
