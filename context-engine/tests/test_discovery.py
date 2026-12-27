from pathlib import Path
from extractor.engine import discover_all_routes, extract_endpoint_context


def test_fastapi_router_prefix_and_relative_imports(tmp_path: Path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "__init__.py").write_text("")
    (tmp_path / "app" / "routers").mkdir()
    (tmp_path / "app" / "routers" / "__init__.py").write_text("")

    (tmp_path / "app" / "models.py").write_text(
        """
from pydantic import BaseModel, Field

class ItemCreate(BaseModel):
    name: str = Field(min_length=3, max_length=50)
    price: float = Field(gt=0)
"""
    )

    (tmp_path / "app" / "routers" / "items.py").write_text(
        """
from fastapi import APIRouter
from ..models import ItemCreate

router = APIRouter(prefix="/items")

@router.post("/", status_code=201)
async def create_item(payload: ItemCreate):
    return payload

@router.get("/{item_id}")
async def get_item(item_id: int):
    return {"id": item_id}
"""
    )

    (tmp_path / "app" / "main.py").write_text(
        """
from fastapi import FastAPI
from app.routers.items import router as items_router

app = FastAPI()
app.include_router(items_router, prefix="/api/v1")
"""
    )

    eps = discover_all_routes(str(tmp_path))
    routes = {(ep.method, ep.route, ep.framework) for ep in eps}
    assert ("POST", "/api/v1/items", "fastapi") in routes
    assert ("GET", "/api/v1/items/{item_id}", "fastapi") in routes

    post_ep = next(ep for ep in eps if ep.method == "POST")
    ctx = extract_endpoint_context(str(tmp_path), post_ep)
    assert "class ItemCreate" in "\n".join(ctx.model_chunks)
    assert "create_item" in ctx.handler_code


def test_flask_blueprint_routes(tmp_path: Path):
    (tmp_path / "routes.py").write_text(
        """
from flask import Blueprint, jsonify

bp = Blueprint("users", __name__, url_prefix="/users")

@bp.route("/<int:user_id>", methods=["GET", "DELETE"])
def user_detail(user_id):
    return jsonify({"id": user_id})
"""
    )

    eps = discover_all_routes(str(tmp_path))
    assert {(ep.method, ep.route, ep.framework) for ep in eps} == {
        ("GET", "/users/<int:user_id>", "flask"),
        ("DELETE", "/users/<int:user_id>", "flask"),
    }


def test_express_routes_chaining_mounts_and_false_positives(tmp_path: Path):
    (tmp_path / "routes").mkdir()
    (tmp_path / "routes" / "orders.ts").write_text(
        """
import { Router, Request, Response } from "express";

export interface CreateOrderDto {
  sku: string;
  quantity: number;
  notes?: string;
}

const router = Router();

function listOrders(req: Request, res: Response) {
  const auth = req.get("Authorization");
  const filter = req.query.status;
  return res.json({ auth, filter });
}

router.route("/").get(listOrders).post((req: Request, res: Response) => {
  const { sku, quantity } = req.body as CreateOrderDto;
  if (!sku) return res.status(400).json({ error: "sku required" });
  return res.status(201).json({ sku, quantity });
});

router.get("/:orderId", (req: Request, res: Response) => {
  return res.json({ id: req.params.orderId });
});

export default router;
"""
    )

    (tmp_path / "app.ts").write_text(
        """
import express from "express";
import ordersRouter from "./routes/orders";

const app = express();
app.use("/api/orders", ordersRouter);
"""
    )

    eps = discover_all_routes(str(tmp_path))
    discovered = {(ep.method, ep.route) for ep in eps}
    assert ("GET", "/api/orders") in discovered
    assert ("POST", "/api/orders") in discovered
    assert ("GET", "/api/orders/:orderId") in discovered
    # False positive guard: req.get("Authorization") must NOT be discovered as a route
    assert not any("Authorization" in r for _, r in discovered)


def test_openapi_petstore_discovery_and_context():
    petstore = Path(__file__).resolve().parent.parent.parent / "swagger-petstore"
    eps = discover_all_routes(str(petstore))
    assert len(eps) == 19
    post_pet = next(ep for ep in eps if ep.method == "POST" and ep.route == "/pet")
    ctx = extract_endpoint_context(str(petstore), post_pet)
    assert "openapi" in ctx.metadata
    assert ctx.model_chunks
