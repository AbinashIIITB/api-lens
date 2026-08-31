from pydantic import BaseModel, Field
from typing import Optional

class ExtractRequest(BaseModel):
    """Request body for the /extract-context endpoint."""
    repo_absolute_path: str = Field(
        ...,
        description="Absolute filesystem path to the backend repository.",
        examples=["/home/dev/projects/my-api"],
    )
    max_endpoints: Optional[int] = Field(
        default=None,
        description="(Optional) Cap the number of endpoints to process.  "
                    "Useful for large repos where you want a quick preview.",
        ge=1,
    )
    skip_llm: bool = Field(
        default=False,
        description="If true, only run the AST extraction step and skip "
                    "the LLM call.  Useful for debugging the crawler.",
    )


class EndpointResult(BaseModel):
    """A single endpoint's extraction result."""
    method: str
    route: str
    handler_name: Optional[str]
    file_path: str
    framework: str
    markdown: str = ""          # Generated Markdown (empty if skip_llm)
    handler_code: str = ""      # Raw handler code for inspection
    error: Optional[str] = None  # Per-endpoint error message if LLM failed


class ExtractResponse(BaseModel):
    """Response body for the /extract-context endpoint."""
    total: int
    duration_seconds: float
    endpoints: list[EndpointResult]
    errors: list[str]           # Global-level errors
