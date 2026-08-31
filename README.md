# Context Engine

A FastAPI service that takes any code repository path and automatically generates markdown documentation for every HTTP endpoint it finds — using AST parsing to extract precise code context and GPT-4o to write the docs.

---

## What It Does

Point it at a repo. It finds every API endpoint, pulls only the relevant code (handler + services + models), and produces a detailed markdown doc per endpoint — without you writing a single line of documentation.

---

## How It Works

```
Repo path passed via API
        ↓
Collect all source files (.java, .py, .js, .ts)
        ↓
For each file → select parser by extension
        ↓
Build AST (Abstract Syntax Tree) using tree-sitter
        ↓
Walk AST nodes → find HTTP route annotations/decorators
        ↓
Extract handler function code (start line → end line)
        ↓
Resolve all imports in that file → filter to only what this handler uses
(two-pass: direct symbol mention + field type lookup)
        ↓
Follow filtered imports up to 2 levels deep recursively
        ↓
Assemble: handler code + service chunks + model chunks
        ↓
Send to GPT-4o → receive markdown documentation
        ↓
Save to output/ directory
```

---

## Supported Frameworks

| Language   | Frameworks Detected |
|------------|---------------------|
| Java       | Spring Boot (`@GetMapping`, `@PostMapping`, `@RequestMapping`), JAX-RS |
| Python     | FastAPI, Flask |
| JavaScript | Express.js |
| TypeScript | Express.js |
| Any        | OpenAPI / Swagger specs (`openapi.yaml`, `swagger.yaml`) |

---

## Project Structure

```
context-engine/
├── main.py                        # App entrypoint, starts FastAPI
├── api/
│   └── routes.py                  # POST /extract-context handler, orchestrates pipeline
├── extractor/
│   ├── engine.py                  # Core pipeline: discover routes + extract context
│   ├── core.py                    # Low-level: parse files, walk AST nodes, extract bodies
│   └── parsers/
│       ├── java_parser.py         # Java route discovery + import resolution
│       ├── python_parser.py       # Python route discovery + import resolution
│       ├── js_parser.py           # JS/TS route discovery + import resolution
│       └── openapi_parser.py      # OpenAPI spec parsing + operationId matching
├── llm/
│   ├── synthesizer.py             # Builds GPT-4o prompt, calls OpenAI, returns markdown
│   └── prompts.py                 # System prompt for GPT-4o
├── models/
│   ├── ast_models.py              # DiscoveredEndpoint, EndpointContext dataclasses
│   └── api_models.py              # Request/response Pydantic models
├── output/                        # Generated markdown docs saved here
├── requirements.txt
└── .env                           # OPENAI_API_KEY goes here
```

---

## Setup

**Requires Python 3.11+ and [uv](https://github.com/astral-sh/uv)**

```bash
cd context-engine

# Create virtual environment
uv venv .venv
source .venv/bin/activate

# Install dependencies
uv pip install -r requirements.txt
```

Create a `.env` file:
```env
OPENAI_API_KEY=sk-...
OPENAI_MODEL=gpt-4o
```

---

## Running

```bash
cd context-engine
source .venv/bin/activate
uvicorn main:app --host 0.0.0.0 --port 8420 --reload
```

Health check:
```bash
curl http://localhost:8420/health
```

---

## API Usage

### `POST /extract-context`

**Request:**
```json
{
  "repo_path": "/absolute/path/to/your/repo",
  "skip_llm": false
}
```

| Field | Type | Description |
|---|---|---|
| `repo_path` | string | Absolute path to the repository on disk |
| `skip_llm` | boolean | If true, returns raw assembled context instead of calling GPT-4o (useful for debugging) |

**Response:**
```json
{
  "endpoints": [
    {
      "method": "GET",
      "route": "/store/inventory",
      "file": "OrderController.java",
      "handler": "getInventory",
      "markdown": "## GET /store/inventory\n..."
    }
  ],
  "total": 19,
  "elapsed_seconds": 12.4
}
```

**Example:**
```bash
curl -X POST http://localhost:8420/extract-context \
  -H "Content-Type: application/json" \
  -d '{
    "repo_path": "/path/to/swagger-petstore",
    "skip_llm": false
  }'
```

---

## Key Design Decisions

### AST over Regex
Uses [tree-sitter](https://tree-sitter.github.io/tree-sitter/) to build a real Abstract Syntax Tree for each file. This means route detection works correctly even with complex annotations, multiline decorators, or unusual formatting — where regex would break.

### Import Filtering (two-pass)
When a file imports 10 things but a handler only uses 2, only those 2 are resolved and sent to GPT-4o. This keeps the context tight and accurate.

- **Pass 1:** Does the symbol name appear in the handler code as a word? (`Util` → yes)
- **Pass 2:** Does a class field in this file use this type, and does that field variable appear in the handler? (`orderData` field → type `OrderData` → included)

### Deep Context Resolution
Configurable via `CONTEXT_DEPTH` in `engine.py` (default: 2).

- Depth 1: Pull the directly imported class body
- Depth 2: Also pull classes that the imported class itself uses (recommended)
- Depth 3: One more level — expensive, rarely needed

Uses a `visited` set to prevent circular import loops.

### Concurrent LLM Calls
All GPT-4o calls run concurrently via `asyncio.gather()` — a 19-endpoint repo hits OpenAI 19 times in parallel instead of sequentially.

---

## Output

Markdown files are saved to `output/` automatically:
```
output/
├── GET_store_inventory.md
├── POST_pet.md
├── GET_pet_{petId}.md
...
```

Each file contains:
- Endpoint summary and purpose
- Parameters and types
- Business logic walkthrough
- Response structure
- Suggested test cases

---

## Configuration

| Variable | Location | Default | Description |
|---|---|---|---|
| `OPENAI_API_KEY` | `.env` | required | Your OpenAI API key |
| `OPENAI_MODEL` | `.env` | `gpt-4o` | Model to use for doc generation |
| `CONTEXT_DEPTH` | `extractor/engine.py` | `2` | How many import levels to follow |
