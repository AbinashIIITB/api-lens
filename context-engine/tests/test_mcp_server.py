import asyncio
import json
import sys
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


async def _exercise_mcp_server(repo_path: Path, out_dir: Path) -> dict:
    server_script = Path(__file__).resolve().parent.parent / "mcp_server.py"
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(server_script)],
        cwd=str(repo_path),  # Intentionally run from target repo cwd to prove cwd-independence
    )

    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            tools_resp = await session.list_tools()
            tool_names = sorted(t.name for t in tools_resp.tools)

            prompts_resp = await session.list_prompts()
            prompt_names = sorted(p.name for p in prompts_resp.prompts)

            disc_res = await session.call_tool(
                "discover_routes",
                arguments={"repo_path": str(repo_path)},
            )
            disc_payload = json.loads(disc_res.content[0].text)

            ctx_res = await session.call_tool(
                "get_endpoint_context",
                arguments={"repo_path": str(repo_path), "route": "/orders", "method": "POST"},
            )
            ctx_payload = json.loads(ctx_res.content[0].text)

            gen_res = await session.call_tool(
                "generate_edge_case_tests",
                arguments={
                    "repo_path": str(repo_path),
                    "test_framework": "pytest",
                    "save_to_disk": True,
                    "output_dir": str(out_dir),
                },
            )
            gen_payload = json.loads(gen_res.content[0].text)

            docs_res = await session.call_tool(
                "generate_endpoint_docs",
                arguments={"repo_path": str(repo_path), "skip_llm": True},
            )
            docs_payload = json.loads(docs_res.content[0].text)

            return {
                "tool_names": tool_names,
                "prompt_names": prompt_names,
                "disc_payload": disc_payload,
                "ctx_payload": ctx_payload,
                "gen_payload": gen_payload,
                "docs_payload": docs_payload,
            }


def test_mcp_server_end_to_end_stdio(tmp_path: Path):
    repo = tmp_path / "mcp_repo"
    repo.mkdir()
    (repo / "main.py").write_text(
        """
from fastapi import FastAPI
from pydantic import BaseModel, Field

app = FastAPI()

class OrderCreate(BaseModel):
    sku: str = Field(min_length=2)
    qty: int = Field(gt=0)

@app.post("/orders", status_code=201)
def create_order(body: OrderCreate):
    return body

@app.get("/orders/{order_id}")
def get_order(order_id: int):
    return {"order_id": order_id}
"""
    )

    out_dir = tmp_path / "mcp_generated_tests"
    result = asyncio.run(_exercise_mcp_server(repo, out_dir))

    assert result["tool_names"] == [
        "discover_routes",
        "generate_edge_case_tests",
        "generate_endpoint_docs",
        "get_endpoint_context",
    ]
    assert "api-edge-case-audit" in result["prompt_names"]

    disc = result["disc_payload"]
    assert disc["total"] == 2
    assert disc["by_method"] == {"POST": 1, "GET": 1}

    ctx = result["ctx_payload"]
    assert ctx["matched"] == 1
    assert ctx["endpoints"][0]["contract"]["body_model_name"] == "OrderCreate"

    gen = result["gen_payload"]
    assert gen["test_framework"] == "pytest"
    assert gen["total_endpoints"] == 2
    assert (out_dir / "conftest.py").exists()
    assert (out_dir / "test_post_orders.py").exists()

    docs = result["docs_payload"]
    assert docs["total"] == 2
