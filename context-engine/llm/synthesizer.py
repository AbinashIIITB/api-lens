import os
import logging
from openai import AsyncOpenAI
from dotenv import load_dotenv

from models.ast_models import EndpointContext
from llm.prompts import SYSTEM_PROMPT

load_dotenv()
logger = logging.getLogger(__name__)

OPENAI_API_KEY: str = os.getenv("OPENAI_API_KEY", "")
OPENAI_MODEL: str = os.getenv("OPENAI_MODEL", "gpt-4o")

_client: AsyncOpenAI | None = None

def _get_client() -> AsyncOpenAI:
    global _client
    if _client is None:
        _client = AsyncOpenAI(
            api_key=OPENAI_API_KEY,
            timeout=120.0,
            max_retries=3,
        )
    return _client

def _build_user_message(ctx: EndpointContext) -> str:
    ep = ctx.endpoint
    parts: list[str] = []

    parts.append(f"# Endpoint: {ep.method} {ep.route}")
    parts.append(f"**Framework**: {ep.framework}")
    parts.append(f"**File**: `{ep.file_path}`")
    parts.append(f"**Handler**: `{ep.handler_name or 'unknown'}` (lines {ep.start_line}–{ep.end_line})")
    parts.append("")

    parts.append("## Handler Code")
    parts.append("```")
    parts.append(ctx.handler_code or "(handler code not extracted)")
    parts.append("```")
    parts.append("")

    if ctx.service_chunks:
        parts.append("## Service / Business Logic")
        for chunk in ctx.service_chunks:
            parts.append("```")
            parts.append(chunk)
            parts.append("```")
            parts.append("")

    if ctx.model_chunks:
        parts.append("## Models / Schemas")
        for chunk in ctx.model_chunks:
            parts.append("```")
            parts.append(chunk)
            parts.append("```")
            parts.append("")

    if ctx.import_map:
        parts.append("## Import Map")
        for symbol, path in ctx.import_map.items():
            parts.append(f"- `{symbol}` → `{path}`")
        parts.append("")

    return "\n".join(parts)


async def generate_markdown_context(ctx: EndpointContext) -> str:
    user_message = _build_user_message(ctx)
    logger.info(
        "Calling %s for %s %s (%d chars)",
        OPENAI_MODEL,
        ctx.endpoint.method,
        ctx.endpoint.route,
        len(user_message),
    )

    response = await _get_client().chat.completions.create(
        model=OPENAI_MODEL,
        temperature=0.2,
        max_tokens=4096,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_message},
        ],
    )

    content = response.choices[0].message.content or ""
    logger.info(
        "Received %d chars for %s %s",
        len(content),
        ctx.endpoint.method,
        ctx.endpoint.route,
    )
    return content
