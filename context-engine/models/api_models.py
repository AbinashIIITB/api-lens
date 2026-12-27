from typing import Any, Literal, Optional
from pydantic import BaseModel, Field


class ExtractRequest(BaseModel):
    """Request body for the /extract-context endpoint."""
    repo_absolute_path: str = Field(
        ...,
        description="Absolute filesystem path to the backend repository.",
        examples=["/home/dev/projects/my-api"],
    )
    max_endpoints: Optional[int] = Field(
        default=None,
        description="(Optional) Cap the number of endpoints to process.",
        ge=1,
    )
    skip_llm: bool = Field(
        default=False,
        description="If true, skip OpenAI calls (returns raw AST context in docs mode, "
                    "or uses deterministic AST edge-case test generation in test modes).",
    )
    mode: Literal["docs", "pytest", "jest", "tests", "all"] = Field(
        default="docs",
        description="Extraction mode: 'docs' (Markdown QA docs), 'pytest' (runnable pytest suites), "
                    "'jest' (runnable Jest suites), 'tests' (auto-detect pytest/jest), or 'all' (docs + tests).",
    )
    test_framework: Literal["auto", "pytest", "jest"] = Field(
        default="auto",
        description="Test framework used when mode is 'tests' or 'all'.",
    )
    output_dir: Optional[str] = Field(
        default=None,
        description="Optional directory path to save generated test suites (defaults to context-engine/output/tests/<framework>).",
    )
    base_url: Optional[str] = Field(
        default=None,
        description="Optional fallback base URL for generated HTTP test clients.",
    )
    save_to_disk: bool = Field(
        default=True,
        description="Whether to write generated markdown docs / test files to disk.",
    )


class EndpointResult(BaseModel):
    """A single endpoint's extraction / generation result."""
    method: str
    route: str
    handler_name: Optional[str]
    file_path: str
    framework: str
    markdown: str = ""
    handler_code: str = ""
    error: Optional[str] = None
    test_framework: Optional[str] = None
    test_filename: Optional[str] = None
    test_code: str = ""
    saved_test_path: Optional[str] = None
    contract: Optional[dict[str, Any]] = None


class ExtractResponse(BaseModel):
    """Response body for the /extract-context endpoint."""
    total: int
    duration_seconds: float
    endpoints: list[EndpointResult]
    errors: list[str]
    mode: str = "docs"
    support_files: dict[str, str] = Field(default_factory=dict)
    saved_files: list[str] = Field(default_factory=list)


class DiscoverRequest(BaseModel):
    """Request body for POST /discover-routes."""
    repo_absolute_path: str = Field(..., description="Absolute path to the repository.")
    method: Optional[str] = Field(default=None, description="Optional HTTP method filter.")
    route_contains: Optional[str] = Field(default=None, description="Optional route substring filter.")
    framework: Optional[str] = Field(default=None, description="Optional framework filter.")


class DiscoveredEndpointModel(BaseModel):
    method: str
    route: str
    handler_name: Optional[str]
    file_path: str
    start_line: int
    end_line: int
    framework: str
    path_params: list[str] = Field(default_factory=list)
    summary: str = ""


class DiscoverResponse(BaseModel):
    total: int
    duration_seconds: float
    by_method: dict[str, int]
    by_framework: dict[str, int]
    endpoints: list[DiscoveredEndpointModel]


class GenerateTestsRequest(BaseModel):
    """Request body for POST /generate-tests."""
    repo_absolute_path: str = Field(..., description="Absolute path to the repository.")
    test_framework: Literal["auto", "pytest", "jest"] = Field(
        default="auto",
        description="Target test runner: 'auto', 'pytest', or 'jest'.",
    )
    route: Optional[str] = Field(default=None, description="Optional exact or substring route filter.")
    method: Optional[str] = Field(default=None, description="Optional HTTP method filter.")
    max_endpoints: Optional[int] = Field(default=None, ge=1)
    use_llm: bool = Field(
        default=False,
        description="If true and OPENAI_API_KEY is configured, enhance tests with LLM synthesis (falls back to AST generator on failure).",
    )
    save_to_disk: bool = Field(default=True)
    output_dir: Optional[str] = Field(default=None)
    base_url: Optional[str] = Field(default=None)


class GeneratedTestItem(BaseModel):
    method: str
    route: str
    framework: str
    test_framework: str
    filename: str
    test_count: int
    used_llm: bool
    warning: Optional[str] = None
    saved_path: Optional[str] = None
    contract: dict[str, Any]
    code: str


class GenerateTestsResponse(BaseModel):
    test_framework: str
    total_endpoints: int
    total_tests: int
    duration_seconds: float
    support_files: dict[str, str]
    saved_files: list[str]
    warnings: list[str]
    tests: list[GeneratedTestItem]
