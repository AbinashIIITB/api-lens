"""
API Lens Model Context Protocol (MCP) Server.

Exposes tree-sitter AST + OpenAPI endpoint discovery, handler/model context
extraction, Markdown doc generation, and runnable pytest / Jest edge-case
test suite generation to AI coding agents over stdio or HTTP transports.
"""
import argparse
from collections import Counter
from dataclasses import asdict
import logging
from pathlib import Path
import sys
from typing import Any, Literal, Optional

# Ensure `context-engine/` is importable regardless of the caller's cwd
_ENGINE_ROOT = Path(__file__).resolve().parent
if str(_ENGINE_ROOT) not in sys.path:
    sys.path.insert(0, str(_ENGINE_ROOT))

# IMPORTANT: Never log to stdout over MCP stdio transport — stdout carries JSON-RPC frames.
logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("api-lens.mcp")

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from extractor.engine import discover_all_routes, extract_endpoint_context
from generator.orchestrator import generate_test_suites
from generator.schema_analyzer import analyze_endpoint_contract
from llm.synthesizer import _build_user_message, generate_markdown_context, has_llm_credentials

mcp = FastMCP(
    name="api-lens",
    instructions=(
        "API Lens inspects code repositories using tree-sitter AST parsing and OpenAPI specs "
        "to discover HTTP endpoints, extract handler/service/model context, and generate "
        "runnable pytest or Jest edge-case test suites."
    ),
)


def _resolve_repo(repo_path: str) -> Path:
    path = Path(repo_path).expanduser().resolve()
    if not path.is_dir():
        raise ValueError(f"Repository directory does not exist: {repo_path}")
    return path


def _filter_endpoints(
    endpoints,
    method: Optional[str] = None,
    route_query: Optional[str] = None,
    framework: Optional[str] = None,
):
    filtered = endpoints
    if method:
        m_up = method.strip().upper()
        filtered = [ep for ep in filtered if ep.method.upper() == m_up]
    if route_query:
        rq = route_query.strip().lower()
        filtered = [ep for ep in filtered if rq in ep.route.lower()]
    if framework:
        fw = framework.strip().lower()
        filtered = [ep for ep in filtered if ep.framework.lower() == fw]
    return filtered


@mcp.tool(
    name="discover_routes",
    description=(
        "Scan a code repository using tree-sitter AST (FastAPI, Flask, Express.js JS/TS) "
        "and OpenAPI/Swagger specs to list every HTTP route, method, handler name, file path, "
        "line range, and path parameters."
    ),
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True),
)
def discover_routes(
    repo_path: str,
    method: Optional[str] = None,
    route_contains: Optional[str] = None,
    framework: Optional[str] = None,
) -> dict[str, Any]:
    """Discover all HTTP endpoints in `repo_path` with optional method/route/framework filters."""
    repo = _resolve_repo(repo_path)
    endpoints = discover_all_routes(str(repo))
    filtered = _filter_endpoints(endpoints, method=method, route_query=route_contains, framework=framework)

    return {
        "repo_path": str(repo),
        "total": len(filtered),
        "by_method": dict(Counter(ep.method for ep in filtered)),
        "by_framework": dict(Counter(ep.framework for ep in filtered)),
        "endpoints": [
            {
                "method": ep.method,
                "route": ep.route,
                "handler_name": ep.handler_name,
                "file_path": ep.file_path,
                "start_line": ep.start_line,
                "end_line": ep.end_line,
                "framework": ep.framework,
                "path_params": ep.path_params,
                "summary": ep.summary,
            }
            for ep in filtered
        ],
    }


@mcp.tool(
    name="get_endpoint_context",
    description=(
        "Extract deep AST context for matching HTTP route(s): handler source code, "
        "imported services (up to 2 levels deep), Pydantic/TypeScript/Zod/OpenAPI models, "
        "and structured contract metadata (parameters, constraints, auth, status codes)."
    ),
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True),
)
def get_endpoint_context(
    repo_path: str,
    route: str,
    method: Optional[str] = None,
    include_prompt_preview: bool = False,
) -> dict[str, Any]:
    """Extract handler, service, model chunks, and inferred contract for matching route(s)."""
    repo = _resolve_repo(repo_path)
    endpoints = discover_all_routes(str(repo))

    # Prefer exact route match first, fall back to substring match
    exact = [
        ep for ep in endpoints
        if ep.route == route and (method is None or ep.method.upper() == method.strip().upper())
    ]
    matches = exact or _filter_endpoints(endpoints, method=method, route_query=route)

    results: list[dict[str, Any]] = []
    for ep in matches:
        ctx = extract_endpoint_context(str(repo), ep)
        contract = analyze_endpoint_contract(ctx)
        item: dict[str, Any] = {
            "method": ep.method,
            "route": ep.route,
            "handler_name": ep.handler_name,
            "file_path": ep.file_path,
            "framework": ep.framework,
            "handler_code": ctx.handler_code,
            "service_chunks": ctx.service_chunks,
            "model_chunks": ctx.model_chunks,
            "import_map": ctx.import_map,
            "contract": asdict(contract),
        }
        if include_prompt_preview:
            item["prompt_preview"] = _build_user_message(ctx)
        results.append(item)

    return {
        "repo_path": str(repo),
        "matched": len(results),
        "endpoints": results,
    }


