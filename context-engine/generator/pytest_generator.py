from pathlib import Path
from typing import Optional

from models.ast_models import EndpointContract
from generator.common import (
    boundary_mutations_for_param,
    build_valid_body,
    build_valid_path_params,
    build_valid_query,
    find_python_asgi_app,
    format_route_template,
    invalid_type_value_for_param,
    safe_endpoint_slug,
    sample_value_for_param,
)


def render_pytest_conftest(
    repo_path: Path,
    base_url: str = "http://localhost:8000",
) -> str:
    """Render a runnable `conftest.py` supporting in-process FastAPI/Flask TestClient OR live HTTP `API_BASE_URL`."""
    asgi_info = find_python_asgi_app(repo_path)

    lines: list[str] = [
        '"""Auto-generated pytest fixtures for API Lens edge-case test suites."""',
        "import importlib",
        "import os",
        "import sys",
        "from pathlib import Path",
        "",
        "import httpx",
        "import pytest",
        "",
        f'DEFAULT_BASE_URL = os.getenv("API_BASE_URL", {base_url!r})',
        "",
    ]

    if asgi_info is not None:
        sys_root, mod_name, attr_name = asgi_info
        lines.extend([
            f"REPO_IMPORT_ROOT = Path({str(sys_root)!r})",
            f"APP_MODULE = {mod_name!r}",
            f"APP_ATTR = {attr_name!r}",
            "",
            "",
            "class _FlaskTestClientAdapter:",
            '    """Minimal httpx-like adapter for Flask test_client()."""',
            "",
            "    def __init__(self, flask_app):",
            "        self._client = flask_app.test_client()",
            "",
            "    def request(self, method: str, url: str, **kwargs):",
            "        params = kwargs.pop('params', None)",
            "        content = kwargs.pop('content', None)",
            "        data = kwargs.pop('data', None)",
            "        if content is not None and data is None:",
            "            data = content",
            "        json_body = kwargs.pop('json', None)",
            "        headers = kwargs.pop('headers', None)",
            "        resp = self._client.open(",
            "            url,",
            "            method=method,",
            "            query_string=params,",
            "            data=data,",
            "            json=json_body,",
            "            headers=headers,",
            "        )",
            "        return _FlaskResponseAdapter(resp)",
            "",
            "    def __enter__(self):",
            "        return self",
            "",
            "    def __exit__(self, *args):",
            "        return False",
            "",
            "",
            "class _FlaskResponseAdapter:",
            "    def __init__(self, resp):",
            "        self._resp = resp",
            "        self.status_code = resp.status_code",
            "        self.headers = dict(resp.headers)",
            "        self.text = resp.get_data(as_text=True)",
            "",
            "    def json(self):",
            "        return self._resp.get_json()",
            "",
        ])

    lines.extend([
        "@pytest.fixture(scope='session')",
        "def api_client():",
        '    """Yield an HTTP client (live API_BASE_URL if set, else local ASGI/WSGI TestClient)."""',
        '    live_url = os.getenv("API_BASE_URL")',
        "    if live_url:",
        "        with httpx.Client(base_url=live_url, timeout=15.0) as client:",
        "            yield client",
        "        return",
        "",
    ])

    if asgi_info is not None:
        lines.extend([
            "    if str(REPO_IMPORT_ROOT) not in sys.path:",
            "        sys.path.insert(0, str(REPO_IMPORT_ROOT))",
            "    module = importlib.import_module(APP_MODULE)",
            "    app_obj = getattr(module, APP_ATTR)",
            '    if hasattr(app_obj, "test_client") and not hasattr(app_obj, "router"):',
            "        with _FlaskTestClientAdapter(app_obj) as client:",
            "            yield client",
            "        return",
            "",
            "    from fastapi.testclient import TestClient",
            "    with TestClient(app_obj, raise_server_exceptions=False) as client:",
            "        yield client",
        ])
    else:
        lines.extend([
            "    with httpx.Client(base_url=DEFAULT_BASE_URL, timeout=15.0) as client:",
            "        yield client",
        ])

    lines.extend([
        "",
        "",
        "@pytest.fixture(scope='session')",
        "def auth_headers() -> dict[str, str]:",
        '    """Provide Authorization header from API_AUTH_TOKEN when testing protected routes."""',
        '    token = os.getenv("API_AUTH_TOKEN", "").strip()',
        "    if not token:",
        "        return {}",
        '    return {"Authorization": f"Bearer {token}"}',
        "",
    ])

    return "\n".join(lines)


