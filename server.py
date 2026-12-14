"""
server.py - REST API bridge connecting Frontend (React/Lovable) to Databricks Monitoring & Custom RAG.
"""

from __future__ import annotations

import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

# Ensure repo root is on sys.path
ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.app import CACHE_PATH, DEFAULT_DATA, DOC_DIR, _load_dotenv
from src.generation.llm_client import LLMError, OllamaClient
from src.ingestion.chunker import chunk_document
from src.ingestion.parser import Document, load_documents
from src.monitoring.collector import load_mock_runs
from src.monitoring.databricks_client import DatabricksClient, DatabricksError
from src.monitoring.formatting import fmt_duration, fmt_time
from src.monitoring.live_collector import (
    SNAPSHOT_PATH,
    collect_live,
    load_snapshot,
    save_snapshot,
)
from src.monitoring.models import ResultState, RunRecord
from src.monitoring.stats import compute_stats
from src.monitoring.queries import failed_runs, get_failed_runs, repeated_errors
from src.reporting.brief_report import build_brief_report
from src.reporting.insights import build_insights, thresholds
from src.reporting.references import find_references
from src.reporting.resolutions import (
    find_similar_resolutions, get_resolution, resolution_doc_id, resolution_min_score, save_resolution,
)
from src.reporting.incident_report import build_incident_report
from src.retrieval.chunk_embeddings import EmbeddingCache, embed_chunks
from src.retrieval.embeddings import load_embedder
from src.retrieval.run_context import retrieve_for_question
from src.retrieval.search import RetrievalPipeline
from src.retrieval.vector_index import VectorIndex
from src.routing.executor import DisabledLLM, answer_question

# Load environment variables (.env)
_load_dotenv()

app = FastAPI(
    title="PipelinePulse AI API",
    description="Databricks Pipeline Monitoring & Diagnostic Assistant API",
    version="1.0.0",
)

# Allow requests from local frontend (Vite port 5173, 3000, 8080, etc.)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

from src.monitoring.sample_pipeline import PRESETS_CATALOG, execute_sample_pipeline

# Global in-memory system instances
runs_data: list[RunRecord] = []
last_processed_runs: list[RunRecord] = []
docs: list[Document] = []
search_pipeline: Optional[RetrievalPipeline] = None
llm_client = None


def _format_run(r: RunRecord) -> dict[str, Any]:
    return {
        "run_id": r.run_id,
        "job_id": r.job_id,
        "pipeline_name": r.job_name or "unnamed",
        "job_name": r.job_name or "unnamed",
        "status": r.result_state.value,
        "lifecycle_state": r.lifecycle_state or "n/a",
        "start_time": r.start_time.isoformat() if r.start_time else None,
        "end_time": r.end_time.isoformat() if r.end_time else None,
        "duration_seconds": r.duration_seconds or 0,
        "duration_formatted": fmt_duration(r.duration_seconds),
        "error_message": r.error_message or "",
        "tasks_count": len(r.tasks),
        "source": r.source,
    }


def _build_search_pipeline(documents: list[Document], runs: list[RunRecord]) -> Optional[RetrievalPipeline]:
    if not documents:
        return None
    try:
        # Falls back to a lexical (word-overlap) embedder if the model cannot be downloaded/loaded.
        embedder = load_embedder(allow_fallback=True)
        chunks = [c for d in documents for c in chunk_document(d)]
        try:
            cache = EmbeddingCache.load(CACHE_PATH, embedder.model_name, embedder.dim)
        except Exception:
            cache = EmbeddingCache(embedder.model_name, embedder.dim)
        vectors = embed_chunks(chunks, embedder, cache)
        cache.save(CACHE_PATH)
        index = VectorIndex(embedder.dim, embedder.model_name)
        index.add(chunks, vectors)
        return RetrievalPipeline(index, embedder, known_run_ids=[r.run_id for r in runs], min_score=0.5)
    except Exception as exc:
        print(f"Warning: Could not build search pipeline: {exc}", file=sys.stderr)
        return None


RES_DIR = ROOT / "data" / "resolutions"


