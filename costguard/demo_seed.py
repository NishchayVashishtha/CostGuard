"""Idempotent demo seeder for CostGuard (PostgreSQL + OpenTelemetry tracer).

Runs at container startup when COSTGUARD_DEMO=1 so every page renders real
persisted PostgreSQL rows and live OpenTelemetry waterfall spans immediately,
with zero paid API keys required.
"""

from __future__ import annotations

import json
import os
from decimal import Decimal
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import httpx

from . import db
from .economics import compare_artifacts
from .execution import Call, CaseExecution, ExecutionArtifact, ExperimentSpec, Step
from .investigation import AnalystSettings, EvidenceTools, investigate
from .models import ComparisonPolicy, ModelPrice, PricingCatalog
from .observability import tracer
from .rag_qa import CostGuardRAGBot

ROOT = Path(__file__).resolve().parent.parent
LIVE_KEY_ENVS = (
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GROQ_API_KEY",
    "OLLAMA_BASE_URL",
)


def _uuid(label: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"costguard-demo:{label}"))


def _build_mock_artifact(spec: ExperimentSpec, artifact_id: str, latency_ms: Decimal) -> ExecutionArtifact:
    """Build an ExecutionArtifact matching demo.mock_provider token accounting."""
    cases: list[CaseExecution] = []
    for idx, case_in in enumerate(spec.cases, start=1):
        prompt_tokens = len(spec.system_prompt.split()) + len(case_in.prompt.split())
        output_tokens = len(case_in.prompt.split())
        step_id = "model-1"
        case_lat = latency_ms + Decimal(idx * 3)
        cases.append(CaseExecution(
            case_id=case_in.case_id,
            status="ok",
            latency_ms=case_lat,
            steps=[Step(step_id=step_id, kind="model", name=spec.model, status="ok", latency_ms=case_lat)],
            calls=[Call(
                call_id=_uuid(f"{artifact_id}:{case_in.case_id}:call"),
                step_id=step_id,
                provider=spec.provider,
                model=spec.model,
                input_tokens=prompt_tokens,
                output_tokens=output_tokens,
                usage_source="gateway",
                status="ok",
                latency_ms=case_lat,
                attempt=1,
            )],
            quality_score=Decimal("1"),
            evaluator="exact:v1",
        ))
    return ExecutionArtifact(
        artifact_id=artifact_id,
        suite_id=spec.suite_id,
        name=spec.name,
        configuration={
            "kind": spec.kind,
            "provider": spec.provider,
            "model": spec.model,
            "system_prompt": spec.system_prompt,
            "limits": spec.limits.model_dump_json(),
        },
        pricing=spec.pricing,
        cases=cases,
    )


def _build_rag_artifacts() -> tuple[ExecutionArtifact, ExecutionArtifact]:
    """Build k=2 baseline vs k=8 candidate RAG artifacts matching demo_rag.py."""
    pricing = PricingCatalog(
        version="rag-pricing-2026",
        source="OpenAI / Claude reference pricing (demo)",
        entries=[ModelPrice(
            provider="openai-compatible",
            model="gpt-4o-mini",
            input_per_million_usd=Decimal("15"),
            output_per_million_usd=Decimal("60"),
        )],
    )
    baseline = ExecutionArtifact(
        artifact_id=_uuid("rag-baseline-k2"),
        suite_id="rag-codebase-qa",
        name="rag-pipeline-k2 (baseline)",
        configuration={
            "kind": "retrieval_qa",
            "provider": "openai-compatible",
            "model": "gpt-4o-mini",
            "top_k": "2",
            "system_prompt": "Answer concisely using the top 2 retrieved repository chunks.",
        },
        pricing=pricing,
        cases=[CaseExecution(
            case_id="codebase-qa-query",
            status="ok",
            latency_ms=Decimal("450"),
            steps=[
                Step(step_id="retrieval-1", kind="retrieval", name="semantic_retrieval_k2",
                     status="ok", latency_ms=Decimal("80"), tags={"top_k": "2", "retrieved_tokens": "500"}),
                Step(step_id="model-1", parent_step_id="retrieval-1", kind="model", name="gpt-4o-mini",
                     status="ok", latency_ms=Decimal("350")),
            ],
            calls=[Call(
                call_id=_uuid("rag-baseline-k2:call-1"),
                step_id="model-1",
                provider="openai-compatible",
                model="gpt-4o-mini",
                input_tokens=600,
                output_tokens=200,
                usage_source="gateway",
                status="ok",
                latency_ms=Decimal("350"),
                attempt=1,
            )],
            quality_score=Decimal("0.85"),
            evaluator="rag-eval:v1",
        )],
    )
    candidate = ExecutionArtifact(
        artifact_id=_uuid("rag-candidate-k8"),
        suite_id="rag-codebase-qa",
        name="rag-pipeline-k8 (candidate PR)",
        configuration={
            "kind": "retrieval_qa",
            "provider": "openai-compatible",
            "model": "gpt-4o-mini",
            "top_k": "8",
            "system_prompt": "Answer using the top 8 retrieved repository chunks with full surrounding context.",
        },
        pricing=pricing,
        cases=[CaseExecution(
            case_id="codebase-qa-query",
            status="ok",
            latency_ms=Decimal("1150"),
            steps=[
                Step(step_id="retrieval-1", kind="retrieval", name="semantic_retrieval_k8",
                     status="ok", latency_ms=Decimal("220"), tags={"top_k": "8", "retrieved_tokens": "2300"}),
                Step(step_id="model-1", parent_step_id="retrieval-1", kind="model", name="gpt-4o-mini",
                     status="ok", latency_ms=Decimal("910")),
            ],
            calls=[Call(
                call_id=_uuid("rag-candidate-k8:call-1"),
                step_id="model-1",
                provider="openai-compatible",
                model="gpt-4o-mini",
                input_tokens=2400,
                output_tokens=220,
                usage_source="gateway",
                status="ok",
                latency_ms=Decimal("910"),
                attempt=1,
            )],
            quality_score=Decimal("0.88"),
            evaluator="rag-eval:v1",
        )],
    )
    return baseline, candidate


