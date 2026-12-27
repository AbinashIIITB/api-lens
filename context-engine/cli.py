"""
Command-line interface for API Lens (route discovery, edge-case test generation, and MCP server).
"""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys

_ENGINE_ROOT = Path(__file__).resolve().parent
if str(_ENGINE_ROOT) not in sys.path:
    sys.path.insert(0, str(_ENGINE_ROOT))

from extractor.engine import discover_all_routes, extract_endpoint_context
from generator.orchestrator import generate_test_suites


def main() -> None:
    parser = argparse.ArgumentParser(prog="api-lens", description="API Lens CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_disc = sub.add_parser("discover", help="Discover HTTP routes in a repository")
    p_disc.add_argument("repo_path", help="Path to target repository")
    p_disc.add_argument("--method", default=None, help="Filter by HTTP method")
    p_disc.add_argument("--route", default=None, help="Filter by route substring")
    p_disc.add_argument("--json", action="store_true", help="Output raw JSON")

    p_gen = sub.add_parser("generate-tests", help="Generate runnable pytest or Jest edge-case suites")
    p_gen.add_argument("repo_path", help="Path to target repository")
    p_gen.add_argument("--framework", choices=["auto", "pytest", "jest"], default="auto")
    p_gen.add_argument("--out", default=None, help="Output directory for generated test files")
    p_gen.add_argument("--route", default=None, help="Optional route substring filter")
    p_gen.add_argument("--method", default=None, help="Optional HTTP method filter")
    p_gen.add_argument("--base-url", default=None, help="Fallback base URL")
    p_gen.add_argument("--use-llm", action="store_true", help="Use OpenAI LLM when OPENAI_API_KEY is set")

    p_mcp = sub.add_parser("mcp", help="Launch the API Lens MCP server")
    p_mcp.add_argument("--transport", choices=["stdio", "sse", "streamable-http"], default="stdio")
    p_mcp.add_argument("--host", default="127.0.0.1")
    p_mcp.add_argument("--port", type=int, default=8421)

    args = parser.parse_args()

    if args.command == "discover":
        repo = str(Path(args.repo_path).expanduser().resolve())
        eps = discover_all_routes(repo)
        if args.method:
            eps = [e for e in eps if e.method.upper() == args.method.upper()]
        if args.route:
            eps = [e for e in eps if args.route.lower() in e.route.lower()]
        if args.json:
            print(json.dumps([e.__dict__ for e in eps], indent=2))
        else:
            print(f"Discovered {len(eps)} endpoint(s) in {repo}:")
            for e in eps:
                print(f"  [{e.framework:7s}] {e.method:6s} {e.route:35s} -> {e.handler_name or '-'} ({Path(e.file_path).name}:{e.start_line})")
        return

    if args.command == "generate-tests":
        repo = str(Path(args.repo_path).expanduser().resolve())
        eps = discover_all_routes(repo)
        if args.method:
            eps = [e for e in eps if e.method.upper() == args.method.upper()]
        if args.route:
            eps = [e for e in eps if args.route.lower() in e.route.lower()]
        contexts = [extract_endpoint_context(repo, ep) for ep in eps]
        bundle = asyncio.run(
            generate_test_suites(
                repo_path=repo,
                contexts=contexts,
                test_framework=args.framework,
                use_llm=args.use_llm,
                save_to_disk=True,
                output_dir=args.out,
                base_url=args.base_url,
            )
        )
        print(f"Generated {sum(t.test_count for t in bundle.endpoint_tests)} test(s) across {len(bundle.endpoint_tests)} endpoint(s) ({bundle.test_framework}):")
        for f in bundle.saved_files:
            print(f"  + {f}")
        for w in bundle.warnings:
            print(f"  ! {w}", file=sys.stderr)
        return

    if args.command == "mcp":
        from mcp_server import mcp
        if args.transport != "stdio":
            mcp.settings.host = args.host
            mcp.settings.port = args.port
        mcp.run(transport=args.transport)


if __name__ == "__main__":
    main()
