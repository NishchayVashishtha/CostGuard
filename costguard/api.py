"""Versioned API backed by the same analysis functions as the CLI and MCP server."""

import json
import os
from decimal import Decimal
from pathlib import Path

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import Field

from . import db
from .analysis import _compare, _mean
from .economics import case_cost, compare_artifacts
from .execution import ExecutionArtifact, ExperimentSpec
from .investigation import AnalystSettings, InvestigationInput
from .llm import LLMMessage, default_llm_client
from .models import ComparisonPolicy, PricingCatalog, Schema
from .observability import tracer

router = APIRouter(prefix="/api/v1")


@router.get("/analyst")
def analyst_settings():
    return {"settings": db.get_analyst_settings()}


@router.put("/analyst")
def configure_analyst(settings: AnalystSettings):
    db.save_analyst_settings(settings)
    return {"settings": settings.model_dump(mode="json")}


def _is_direct_mock_gateway(url: str) -> bool:
    """Detect whether GATEWAY_URL directly serves demo.mock_provider (without Bifrost)."""
    try:
        with httpx.Client(timeout=3) as client:
            resp = client.get(f"{url.rstrip('/')}/v1/models")
            resp.raise_for_status()
            ids = {m.get("id") for m in resp.json().get("data", []) if isinstance(m, dict)}
            return {"echo", "analyst"}.issubset(ids)
    except (httpx.HTTPError, ValueError):
        return False


@router.post("/demo", status_code=202)
def start_demo():
    if os.environ.get("COSTGUARD_DEMO") != "1":
        raise HTTPException(404, "Demo is disabled. Start Compose with COSTGUARD_DEMO=1 and --profile demo.")
    gateway_url = os.environ.get("GATEWAY_URL", "http://bifrost:8080")
    if not _is_direct_mock_gateway(gateway_url):
        from .bootstrap_gateway import bootstrap
        try:
            bootstrap()
        except (httpx.HTTPError, RuntimeError) as exc:
            raise HTTPException(503, "Demo gateway setup failed. Check that the demo profile is running.") from exc
    root = Path(__file__).resolve().parent.parent
    specs = [ExperimentSpec.model_validate_json((root / "examples" / f"experiment_{name}.json").read_text(encoding="utf-8"))
             for name in ("baseline", "candidate")]
    if db.get_analyst_settings() is None:
        db.save_analyst_settings(AnalystSettings(provider="costguard-mock", model="analyst",
            pricing_version="mock-demo", input_per_million_usd=0, output_per_million_usd=0))
    return {"baseline_job_id": db.create_job(specs[0]), "candidate_job_id": db.create_job(specs[1]),
            "pricing": specs[0].pricing.model_dump(mode="json"),
            "policy": {"max_cost_increase_percent": 10, "min_candidate_quality_score": 1}}


@router.post("/investigations", status_code=202)
def start_investigation(data: InvestigationInput):
    settings = db.get_analyst_settings()
    if settings is None:
        raise HTTPException(400, "Configure an analyst model on Connections before starting an investigation.")
    saved = db.get_comparison(data.report_id)
    if saved is None:
        raise HTTPException(404, "Comparison report not found.")
    source = db.source_experiment(saved["request"]["candidate_id"])
    artifact = db.get_artifact(saved["request"]["candidate_id"])
    if artifact is None:
        raise HTTPException(404, "Candidate artifact not found.")
    if source and ({case.case_id for case in source.cases} != {case.case_id for case in artifact.cases}
                   or source.suite_id != artifact.suite_id):
        source = None
    return {"investigation_id": db.create_investigation(data.report_id, data.question,
            AnalystSettings.model_validate(settings), source)}


@router.get("/investigations")
def investigations():
    return db.list_investigations()


@router.get("/investigations/{investigation_id}")
def investigation(investigation_id: str):
    result = db.get_investigation(investigation_id)
    if result is None:
        raise HTTPException(404, "investigation not found")
    return result