def _save_job_if_missing(job_id: str, spec: ExperimentSpec, artifact_id: str) -> None:
    with db.session_scope() as session:
        if session.get(db.JobRow, job_id) is None:
            session.add(db.JobRow(
                id=job_id,
                state="completed",
                spec=json.loads(spec.model_dump_json()),
                progress=len(spec.cases),
                total=len(spec.cases),
                artifact_id=artifact_id,
            ))


def _save_comparison_deterministic(
    report_id: str,
    baseline_id: str,
    candidate_id: str,
    request_payload: dict,
    report_payload: dict,
) -> str:
    with db.session_scope() as session:
        if session.get(db.ComparisonRow, report_id) is None:
            session.add(db.ComparisonRow(
                id=report_id,
                baseline_id=baseline_id,
                candidate_id=candidate_id,
                request_payload=request_payload,
                report=report_payload,
            ))
    return report_id


def _run_seeded_investigation(
    saved: dict,
    baseline: ExecutionArtifact,
    candidate: ExecutionArtifact,
    source_spec: ExperimentSpec,
    analyst: AnalystSettings,
) -> dict:
    """Run the bounded investigator loop locally against demo.mock_provider.analyst_message."""
    from demo.mock_provider import analyst_message

    tools = EvidenceTools(saved, baseline, candidate, source_spec)

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        messages = body.get("messages", [])
        message = analyst_message(messages)
        prompt_tokens = sum(len(str(m.get("content", "")).split()) for m in messages)
        return httpx.Response(200, json={
            "id": "demo-seed-analyst",
            "object": "chat.completion",
            "model": analyst.model,
            "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls"}],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": 100,
                "total_tokens": prompt_tokens + 100,
            },
        })

    question = (
        "Diagnose the prompt token bloat regression in demo-suite and propose a "
        "concise system-prompt experiment that preserves quality."
    )
    with httpx.Client(base_url="http://mock-demo", transport=httpx.MockTransport(handle)) as client:
        result = investigate(question, analyst, tools, client)

    inv_id = _uuid("demo-suite-investigation")
    with db.session_scope() as session:
        if session.get(db.InvestigationRow, inv_id) is None:
            session.add(db.InvestigationRow(
                id=inv_id,
                report_id=saved["id"],
                state=result["state"],
                request={
                    "question": question,
                    "analyst": json.loads(analyst.model_dump_json()),
                    "source_spec": json.loads(source_spec.model_dump_json()),
                },
                result=json.loads(json.dumps(result, default=str)),
                error=result.get("error"),
                proposal_job_id=None,
                proposal_report_id=None,
            ))
    return {"investigation_id": inv_id, "state": result["state"]}


