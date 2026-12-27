from dataclasses import dataclass, field
import re
from typing import Any, Optional


_PATH_PARAM_RE = re.compile(r"\{([^}:]+)(?::[^}]+)?\}|<(?:\w+:)?(\w+)>|:([A-Za-z_]\w*)")


def extract_path_param_names(route: str) -> list[str]:
    """Extract parameter names from FastAPI `{id}`, Flask `<int:id>`, or Express `:id` routes."""
    names: list[str] = []
    for m in _PATH_PARAM_RE.finditer(route):
        name = m.group(1) or m.group(2) or m.group(3)
        if name and name not in names:
            names.append(name)
    return names


@dataclass
class DiscoveredEndpoint:
    """Represents a single HTTP endpoint found in the codebase."""
    method: str                         # GET, POST, PUT, DELETE, PATCH, …
    route: str                          # e.g. "/api/users/:id"
    file_path: str                      # absolute path to the source file
    handler_name: Optional[str] = None  # function / method name
    start_line: int = 0
    end_line: int = 0
    framework: str = ""                 # fastapi | flask | express | openapi
    path_params: list[str] = field(default_factory=list)
    summary: str = ""


@dataclass
class EndpointContext:
    """All code chunks and metadata extracted for a single endpoint."""
    endpoint: DiscoveredEndpoint
    handler_code: str = ""
    service_chunks: list[str] = field(default_factory=list)
    model_chunks: list[str] = field(default_factory=list)
    import_map: dict[str, str] = field(default_factory=dict)  # symbol → file
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class ParameterInfo:
    """Normalized parameter or request body field extracted from AST/OpenAPI."""
    name: str
    location: str = "body"              # path | query | header | cookie | body
    param_type: str = "string"          # string | integer | number | boolean | array | object | uuid | email | url | date | datetime | any
    required: bool = True
    default: Optional[Any] = None
    constraints: dict[str, Any] = field(default_factory=dict)
    example: Any = None


@dataclass
class EndpointContract:
    """Structured API contract inferred for test generation and inspection."""
    method: str
    route: str
    framework: str
    handler_name: Optional[str] = None
    path_params: list[ParameterInfo] = field(default_factory=list)
    query_params: list[ParameterInfo] = field(default_factory=list)
    header_params: list[ParameterInfo] = field(default_factory=list)
    body_fields: list[ParameterInfo] = field(default_factory=list)
    body_required: bool = False
    body_model_name: Optional[str] = None
    auth_required: bool = False
    auth_schemes: list[str] = field(default_factory=list)
    success_status_codes: list[int] = field(default_factory=lambda: [200])
    error_status_codes: list[int] = field(default_factory=lambda: [400, 422])
    response_fields: list[str] = field(default_factory=list)
    content_type: str = "application/json"
