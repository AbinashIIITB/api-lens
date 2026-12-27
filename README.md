# API Lens (Context Engine)

Tree-sitter AST endpoint discovery, deep context extraction, **Model Context Protocol (MCP) server**, and **automated runnable pytest / Jest edge-case test generator** for backend repositories.

---

## What It Does

Point **API Lens** at any repository and it can:

1. **Discover HTTP Endpoints** across Python (FastAPI, Flask), JavaScript/TypeScript (Express.js, including router mounts and chained `.route()`), and OpenAPI / Swagger specs (`openapi.yaml`, `swagger.json`).
2. **Expose Route Discovery & Context over MCP** so AI coding agents (Claude Desktop, Cursor, Antigravity, VS Code) can query repo routes, inspect handler/service/model contracts, and generate tests directly over `stdio` or HTTP.
3. **Generate Runnable `pytest` & `Jest` Edge-Case Test Suites** deterministically from AST + OpenAPI contracts (no OpenAI key required) or optionally enhanced via GPT-4o (`use_llm=true`).
4. **Generate Structured Markdown QA Docs** per endpoint via GPT-4o (`POST /extract-context` in `docs` mode).

---

## How It Works

```
Repo path passed via MCP / CLI / HTTP API
        ↓
Collect source files (.py, .js, .mjs, .cjs, .ts, .tsx) + OpenAPI specs
        ↓
Build AST using tree-sitter (FastAPI, Flask, Express.js) & resolve router mounts
        ↓
Extract handler body + filtered recursive imports (two-pass, depth ≤ 2) + models
        ↓
Analyze contract (path/query/header/body params, constraints, auth, status codes)
        ↓
  ├── MCP Tools     → Query routes & context directly from AI coding agents
  ├── Test Mode     → Emit runnable pytest (TestClient/httpx) or Jest (supertest/fetch) edge-case suites
  └── Docs Mode     → Send context to GPT-4o → save structured Markdown QA docs
```

---

## Supported Frameworks & Test Runners

| Layer | Supported |
|---|---|
| Route Discovery | Python (`FastAPI`, `Flask`), JS/TS (`Express.js`), `OpenAPI` / `Swagger` |
| Generated Test Suites | `pytest` (`TestClient` / `httpx` + `conftest.py`), `Jest` (`supertest` / `fetch` + `apiClient.helper.js`) |
| MCP Transports | `stdio` (default), `streamable-http`, `sse` |

---

## Project Structure

```
context-engine/
├── main.py                        # FastAPI entrypoint (port 8420)
├── mcp_server.py                  # MCP Server exposing discovery, context, docs, and test generation
├── cli.py                         # CLI for route discovery, test generation, and MCP launch
├── api/
│   └── routes.py                  # /discover-routes, /generate-tests, /extract-context
├── extractor/
│   ├── engine.py                  # Route discovery, router mount prefixing, deep context extraction
│   ├── core.py                    # Tree-sitter file parsing, AST walk, function/class/interface extraction
│   └── parsers/
│       ├── python_parser.py       # FastAPI & Flask route discovery + relative/multiline import resolution
│       ├── js_parser.py           # Express route/mount discovery + ESM/CJS import resolution
│       └── openapi_parser.py      # OpenAPI/Swagger parsing + recursive $ref schema resolution
├── generator/
│   ├── schema_analyzer.py         # Deterministic AST/OpenAPI contract & constraint analyzer
│   ├── common.py                  # Sample payload builders, boundary mutations, app entrypoint detection
│   ├── pytest_generator.py        # Runnable pytest + conftest.py generator
│   ├── jest_generator.py          # Runnable Jest + apiClient.helper.js generator
│   └── orchestrator.py            # Coordinates AST + optional LLM generation & syntax validation
├── llm/
│   ├── synthesizer.py             # GPT-4o Markdown doc & optional test synthesis
│   └── prompts.py                 # System prompts for docs, pytest, and Jest
├── models/
│   ├── ast_models.py              # DiscoveredEndpoint, EndpointContext, ParameterInfo, EndpointContract
│   └── api_models.py              # Request/Response schemas
├── tests/                         # Unit & end-to-end test suite (pytest, Jest, API, MCP stdio)
├── requirements.txt
└── .env                           # Optional OPENAI_API_KEY / OPENAI_MODEL
```

---

## Setup

**Requires Python 3.11+** (and Node.js 18+ if running generated Jest suites).

```bash
cd context-engine

python3 -m venv .venv
source .venv/bin/activate

pip install -r requirements.txt
```

Optional `.env` file (only needed for GPT-4o doc generation or `use_llm=true` test synthesis; AST route discovery, MCP tools, and deterministic edge-case test generation work offline without an API key):
```env
OPENAI_API_KEY=sk-...
OPENAI_MODEL=gpt-4o
```

