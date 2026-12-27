import asyncio
from collections import Counter
from dataclasses import asdict
import logging
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException

from models.api_models import (
    DiscoverRequest,
    DiscoverResponse,
    DiscoveredEndpointModel,
    EndpointResult,
    ExtractRequest,
    ExtractResponse,
    GenerateTestsRequest,
    GenerateTestsResponse,
    GeneratedTestItem,
)
from extractor.engine import discover_all_routes, extract_endpoint_context
from generator.orchestrator import generate_test_suites
from llm.synthesizer import generate_markdown_context, _build_user_message

logger = logging.getLogger("context-engine")
router = APIRouter()


def _validate_repo_path(raw_path: str) -> Path:
    repo_path = Path(raw_path)
    if not repo_path.is_absolute():
        raise HTTPException(
            status_code=422,
            detail=f"Path must be absolute. Got: {raw_path}",
        )
    if not repo_path.is_dir():
        raise HTTPException(
            status_code=404,
            detail=f"Directory not found: {raw_path}",
        )
    return repo_path


def _filter_endpoints(discovered, method: str | None = None, route_query: str | None = None, framework: str | None = None):
    filtered = discovered
    if method:
        m_up = method.upper().strip()
        filtered = [ep for ep in filtered if ep.method.upper() == m_up]
    if route_query:
        rq = route_query.strip().lower()
        filtered = [ep for ep in filtered if rq in ep.route.lower()]
    if framework:
        fw = framework.strip().lower()
        filtered = [ep for ep in filtered if ep.framework.lower() == fw]
    return filtered


def _safe_md_filename(method: str, route: str) -> str:
    safe_route = route.replace("/", "_").replace("{", "").replace("}", "").replace(":", "").strip("_")
    if not safe_route:
        safe_route = "root"
    return f"{method}_{safe_route}.md"


@router.post(
    "/discover-routes",
    response_model=DiscoverResponse,
    tags=["discovery"],
    summary="Discover HTTP routes via tree-sitter AST & OpenAPI parsing",
)
async def discover_routes_endpoint(body: DiscoverRequest) -> DiscoverResponse:
    t0 = time.perf_counter()
    repo_path = _validate_repo_path(body.repo_absolute_path)

    try:
        discovered = discover_all_routes(str(repo_path))
    except Exception as exc:
        logger.exception("Route discovery failed")
        raise HTTPException(status_code=500, detail=str(exc))

    filtered = _filter_endpoints(discovered, body.method, body.route_contains, body.framework)
    by_method = dict(Counter(ep.method for ep in filtered))
    by_framework = dict(Counter(ep.framework for ep in filtered))

    return DiscoverResponse(
        total=len(filtered),
        duration_seconds=round(time.perf_counter() - t0, 2),
        by_method=by_method,
        by_framework=by_framework,
        endpoints=[
            DiscoveredEndpointModel(
                method=ep.method,
                route=ep.route,
                handler_name=ep.handler_name,
                file_path=ep.file_path,
                start_line=ep.start_line,
                end_line=ep.end_line,
                framework=ep.framework,
                path_params=ep.path_params,
                summary=ep.summary,
            )
            for ep in filtered
        ],
    )


@router.post(
    "/generate-tests",
    response_model=GenerateTestsResponse,
    tags=["testing"],
    summary="Generate runnable pytest or Jest edge-case test suites",
)
async def generate_tests_endpoint(body: GenerateTestsRequest) -> GenerateTestsResponse:
    t0 = time.perf_counter()
    repo_path = _validate_repo_path(body.repo_absolute_path)

    try:
        discovered = discover_all_routes(str(repo_path))
    except Exception as exc:
        logger.exception("Route discovery failed")
        raise HTTPException(status_code=500, detail=str(exc))

    filtered = _filter_endpoints(discovered, body.method, body.route)
    if body.max_endpoints and len(filtered) > body.max_endpoints:
        filtered = filtered[: body.max_endpoints]

    if not filtered:
        return GenerateTestsResponse(
            test_framework=body.test_framework if body.test_framework != "auto" else "pytest",
            total_endpoints=0,
            total_tests=0,
            duration_seconds=round(time.perf_counter() - t0, 2),
            support_files={},
            saved_files=[],
            warnings=["No matching HTTP endpoints found."],
            tests=[],
        )

    contexts = [extract_endpoint_context(str(repo_path), ep) for ep in filtered]
    bundle = await generate_test_suites(
        repo_path=str(repo_path),
        contexts=contexts,
        test_framework=body.test_framework,
        use_llm=body.use_llm,
        save_to_disk=body.save_to_disk,
        output_dir=body.output_dir,
        base_url=body.base_url,
    )

    return GenerateTestsResponse(
        test_framework=bundle.test_framework,
        total_endpoints=len(bundle.endpoint_tests),
        total_tests=sum(t.test_count for t in bundle.endpoint_tests),
        duration_seconds=round(time.perf_counter() - t0, 2),
        support_files=bundle.support_files,
        saved_files=bundle.saved_files,
        warnings=bundle.warnings,
        tests=[
            GeneratedTestItem(
                method=t.method,
                route=t.route,
                framework=t.framework,
                test_framework=t.test_framework,
                filename=t.filename,
                test_count=t.test_count,
                used_llm=t.used_llm,
                warning=t.warning,
                saved_path=t.saved_path,
                contract=asdict(t.contract),
                code=t.code,
            )
            for t in bundle.endpoint_tests
        ],
    )


