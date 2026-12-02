from fastapi import APIRouter, Depends
from psycopg.types.json import Jsonb

from core.access import allow
from core.db import transaction
from core.errors import DomainError

router = APIRouter(tags=["Worker"])
JOB_FIELDS = "id, kind, status, result, error, created_at, completed_at"


def enqueue(conn, kind: str, payload: dict) -> dict:
    return conn.execute(
        "INSERT INTO jobs (kind,payload) VALUES (%s,%s) RETURNING id, kind, status",
        (kind, Jsonb(payload)),
    ).fetchone()


@router.get("/jobs/{job_id}")
def detail(job_id: int, _user=Depends(allow())):
    with transaction() as conn:
        row = conn.execute(
            f"SELECT {JOB_FIELDS} FROM jobs WHERE id=%s", (job_id,)
        ).fetchone()
    if row is None:
        raise DomainError(404, "Job not found")
    return row


@router.post("/jobs/{job_id}/retry", status_code=201)
def retry(job_id: int, _user=Depends(allow("admin", "operator"))):
    """Re-run a failed job with its original payload.

    For roast grading the payload carries the model/reference selection frozen
    when the grade order was accepted, so a retry never silently switches model
    or reference window.
    """
    with transaction() as conn:
        job = conn.execute(
            "SELECT id, kind, payload, status FROM jobs WHERE id=%s FOR UPDATE",
            (job_id,),
        ).fetchone()
        if job is None:
            raise DomainError(404, "Job not found")
        if job["status"] == "queued":
            return conn.execute(
                "SELECT id, kind, status FROM jobs WHERE id=%s", (job_id,)
            ).fetchone()
        if job["kind"] == "roast_profile":
            code = (job["payload"] or {}).get("batch_code")
            if code and conn.execute(
                "SELECT 1 FROM roast_scores WHERE batch_code=%s", (code,)
            ).fetchone():
                raise DomainError(409, "This roast already has a sealed model score")
            waiting = conn.execute("""
                SELECT id, kind, status FROM jobs WHERE kind='roast_profile'
                AND payload->>'batch_code'=%s AND status='queued'
                """, (code,)).fetchone()
            if waiting:
                return waiting
        return enqueue(conn, job["kind"], job["payload"])