def seed_database() -> dict:
    """Idempotently seed PostgreSQL with real demo suites, artifacts, reports, and investigation."""
    analyst = AnalystSettings(
        provider="costguard-mock",
        model="analyst",
        pricing_version="mock-demo",
        input_per_million_usd=Decimal("0"),
        output_per_million_usd=Decimal("0"),
        max_calls=5,
        max_output_tokens=1200,
        timeout_seconds=60,
        stop_after_usd=Decimal("0.10"),
    )
    if db.get_analyst_settings() is None:
        db.save_analyst_settings(analyst)
    else:
        analyst = AnalystSettings.model_validate(db.get_analyst_settings())

    if db.list_artifacts() or db.list_comparisons():
        return {"seeded": False, "reason": "database already contains artifacts or comparisons"}

    # 1. Executable demo-suite (backed by demo.mock_provider + costguard.runner)
    baseline_spec = ExperimentSpec.model_validate_json(
        (ROOT / "examples" / "experiment_baseline.json").read_text(encoding="utf-8")
    )
    candidate_spec = ExperimentSpec.model_validate_json(
        (ROOT / "examples" / "experiment_candidate.json").read_text(encoding="utf-8")
    )
    db.save_suite(baseline_spec)

    base_art = _build_mock_artifact(baseline_spec, _uuid("demo-suite-baseline"), Decimal("42"))
    cand_art = _build_mock_artifact(candidate_spec, _uuid("demo-suite-candidate"), Decimal("68"))
    base_id, _ = db.import_artifact(base_art)
    cand_id, _ = db.import_artifact(cand_art)

    _save_job_if_missing(_uuid("demo-suite-job-baseline"), baseline_spec, base_id)
    _save_job_if_missing(_uuid("demo-suite-job-candidate"), candidate_spec, cand_id)
    db.set_baseline(baseline_spec.suite_id, base_id)

    demo_policy = ComparisonPolicy(
        max_cost_increase_percent=Decimal("10"),
        min_candidate_quality_score=Decimal("1"),
    )
    demo_report = compare_artifacts(
        base_art, cand_art, baseline_spec.pricing, demo_policy, monthly_requests=100000
    )
    demo_request = {
        "baseline_id": base_id,
        "candidate_id": cand_id,
        "pricing": json.loads(baseline_spec.pricing.model_dump_json()),
        "policy": json.loads(demo_policy.model_dump_json()),
        "monthly_requests": 100000,
    }
    demo_report_payload = json.loads(demo_report.model_dump_json())
    demo_report_id = _save_comparison_deterministic(
        _uuid("demo-suite-report"), base_id, cand_id, demo_request, demo_report_payload
    )
    saved_demo = {"id": demo_report_id, "request": demo_request, "report": demo_report_payload}

    inv_info = _run_seeded_investigation(saved_demo, base_art, cand_art, candidate_spec, analyst)

    # 2. RAG k=2 vs k=8 showcase (matches demo_rag.py and /observability traces)
    rag_base, rag_cand = _build_rag_artifacts()
    rag_base_id, _ = db.import_artifact(rag_base)
    rag_cand_id, _ = db.import_artifact(rag_cand)
    db.set_baseline(rag_base.suite_id, rag_base_id)

    rag_policy = ComparisonPolicy(
        max_cost_increase_percent=Decimal("25"),
        max_candidate_mean_latency_ms=Decimal("1000"),
    )
    rag_report = compare_artifacts(
        rag_base, rag_cand, rag_base.pricing, rag_policy, monthly_requests=250000
    )
    rag_request = {
        "baseline_id": rag_base_id,
        "candidate_id": rag_cand_id,
        "pricing": json.loads(rag_base.pricing.model_dump_json()),
        "policy": json.loads(rag_policy.model_dump_json()),
        "monthly_requests": 250000,
    }
    rag_report_id = _save_comparison_deterministic(
        _uuid("rag-codebase-qa-report"),
        rag_base_id,
        rag_cand_id,
        rag_request,
        json.loads(rag_report.model_dump_json()),
    )

    return {
        "seeded": True,
        "demo_report_id": demo_report_id,
        "demo_report_status": demo_report.status,
        "rag_report_id": rag_report_id,
        "rag_report_status": rag_report.status,
        "investigation_id": inv_info["investigation_id"],
        "investigation_state": inv_info["state"],
    }


def seed_observability_traces() -> int:
    """Populate the in-memory tracer with real CostGuardRAGBot waterfall spans."""
    existing = tracer.list_traces(limit=100)
    if any(t.get("name") == "rag_codebase_qa" for t in existing):
        return 0

    bot = CostGuardRAGBot(repo_root=ROOT)
    # Never trigger paid external API calls automatically during startup seeding.
    has_live_key = any(os.environ.get(k) for k in LIVE_KEY_ENVS)
    seed_provider = "simulator" if (has_live_key or os.environ.get("COSTGUARD_DEMO") == "1") else None

    questions = [
        ("How does CostGuard gate economic regressions in CI/CD pipelines?", 2),
        ("What are the valid step kinds in execution traces?", 2),
    ]
    for question, top_k in questions:
        bot.ask(question, top_k=top_k, provider=seed_provider)
    return len(questions)


def main() -> None:
    if os.environ.get("COSTGUARD_DEMO", "1") == "0":
        print(json.dumps({"seeded": False, "reason": "COSTGUARD_DEMO=0"}))
        return
    result = seed_database()
    traces_added = seed_observability_traces()
    result["traces_added"] = traces_added
    print(json.dumps(result))


if __name__ == "__main__":
    main()
