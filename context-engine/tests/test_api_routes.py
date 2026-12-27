from pathlib import Path
from fastapi.testclient import TestClient

from main import app

client = TestClient(app)


def _create_sample_fastapi_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "main.py").write_text(
        """
from fastapi import FastAPI
from pydantic import BaseModel

app = FastAPI()

class NoteIn(BaseModel):
    title: str

@app.post("/notes", status_code=201)
def create_note(body: NoteIn):
    return {"title": body.title}
"""
    )
    return root


def test_health_and_discovery_endpoints(tmp_path: Path):
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"

    repo = _create_sample_fastapi_repo(tmp_path / "repo")
    disc = client.post("/discover-routes", json={"repo_absolute_path": str(repo)})
    assert disc.status_code == 200
    data = disc.json()
    assert data["total"] == 1
    assert data["endpoints"][0]["route"] == "/notes"


def test_extract_context_modes_and_generate_tests(tmp_path: Path):
    repo = _create_sample_fastapi_repo(tmp_path / "repo")
    out_pytest = tmp_path / "out_pytest"
    out_jest = tmp_path / "out_jest"

    # Backward-compatible docs mode with skip_llm=True
    docs_resp = client.post(
        "/extract-context",
        json={"repo_absolute_path": str(repo), "skip_llm": True},
    )
    assert docs_resp.status_code == 200
    assert docs_resp.json()["mode"] == "docs"
    assert "EXACT TEXT SENT TO LLM" in docs_resp.json()["endpoints"][0]["markdown"]

    # mode="pytest"
    py_resp = client.post(
        "/extract-context",
        json={
            "repo_absolute_path": str(repo),
            "mode": "pytest",
            "skip_llm": True,
            "output_dir": str(out_pytest),
            "save_to_disk": True,
        },
    )
    assert py_resp.status_code == 200
    py_data = py_resp.json()
    assert py_data["mode"] == "pytest"
    assert "conftest.py" in py_data["support_files"]
    assert py_data["endpoints"][0]["test_framework"] == "pytest"
    assert "def test_" in py_data["endpoints"][0]["test_code"]
    assert (out_pytest / "test_post_notes.py").exists()

    # Dedicated /generate-tests with jest
    jest_resp = client.post(
        "/generate-tests",
        json={
            "repo_absolute_path": str(repo),
            "test_framework": "jest",
            "output_dir": str(out_jest),
            "save_to_disk": True,
        },
    )
    assert jest_resp.status_code == 200
    jest_data = jest_resp.json()
    assert jest_data["test_framework"] == "jest"
    assert jest_data["total_endpoints"] == 1
    assert "apiClient.helper.js" in jest_data["support_files"]
    assert (out_jest / "post_notes.test.js").exists()


def test_extract_context_rejects_bad_paths():
    rel_resp = client.post("/extract-context", json={"repo_absolute_path": "relative/path"})
    assert rel_resp.status_code == 422

    missing_resp = client.post("/extract-context", json={"repo_absolute_path": "/nonexistent/api-lens/path"})
    assert missing_resp.status_code == 404
