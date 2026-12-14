"""Dashboard endpoints: connect validation, stateless RAG analyze, save-fix round trip."""
import pytest
from fastapi.testclient import TestClient

import server
from src.retrieval.embeddings import HashingEmbedder

RUN = {"run_id": "987654", "job_id": "j_x", "job_name": "x",
       "error_message": "AnalysisException: A column with name `order_total` cannot be resolved."}


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "load_embedder", lambda **kw: HashingEmbedder())
    monkeypatch.setattr(server, "CACHE_PATH", tmp_path / "cache.npz")
    monkeypatch.setattr(server, "RES_DIR", tmp_path / "resolutions")
    with TestClient(server.app) as c:
        yield c
    server.search_pipeline = None


def test_analyze_numeric_run_id_retrieves_documents(client):
    out = client.post("/api/rag/analyze", json=RUN).json()
    assert out["status"] == "ok" and out["lexical_fallback"]
    assert out["references"]


def test_analyze_without_error_text(client):
    out = client.post("/api/rag/analyze", json={**RUN, "error_message": " "}).json()
    assert out["status"] == "no_error_text"


def test_saved_fix_is_retrieved_for_next_similar_failure(client):
    assert client.post("/api/rag/resolve", json={**RUN, "note": "Use order_amount"}).status_code == 200
    out = client.post("/api/rag/analyze", json={**RUN, "run_id": "987655"}).json()
    assert out["resolutions"][0]["note"] == "Use order_amount"


@pytest.mark.parametrize("host", ["http://a.cloud.databricks.com", "https://evil.com", "https://a.cloud.databricks.com/x"])
def test_connect_rejects_bad_hosts(client, host):
    assert client.post("/api/databricks/connect", json={"host": host, "token": "t"}).status_code == 400
