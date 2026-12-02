"""Stage one durable scoring job per sealed roast and expose its provenance.

The model/reference selection is fixed when the grade order is accepted and
carried in the job payload, so a failed score retries with exactly the model
or references the order was accepted with. Every sealed score records the
actual model version (or the original rolling method).
"""
from fastapi import APIRouter, Body, Depends
from pydantic import BaseModel, ConfigDict
from psycopg.types.json import Jsonb

from core.access import allow
from core.db import transaction
from core.errors import DomainError
from core.jobs import enqueue
from domain.batches import get_batch
from domain.classifier import MIN_SAMPLE_DAYS, train_and_grade
from domain.features import from_record
from domain.model_versions import (
    activate_version,
    get_version,
    load_reference_rows,
    provenance,
    resolve_selection,
    rollback_scope,
    bake_day_of,
)
from domain.reference import prior_samples
from domain.traces import get_trace

router = APIRouter(tags=["Roast grading"])
SCORE_FIELDS = (
    "batch_code,job_id,predicted_class,confidence,balanced_accuracy,"
    "evidence,model_version_id,model_version_code,scored_at"
)


class GradeSubmission(BaseModel):
    """Optional combined submission: name a version, possibly switching/rolling
    the scope in the same transaction as the grade request."""

    model_config = ConfigDict(extra="allow")
    model_version: str | int | None = None
    action: str | None = None

    def version_ref(self) -> str | int | None:
        if self.model_version is not None:
            return self.model_version
        extra = self.model_extra or {}
        for key in ("model_version_id", "version_code", "version_ref", "version", "version_id", "id"):
            if extra.get(key) is not None:
                return extra[key]
        return None


def read_score(conn, code: str):
    row = conn.execute(f"SELECT {SCORE_FIELDS} FROM roast_scores WHERE batch_code=%s", (code,)).fetchone()
    if row is None:
        raise DomainError(404, "A finished score is required")
    return row


def training_set(conn, batch):
    day = bake_day_of(batch)
    return prior_samples(conn, batch["blend_code"], batch["roaster"], day)


def _submitted_selection(conn, batch, body: GradeSubmission, actor: dict) -> dict:
    if actor["role"] != "admin":
        raise DomainError(403, "Choosing or switching the model version requires the quality-control admin")
    ref = body.version_ref()
    if ref is None and body.action == "rollback":
        rollback_scope(conn, batch["blend_code"], batch["roaster"], None, actor["id"])
        # The rollback just made a version active for the scope; grade that one.
        active = conn.execute(
            "SELECT id FROM model_versions WHERE blend_code=%s AND roaster=%s AND status='active'",
            (batch["blend_code"], batch["roaster"]),
        ).fetchone()
        if active is None:
            raise DomainError(409, "No effective model version after rollback")
        version_row = get_version(conn, active["id"])
        return _version_selection(version_row, "switch_or_rollback_with_grade")
    if ref is None:
        raise DomainError(422, "Provide model_version when submitting a model choice with the grade")
    version = get_version(conn, ref)
    if version["blend_code"] != batch["blend_code"] or version["roaster"] != batch["roaster"]:
        raise DomainError(400, "Model version belongs to a different blend or drum")
    if body.action == "activate" or body.action == "switch":
        activate_version(conn, version["id"], actor["id"])
        version = get_version(conn, version["id"])
    elif body.action == "rollback":
        rollback_scope(conn, batch["blend_code"], batch["roaster"], version["id"], actor["id"])
        version = get_version(conn, version["id"])
    elif body.action is not None:
        raise DomainError(422, "Grade action must be 'activate', 'rollback' or omitted")
    if not version["passed"] or version["validation_balanced_accuracy"] is None \
            or version["validation_balanced_accuracy"] < version["calibration_line"]:
        raise DomainError(409, "The named model version has not passed the calibration line")
    return _version_selection(version, "submitted_with_grade")