---

## MCP Server (Model Context Protocol)

Run the MCP server over `stdio` (for Claude Desktop, Cursor, Antigravity, VS Code):

```bash
/abs/path/to/api-lens/context-engine/.venv/bin/python /abs/path/to/api-lens/context-engine/mcp_server.py
```

Or over HTTP (`streamable-http` / `sse`):
```bash
.venv/bin/python mcp_server.py --transport streamable-http --host 127.0.0.1 --port 8421
```

### Example MCP Client Configuration (`mcp_config.json`)

```json
{
  "mcpServers": {
    "api-lens": {
      "command": "/abs/path/to/api-lens/context-engine/.venv/bin/python",
      "args": [
        "/abs/path/to/api-lens/context-engine/mcp_server.py"
      ]
    }
  }
}
```

### Exposed MCP Tools & Prompts

| Tool | Description |
|---|---|
| `discover_routes` | Scan a repo with tree-sitter AST + OpenAPI and filter routes by `method`, `route_contains`, or `framework` |
| `get_endpoint_context` | Extract handler source, imported services, models/schemas, and inferred `EndpointContract` for a route |
| `generate_edge_case_tests` | Generate runnable `pytest` or `Jest` edge-case suites (`auto` selects Jest for Express and pytest for Python/OpenAPI) |
| `generate_endpoint_docs` | Generate Markdown QA docs (GPT-4o when `skip_llm=false`, raw AST context when `skip_llm=true`) |

Prompt: `api-edge-case-audit` guides an AI agent through route discovery, contract inspection, and edge-case test execution.

---

## Automated Edge-Case Test Generator

Every generated `pytest` or `Jest` test file covers:
- **Happy Path**: Valid parameters/body built from Pydantic, TypeScript, Zod, or OpenAPI schemas
- **Missing Required Fields**: Empty payload `{}` and parameterized per-field omissions (`400`/`422`)
- **Invalid Data Types**: Type-mismatched values for body and query fields
- **Boundary & Constraint Values**: `min_length`, `max_length`, `gt`/`ge`/`lt`/`le`, `enum`, empty/whitespace/oversized strings, `0`, `-1`, large ints
- **Path Parameter Edge Cases**: Nonexistent IDs, invalid path types, negative IDs, path traversal probes
- **Malformed Payloads & Extra Fields**: Invalid JSON syntax (`400`/`422`) and unknown property probes
- **Security & Auth Checks**: Missing/invalid Bearer tokens (`401`/`403` when auth detected) and SQLi/XSS/null-byte resilience (`< 500`)

Generated support files (`conftest.py` for pytest; `apiClient.helper.js` + `jest.config.cjs` for Jest) automatically run **in-process** against FastAPI `TestClient`, Flask `test_client()`, or Express `supertest(app)` when detected — or against a live server when `API_BASE_URL` is set.

---

## CLI Usage

```bash
cd context-engine

# 1. Discover routes
.venv/bin/python cli.py discover ../swagger-petstore

# 2. Generate runnable pytest edge-case suites
.venv/bin/python cli.py generate-tests /path/to/fastapi-repo --framework pytest --out ./generated_pytest
pytest -v ./generated_pytest

# 3. Generate runnable Jest edge-case suites
.venv/bin/python cli.py generate-tests /path/to/express-repo --framework jest --out ./generated_jest
npx jest --config ./generated_jest/jest.config.cjs --roots ./generated_jest

# 4. Launch MCP server
.venv/bin/python cli.py mcp
```

---

## HTTP API Usage

Start the FastAPI service:
```bash
cd context-engine
.venv/bin/uvicorn main:app --host 0.0.0.0 --port 8420 --reload
```

### `POST /discover-routes`
```bash
curl -X POST http://localhost:8420/discover-routes \
  -H "Content-Type: application/json" \
  -d '{"repo_absolute_path": "/abs/path/to/repo"}'
```

### `POST /generate-tests`
```bash
curl -X POST http://localhost:8420/generate-tests \
  -H "Content-Type: application/json" \
  -d '{
    "repo_absolute_path": "/abs/path/to/repo",
    "test_framework": "auto",
    "save_to_disk": true
  }'
```

### `POST /extract-context` (supports `mode`: `"docs" | "pytest" | "jest" | "tests" | "all"`)
```bash
curl -X POST http://localhost:8420/extract-context \
  -H "Content-Type: application/json" \
  -d '{
    "repo_absolute_path": "/abs/path/to/repo",
    "mode": "pytest",
    "skip_llm": true
  }'
```

---

## Running Tests

```bash
cd context-engine
.venv/bin/pytest -v tests/
```
