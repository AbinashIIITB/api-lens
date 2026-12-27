import asyncio
import json
import subprocess
import sys
from pathlib import Path

from extractor.engine import discover_all_routes, extract_endpoint_context
from generator.orchestrator import generate_test_suites


def test_generated_pytest_suite_executes_and_passes_on_real_fastapi_app(tmp_path: Path):
    repo = tmp_path / "sample_fastapi"
    repo.mkdir()
    (repo / "main.py").write_text(
        """
from typing import Optional
from fastapi import FastAPI, Depends, Header, HTTPException
from pydantic import BaseModel, Field

app = FastAPI()
ITEMS = {}

class ItemCreate(BaseModel):
    name: str = Field(min_length=3, max_length=30)
    quantity: int = Field(ge=1, le=100)
    note: Optional[str] = None

def require_bearer(authorization: Optional[str] = Header(default=None)):
    if not authorization or not authorization.startswith("Bearer valid-"):
        raise HTTPException(status_code=401, detail="Unauthorized")
    return authorization

@app.get("/health")
def health():
    return {"status": "ok"}

@app.post("/items", status_code=201)
def create_item(payload: ItemCreate):
    new_id = len(ITEMS) + 1
    ITEMS[new_id] = payload.model_dump()
    return {"id": new_id, **ITEMS[new_id]}

@app.get("/items/{item_id}")
def get_item(item_id: int):
    if item_id not in ITEMS:
        raise HTTPException(status_code=404, detail="Not found")
    return ITEMS[item_id]

@app.get("/admin/stats")
def admin_stats(_auth=Depends(require_bearer)):
    return {"count": len(ITEMS)}
"""
    )

    eps = discover_all_routes(str(repo))
    contexts = [extract_endpoint_context(str(repo), ep) for ep in eps]
    out_dir = tmp_path / "generated_pytest"

    bundle = asyncio.run(
        generate_test_suites(
            repo_path=str(repo),
            contexts=contexts,
            test_framework="pytest",
            use_llm=False,
            save_to_disk=True,
            output_dir=str(out_dir),
        )
    )

    assert bundle.test_framework == "pytest"
    assert (out_dir / "conftest.py").exists()
    assert len(bundle.endpoint_tests) == 4

    # Actually execute pytest on the generated suite!
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-v", str(out_dir)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"Generated pytest suite failed:\n{proc.stdout}\n{proc.stderr}"


def test_generated_jest_suite_syntax_and_live_execution(tmp_path: Path):
    repo = tmp_path / "sample_express"
    repo.mkdir()
    (repo / "app.js").write_text(
        """
const express = require("express");
const app = express();
app.use(express.json());

app.get("/api/ping", (req, res) => {
  res.json({ ok: true });
});

app.post("/api/users", (req, res) => {
  const { email, name } = req.body;
  if (!email || !name) {
    return res.status(400).json({ error: "Missing fields" });
  }
  return res.status(201).json({ email, name });
});

app.get("/api/users/:userId", (req, res) => {
  if (req.params.userId === "nonexistent-id-999999") {
    return res.status(404).json({ error: "Not found" });
  }
  return res.json({ id: req.params.userId });
});

module.exports = app;
"""
    )

    eps = discover_all_routes(str(repo))
    contexts = [extract_endpoint_context(str(repo), ep) for ep in eps]
    out_dir = tmp_path / "generated_jest"

    bundle = asyncio.run(
        generate_test_suites(
            repo_path=str(repo),
            contexts=contexts,
            test_framework="auto",
            use_llm=False,
            save_to_disk=True,
            output_dir=str(out_dir),
        )
    )

    assert bundle.test_framework == "jest"
    assert (out_dir / "apiClient.helper.js").exists()
    assert (out_dir / "jest.config.cjs").exists()
    assert len(bundle.endpoint_tests) == 3

    # Verify JS syntax of every generated file using `node --check`
    for saved in bundle.saved_files:
        if saved.endswith(".js") or saved.endswith(".cjs"):
            chk = subprocess.run(["node", "--check", saved], capture_output=True, text=True, timeout=10)
            assert chk.returncode == 0, f"Syntax check failed for {saved}: {chk.stderr}"

    # Execute every generated .test.js file against a live Node HTTP server implementing the routes
    runner_js = out_dir / "_verify_jest_runner.js"
    test_files_json = json.dumps([t.saved_path for t in bundle.endpoint_tests])
    runner_js.write_text(
        f"""
const http = require("http");

const server = http.createServer((req, res) => {{
  let raw = "";
  req.on("data", (c) => (raw += c));
  req.on("end", () => {{
    const urlPath = req.url.split("?")[0];
    if (req.method === "GET" && urlPath === "/api/ping") {{
      res.writeHead(200, {{ "Content-Type": "application/json" }});
      return res.end(JSON.stringify({{ ok: true }}));
    }}
    if (req.method === "POST" && urlPath === "/api/users") {{
      let body = null;
      try {{
        body = raw ? JSON.parse(raw) : {{}};
      }} catch (_e) {{
        res.writeHead(400, {{ "Content-Type": "application/json" }});
        return res.end(JSON.stringify({{ error: "Invalid JSON" }}));
      }}
      if (!body || !body.email || !body.name) {{
        res.writeHead(400, {{ "Content-Type": "application/json" }});
        return res.end(JSON.stringify({{ error: "Missing fields" }}));
      }}
      res.writeHead(201, {{ "Content-Type": "application/json" }});
      return res.end(JSON.stringify({{ email: body.email, name: body.name }}));
    }}
    if (req.method === "GET" && urlPath.startsWith("/api/users/")) {{
      const id = urlPath.slice("/api/users/".length);
      if (id === "nonexistent-id-999999") {{
        res.writeHead(404, {{ "Content-Type": "application/json" }});
        return res.end(JSON.stringify({{ error: "Not found" }}));
      }}
      res.writeHead(200, {{ "Content-Type": "application/json" }});
      return res.end(JSON.stringify({{ id }}));
    }}
    res.writeHead(404);
    res.end();
  }});
}});

const tests = [];
global.describe = (_name, fn) => fn();
global.test = (name, fn) => tests.push({{ name, fn }});
global.test.each = (cases) => (name, fn) => {{
  for (const row of cases) {{
    const args = Array.isArray(row) ? row : [row];
    tests.push({{ name: `${{name}} [${{JSON.stringify(row)}}]`, fn: () => fn(...args) }});
  }}
}};
global.expect = (actual) => ({{
  toContain(item) {{
    if (!actual.includes(item)) throw new Error(`Expected ${{JSON.stringify(actual)}} to contain ${{item}}`);
  }},
  toBeLessThan(bound) {{
    if (!(actual < bound)) throw new Error(`Expected ${{actual}} < ${{bound}}`);
  }},
}});

(async () => {{
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const addr = server.address();
  process.env.API_BASE_URL = `http://127.0.0.1:${{addr.port}}`;
  try {{
    for (const f of {test_files_json}) {{
      require(f);
    }}
    for (const t of tests) {{
      await t.fn();
    }}
    console.log(`Executed ${{tests.length}} Jest tests successfully.`);
  }} finally {{
    server.close();
  }}
}})().catch((err) => {{
  console.error(err);
  process.exit(1);
}});
""",
        encoding="utf-8",
    )

    run_proc = subprocess.run(["node", str(runner_js)], capture_output=True, text=True, timeout=20)
    assert run_proc.returncode == 0, f"Jest suite execution failed:\n{run_proc.stdout}\n{run_proc.stderr}"
    assert "Executed " in run_proc.stdout