def _load_all_docs() -> list[Document]:
    """Diagnostic documents plus resolutions saved by people. Bad files are reported, never fatal."""
    out: list[Document] = []
    for d in (DOC_DIR, RES_DIR):
        if not d.is_dir():
            continue
        try:
            res = load_documents(d)
            out.extend(res.docs)
            for issue in res.issues:
                print(f"Warning: document issue in {d.name}: {issue}", file=sys.stderr)
        except Exception as exc:
            print(f"Warning: Could not load documents from {d}: {exc}", file=sys.stderr)
    return out


def init_system(source: str = "live") -> None:
    global runs_data, docs, search_pipeline, llm_client

    # 1. Ingest live snapshot (fallback to mock if live is absent)
    runs_data = []
    if source == "live":
        try:
            collection = load_snapshot(SNAPSHOT_PATH)
            runs_data = list(collection.runs)
        except Exception:
            pass

    if not runs_data:
        try:
            loaded = load_mock_runs(DEFAULT_DATA)
            runs_data = list(loaded.runs)
        except Exception as exc:
            print(f"Warning: Could not load mock runs: {exc}", file=sys.stderr)

    # 2. Ingest diagnostic documents (+ saved resolutions)
    docs = _load_all_docs()

    # 3. Retrieval pipeline is built lazily (only chat/LLM paths need it)
    search_pipeline = None

    # 4. Initialize LLM client
    try:
        llm_client = OllamaClient.from_env()
    except Exception:
        llm_client = None


@app.on_event("startup")
def startup_event():
    init_system("live")
    print("Backend initialized successfully!")


# --- ENDPOINTS ---

@app.get("/")
def root():
    return {"status": "healthy", "service": "PipelinePulse AI Backend", "ui": "http://localhost:5173"}


@app.get("/api/health")
def health_check():
    return {
        "status": "healthy",
        "service": "PipelinePulse AI Backend",
        "runs_count": len(runs_data),
        "docs_count": len(docs),
    }


# 1. Pipeline Runs Telemetry Endpoint
@app.get("/api/runs")
def get_runs(source: Optional[str] = None):
    global runs_data
    if source in ("live", "mock"):
        init_system(source)
    return {
        "count": len(runs_data),
        "runs": [_format_run(r) for r in runs_data],
    }


# 2. Refresh Snapshot from Databricks API
@app.post("/api/runs/refresh")
def refresh_runs():
    global runs_data, search_pipeline
    try:
        client = DatabricksClient.from_env()
        collection = collect_live(client, max_runs=100, max_output_fetches=20)
        save_snapshot(collection, SNAPSHOT_PATH)
        runs_data = list(collection.runs)
        search_pipeline = _build_search_pipeline(docs, runs_data)
        return {"status": "refreshed", "count": len(runs_data)}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to refresh live runs: {exc}")


# 2b. Dashboard summary + minimal incident report (deterministic, no model)
@app.get("/api/summary")
def summary():
    bad = {"FAILED", "TIMED_OUT", "CANCELLED"}
    total = len(runs_data)
    failed = sum(1 for r in runs_data if r.result_state.value in bad)
    ok = sum(1 for r in runs_data if r.result_state is ResultState.SUCCESS)
    return {
        "total": total, "failed": failed, "succeeded": ok,
        "source": runs_data[0].source if runs_data else None,
    }


@app.get("/api/stats")
def stats():
    return compute_stats(runs_data)


@app.get("/api/report/{run_id}")
def brief_report(run_id: str):
    found = [r for r in runs_data if str(r.run_id) == str(run_id)]
    if not found:
        raise HTTPException(status_code=404, detail=f"Run ID '{run_id}' not found.")
    rep = build_brief_report(found[0], runs_data)
    return {**rep.to_dict(), "markdown": rep.to_markdown()}


