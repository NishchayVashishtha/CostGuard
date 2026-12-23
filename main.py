import os
from contextlib import asynccontextmanager

from fastapi import FastAPI

from costguard import ComparisonReport, ComparisonRequest, compare_workloads
from costguard.api import router
from costguard.web import router as web_router


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if os.environ.get("COSTGUARD_DEMO") == "1":
        from costguard.demo_seed import seed_observability_traces
        seed_observability_traces()
    yield


app = FastAPI(
    title="CostGuard API",
    description="Economic regression analysis for AI workloads",
    lifespan=lifespan,
)
app.include_router(router)
app.include_router(web_router)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/compare", response_model=ComparisonReport)
def compare(request: ComparisonRequest) -> ComparisonReport:
    return compare_workloads(request)