@mcp.tool(
    name="generate_edge_case_tests",
    description=(
        "Generate runnable pytest or Jest edge-case test suites (happy path, missing required fields, "
        "invalid types, boundary values, path parameter edge cases, malformed JSON, auth rejections, "
        "and injection resilience) for endpoints discovered in a repository."
    ),
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True),
)
async def generate_edge_case_tests(
    repo_path: str,
    test_framework: Literal["auto", "pytest", "jest"] = "auto",
    route: Optional[str] = None,
    method: Optional[str] = None,
    max_endpoints: Optional[int] = None,
    use_llm: bool = False,
    save_to_disk: bool = False,
    output_dir: Optional[str] = None,
    base_url: Optional[str] = None,
) -> dict[str, Any]:
    """Generate runnable pytest or Jest edge-case test suites for discovered endpoints."""
    repo = _resolve_repo(repo_path)
    endpoints = discover_all_routes(str(repo))
    filtered = _filter_endpoints(endpoints, method=method, route_query=route)

    if max_endpoints is not None and max_endpoints > 0:
        filtered = filtered[:max_endpoints]

    if not filtered:
        return {
            "repo_path": str(repo),
            "test_framework": test_framework,
            "total_endpoints": 0,
            "total_tests": 0,
            "saved_files": [],
            "warnings": ["No matching HTTP endpoints found."],
            "support_files": {},
            "tests": [],
        }

    contexts = [extract_endpoint_context(str(repo), ep) for ep in filtered]
    bundle = await generate_test_suites(
        repo_path=str(repo),
        contexts=contexts,
        test_framework=test_framework,
        use_llm=use_llm,
        save_to_disk=save_to_disk,
        output_dir=output_dir,
        base_url=base_url,
    )
    payload = bundle.to_dict()
    payload["repo_path"] = str(repo)
    return payload


@mcp.tool(
    name="generate_endpoint_docs",
    description=(
        "Generate structured Markdown API QA documentation for discovered endpoints. "
        "Uses OpenAI GPT-4o when skip_llm=False and OPENAI_API_KEY is set, or returns "
        "the raw AST context summary when skip_llm=True."
    ),
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True),
)
async def generate_endpoint_docs(
    repo_path: str,
    route: Optional[str] = None,
    method: Optional[str] = None,
    max_endpoints: Optional[int] = None,
    skip_llm: bool = True,
    save_to_disk: bool = False,
    output_dir: Optional[str] = None,
) -> dict[str, Any]:
    """Generate Markdown endpoint documentation or AST context previews."""
    repo = _resolve_repo(repo_path)
    endpoints = discover_all_routes(str(repo))
    filtered = _filter_endpoints(endpoints, method=method, route_query=route)

    if max_endpoints is not None and max_endpoints > 0:
        filtered = filtered[:max_endpoints]

    contexts = [extract_endpoint_context(str(repo), ep) for ep in filtered]
    docs: list[dict[str, Any]] = []
    warnings: list[str] = []

    use_openai = (not skip_llm) and has_llm_credentials()
    if (not skip_llm) and not has_llm_credentials():
        warnings.append("OPENAI_API_KEY is not configured; returning raw AST context preview.")

    target_dir = (
        Path(output_dir).expanduser().resolve()
        if output_dir
        else _ENGINE_ROOT / "output"
    )
    if save_to_disk and contexts:
        target_dir.mkdir(parents=True, exist_ok=True)

    for ctx in contexts:
        ep = ctx.endpoint
        if use_openai:
            md = await generate_markdown_context(ctx)
        else:
            md = _build_user_message(ctx)

        saved_path: Optional[str] = None
        if save_to_disk:
            safe_route = ep.route.replace("/", "_").replace("{", "").replace("}", "").replace(":", "").strip("_") or "root"
            dest = target_dir / f"{ep.method}_{safe_route}.md"
            dest.write_text(md, encoding="utf-8")
            saved_path = str(dest)

        docs.append({
            "method": ep.method,
            "route": ep.route,
            "handler_name": ep.handler_name,
            "file_path": ep.file_path,
            "framework": ep.framework,
            "markdown": md,
            "saved_path": saved_path,
        })

    return {
        "repo_path": str(repo),
        "total": len(docs),
        "warnings": warnings,
        "endpoints": docs,
    }


@mcp.prompt(
    name="api-edge-case-audit",
    description="Guide an AI coding agent through discovering endpoints and generating runnable edge-case test suites.",
)
def api_edge_case_audit_prompt(repo_path: str, test_framework: str = "auto") -> str:
    return (
        f"Audit the HTTP API surface of `{repo_path}` using API Lens:\n"
        f"1. Call `discover_routes(repo_path={repo_path!r})` to inventory every route.\n"
        f"2. Call `get_endpoint_context` on high-risk mutating or authenticated endpoints.\n"
        f"3. Call `generate_edge_case_tests(repo_path={repo_path!r}, test_framework={test_framework!r}, save_to_disk=True)` "
        "to generate runnable edge-case suites, then run the generated suite and summarize any failures or missing validations."
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the API Lens MCP server.")
    parser.add_argument(
        "--transport",
        choices=["stdio", "sse", "streamable-http"],
        default="stdio",
        help="MCP transport protocol (default: stdio).",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Host for HTTP transports.")
    parser.add_argument("--port", type=int, default=8421, help="Port for HTTP transports.")
    args = parser.parse_args()

    if args.transport != "stdio":
        mcp.settings.host = args.host
        mcp.settings.port = args.port

    logger.info("Starting API Lens MCP server (transport=%s)", args.transport)
    mcp.run(transport=args.transport)


if __name__ == "__main__":
    main()