@app.get("/api/report/{run_id}/references")
def report_references(run_id: str):
    """Custom-RAG reference docs for a run's recorded error. Loads the embedding model on first call."""
    global search_pipeline
    found = [r for r in runs_data if str(r.run_id) == str(run_id)]
    if not found:
        raise HTTPException(status_code=404, detail=f"Run ID '{run_id}' not found.")
    run = found[0]
    reason = build_brief_report(run).to_dict()["failure"]
    if not reason["reason_recorded"]:
        return find_references(None, run.run_id, "")  # pipeline unused when no error text
    if search_pipeline is None:
        search_pipeline = _build_search_pipeline(docs, runs_data)
    if search_pipeline is None:
        return {"status": "unavailable", "items": [],
                "note": "Retrieval pipeline could not be built (embedding model or documents missing)."}
    try:
        return find_references(search_pipeline, run.run_id, reason["reason"])
    except Exception as exc:
        return {"status": "unavailable", "items": [], "note": f"Retrieval failed: {exc}"}


@app.get("/api/report/{run_id}/insights")
def report_insights(run_id: str):
    """RAG-driven category, suggested checks (quoted from runbooks) and novelty flag. Loads the model on first call."""
    global search_pipeline
    found = [r for r in runs_data if str(r.run_id) == str(run_id)]
    if not found:
        raise HTTPException(status_code=404, detail=f"Run ID '{run_id}' not found.")
    run = found[0]
    rep = build_brief_report(run, runs_data).to_dict()
    unavailable = {"status": "unavailable", "category": None, "checks": [], "novelty": None}
    if not rep["failure"]["reason_recorded"]:
        return {"status": "no_error_text", "category": None, "checks": [], "novelty": None,
                "note": "No error text was recorded, so nothing was searched."}
    if search_pipeline is None:
        search_pipeline = _build_search_pipeline(docs, runs_data)
    if search_pipeline is None:
        return {**unavailable, "note": "Retrieval pipeline could not be built (embedding model or documents missing)."}
    try:
        out = build_insights(search_pipeline, docs, run.run_id, rep["failure"]["reason"],
                             same_error_before=rep["history"]["same_error_before"])
        out["resolutions"] = find_similar_resolutions(search_pipeline, docs, run.run_id, rep["failure"]["reason"])
        return out
    except Exception as exc:
        return {**unavailable, "note": f"Retrieval failed: {exc}"}


@app.get("/api/rag/status")
def rag_status():
    """What the RAG knows: documents, chunks, saved fixes, and how many failed runs already have a fix on record."""
    global search_pipeline
    res_docs = [d for d in docs if d.doc_id.startswith("RES-")]
    by_type: dict[str, int] = {}
    for d in docs:
        by_type[d.doc_type] = by_type.get(d.doc_type, 0) + 1
    failed = [r for r in runs_data if r.result_state.value in _BAD]
    out = {
        "documents": len(docs), "by_type": by_type, "resolutions": len(res_docs),
        "failed_runs": len(failed), "failed_with_fix": None, "chunks": None, "model": None, "status": "ok",
        "thresholds": {**thresholds(), "resolution_min_score": resolution_min_score()},
    }
    if search_pipeline is None:
        search_pipeline = _build_search_pipeline(docs, runs_data)
    if search_pipeline is None:
        return {**out, "status": "unavailable"}
    out["chunks"] = search_pipeline.index.size
    out["model"] = search_pipeline.index.model_name
    known = 0
    try:
        for r in failed[:100]:
            reason = build_brief_report(r).to_dict()["failure"]
            if get_resolution(docs, str(r.run_id)) or (
                    reason["reason_recorded"]
                    and find_similar_resolutions(search_pipeline, docs, r.run_id, reason["reason"])):
                known += 1
        out["failed_with_fix"] = known
    except Exception:
        out["status"] = "partial"
    return out


class ResolveRequest(BaseModel):
    note: str
    category: Optional[str] = None


_BAD = {"FAILED", "TIMED_OUT", "CANCELLED"}


def _find_run(run_id: str) -> RunRecord:
    found = [r for r in runs_data if str(r.run_id) == str(run_id)]
    if not found:
        raise HTTPException(status_code=404, detail=f"Run ID '{run_id}' not found.")
    return found[0]


