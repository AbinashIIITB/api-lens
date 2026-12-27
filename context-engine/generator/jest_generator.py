import json
from pathlib import Path

from models.ast_models import EndpointContract
from generator.common import (
    boundary_mutations_for_param,
    build_valid_body,
    build_valid_path_params,
    build_valid_query,
    find_express_app_entry,
    format_route_template,
    invalid_type_value_for_param,
    safe_endpoint_slug,
)


def render_jest_helper(repo_path: Path, base_url: str = "http://localhost:3000") -> str:
    """
    Render `apiClient.helper.js` supporting in-process `supertest(app)` when an Express
    entrypoint exports `app` AND native Node `fetch()` against `API_BASE_URL` otherwise.
    """
    express_entry = find_express_app_entry(repo_path)
    entry_literal = json.dumps(str(express_entry)) if express_entry else "null"

    return f"""// Auto-generated HTTP test client helper for API Lens Jest edge-case suites.
const DEFAULT_BASE_URL = process.env.API_BASE_URL || {json.dumps(base_url)};
const EXPRESS_ENTRY = {entry_literal};

let cachedSupertest = null;
let cachedApp = null;

function resolveExpressTarget() {{
  if (process.env.API_BASE_URL || !EXPRESS_ENTRY) {{
    return null;
  }}
  if (cachedSupertest && cachedApp) {{
    return {{ request: cachedSupertest, app: cachedApp }};
  }}
  try {{
    const supertest = require("supertest");
    const mod = require(EXPRESS_ENTRY);
    const candidate = mod && (typeof mod === "function" || typeof mod.handle === "function")
      ? mod
      : (mod && mod.app && (typeof mod.app === "function" || typeof mod.app.handle === "function") ? mod.app : null);
    if (candidate) {{
      cachedSupertest = supertest;
      cachedApp = candidate;
      return {{ request: cachedSupertest, app: cachedApp }};
    }}
  }} catch (_err) {{
    // supertest or app import unavailable — fall back to fetch(DEFAULT_BASE_URL)
  }}
  return null;
}}

function buildPathWithQuery(path, query) {{
  if (!query || Object.keys(query).length === 0) {{
    return path;
  }}
  const params = new URLSearchParams();
  for (const [k, v] of Object.entries(query)) {{
    if (v !== undefined && v !== null) {{
      params.append(k, String(v));
    }}
  }}
  const qs = params.toString();
  return qs ? `${{path}}?${{qs}}` : path;
}}

async function sendRequest({{ method, path, query = null, headers = {{}}, body = undefined, rawBody = undefined }}) {{
  const target = resolveExpressTarget();
  const fullPath = buildPathWithQuery(path, query);
  const reqHeaders = {{ ...headers }};

  if (target) {{
    let req = target.request(target.app)[method.toLowerCase()](fullPath);
    for (const [k, v] of Object.entries(reqHeaders)) {{
      req = req.set(k, v);
    }}
    if (rawBody !== undefined) {{
      if (!reqHeaders["Content-Type"] && !reqHeaders["content-type"]) {{
        req = req.set("Content-Type", "application/json");
      }}
      req = req.send(rawBody);
    }} else if (body !== undefined && body !== null) {{
      req = req.send(body);
    }}
    const res = await req;
    return {{
      status: res.status,
      headers: res.headers || {{}},
      data: res.body,
      text: res.text || "",
    }};
  }}

  const url = `${{DEFAULT_BASE_URL.replace(/\\/+$/, "")}}${{fullPath}}`;
  const init = {{ method, headers: reqHeaders }};
  if (rawBody !== undefined) {{
    init.headers["Content-Type"] = init.headers["Content-Type"] || "application/json";
    init.body = rawBody;
  }} else if (body !== undefined && body !== null) {{
    init.headers["Content-Type"] = init.headers["Content-Type"] || "application/json";
    init.body = JSON.stringify(body);
  }}

  const res = await fetch(url, init);
  const text = await res.text();
  let data = null;
  try {{
    data = text ? JSON.parse(text) : null;
  }} catch (_e) {{
    data = text;
  }}
  return {{
    status: res.status,
    headers: Object.fromEntries(res.headers.entries()),
    data,
    text,
  }};
}}

function getAuthHeaders() {{
  const token = (process.env.API_AUTH_TOKEN || "").trim();
  return token ? {{ Authorization: `Bearer ${{token}}` }} : {{}};
}}

module.exports = {{ sendRequest, getAuthHeaders }};
"""


def render_jest_config() -> str:
    return """module.exports = {
  testEnvironment: "node",
  testMatch: ["**/*.test.js"],
};
"""