def render_pytest_suite(contract: EndpointContract) -> tuple[str, str]:
    """
    Generate `(filename, pytest_source_code)` for a single EndpointContract.
    Guaranteed syntactically valid and runnable against `api_client`.
    """
    slug = safe_endpoint_slug(contract.method, contract.route)
    filename = f"test_{slug}.py"
    route_tmpl = format_route_template(contract.route)
    method = contract.method.upper()
    has_body_method = method in ("POST", "PUT", "PATCH")
    has_path_params = bool(contract.path_params)

    sample_path = build_valid_path_params(contract)
    sample_query = build_valid_query(contract)
    sample_body = build_valid_body(contract)

    # Determine valid path expression
    def _build_url_expr(overrides: Optional[dict[str, str]] = None) -> str:
        if not contract.path_params:
            return repr(route_tmpl)
        fmt_parts = []
        for p in contract.path_params:
            if overrides and p.name in overrides:
                fmt_parts.append(f"{p.name}={overrides[p.name]}")
            else:
                val = sample_path.get(p.name, sample_value_for_param(p))
                fmt_parts.append(f"{p.name}={val!r}")
        return f"{route_tmpl!r}.format({', '.join(fmt_parts)})"

    url_expr = _build_url_expr()

    lines: list[str] = [
        f'"""Auto-generated edge-case pytest suite for {method} {contract.route}."""',
        "import os",
        "import pytest",
        "",
        f"METHOD = {method!r}",
        f"ROUTE_TEMPLATE = {route_tmpl!r}",
        f"SAMPLE_BODY = {sample_body!r}",
        f"SAMPLE_QUERY = {sample_query!r}",
        "",
        "",
        "def _build_url(**path_overrides) -> str:",
        f"    params = {sample_path!r}",
        "    params.update(path_overrides)",
    ]
    if contract.path_params:
        lines.append("    return ROUTE_TEMPLATE.format(**params)")
    else:
        lines.append("    return ROUTE_TEMPLATE")

    lines.extend(["", ""])

    # 1. Happy Path
    if contract.auth_required:
        allowed_codes = sorted(set(contract.success_status_codes + ([404] if has_path_params and method in ("GET", "DELETE", "PUT", "PATCH") else [])))
        lines.extend([
            f"def test_{slug}_happy_path(api_client, auth_headers):",
            '    """Verify happy-path behavior when valid auth and inputs are provided."""',
            "    if not auth_headers:",
            '        pytest.skip("Set API_AUTH_TOKEN to run authenticated happy-path test")',
            f"    url = {url_expr}",
            "    resp = api_client.request(",
            "        METHOD,",
            "        url,",
            "        params=SAMPLE_QUERY or None,",
            f"        json={'SAMPLE_BODY' if (has_body_method and (sample_body or contract.body_required)) else 'None'},",
            "        headers=auth_headers,",
            "    )",
            f"    assert resp.status_code in {tuple(allowed_codes)!r}, f'Unexpected status {{resp.status_code}}: {{resp.text}}'",
            "",
        ])
    else:
        allowed_codes = set(contract.success_status_codes)
        if has_path_params and method in ("GET", "DELETE", "PUT", "PATCH"):
            # Unseeded resource IDs naturally return 404 unless TEST_RESOURCE_ID is set
            allowed_codes.add(404)
        if method == "POST":
            allowed_codes.update({200, 201})
        lines.extend([
            f"def test_{slug}_happy_path(api_client):",
            '    """Verify happy-path request succeeds without server errors."""',
            "    override_id = os.getenv('TEST_RESOURCE_ID')",
        ])
        if contract.path_params:
            first_p = contract.path_params[0].name
            lines.append(f"    url = _build_url(**({{{first_p!r}: override_id}} if override_id else {{}}))")
        else:
            lines.append("    url = _build_url()")
        lines.extend([
            "    resp = api_client.request(",
            "        METHOD,",
            "        url,",
            "        params=SAMPLE_QUERY or None,",
            f"        json={'SAMPLE_BODY' if (has_body_method and (sample_body or contract.body_required)) else 'None'},",
            "    )",
            f"    assert resp.status_code in {tuple(sorted(allowed_codes))!r}, f'Unexpected status {{resp.status_code}}: {{resp.text}}'",
            "    if resp.status_code in (200, 201) and 'application/json' in resp.headers.get('content-type', ''):",
            "        assert resp.json() is not None",
            "",
        ])

    # 2. Auth Edge Cases (if auth detected)
    if contract.auth_required:
        lines.extend([
            f"def test_{slug}_missing_auth_rejected(api_client):",
            '    """Requests without credentials must be rejected with 401 or 403."""',
            "    resp = api_client.request(",
            "        METHOD,",
            "        _build_url(),",
            "        params=SAMPLE_QUERY or None,",
            f"        json={'SAMPLE_BODY' if (has_body_method and sample_body) else 'None'},",
            "    )",
            "    assert resp.status_code in (401, 403)",
            "",
            "",
            f"def test_{slug}_invalid_bearer_token_rejected(api_client):",
            '    """Malformed or invalid Bearer tokens must be rejected with 401 or 403."""',
            "    resp = api_client.request(",
            "        METHOD,",
            "        _build_url(),",
            "        params=SAMPLE_QUERY or None,",
            f"        json={'SAMPLE_BODY' if (has_body_method and sample_body) else 'None'},",
            '        headers={"Authorization": "Bearer invalid.jwt.token"},',
            "    )",
            "    assert resp.status_code in (401, 403)",
            "",
        ])

    # 3. Missing Required Body Fields
    required_body_fields = [f for f in contract.body_fields if f.required]
    if has_body_method and (required_body_fields or contract.body_required):
        lines.extend([
            f"def test_{slug}_empty_body_rejected(api_client, auth_headers):",
            '    """Submitting an empty JSON object for a required payload must return 400 or 422."""',
            "    resp = api_client.request(METHOD, _build_url(), json={}, headers=auth_headers or None)",
            "    expected = (400, 401, 403, 422) if not auth_headers else (400, 422)",
        ])
        if not contract.auth_required:
            lines[-1] = "    expected = (400, 422)"
        lines.extend([
            "    assert resp.status_code in expected, f'Expected validation error, got {resp.status_code}'",
            "",
        ])

        if required_body_fields:
            missing_names = [f.name for f in required_body_fields]
            lines.extend([
                f"@pytest.mark.parametrize('missing_field', {missing_names!r})",
                f"def test_{slug}_missing_required_field(api_client, auth_headers, missing_field):",
                '    """Omitting each required body field must fail validation (400/422)."""',
                "    payload = dict(SAMPLE_BODY)",
                "    payload.pop(missing_field, None)",
                "    resp = api_client.request(METHOD, _build_url(), json=payload, headers=auth_headers or None)",
                f"    expected = {'(400, 401, 403, 422) if not auth_headers else (400, 422)' if contract.auth_required else '(400, 422)'}",
                "    assert resp.status_code in expected, f'Field {missing_field} returned {resp.status_code}'",
                "",
            ])

    # 4. Missing Required Query Parameters
    required_query_params = [q for q in contract.query_params if q.required]
    if required_query_params:
        req_q_names = [q.name for q in required_query_params]
        lines.extend([
            f"@pytest.mark.parametrize('missing_param', {req_q_names!r})",
            f"def test_{slug}_missing_required_query_param(api_client, auth_headers, missing_param):",
            '    """Omitting a required query parameter must fail validation (400/422)."""',
            "    query = dict(SAMPLE_QUERY)",
            "    query.pop(missing_param, None)",
            "    resp = api_client.request(",
            "        METHOD,",
            "        _build_url(),",
            "        params=query,",
            f"        json={'SAMPLE_BODY' if (has_body_method and sample_body) else 'None'},",
            "        headers=auth_headers or None,",
            "    )",
            f"    expected = {'(400, 401, 403, 422) if not auth_headers else (400, 422)' if contract.auth_required else '(400, 422)'}",
            "    assert resp.status_code in expected",
            "",
        ])

    # 5. Invalid Data Types (Body & Query)
    strict_validation = contract.framework in ("fastapi", "openapi") or bool(contract.body_model_name)
    invalid_cases: list[tuple[str, str, object]] = []
    for f in contract.body_fields:
        if f.param_type != "any":
            invalid_cases.append(("body", f.name, invalid_type_value_for_param(f)))
    for q in contract.query_params:
        if q.param_type in ("integer", "number", "boolean", "uuid", "email", "date", "datetime"):
            invalid_cases.append(("query", q.name, invalid_type_value_for_param(q)))

    if invalid_cases:
        lines.extend([
            f"@pytest.mark.parametrize('location,field_name,bad_value', {invalid_cases!r})",
            f"def test_{slug}_invalid_field_types(api_client, auth_headers, location, field_name, bad_value):",
            '    """Invalid field data types must be handled cleanly without 5xx crashes."""',
            "    query = dict(SAMPLE_QUERY)",
            "    body = dict(SAMPLE_BODY) if SAMPLE_BODY else None",
            "    if location == 'query':",
            "        query[field_name] = bad_value",
            "    elif body is not None:",
            "        body[field_name] = bad_value",
            "    resp = api_client.request(METHOD, _build_url(), params=query or None, json=body, headers=auth_headers or None)",
        ])
        if strict_validation:
            lines.append(
                f"    expected = {'(400, 401, 403, 422) if not auth_headers else (400, 422)' if contract.auth_required else '(400, 422)'}"
            )
            lines.append("    assert resp.status_code in expected, f'Expected 400/422 for {field_name}={bad_value!r}, got {resp.status_code}'")
        else:
            lines.append("    assert resp.status_code < 500, f'Server crashed (5xx) on invalid type for {field_name}'")
        lines.append("")

    # 6. Boundary & Constraint Edge Cases
    boundary_cases: list[tuple[str, str, str, object, bool]] = []
    for f in contract.body_fields:
        for label, mut_val, strict in boundary_mutations_for_param(f):
            boundary_cases.append(("body", f.name, label, mut_val, strict and strict_validation))
    for q in contract.query_params:
        for label, mut_val, strict in boundary_mutations_for_param(q):
            boundary_cases.append(("query", q.name, label, mut_val, strict and strict_validation))

    if boundary_cases:
        formatted_cases = [
            f"({loc!r}, {fname!r}, {lbl!r}, 'x' * {len(val)}, {strict!r})"
            if isinstance(val, str) and len(val) > 80 and len(set(val)) == 1
            else repr((loc, fname, lbl, val, strict))
            for loc, fname, lbl, val, strict in boundary_cases
        ]
        lines.extend([
            f"@pytest.mark.parametrize('location,field_name,case_label,bad_value,strict_4xx', [{', '.join(formatted_cases)}])",
            f"def test_{slug}_boundary_values(api_client, auth_headers, location, field_name, case_label, bad_value, strict_4xx):",
            '    """Boundary values (empty, oversized, min/max bounds, negative) must not crash the server."""',
            "    query = dict(SAMPLE_QUERY)",
            "    body = dict(SAMPLE_BODY) if SAMPLE_BODY else None",
            "    if location == 'query':",
            "        query[field_name] = bad_value",
            "    elif body is not None:",
            "        body[field_name] = bad_value",
            "    resp = api_client.request(METHOD, _build_url(), params=query or None, json=body, headers=auth_headers or None)",
            "    assert resp.status_code < 500, f'Boundary case {case_label} triggered {resp.status_code}'",
            "    if strict_4xx:",
            f"        expected = {'(400, 401, 403, 422) if not auth_headers else (400, 422)' if contract.auth_required else '(400, 422)'}",
            "        assert resp.status_code in expected, f'Expected 400/422 for {case_label}, got {resp.status_code}'",
            "",
        ])

    # 7. Path Parameter Edge Cases
    if contract.path_params:
        path_edge_cases: list[tuple[str, str, object, tuple[int, ...]]] = []
        for p in contract.path_params:
            nonexistent = 999999999 if p.param_type == "integer" else (
                "00000000-0000-0000-0000-000000000000" if p.param_type == "uuid" else "nonexistent-id-999999"
            )
            path_edge_cases.append((p.name, "nonexistent_id", nonexistent, (400, 401, 403, 404, 422)))
            if p.param_type in ("integer", "number", "uuid"):
                path_edge_cases.append((p.name, "invalid_type", "not-valid-id", (400, 401, 403, 404, 422)))
            path_edge_cases.append((p.name, "negative_id", "-1", (200, 400, 401, 403, 404, 422)))
            path_edge_cases.append((p.name, "path_traversal_probe", "..%2F..%2Fetc%2Fpasswd", (200, 400, 401, 403, 404, 422)))

        lines.extend([
            f"@pytest.mark.parametrize('param_name,case_label,bad_value,allowed', {path_edge_cases!r})",
            f"def test_{slug}_path_param_edge_cases(api_client, auth_headers, param_name, case_label, bad_value, allowed):",
            '    """Edge-case path parameters (nonexistent, invalid type, negative, traversal) must fail safely."""',
            "    url = _build_url(**{param_name: bad_value})",
            "    resp = api_client.request(",
            "        METHOD,",
            "        url,",
            "        params=SAMPLE_QUERY or None,",
            f"        json={'SAMPLE_BODY' if (has_body_method and sample_body) else 'None'},",
            "        headers=auth_headers or None,",
            "    )",
            "    assert resp.status_code < 500, f'Path case {case_label} triggered 5xx: {resp.status_code}'",
            "    if case_label == 'invalid_type':",
            "        assert resp.status_code in allowed",
            "",
        ])

    # 8. Malformed JSON & Security Probes
    if has_body_method:
        lines.extend([
            f"def test_{slug}_malformed_json_rejected(api_client, auth_headers):",
            '    """Syntactically invalid JSON payloads must return 400 or 422, never 500."""',
            "    headers = {'Content-Type': 'application/json', **(auth_headers or {})}",
            "    resp = api_client.request(METHOD, _build_url(), content=b'{invalid-json', headers=headers)",
            f"    expected = {'(400, 401, 403, 422) if not auth_headers else (400, 422)' if contract.auth_required else '(400, 422)'}",
            "    assert resp.status_code in expected, f'Expected 400/422 for malformed JSON, got {resp.status_code}'",
            "",
            f"def test_{slug}_unexpected_extra_field_safe(api_client, auth_headers):",
            '    """Unexpected extra fields must either be ignored/validated cleanly without 5xx."""',
            "    payload = {**(SAMPLE_BODY or {}), '__unexpected_extra_field__': 'probe'}",
            "    resp = api_client.request(METHOD, _build_url(), json=payload, headers=auth_headers or None)",
            "    assert resp.status_code < 500",
            "",
        ])

    # 9. Injection Resilience Probe
    str_body_fields = [f.name for f in contract.body_fields if f.param_type in ("string", "email", "url")]
    str_query_params = [q.name for q in contract.query_params if q.param_type in ("string", "email", "url")]
    if str_body_fields or str_query_params:
        target_loc = "body" if str_body_fields else "query"
        target_name = str_body_fields[0] if str_body_fields else str_query_params[0]
        lines.extend([
            "@pytest.mark.parametrize('probe', [\"' OR '1'='1\", '<script>alert(1)</script>', 'null\\x00byte'])",
            f"def test_{slug}_injection_resilience(api_client, auth_headers, probe):",
            '    """SQLi/XSS/null-byte probes must be handled safely without 500 Internal Server Error."""',
            "    query = dict(SAMPLE_QUERY)",
            "    body = dict(SAMPLE_BODY) if SAMPLE_BODY else None",
            f"    if body is not None: body[{target_name!r}] = probe" if target_loc == "body" else f"    query[{target_name!r}] = probe",
            "    resp = api_client.request(METHOD, _build_url(), params=query or None, json=body, headers=auth_headers or None)",
            "    assert resp.status_code < 500",
            "",
        ])

    return filename, "\n".join(lines)