@router.post("/investigations/{investigation_id}/cancel")
def stop_investigation(investigation_id: str):
    if not db.cancel_investigation(investigation_id):
        raise HTTPException(409, "investigation is not active")
    return {"state": "cancelled"}


@router.post("/investigations/{investigation_id}/run-proposal")
def run_proposal(investigation_id: str):
    try:
        return {"job_id": db.run_investigation_proposal(investigation_id)}
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/investigations/{investigation_id}/compare-proposal")
def compare_proposal(investigation_id: str):
    try:
        return {"report_id": db.compare_investigation_proposal(investigation_id)}
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


class ComparisonInput(Schema):
    baseline_id: str
    candidate_id: str
    pricing: PricingCatalog
    policy: ComparisonPolicy | None = None
    monthly_requests: int | None = Field(default=None, ge=0, strict=True)


class BaselineInput(Schema):
    artifact_id: str


class ScenarioInput(Schema):
    artifact_id: str
    pricing: PricingCatalog
    monthly_requests: int = Field(ge=0, strict=True)


@router.get("/ready")
def readiness():
    try:
        db.ready()
    except Exception as exc:
        raise HTTPException(status_code=503, detail="database unavailable") from exc
    return {"status": "ok"}


@router.get("/gateway")
def gateway_status():
    from .investigation_worker import gateway_headers
    url = os.environ.get("GATEWAY_URL", "http://bifrost:8080").rstrip("/")
    public_url = os.environ.get("BIFROST_PUBLIC_URL")
    if not public_url and os.environ.get("COSTGUARD_DEMO") != "1":
        public_url = "http://localhost:8080"
    try:
        with httpx.Client(timeout=3, headers=gateway_headers()) as client:
            response = client.get(f"{url}/v1/models")
            response.raise_for_status()
            models = response.json().get("data", [])
        raw_ids = [m.get("id") for m in models if isinstance(m, dict) and m.get("id")]
        is_mock_direct = {"echo", "analyst"}.issubset(set(raw_ids))
        display_models = [f"costguard-mock/{mid}" if is_mock_direct and "/" not in mid else mid for mid in raw_ids]
        return {
            "status": "connected",
            "mode": "mock-direct" if is_mock_direct else "bifrost",
            "gateway_url": url,
            "models": display_models,
            "settings_url": public_url,
        }
    except (httpx.HTTPError, ValueError):
        return {
            "status": "unavailable",
            "mode": "mock-direct" if os.environ.get("COSTGUARD_DEMO") == "1" else "bifrost",
            "gateway_url": url,
            "models": [],
            "settings_url": public_url,
        }


@router.post("/suites")
def put_suite(spec: ExperimentSpec):
    return {"suite_id": db.save_suite(spec)}


@router.get("/suites")
def suites():
    return db.list_suites()


@router.get("/suites/{suite_id}")
def suite(suite_id: str):
    result = db.get_suite(suite_id)
    if result is None:
        raise HTTPException(404, "suite not found")
    return result


@router.post("/artifacts")
def import_run(artifact: ExecutionArtifact):
    try:
        artifact_id, created = db.import_artifact(artifact)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"artifact_id": artifact_id, "created": created}


@router.get("/artifacts")
def artifacts():
    return db.list_artifacts()


@router.get("/artifacts/{artifact_id}")
def artifact(artifact_id: str):
    result = db.get_artifact(artifact_id)
    if result is None:
        raise HTTPException(404, "artifact not found")
    return result


@router.put("/baselines/{suite_id}")
def promote_baseline(suite_id: str, data: BaselineInput):
    try:
        db.set_baseline(suite_id, data.artifact_id)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"suite_id": suite_id, "artifact_id": data.artifact_id}


