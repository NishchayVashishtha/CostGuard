"""Local web interface for the complete experiment-to-report flow."""

import json
import os
from decimal import Decimal
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from . import db
from .observability import tracer

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.filters["money"] = lambda value: format(Decimal(str(value)), ".8f") if value is not None else "Unknown"
templates.env.globals["demo_mode"] = lambda: os.environ.get("COSTGUARD_DEMO") == "1"
root = Path(__file__).resolve().parent.parent


def _example_baseline() -> str:
    return (root / "examples" / "experiment_baseline.json").read_text(encoding="utf-8")


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    jobs = db.list_jobs()[:8]
    reports = db.list_comparisons()[:8]
    artifacts = db.list_artifacts()[:8]
    investigations = db.list_investigations()[:8]
    return templates.TemplateResponse(request, "dashboard.html", {
        "jobs": jobs,
        "reports": reports,
        "artifacts": artifacts,
        "investigations": investigations,
        "demo_enabled": os.environ.get("COSTGUARD_DEMO") == "1",
    })


@router.get("/connections", response_class=HTMLResponse)
def connections(request: Request):
    from .api import gateway_status
    gw = gateway_status()
    analyst = db.get_analyst_settings()
    return templates.TemplateResponse(request, "connections.html", {
        "gateway": gw,
        "analyst": analyst,
    })


@router.get("/observability", response_class=HTMLResponse)
def observability_page(request: Request):
    traces = tracer.list_traces(limit=25)
    metrics = tracer.get_metrics()
    return templates.TemplateResponse(request, "observability.html", {
        "traces": traces,
        "metrics": metrics,
    })


@router.get("/investigations", response_class=HTMLResponse)
def investigations_page(request: Request, report_id: str | None = None):
    reports = db.list_comparisons()
    analyst = db.get_analyst_settings()
    investigations = db.list_investigations()
    selected_report = report_id or (reports[0]["id"] if reports else "")
    return templates.TemplateResponse(request, "investigations.html", {
        "reports": reports,
        "selected_report": selected_report,
        "analyst": analyst,
        "investigations": investigations,
    })


@router.get("/investigations/{investigation_id}", response_class=HTMLResponse)
def investigation_page(request: Request, investigation_id: str):
    row = db.get_investigation(investigation_id)
    if row is None:
        raise HTTPException(404, "investigation not found")
    proposal_job = db.get_job(row["proposal_job_id"]) if row.get("proposal_job_id") else None
    return templates.TemplateResponse(request, "investigation.html", {
        "investigation": row,
        "proposal_job": proposal_job,
    })


@router.get("/experiments", response_class=HTMLResponse)
def experiments(request: Request):
    example = _example_baseline()
    jobs = db.list_jobs()[:20]
    suites = db.list_suites()
    return templates.TemplateResponse(request, "experiments.html", {
        "example": example,
        "jobs": jobs,
        "suites": suites,
    })


@router.get("/jobs/{job_id}", response_class=HTMLResponse)
def job_page(request: Request, job_id: str):
    job = db.get_job(job_id)
    if job is None:
        raise HTTPException(404, "job not found")
    return templates.TemplateResponse(request, "job.html", {"job": job})


@router.get("/reports", response_class=HTMLResponse)
def reports(request: Request):
    example = json.loads(_example_baseline())
    artifacts = db.list_artifacts()
    reps = db.list_comparisons()
    return templates.TemplateResponse(request, "reports.html", {
        "artifacts": artifacts,
        "reports": reps,
        "pricing": json.dumps(example["pricing"], indent=2),
    })


@router.get("/reports/{report_id}", response_class=HTMLResponse)
def report_page(request: Request, report_id: str):
    report = db.get_comparison(report_id)
    if report is None:
        raise HTTPException(404, "report not found")
    return templates.TemplateResponse(request, "report.html", {"saved": report})


@router.get("/artifacts/{artifact_id}", response_class=HTMLResponse)
def artifact_page(request: Request, artifact_id: str):
    art = db.get_artifact(artifact_id)
    if art is None:
        raise HTTPException(404, "artifact not found")
    return templates.TemplateResponse(request, "artifact.html", {"artifact": art})


@router.get("/scenarios", response_class=HTMLResponse)
def scenarios(request: Request):
    example = json.loads(_example_baseline())
    artifacts = db.list_artifacts()
    return templates.TemplateResponse(request, "scenarios.html", {
        "artifacts": artifacts,
        "pricing": json.dumps(example["pricing"], indent=2),
    })
