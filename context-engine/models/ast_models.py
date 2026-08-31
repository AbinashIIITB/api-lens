from dataclasses import dataclass, field
from typing import Optional

@dataclass
class DiscoveredEndpoint:
    """Represents a single HTTP endpoint found in the codebase."""
    method: str                      # GET, POST, PUT, DELETE, PATCH, …
    route: str                       # e.g. "/api/users/:id"
    file_path: str                   # absolute path to the source file
    handler_name: Optional[str] = None  # function / method name
    start_line: int = 0
    end_line: int = 0
    framework: str = ""              # express | fastapi | flask | spring


@dataclass
class EndpointContext:
    """All code chunks the LLM needs for a single endpoint."""
    endpoint: DiscoveredEndpoint
    handler_code: str = ""
    service_chunks: list[str] = field(default_factory=list)
    model_chunks: list[str] = field(default_factory=list)
    import_map: dict[str, str] = field(default_factory=dict)  # symbol → file
