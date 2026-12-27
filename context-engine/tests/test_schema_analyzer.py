from pathlib import Path
from extractor.engine import discover_all_routes, extract_endpoint_context
from generator.schema_analyzer import analyze_endpoint_contract


def test_python_pydantic_contract_extraction(tmp_path: Path):
    (tmp_path / "main.py").write_text(
        """
from typing import Literal, Optional
from fastapi import FastAPI, Depends, HTTPException, Query
from pydantic import BaseModel, EmailStr, Field

app = FastAPI()

def get_current_user():
    return {"sub": "user1"}

class UserCreate(BaseModel):
    email: EmailStr
    username: str = Field(min_length=3, max_length=20)
    age: int = Field(ge=18, le=120)
    role: Literal["member", "admin"] = "member"
    bio: Optional[str] = None

@app.post("/orgs/{org_id}/users", status_code=201)
async def create_user(
    org_id: int,
    payload: UserCreate,
    notify: bool = Query(default=True),
    user=Depends(get_current_user),
):
    if org_id <= 0:
        raise HTTPException(status_code=400, detail="Invalid org")
    return {"org_id": org_id, "email": payload.email}
"""
    )

    eps = discover_all_routes(str(tmp_path))
    assert len(eps) == 1
    ctx = extract_endpoint_context(str(tmp_path), eps[0])
    contract = analyze_endpoint_contract(ctx)

    assert contract.method == "POST"
    assert contract.auth_required is True
    assert contract.success_status_codes == [201]
    assert [p.name for p in contract.path_params] == ["org_id"]
    assert contract.path_params[0].param_type == "integer"
    assert [q.name for q in contract.query_params] == ["notify"]
    assert contract.query_params[0].param_type == "boolean"

    by_name = {f.name: f for f in contract.body_fields}
    assert by_name["email"].param_type == "email"
    assert by_name["email"].required is True
    assert by_name["username"].constraints == {"min_length": 3, "max_length": 20}
    assert by_name["age"].constraints == {"ge": 18, "le": 120}
    assert by_name["role"].constraints["enum"] == ["member", "admin"]
    assert by_name["role"].required is False
    assert by_name["bio"].required is False


def test_express_ts_zod_contract_extraction(tmp_path: Path):
    (tmp_path / "server.ts").write_text(
        """
import express from "express";
import { z } from "zod";

const app = express();

const CreateItemSchema = z.object({
  title: z.string().min(4).max(40),
  qty: z.number().int().min(1),
  tag: z.string().optional(),
});

function requireAuth(req: any, res: any, next: any) { next(); }

app.post("/items/:bucketId", requireAuth, (req: any, res: any) => {
  const parsed = CreateItemSchema.parse(req.body);
  const { dryRun } = req.query;
  return res.status(201).json({ parsed, dryRun });
});
"""
    )

    eps = discover_all_routes(str(tmp_path))
    assert len(eps) == 1
    ctx = extract_endpoint_context(str(tmp_path), eps[0])
    contract = analyze_endpoint_contract(ctx)

    assert contract.auth_required is True
    assert contract.body_model_name == "CreateItemSchema"
    assert [p.name for p in contract.path_params] == ["bucketId"]
    assert [q.name for q in contract.query_params] == ["dryRun"]
    by_name = {f.name: f for f in contract.body_fields}
    assert by_name["title"].required is True
    assert by_name["title"].constraints == {"min_length": 4, "max_length": 40}
    assert by_name["qty"].param_type == "integer"
    assert by_name["tag"].required is False


def test_openapi_petstore_contract():
    petstore = Path(__file__).resolve().parent.parent.parent / "swagger-petstore"
    eps = discover_all_routes(str(petstore))
    post_pet = next(ep for ep in eps if ep.method == "POST" and ep.route == "/pet")
    ctx = extract_endpoint_context(str(petstore), post_pet)
    contract = analyze_endpoint_contract(ctx)

    assert contract.auth_required is True
    by_name = {f.name: f for f in contract.body_fields}
    assert "name" in by_name
    assert by_name["name"].required is True
    assert "photoUrls" in by_name
    assert by_name["status"].constraints.get("enum") == ["available", "pending", "sold"]