def _reload_docs() -> None:
    """Re-read documents and drop the retrieval index so the next call re-embeds (cache makes it fast)."""
    global docs, search_pipeline
    docs = _load_all_docs()
    search_pipeline = None


@app.get("/api/report/{run_id}/resolution")
def get_run_resolution(run_id: str):
    _find_run(run_id)
    return {"resolution": get_resolution(docs, str(run_id))}


@app.post("/api/report/{run_id}/resolve")
def resolve_run(run_id: str, req: ResolveRequest):
    """Save a person's resolution note for a failed run as a document the RAG can retrieve later."""
    run = _find_run(run_id)
    if run.result_state.value not in _BAD:
        raise HTTPException(status_code=400, detail="Only failed, timed-out or cancelled runs can be marked resolved.")
    reason = build_brief_report(run).to_dict()["failure"]["reason"] if run.error_message or any(
        t.error_message for t in run.tasks) else ""
    try:
        save_resolution(RES_DIR, run.run_id, run.job_id, run.job_name or "unnamed", reason, req.note, req.category)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    _reload_docs()
    return {"resolution": get_resolution(docs, str(run.run_id))}


@app.delete("/api/report/{run_id}/resolution")
def unresolve_run(run_id: str):
    run = _find_run(run_id)
    try:
        path = RES_DIR / f"{resolution_doc_id(run.run_id)}.txt"
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if path.is_file():
        path.unlink()
        _reload_docs()
    return {"resolution": None}


# 3. Incident Report Generator Endpoint (long form, optional LLM)
@app.get("/api/incident-report/{run_id}")
def generate_incident_report(run_id: str, similarity_threshold: float = 0.5):
    found = [r for r in runs_data if str(r.run_id) == str(run_id)]
    if not found:
        raise HTTPException(status_code=404, detail=f"Run ID '{run_id}' not found in active telemetry store.")

    target_run = found[0]
    try:
        report = build_incident_report(
            target_run=target_run,
            all_runs=runs_data,
            pipeline=search_pipeline,
            docs=docs,
            llm=llm_client,
            min_score=similarity_threshold,
        )
        return {
            "status": "success",
            "run_id": target_run.run_id,
            "job_id": target_run.job_id,
            "job_name": target_run.job_name,
            "result_state": target_run.result_state.value,
            "report_markdown": report.text,
            "has_prior_occurrences": report.has_prior_occurrences,
            "evidence_count": report.evidence_count,
            "llm_used": report.llm_used,
        }
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to generate report: {exc}")


# 4. Interactive RAG & Question Answering Endpoint
class ChatRequest(BaseModel):
    query: str
    similarity_threshold: Optional[float] = 0.5


@app.post("/api/chat")
def handle_chat(req: ChatRequest):
    query = req.query.strip()
    if not query:
        raise HTTPException(status_code=400, detail="Query cannot be empty.")

    now = datetime.now(timezone.utc)
    threshold = req.similarity_threshold or 0.5

    # Use unified query router & executor
    try:
        pipeline = search_pipeline or _build_search_pipeline(docs, runs_data)
        answer = answer_question(
            question=query,
            now=now,
            runs=runs_data,
            get_pipeline=lambda: pipeline,
            docs=docs,
            llm=llm_client or DisabledLLM(),
            top_k=3,
        )
        return {
            "route": answer.intent,
            "reply": answer.text,
            "llm_used": answer.llm_used,
            "resolved_run_id": answer.resolved_run_id,
            "warnings": list(answer.warnings),
        }
    except Exception as exc:
        # Fallback to direct semantic vector search if routing raises
        if search_pipeline is not None:
            try:
                rep = search_pipeline.retrieve(query, top_k=3, min_score=threshold)
                hits = rep.related.results
                if hits:
                    formatted = "\n\n".join([f"- **[{h.chunk.chunk_id}]**: {h.chunk.text}" for h in hits])
                    return {
                        "route": "semantic_retrieval",
                        "reply": f"Found relevant reference documentation:\n\n{formatted}",
                        "evidence": [
                            {"chunk_id": h.chunk.chunk_id, "text": h.chunk.text, "score": h.score}
                            for h in hits
                        ],
                    }
            except Exception:
                pass
        raise HTTPException(status_code=500, detail=f"Chat failed: {exc}")

