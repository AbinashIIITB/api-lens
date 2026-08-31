import asyncio
import logging
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException

from models.api_models import ExtractRequest, ExtractResponse, EndpointResult
from extractor.engine import discover_all_routes, extract_endpoint_context
from llm.synthesizer import generate_markdown_context, _build_user_message

logger = logging.getLogger("context-engine")
router = APIRouter()

@router.post(
    "/extract-context",
    response_model=ExtractResponse,
    tags=["extraction"],
    summary="Extract test context from a backend codebase",
)
async def extract_context(body: ExtractRequest) -> ExtractResponse:
    t0 = time.perf_counter()
    global_errors: list[str] = []

    repo_path = Path(body.repo_absolute_path)
    if not repo_path.is_absolute():
        raise HTTPException(
            status_code=422,
            detail=f"Path must be absolute.  Got: {body.repo_absolute_path}",
        )
    if not repo_path.is_dir():
        raise HTTPException(
            status_code=404,
            detail=f"Directory not found: {body.repo_absolute_path}",
        )

    logger.info("🔍 Discovering routes in %s …", repo_path)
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
        )

    if body.max_endpoints and len(discovered) > body.max_endpoints:
        logger.info("Capping endpoints from %d → %d", len(discovered), body.max_endpoints)
        discovered = discovered[: body.max_endpoints]

    logger.info("📡 Found %d endpoint(s).  Extracting context …", len(discovered))

    contexts = []
    for ep in discovered:
        try:
            ctx = extract_endpoint_context(str(repo_path), ep)
            contexts.append(ctx)
        except Exception as exc:
            logger.exception("Context extraction failed for %s %s", ep.method, ep.route)
            global_errors.append(f"Extraction error ({ep.method} {ep.route}): {exc}")

    results = []

    if body.skip_llm:
        for ctx in contexts:
            results.append(EndpointResult(
                method=ctx.endpoint.method,
                route=ctx.endpoint.route,
                handler_name=ctx.endpoint.handler_name,
                file_path=ctx.endpoint.file_path,
                framework=ctx.endpoint.framework,
                handler_code=ctx.handler_code,
                markdown=f"=== EXACT TEXT SENT TO LLM ===\n\n{_build_user_message(ctx)}",
            ))
    else:
        # Run all LLM calls concurrently for speed
        logger.info("🧠 Sending %d endpoint(s) to LLM …", len(contexts))

        async def _process(ctx) -> EndpointResult:
            try:
                md = await generate_markdown_context(ctx)
                
                # --- Automatically save to disk ---
                out_dir = Path(__file__).parent.parent / "output"
                out_dir.mkdir(exist_ok=True)
                safe_route = ctx.endpoint.route.replace("/", "_").replace("{", "").replace("}", "").strip("_")
                if not safe_route:
                    safe_route = "root"
                fname = f"{ctx.endpoint.method}_{safe_route}.md"
                out_file = out_dir / fname
                out_file.write_text(md, encoding="utf-8")
                
                return EndpointResult(
                    method=ctx.endpoint.method,
                    route=ctx.endpoint.route,
                    handler_name=ctx.endpoint.handler_name,
                    file_path=ctx.endpoint.file_path,
                    framework=ctx.endpoint.framework,
                    handler_code=ctx.handler_code,
                    markdown=md,
                )
            except Exception as exc:
                logger.exception("LLM failed for %s %s", ctx.endpoint.method, ctx.endpoint.route)
                return EndpointResult(
                    method=ctx.endpoint.method,
                    route=ctx.endpoint.route,
                    handler_name=ctx.endpoint.handler_name,
                    file_path=ctx.endpoint.file_path,
                    framework=ctx.endpoint.framework,
                    handler_code=ctx.handler_code,
                    error=str(exc),
                )

        results = await asyncio.gather(*[_process(ctx) for ctx in contexts])

    elapsed = round(time.perf_counter() - t0, 2)
    logger.info("✅ Done in %.2fs — %d endpoint(s) processed", elapsed, len(results))

    return ExtractResponse(
        total=len(results),
        duration_seconds=elapsed,
        endpoints=list(results),
        errors=global_errors,
    )