def _version_selection(version: dict, reason: str) -> dict:
    return {
        "mode": "version",
        "reason": reason,
        "model_version_id": version["id"],
        "model_version_code": version["version_code"],
        "reference_codes": list(version["training_reference_codes"] or []),
        "cutoff_day": version["cutoff_day"].isoformat(),
        "last_cup_day": version["training_last_day"].isoformat() if version["training_last_day"] else None,
        "bake_day": None,
    }


@router.post("/roasts/{code}/grade", status_code=202)
def request_grade(code: str, body: GradeSubmission | None = Body(default=None),
                  actor=Depends(allow("admin", "operator"))):
    with transaction() as conn:
        batch = get_batch(conn, code, lock=True)
        get_trace(conn, code)
        existing = conn.execute("SELECT 1 FROM roast_scores WHERE batch_code=%s", (code,)).fetchone()
        if existing:
            raise DomainError(409, "This roast already has a sealed model score")
        queued = conn.execute("""
            SELECT id,kind,status FROM jobs WHERE kind='roast_profile'
            AND payload->>'batch_code'=%s AND status='queued'
            """, (code,)).fetchone()
        if queued:
            return queued

        if body is not None and (body.version_ref() is not None or body.action):
            selection = _submitted_selection(conn, batch, body, actor)
        else:
            # A retry of a failed order reuses the selection frozen on its
            # original job; otherwise resolve from the intake pin and the
            # bake-day cutoff rule.
            previous = conn.execute("""
                SELECT payload FROM jobs WHERE kind='roast_profile'
                AND payload->>'batch_code'=%s AND status='failed'
                ORDER BY id DESC LIMIT 1
                """, (code,)).fetchone()
            previous_selection = (previous["payload"] or {}).get("selection") if previous else None
            selection = previous_selection or resolve_selection(conn, batch)

        if selection["mode"] == "legacy":
            samples = training_set(conn, batch)
            if len({row["roast_day"] for row in samples}) < MIN_SAMPLE_DAYS:
                raise DomainError(409, "No sufficient prior roast days for this recipe and drum")
        return enqueue(conn, "roast_profile", {"batch_code": code, "selection": selection})


@router.get("/roasts/{code}/score")
def grade_detail(code: str, _actor=Depends(allow())):
    with transaction() as conn:
        return read_score(conn, code)


def run_grade(conn, code: str, payload: dict | None = None):
    # Sealed probes and historical records are append-only. A committed score fixes this result.
    batch = get_batch(conn, code, lock=True)
    trace = get_trace(conn, code)
    job = conn.execute("""
        SELECT id,payload FROM jobs WHERE kind='roast_profile'
        AND payload->>'batch_code'=%s AND status='queued'
        """, (code,)).fetchone()
    if job is None:
        raise DomainError(409, "No queued grading job for this roast")

    selection = (payload or job["payload"] or {}).get("selection")
    if not selection:
        selection = resolve_selection(conn, batch)

    version_row = None
    if selection["mode"] == "version" and selection.get("model_version_id") is not None:
        version_row = get_version(conn, selection["model_version_id"])
        archive = load_reference_rows(conn, selection.get("reference_codes") or [])
    else:
        codes = selection.get("reference_codes") or []
        archive = load_reference_rows(conn, codes) if codes else training_set(conn, batch)

    result = train_and_grade(archive, from_record(trace))
    result["evidence"]["model_version"] = provenance(selection, version_row)

    model_version_id = version_row["id"] if version_row is not None else None
    model_version_code = version_row["version_code"] if version_row is not None else None
    conn.execute("""
        INSERT INTO roast_scores(batch_code,job_id,predicted_class,confidence,balanced_accuracy,evidence,
                                  model_version_id,model_version_code)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
        """, (code, job["id"], result["predicted_class"], result["confidence"],
              result["balanced_accuracy"], Jsonb(result["evidence"]),
              model_version_id, model_version_code),
    )
    return {
        "batch_code": code,
        "model_version_id": model_version_id,
        "model_version_code": model_version_code,
        **result,
    }