# 5. Sample Data Upload, Processing Stages & Telemetry Staging
class ProcessSampleRequest(BaseModel):
    data: Optional[Any] = None
    preset_id: Optional[str] = None
    apply_immediately: Optional[bool] = False


@app.get("/api/sample-data/presets")
def get_sample_presets():
    """Returns catalog of built-in sample datasets for instant 1-click testing."""
    return [
        {
            "id": p["id"],
            "title": p["title"],
            "description": p["description"],
            "badge": p["badge"],
            "runs_count": len(p["runs"]),
        }
        for p in PRESETS_CATALOG.values()
    ]


@app.get("/api/sample-data/preset/{preset_id}")
def get_sample_preset_detail(preset_id: str):
    if preset_id not in PRESETS_CATALOG:
        raise HTTPException(status_code=404, detail=f"Preset '{preset_id}' not found.")
    return PRESETS_CATALOG[preset_id]


@app.post("/api/sample-data/process")
def process_sample_data(req: ProcessSampleRequest):
    """Executes the 5 distinct pipeline processing stages on uploaded sample data or selected preset."""
    global last_processed_runs, runs_data, search_pipeline
    raw_payload = req.data
    if not raw_payload and req.preset_id:
        if req.preset_id not in PRESETS_CATALOG:
            raise HTTPException(status_code=404, detail=f"Preset '{req.preset_id}' not found.")
        raw_payload = PRESETS_CATALOG[req.preset_id]["runs"]

    if raw_payload is None:
        raise HTTPException(status_code=400, detail="Must provide either 'data' (JSON runs array) or 'preset_id'")

    res = execute_sample_pipeline(raw_payload, docs=docs, search_pipeline=search_pipeline)
    if res.get("final_output") and "valid_run_objects" in res["final_output"]:
        valid_objs = res["final_output"].pop("valid_run_objects")
        last_processed_runs = valid_objs
        if req.apply_immediately and valid_objs:
            runs_data = list(valid_objs)
            search_pipeline = None

    return res


@app.post("/api/sample-data/apply")
def apply_sample_data():
    """Promotes recently processed sample data to active dashboard telemetry."""
    global runs_data, search_pipeline, last_processed_runs
    if not last_processed_runs:
        raise HTTPException(status_code=400, detail="No recently processed sample data found to apply. Please run processing first.")
    runs_data = list(last_processed_runs)
    search_pipeline = None
    return {
        "status": "applied",
        "count": len(runs_data),
        "source": runs_data[0].source if runs_data else "mock",
    }


# 6. Stateless endpoints used by the dashboard (API connect + RAG on any run)
_WORKSPACE_HOST = re.compile(r"^(?:[a-z0-9-]+\.)+(?:cloud\.databricks\.com|azuredatabricks\.net|gcp\.databricks\.com)$", re.I)

# Used only with the lexical fallback embedder, whose scores run much lower. Not calibrated.
_LEXICAL = {"category_min_score": 0.30, "checks_min_score": 0.20, "novelty_max_score": 0.20}


class ConnectRequest(BaseModel):
    host: str
    token: str


