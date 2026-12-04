from contextlib import asynccontextmanager
import logging

from typing import Annotated

from fastapi import Depends, FastAPI, Query

from src.cache import client
from src.config import settings
from src.database import migrate, pool
from src.domain import contract
from src.enums import Role
from src.errors import configure_errors
from src.middleware import limit_body, request_context
from src.models import audit
from src.routes import auth, datasets, dispatch, reviews, runs
from src.security import require


@asynccontextmanager
async def lifespan(_app):
    settings.validate()
    pool.open(wait=True)
    try:
        migrate()
        if settings.seed_demo:
            from scripts.seed_demo import seed
            try:
                seed()
            except Exception:
                logging.getLogger(__name__).exception("Demo seed failed")
        yield
    finally:
        client.close()
        pool.close()


app = FastAPI(title=contract.TITLE, description=contract.WORKFLOW, version="1.0.0", lifespan=lifespan, docs_url=None, redoc_url=None)
configure_errors(app)
app.middleware("http")(limit_body)
app.middleware("http")(request_context)
for router in (auth.router, datasets.router, runs.router, reviews.router,
               dispatch.router, dispatch.alias_router):
    app.include_router(router, prefix="/api")


@app.get("/healthz", tags=["Operations"])
def health():
    with pool.connection() as conn:
        conn.execute("SELECT 1").fetchone()
    client.ping()
    return {"status": "healthy", "project": contract.SLUG, "postgres": "ready", "redis": "ready"}


@app.get("/api/workflow", tags=["Operations"])
def workflow():
    return {
        "project": contract.SLUG, "title": contract.TITLE, "method": contract.METHOD,
        "team": contract.TEAM, "workflow": contract.WORKFLOW, "downstream": contract.DOWNSTREAM,
        "resource": f"/api/{contract.RESOURCE}", "sample_file": contract.SAMPLE_FILE,
        "observation": contract.Observation.model_json_schema(),
        "parameters": contract.Parameters.model_json_schema(),
        "handoff_rule": contract.RULE, "handoff_route": "/api/runs/{run_id}/release/louver-stroke-replays",
        "collaborative_dispatch": {
            "rule": "主路丢帧时，用同台架两路共同拍到的帧仿射校准备路角度，再以校准后的备路读数补缺，"
                    "对全批重跑同一矩阵剖面检测；放行门槛仍为 holdout_p90_profile_distance <= 0.40。",
            "channel_values": {"main": "主路（缺省）", "backup": "备路"},
            "endpoints": {
                "repair": "POST /api/louver-frame-repairs",
                "repair_detail": "GET /api/louver-frame-repairs/{repair_id}",
                "main_measurements": "POST /api/louver-frame-repairs/{repair_id}/main-measurements",
                "measurements_by_dataset": "POST /api/louver-frame-measurements",
                "claim": "POST /api/louver-dispatch/orders",
                "orders": "GET /api/louver-dispatch/orders",
                "order_detail": "GET /api/louver-dispatch/orders/{order_id}",
                "receipt": "POST /api/louver-dispatch/orders/{order_id}/receipts",
                "board": "GET /api/louver-dispatch/board?dataset_id=&capacity=",
                "dispatch": "POST /api/louver-dispatch/dispatch",
                "ledger": "GET /api/louver-dispatch/ledger?dataset_id=",
            },
            "ordering": "补帧与领单并发时按 dispatch_ledger.seq 入账顺序裁定；回执以 (order_id, receipt_key) 幂等，重试不重复结单。",
            "invalidation": "已领段移位(shifted)或消失(disappeared)后原单仍接收 completed/cancelled 回执；"
                            "收到回执前该行程暂停再派(paused_cycles)，其他行程按最新重算结果交接。",
        },
    }


@app.get("/api/audit", tags=["Operations"])
def recent_audit(
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    _user=Depends(require(Role.REVIEWER)),
):
    with pool.connection() as conn:
        return audit.recent(conn, limit)