@router.get("/baselines/{suite_id}")
def baseline(suite_id: str):
    artifact_id = db.get_baseline(suite_id)
    if artifact_id is None:
        raise HTTPException(404, "baseline not found")
    return {"suite_id": suite_id, "artifact_id": artifact_id}


@router.post("/jobs")
def start_job(spec: ExperimentSpec):
    return {"job_id": db.create_job(spec)}


@router.get("/jobs")
def jobs():
    return db.list_jobs()


@router.get("/jobs/{job_id}")
def job(job_id: str):
    result = db.get_job(job_id)
    if result is None:
        raise HTTPException(404, "job not found")
    return result


@router.post("/jobs/{job_id}/cancel")
def cancel(job_id: str):
    if not db.cancel_job(job_id):
        raise HTTPException(409, "job not active or not found")
    return {"job_id": job_id, "state": "cancelled"}


@router.post("/comparisons")
def compare_saved(data: ComparisonInput):
    left = db.get_artifact(data.baseline_id)
    right = db.get_artifact(data.candidate_id)
    if left is None or right is None:
        raise HTTPException(404, "baseline or candidate artifact not found")
    report = compare_artifacts(left, right, data.pricing, data.policy, data.monthly_requests)
    request_payload = json.loads(data.model_dump_json())
    report_payload = json.loads(report.model_dump_json())
    report_id = db.save_comparison(data.baseline_id, data.candidate_id, request_payload, report_payload)
    return {"id": report_id, "report": report_payload}


@router.get("/comparisons")
def comparisons():
    return db.list_comparisons()


@router.get("/comparisons/{report_id}")
def comparison(report_id: str):
    result = db.get_comparison(report_id)
    if result is None:
        raise HTTPException(404, "comparison not found")
    return result


@router.post("/scenarios")
def scenario(data: ScenarioInput):
    saved = db.get_artifact(data.artifact_id)
    if saved is None:
        raise HTTPException(404, "artifact not found")
    if (any(case.status != "ok" for case in saved.cases)
            or any(call.usage_source in {"missing", "estimated"}
                   for case in saved.cases for call in case.calls)):
        return {"status": "inconclusive", "reason": "failed cases or unobserved usage"}
    original = [case_cost(case, saved.pricing) for case in saved.cases]
    hypothetical = [case_cost(case, data.pricing) for case in saved.cases]
    if any(cost is None for cost in original + hypothetical):
        return {"status": "inconclusive", "reason": "missing usage or pricing"}
    metric = _compare(_mean(original), _mean(hypothetical), Decimal("0.00000001"))
    monthly = _compare(_mean(original) * data.monthly_requests,
                       _mean(hypothetical) * data.monthly_requests,
                       Decimal("0.00000001"))
    return {"status": "hypothetical", "cost_per_request_usd": metric,
            "monthly_cost_usd": monthly, "pricing_versions": [saved.pricing.version, data.pricing.version],
            "assumption": "Observed usage and execution behavior remain unchanged; quality and latency are not predicted."}


class ChatInput(Schema):
    messages: list[dict[str, str]]
    model: str | None = None
    provider: str | None = None
    temperature: float = 0.2
    max_tokens: int = 1024


@router.post("/llm/chat")
def llm_chat(data: ChatInput):
    res = default_llm_client.chat_completion(
        messages=data.messages,
        model=data.model,
        provider=data.provider,
        temperature=data.temperature,
        max_tokens=data.max_tokens,
    )
    return res.to_dict()


@router.get("/observability/traces")
def get_traces(limit: int = 50, status: str | None = None):
    return {"traces": tracer.list_traces(limit=limit, status=status)}


@router.get("/observability/traces/{trace_id}")
def get_trace(trace_id: str):
    trace = tracer.get_trace(trace_id)
    if trace is None:
        raise HTTPException(404, "trace not found")
    return trace


@router.get("/observability/metrics")
def get_observability_metrics():
    return tracer.get_metrics()


@router.get("/observability/otel")
def get_otel_export():
    return tracer.export_otel()