@app.post("/api/databricks/connect")
def databricks_connect(req: ConnectRequest):
    """Read recent runs (GET only) with the caller's token. The token is not stored or logged."""
    url = urlparse(req.host.strip())
    if (url.scheme != "https" or not _WORKSPACE_HOST.match(url.netloc)
            or url.path not in ("", "/") or url.query or url.fragment):
        raise HTTPException(status_code=400, detail="Enter your HTTPS Databricks workspace URL without a path.")
    token = req.token.strip()
    if not token or len(token) > 4096 or "\n" in token or "\r" in token:
        raise HTTPException(status_code=400, detail="Enter a valid Databricks personal access token.")
    try:
        client = DatabricksClient(f"https://{url.netloc}", token, max_retries=1)
        collection = collect_live(client, max_runs=100, max_output_fetches=20)
    except DatabricksError as exc:
        status = exc.status if exc.status in (401, 403, 429) else 502
        raise HTTPException(status_code=status, detail=str(exc).replace(token, "***"))
    runs = []
    for r in collection.runs:
        item = _format_run(r)
        item["job_name"] = r.job_name or f"Job {r.job_id}"
        item["duration_seconds"] = r.duration_seconds
        item["error_message"] = build_brief_report(r).to_dict()["failure"]["reason"] if r.error_message else ""
        if r.result_state is ResultState.UNKNOWN and r.lifecycle_state:
            item["status"] = r.lifecycle_state
        runs.append(item)
    return {"host": f"https://{url.netloc}", "fetched_at": collection.fetched_at.isoformat(),
            "truncated": collection.truncated, "jobs": [], "runs": runs}


class AnalyzeRequest(BaseModel):
    run_id: str
    job_id: str
    job_name: str = "unnamed"
    error_message: str = ""
    explain: bool = False


def _rag_for(run_id: str) -> RetrievalPipeline:
    global search_pipeline
    if search_pipeline is None:
        search_pipeline = _build_search_pipeline(docs, runs_data)
    if search_pipeline is None:
        raise HTTPException(status_code=503, detail="Retrieval index could not be built. Check the server log.")
    return RetrievalPipeline(search_pipeline.index, search_pipeline.embedder, known_run_ids=[run_id], min_score=0.5)


def _explain(error: str, items: list[dict]) -> dict:
    """Generation step: a local LLM answers from the retrieved documents only."""
    if not items:
        return {"text": None, "note": "No document matched, so the model was not asked."}
    context = "\n\n".join(f"[{i['doc_id']}] {i['title']}\n{i['snippet']}" for i in items)
    system = ("You diagnose data pipeline failures. Use only the error and reference documents given. "
              "Cite document IDs in square brackets. Documents describe similar past cases, not this run. "
              "If they do not cover the error, say so. Give a likely cause and checks, under 120 words.")
    try:
        client = llm_client or OllamaClient.from_env()
        reply = client.generate(system, f"ERROR:\n{error[:2000]}\n\nREFERENCE DOCUMENTS:\n{context}")
    except (LLMError, ValueError) as exc:
        return {"text": None, "note": str(exc)}
    return {"text": reply.text, "model": reply.model, "note": "Model-generated hypothesis. Verify before acting."}


@app.post("/api/rag/analyze")
def rag_analyze(req: AnalyzeRequest):
    """Retrieve runbooks, past errors and saved fixes for one failed run's error text."""
    error = req.error_message.strip()[:8000]
    if not error:
        return {"status": "no_error_text", "note": "No error text was recorded for this run, so nothing was searched."}
    pipeline = _rag_for(req.run_id)
    lexical = pipeline.index.model_name.startswith("hashing")
    refs = find_references(pipeline, req.run_id, error, min_score=0.20 if lexical else None)
    out = build_insights(pipeline, docs, req.run_id, error, th=_LEXICAL if lexical else None)
    out["novelty"] = None  # needs job history, which this stateless call does not have
    out["references"] = refs["items"]
    out["resolutions"] = find_similar_resolutions(pipeline, docs, req.run_id, error,
                                                  min_score=0.50 if lexical else None)
    out["saved_fix"] = get_resolution(docs, req.run_id)
    out["model"] = pipeline.index.model_name
    out["lexical_fallback"] = lexical
    if req.explain:
        out["explanation"] = _explain(error, refs["items"])
    return out


class SaveFixRequest(BaseModel):
    run_id: str
    job_id: str
    job_name: str = "unnamed"
    error_message: str
    note: str


@app.post("/api/rag/resolve")
def rag_resolve(req: SaveFixRequest):
    try:
        save_resolution(RES_DIR, req.run_id, req.job_id, req.job_name, req.error_message, req.note)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    _reload_docs()
    return {"saved_fix": get_resolution(docs, req.run_id)}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("server:app", host="127.0.0.1", port=8000, reload=False)