@router.post(
    "/extract-context",
    response_model=ExtractResponse,
    tags=["extraction"],
    summary="Extract test context, Markdown docs, or runnable pytest/Jest edge-case suites",
)
async def extract_context(body: ExtractRequest) -> ExtractResponse:
    t0 = time.perf_counter()
    global_errors: list[str] = []

    repo_path = _validate_repo_path(body.repo_absolute_path)

    logger.info("Discovering routes in %s (mode=%s) ...", repo_path, body.mode)
    try:
        discovered = discover_all_routes(str(repo_path))
    except Exception as exc:
        logger.exception("Route discovery failed")
        raise HTTPException(status_code=500, detail=str(exc))

    if not discovered:
        return ExtractResponse(
            total=0,
            duration_seconds=round(time.perf_counter() - t0, 2),
            endpoints=[],
            errors=["No HTTP endpoints found in the repository."],
            mode=body.mode,
        )

    if body.max_endpoints and len(discovered) > body.max_endpoints:
        logger.info("Capping endpoints from %d -> %d", len(discovered), body.max_endpoints)
        discovered = discovered[: body.max_endpoints]

    logger.info("Found %d endpoint(s). Extracting context ...", len(discovered))

    contexts = []
    for ep in discovered:
        try:
            ctx = extract_endpoint_context(str(repo_path), ep)
            contexts.append(ctx)
        except Exception as exc:
            logger.exception("Context extraction failed for %s %s", ep.method, ep.route)
            global_errors.append(f"Extraction error ({ep.method} {ep.route}): {exc}")

    want_docs = body.mode in ("docs", "all")
    want_tests = body.mode in ("pytest", "jest", "tests", "all")

    docs_by_idx: dict[int, tuple[str, str | None]] = {}
    if want_docs:
        if body.skip_llm:
            for idx, ctx in enumerate(contexts):
                docs_by_idx[idx] = (
                    f"=== EXACT TEXT SENT TO LLM ===\n\n{_build_user_message(ctx)}",
                    None,
                )
        else:
            logger.info("Sending %d endpoint(s) to LLM for Markdown docs ...", len(contexts))

            async def _doc_task(idx: int, ctx) -> tuple[int, str, str | None]:
                try:
                    md = await generate_markdown_context(ctx)
                    if body.save_to_disk:
                        out_dir = Path(__file__).parent.parent / "output"
                        out_dir.mkdir(exist_ok=True)
                        fname = _safe_md_filename(ctx.endpoint.method, ctx.endpoint.route)
                        (out_dir / fname).write_text(md, encoding="utf-8")
                    return idx, md, None
                except Exception as exc:
                    logger.exception("LLM failed for %s %s", ctx.endpoint.method, ctx.endpoint.route)
                    return idx, "", str(exc)

            doc_results = await asyncio.gather(*[_doc_task(i, c) for i, c in enumerate(contexts)])
            for idx, md, err in doc_results:
                docs_by_idx[idx] = (md, err)

    bundle = None
    if want_tests and contexts:
        requested_fw = body.mode if body.mode in ("pytest", "jest") else body.test_framework
        bundle = await generate_test_suites(
            repo_path=str(repo_path),
            contexts=contexts,
            test_framework=requested_fw,
            use_llm=not body.skip_llm,
            save_to_disk=body.save_to_disk,
            output_dir=body.output_dir,
            base_url=body.base_url,
        )
        global_errors.extend(bundle.warnings)

    results: list[EndpointResult] = []
    for idx, ctx in enumerate(contexts):
        md, err = docs_by_idx.get(idx, ("", None))
        test_item = bundle.endpoint_tests[idx] if bundle and idx < len(bundle.endpoint_tests) else None
        results.append(
            EndpointResult(
                method=ctx.endpoint.method,
                route=ctx.endpoint.route,
                handler_name=ctx.endpoint.handler_name,
                file_path=ctx.endpoint.file_path,
                framework=ctx.endpoint.framework,
                handler_code=ctx.handler_code,
                markdown=md,
                error=err,
                test_framework=test_item.test_framework if test_item else None,
                test_filename=test_item.filename if test_item else None,
                test_code=test_item.code if test_item else "",
                saved_test_path=test_item.saved_path if test_item else None,
                contract=asdict(test_item.contract) if test_item else None,
            )
        )

    elapsed = round(time.perf_counter() - t0, 2)
    logger.info("Done in %.2fs — %d endpoint(s) processed", elapsed, len(results))

    return ExtractResponse(
        total=len(results),
        duration_seconds=elapsed,
        endpoints=results,
        errors=global_errors,
        mode=body.mode,
        support_files=bundle.support_files if bundle else {},
        saved_files=bundle.saved_files if bundle else [],
    )