def render_jest_suite(contract: EndpointContract) -> tuple[str, str]:
    """
    Generate `(filename, jest_source_code)` for a single EndpointContract.
    Syntactically valid CommonJS Jest test file using `apiClient.helper.js`.
    """
    slug = safe_endpoint_slug(contract.method, contract.route)
    filename = f"{slug}.test.js"
    route_tmpl = format_route_template(contract.route)
    method = contract.method.upper()
    has_body_method = method in ("POST", "PUT", "PATCH")
    has_path_params = bool(contract.path_params)

    sample_path = build_valid_path_params(contract)
    sample_query = build_valid_query(contract)
    sample_body = build_valid_body(contract)

    allowed_happy = set(contract.success_status_codes)
    if has_path_params and method in ("GET", "DELETE", "PUT", "PATCH"):
        allowed_happy.add(404)
    if method == "POST":
        allowed_happy.update({200, 201})

    lines: list[str] = [
        f"// Auto-generated Jest edge-case suite for {method} {contract.route}",
        'const { sendRequest, getAuthHeaders } = require("./apiClient.helper");',
        "",
        f"const METHOD = {json.dumps(method)};",
        f"const ROUTE_TEMPLATE = {json.dumps(route_tmpl)};",
        f"const SAMPLE_PATH_PARAMS = {json.dumps(sample_path)};",
        f"const SAMPLE_QUERY = {json.dumps(sample_query)};",
        f"const SAMPLE_BODY = {json.dumps(sample_body)};",
        "",
        "function buildPath(overrides = {}) {",
        "  const merged = { ...SAMPLE_PATH_PARAMS, ...overrides };",
        "  let resolved = ROUTE_TEMPLATE;",
        "  for (const [key, val] of Object.entries(merged)) {",
        "    resolved = resolved.replace(`{${key}}`, encodeURIComponent(String(val)));",
        "  }",
        "  return resolved;",
        "}",
        "",
        f"describe({json.dumps(f'{method} {contract.route}')}, () => {{",
    ]

    # 1. Happy Path
    if contract.auth_required:
        lines.extend([
            "  test('happy path succeeds with valid auth credentials', async () => {",
            "    const authHeaders = getAuthHeaders();",
            "    if (Object.keys(authHeaders).length === 0) {",
            "      return; // Set API_AUTH_TOKEN to exercise authenticated happy path",
            "    }",
            "    const res = await sendRequest({",
            "      method: METHOD,",
            "      path: buildPath(),",
            "      query: SAMPLE_QUERY,",
            f"      body: {'SAMPLE_BODY' if (has_body_method and (sample_body or contract.body_required)) else 'undefined'},",
            "      headers: authHeaders,",
            "    });",
            f"    expect({sorted(allowed_happy)}).toContain(res.status);",
            "  });",
            "",
        ])
    else:
        first_param = contract.path_params[0].name if contract.path_params else None
        override_expr = (
            f"process.env.TEST_RESOURCE_ID ? {{ {json.dumps(first_param)}: process.env.TEST_RESOURCE_ID }} : {{}}"
            if first_param
            else "{}"
        )
        lines.extend([
            "  test('happy path returns expected success status', async () => {",
            "    const res = await sendRequest({",
            "      method: METHOD,",
            f"      path: buildPath({override_expr}),",
            "      query: SAMPLE_QUERY,",
            f"      body: {'SAMPLE_BODY' if (has_body_method and (sample_body or contract.body_required)) else 'undefined'},",
            "    });",
            f"    expect({sorted(allowed_happy)}).toContain(res.status);",
            "  });",
            "",
        ])

    # 2. Auth Edge Cases
    if contract.auth_required:
        lines.extend([
            "  test('rejects missing Authorization header with 401 or 403', async () => {",
            "    const res = await sendRequest({",
            "      method: METHOD,",
            "      path: buildPath(),",
            "      query: SAMPLE_QUERY,",
            f"      body: {'SAMPLE_BODY' if (has_body_method and sample_body) else 'undefined'},",
            "    });",
            "    expect([401, 403]).toContain(res.status);",
            "  });",
            "",
            "  test('rejects malformed Bearer token with 401 or 403', async () => {",
            "    const res = await sendRequest({",
            "      method: METHOD,",
            "      path: buildPath(),",
            "      query: SAMPLE_QUERY,",
            f"      body: {'SAMPLE_BODY' if (has_body_method and sample_body) else 'undefined'},",
            "      headers: { Authorization: 'Bearer invalid.jwt.token' },",
            "    });",
            "    expect([401, 403]).toContain(res.status);",
            "  });",
            "",
        ])

    # 3. Missing Required Body Fields
    required_body_fields = [f for f in contract.body_fields if f.required]
    if has_body_method and (required_body_fields or contract.body_required):
        expected_expr = (
            "Object.keys(authHeaders).length ? [400, 422] : [400, 401, 403, 422]"
            if contract.auth_required
            else "[400, 422]"
        )
        lines.extend([
            "  test('rejects empty JSON object with 400 or 422', async () => {",
            "    const authHeaders = getAuthHeaders();",
            "    const res = await sendRequest({",
            "      method: METHOD,",
            "      path: buildPath(),",
            "      body: {},",
            "      headers: authHeaders,",
            "    });",
            f"    expect({expected_expr}).toContain(res.status);",
            "  });",
            "",
        ])

        if required_body_fields:
            req_names = [f.name for f in required_body_fields]
            lines.extend([
                f"  test.each({json.dumps(req_names)})('rejects missing required field: %s', async (missingField) => {{",
                "    const authHeaders = getAuthHeaders();",
                "    const payload = { ...SAMPLE_BODY };",
                "    delete payload[missingField];",
                "    const res = await sendRequest({",
                "      method: METHOD,",
                "      path: buildPath(),",
                "      body: payload,",
                "      headers: authHeaders,",
                "    });",
                f"    expect({expected_expr}).toContain(res.status);",
                "  });",
                "",
            ])

    # 4. Invalid Field Types
    strict_validation = contract.framework in ("fastapi", "openapi") or bool(contract.body_model_name)
    invalid_cases: list[list[object]] = []
    for f in contract.body_fields:
        if f.param_type != "any":
            invalid_cases.append(["body", f.name, invalid_type_value_for_param(f)])
    for q in contract.query_params:
        if q.param_type in ("integer", "number", "boolean", "uuid", "email", "date", "datetime"):
            invalid_cases.append(["query", q.name, invalid_type_value_for_param(q)])

    if invalid_cases:
        expected_expr = (
            "Object.keys(authHeaders).length ? [400, 422] : [400, 401, 403, 422]"
            if contract.auth_required
            else "[400, 422]"
        )
        lines.extend([
            f"  test.each({json.dumps(invalid_cases)})('handles invalid type (%s.%s)', async (location, fieldName, badVal) => {{",
            "    const authHeaders = getAuthHeaders();",
            "    const query = { ...SAMPLE_QUERY };",
            "    const body = Object.keys(SAMPLE_BODY).length ? { ...SAMPLE_BODY } : undefined;",
            "    if (location === 'query') {",
            "      query[fieldName] = badVal;",
            "    } else if (body) {",
            "      body[fieldName] = badVal;",
            "    }",
            "    const res = await sendRequest({ method: METHOD, path: buildPath(), query, body, headers: authHeaders });",
            "    expect(res.status).toBeLessThan(500);",
        ])
        if strict_validation:
            lines.append(f"    expect({expected_expr}).toContain(res.status);")
        lines.extend(["  });", ""])

    # 5. Boundary Values
    boundary_cases: list[list[object]] = []
    for f in contract.body_fields:
        for label, mut_val, strict in boundary_mutations_for_param(f):
            boundary_cases.append(["body", f.name, label, mut_val, bool(strict and strict_validation)])
    for q in contract.query_params:
        for label, mut_val, strict in boundary_mutations_for_param(q):
            boundary_cases.append(["query", q.name, label, mut_val, bool(strict and strict_validation)])

    if boundary_cases:
        expected_expr = (
            "Object.keys(authHeaders).length ? [400, 422] : [400, 401, 403, 422]"
            if contract.auth_required
            else "[400, 422]"
        )
        formatted_cases = []
        for loc, fname, lbl, val, strict in boundary_cases:
            if isinstance(val, str) and len(val) > 80 and len(set(val)) == 1:
                val_js = f"{json.dumps(val[0])}.repeat({len(val)})"
            else:
                val_js = json.dumps(val)
            formatted_cases.append(
                f"[{json.dumps(loc)}, {json.dumps(fname)}, {json.dumps(lbl)}, {val_js}, {json.dumps(strict)}]"
            )
        lines.extend([
            f"  test.each([{', '.join(formatted_cases)}])('handles boundary (%s.%s: %s)', async (location, fieldName, _label, badVal, strict4xx) => {{",
            "    const authHeaders = getAuthHeaders();",
            "    const query = { ...SAMPLE_QUERY };",
            "    const body = Object.keys(SAMPLE_BODY).length ? { ...SAMPLE_BODY } : undefined;",
            "    if (location === 'query') {",
            "      query[fieldName] = badVal;",
            "    } else if (body) {",
            "      body[fieldName] = badVal;",
            "    }",
            "    const res = await sendRequest({ method: METHOD, path: buildPath(), query, body, headers: authHeaders });",
            "    expect(res.status).toBeLessThan(500);",
            "    if (strict4xx) {",
            f"      expect({expected_expr}).toContain(res.status);",
            "    }",
            "  });",
            "",
        ])

    # 6. Path Parameter Edge Cases
    if contract.path_params:
        path_cases: list[list[object]] = []
        for p in contract.path_params:
            nonexistent = 999999999 if p.param_type == "integer" else (
                "00000000-0000-0000-0000-000000000000" if p.param_type == "uuid" else "nonexistent-id-999999"
            )
            path_cases.append([p.name, "nonexistent_id", nonexistent, False])
            if p.param_type in ("integer", "number", "uuid"):
                path_cases.append([p.name, "invalid_type", "not-valid-id", True])
            path_cases.append([p.name, "negative_id", "-1", False])
            path_cases.append([p.name, "path_traversal", "..%2F..%2Fetc%2Fpasswd", False])

        lines.extend([
            f"  test.each({json.dumps(path_cases)})('path param edge case (%s: %s)', async (paramName, _label, badVal, strict4xx) => {{",
            "    const authHeaders = getAuthHeaders();",
            "    const res = await sendRequest({",
            "      method: METHOD,",
            "      path: buildPath({ [paramName]: badVal }),",
            "      query: SAMPLE_QUERY,",
            f"      body: {'SAMPLE_BODY' if (has_body_method and sample_body) else 'undefined'},",
            "      headers: authHeaders,",
            "    });",
            "    expect(res.status).toBeLessThan(500);",
            "    if (strict4xx) {",
            "      expect([400, 401, 403, 404, 422]).toContain(res.status);",
            "    }",
            "  });",
            "",
        ])

    # 7. Malformed JSON & Extra Field Probes
    if has_body_method:
        expected_expr = (
            "Object.keys(authHeaders).length ? [400, 422] : [400, 401, 403, 422]"
            if contract.auth_required
            else "[400, 422]"
        )
        lines.extend([
            "  test('rejects malformed JSON payload without 5xx error', async () => {",
            "    const authHeaders = getAuthHeaders();",
            "    const res = await sendRequest({",
            "      method: METHOD,",
            "      path: buildPath(),",
            "      rawBody: '{invalid-json',",
            "      headers: { 'Content-Type': 'application/json', ...authHeaders },",
            "    });",
            f"    expect({expected_expr}).toContain(res.status);",
            "  });",
            "",
            "  test('handles unexpected extra properties without 5xx crash', async () => {",
            "    const authHeaders = getAuthHeaders();",
            "    const res = await sendRequest({",
            "      method: METHOD,",
            "      path: buildPath(),",
            "      body: { ...SAMPLE_BODY, __unexpected_extra_field__: 'probe' },",
            "      headers: authHeaders,",
            "    });",
            "    expect(res.status).toBeLessThan(500);",
            "  });",
            "",
        ])

    # 8. Injection Resilience Probes
    str_body_fields = [f.name for f in contract.body_fields if f.param_type in ("string", "email", "url")]
    str_query_params = [q.name for q in contract.query_params if q.param_type in ("string", "email", "url")]
    if str_body_fields or str_query_params:
        target_loc = "body" if str_body_fields else "query"
        target_name = str_body_fields[0] if str_body_fields else str_query_params[0]
        probes = ["' OR '1'='1", "<script>alert(1)</script>", "null\x00byte"]
        lines.extend([
            f"  test.each({json.dumps(probes)})('resists injection payload without 5xx crash: %s', async (probe) => {{",
            "    const authHeaders = getAuthHeaders();",
            "    const query = { ...SAMPLE_QUERY };",
            "    const body = Object.keys(SAMPLE_BODY).length ? { ...SAMPLE_BODY } : undefined;",
            f"    if (body) {{ body[{json.dumps(target_name)}] = probe; }}" if target_loc == "body" else f"    query[{json.dumps(target_name)}] = probe;",
            "    const res = await sendRequest({ method: METHOD, path: buildPath(), query, body, headers: authHeaders });",
            "    expect(res.status).toBeLessThan(500);",
            "  });",
            "",
        ])

    lines.append("});")
    lines.append("")
    return filename, "\n".join(lines)
