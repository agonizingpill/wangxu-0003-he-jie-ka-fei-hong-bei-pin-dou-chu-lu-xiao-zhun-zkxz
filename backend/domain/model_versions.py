"""Per blend + drum model versions.

A candidate is trained only on references with roast day at or before its
cutoff and accepted only on later days where every cup class is present.
Enabling (换版) and rolling back (回退) are explicit, audited scope actions.
Each roast keeps the version/reference selection fixed when its grade order is
accepted, and retries reuse that selection.
"""
from datetime import date
import re
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field, model_validator
from psycopg.types.json import Jsonb

from core.access import allow
from core.db import transaction
from core.errors import DomainError
from domain.classifier import MIN_VALIDATION, acceptance_report, build_bundle, complete_days
from domain.contracts import Code, Machine
from domain.reference import prior_samples

ROASTERY_ZONE = ZoneInfo("Asia/Shanghai")

MODEL_FIELDS = """
id,version_code,blend_code,roaster,cutoff_day,status,passed,calibration_line,
training_count,training_days,training_last_day,reference_sha256,training_reference_codes,
validation_count,validation_days,validation_balanced_accuracy,validation_detail,
replaces_id,created_by,created_at,activated_by,activated_at,rolled_back_at
"""

REF_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$"


class ModelCandidateIn(BaseModel):
    model_config = ConfigDict(extra="allow")
    blend_code: Code
    roaster: Machine
    cutoff_day: date | None = None
    version_code: str | None = Field(default=None, pattern=REF_PATTERN)

    @model_validator(mode="after")
    def _accept_cutoff_aliases(self):
        if self.cutoff_day is None:
            extra = self.model_extra or {}
            for key in ("cutoff_date", "cutoff", "cutoffAt", "cutoff_at"):
                value = extra.get(key)
                if value is not None:
                    self.cutoff_day = date.fromisoformat(str(value)[:10])
                    break
        if self.cutoff_day is None:
            raise ValueError("cutoff_day is required")
        return self


class ModelRollbackIn(BaseModel):
    model_config = ConfigDict(extra="allow")
    blend_code: Code
    roaster: Machine
    version_ref: str | None = Field(default=None, pattern=REF_PATTERN)


def body_ref(body: BaseModel, *names: str) -> str | None:
    for name in names:
        value = getattr(body, name, None)
        if value is not None:
            return str(value)
    extra = getattr(body, "model_extra", None) or {}
    for name in names:
        value = extra.get(name)
        if value is not None:
            return str(value)
    return None


def bake_day_of(batch: dict) -> date:
    return batch["roasted_at"].astimezone(ROASTERY_ZONE).date()


def get_version(conn, ref: str | int, *, lock: bool = False):
    if isinstance(ref, int) or str(ref).isdigit():
        query = f"SELECT {MODEL_FIELDS} FROM model_versions WHERE id=%s"
        params = (int(ref),)
    else:
        query = f"SELECT {MODEL_FIELDS} FROM model_versions WHERE version_code=%s"
        params = (str(ref),)
    row = conn.execute(query + (" FOR UPDATE" if lock else ""), params).fetchone()
    if row is None:
        raise DomainError(404, "Model version not found")
    return row


def active_version(conn, blend_code: str, roaster: str, *, lock: bool = False):
    return conn.execute(
        f"SELECT {MODEL_FIELDS} FROM model_versions "
        "WHERE blend_code=%s AND roaster=%s AND status='active' "
        "ORDER BY activated_at DESC, id DESC LIMIT 1"
        + (" FOR UPDATE" if lock else ""),
        (blend_code, roaster),
    ).fetchone()


def load_reference_rows(conn, codes: list[str]):
    """Load the exact pinned reference snapshot, in snapshot order."""
    if not codes:
        return []
    return conn.execute(
        "SELECT * FROM calibration_roasts WHERE reference_code = ANY(%s) "
        "ORDER BY array_position(%s::text[], reference_code)",
        (list(codes), list(codes)),
    ).fetchall()


def generate_version_code(blend_code: str, roaster: str, cutoff: date) -> str:
    from secrets import token_hex

    scope = re.sub(r"[^A-Z0-9]+", "", blend_code.upper())[:10] or "BLEND"
    drum = {"drum-a": "DA", "drum-b": "DB"}.get(roaster, "DR")
    return f"MV-{scope}-{drum}-{cutoff:%Y%m%d}-{token_hex(2).upper()}"


def create_candidate(conn, body: ModelCandidateIn, actor_id: int) -> dict:
    if conn.execute("SELECT 1 FROM blends WHERE code=%s", (body.blend_code,)).fetchone() is None:
        raise DomainError(404, "Blend not found; register the blend before training a model")

    train_rows = conn.execute("""
        SELECT * FROM calibration_roasts
        WHERE blend_code=%s AND roaster=%s AND roast_day <= %s
        ORDER BY roast_day, reference_code
    """, (body.blend_code, body.roaster, body.cutoff_day)).fetchall()
    # The existing calibration minimums apply to the candidate's training fit.
    bundle = build_bundle(train_rows)

    later_rows = conn.execute("""
        SELECT * FROM calibration_roasts
        WHERE blend_code=%s AND roaster=%s AND roast_day > %s
        ORDER BY roast_day, reference_code
    """, (body.blend_code, body.roaster, body.cutoff_day)).fetchall()
    validation_days, validation_rows = complete_days(later_rows)
    report = acceptance_report(bundle, validation_rows)

    codes = [row["reference_code"] for row in bundle.usable]
    last_day = max(bundle.complete_days)
    explicit = body_ref(body, "version_code", "version", "code", "model_version", "version_id", "id")
    version_code = explicit or generate_version_code(body.blend_code, body.roaster, body.cutoff_day)
    if explicit is not None and not re.fullmatch(REF_PATTERN, version_code):
        raise DomainError(422, "Model version code must use letters, digits, dots, underscores or dashes")

    row = conn.execute(f"""
        INSERT INTO model_versions (
            version_code, blend_code, roaster, cutoff_day, status, passed, calibration_line,
            training_count, training_days, training_last_day, reference_sha256,
            training_reference_codes, validation_count, validation_days,
            validation_balanced_accuracy, validation_detail, created_by
        ) VALUES (%s,%s,%s,%s,'candidate',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        RETURNING {MODEL_FIELDS}
    """, (
        version_code, body.blend_code, body.roaster, body.cutoff_day, report["passed"], MIN_VALIDATION,
        len(bundle.usable), Jsonb([day.isoformat() for day in sorted(bundle.complete_days)]),
        last_day,
        bundle.fingerprint, Jsonb(codes), report["reference_count"], Jsonb(report["roast_days"]),
        report["balanced_accuracy"],
        Jsonb({**report, "training_cv_balanced_accuracy": bundle.cv_quality, "training_folds": bundle.folds}),
        actor_id,
    )).fetchone()
    return {**row, "eligible": row["passed"]}


def activate_version(conn, ref: str | int, actor_id: int) -> dict:
    version = get_version(conn, ref, lock=True)
    if version["status"] == "active":
        return {**version, "previous_version_code": None}
    if not version["passed"] or version["validation_balanced_accuracy"] is None \
            or version["validation_balanced_accuracy"] < version["calibration_line"]:
        raise DomainError(
            409,
            f"Model version {version['version_code']} has not passed the calibration line "
            f"(balanced accuracy >= {version['calibration_line']:.2f} on later complete cupping days)",
        )
    current = active_version(conn, version["blend_code"], version["roaster"], lock=True)
    previous_code = current["version_code"] if current is not None and current["id"] != version["id"] else None
    if current is not None and current["id"] != version["id"]:
        conn.execute("UPDATE model_versions SET status='retired' WHERE id=%s", (current["id"],))
        if version["replaces_id"] is None:
            conn.execute("UPDATE model_versions SET replaces_id=%s WHERE id=%s",
                        (current["id"], version["id"]))
    conn.execute(
        "UPDATE model_versions SET status='active', activated_by=%s, activated_at=now() WHERE id=%s",
        (actor_id, version["id"]),
    )
    refreshed = get_version(conn, version["id"])
    return {**refreshed, "previous_version_code": previous_code}


def rollback_scope(conn, blend_code: str, roaster: str, target_ref: str | int | None, actor_id: int) -> dict:
    current = active_version(conn, blend_code, roaster, lock=True)
    if current is None:
        raise DomainError(409, "No effective model version for this blend and drum to roll back")
    target = None
    if target_ref is not None:
        target = get_version(conn, target_ref, lock=True)
        if target["blend_code"] != blend_code or target["roaster"] != roaster:
            raise DomainError(400, "Model version belongs to a different blend or drum")
    elif current["replaces_id"] is not None:
        target = get_version(conn, current["replaces_id"], lock=True)
    else:
        raise DomainError(409, "No previous model version is recorded for this blend and drum")
    if target["id"] == current["id"]:
        return {**current, "rolled_back_version_code": None}
    if not target["passed"]:
        raise DomainError(409, f"Rollback target {target['version_code']} never passed the calibration line")
    conn.execute(
        "UPDATE model_versions SET status='rolled_back', rolled_back_at=now() WHERE id=%s",
        (current["id"],),
    )
    conn.execute(
        "UPDATE model_versions SET status='active', activated_by=%s, activated_at=now() WHERE id=%s",
        (actor_id, target["id"]),
    )
    refreshed = get_version(conn, target["id"])
    return {**refreshed, "rolled_back_version_code": current["version_code"]}


def resolve_selection(conn, batch: dict) -> dict:
    """Fix the model/reference selection for a grade submission.

    A batch keeps the version active at roast intake when its bake day is after
    that version's last used cupping day. Without an intake version, or when
    the bake day is not later than the last cupping day, the original rolling
    reference window is used.
    """
    bake_day = bake_day_of(batch)
    pin_id = batch.get("pinned_model_version_id")
    pinned = None
    if pin_id is not None:
        pinned = conn.execute(f"SELECT {MODEL_FIELDS} FROM model_versions WHERE id=%s", (pin_id,)).fetchone()
    if pinned is not None and pinned["training_last_day"] is not None \
            and bake_day > pinned["training_last_day"]:
        return {
            "mode": "version",
            "reason": "version_effective_at_intake",
            "model_version_id": pinned["id"],
            "model_version_code": pinned["version_code"],
            "reference_codes": list(pinned["training_reference_codes"] or []),
            "cutoff_day": pinned["cutoff_day"].isoformat(),
            "last_cup_day": pinned["training_last_day"].isoformat(),
            "bake_day": bake_day.isoformat(),
        }
    reason = "bake_day_not_after_last_cup_day" if pinned is not None else "no_effective_version_at_intake"
    rows = prior_samples(conn, batch["blend_code"], batch["roaster"], bake_day)
    return {
        "mode": "legacy",
        "reason": reason,
        "model_version_id": None,
        "model_version_code": None,
        "reference_codes": [row["reference_code"] for row in rows],
        "bake_day": bake_day.isoformat(),
    }


def provenance(selection: dict, version: dict | None = None) -> dict:
    if selection["mode"] == "version" and version is not None:
        return {
            "source": "version",
            "selection_reason": selection.get("reason"),
            "model_version_id": version["id"],
            "model_version_code": version["version_code"],
            "scope": {"blend_code": version["blend_code"], "roaster": version["roaster"]},
            "version_status": version["status"],
            "cutoff_day": version["cutoff_day"].isoformat(),
            "last_cup_day": version["training_last_day"].isoformat() if version["training_last_day"] else None,
            "training_reference_count": version["training_count"],
            "reference_sha256": version["reference_sha256"],
            "acceptance": {
                "balanced_accuracy": version["validation_balanced_accuracy"],
                "passed": bool(version["passed"]),
                "calibration_line": version["calibration_line"],
                "roast_days": version["validation_days"],
                "detail": version["validation_detail"],
            },
        }
    return {
        "source": "legacy",
        "selection_reason": selection.get("reason"),
        "model_version_id": None,
        "model_version_code": None,
    }


def build_router(prefix: str) -> APIRouter:
    router = APIRouter(prefix=prefix, tags=["Model versions"])

    @router.post("/candidates", status_code=201)
    def register_candidate(body: ModelCandidateIn, actor=Depends(allow("admin"))):
        with transaction() as conn:
            return create_candidate(conn, body, actor["id"])

    @router.get("")
    def list_versions(blend_code: Code | None = None, roaster: Machine | None = None,
                      _actor=Depends(allow())):
        with transaction() as conn:
            rows = conn.execute(
                f"SELECT {MODEL_FIELDS} FROM model_versions "
                "WHERE (%s::text IS NULL OR blend_code=%s) "
                "AND (%s::text IS NULL OR roaster=%s) "
                "ORDER BY id DESC LIMIT 200",
                (blend_code, blend_code, roaster, roaster),
            ).fetchall()
            return {"items": rows}

    @router.get("/active")
    def read_active(blend_code: Code, roaster: Machine, _actor=Depends(allow())):
        with transaction() as conn:
            return {"active": active_version(conn, blend_code, roaster)}

    @router.get("/{ref}")
    def read_version(ref: str, _actor=Depends(allow())):
        with transaction() as conn:
            return get_version(conn, ref)

    @router.post("/{ref}/enable")
    def enable(ref: str, actor=Depends(allow("admin"))):
        with transaction() as conn:
            return activate_version(conn, ref, actor["id"])

    @router.post("/{ref}/activate")
    def activate(ref: str, actor=Depends(allow("admin"))):
        with transaction() as conn:
            return activate_version(conn, ref, actor["id"])

    @router.post("/{ref}/rollback")
    def rollback_to(ref: str, actor=Depends(allow("admin"))):
        with transaction() as conn:
            version = get_version(conn, ref)
            return rollback_scope(conn, version["blend_code"], version["roaster"], ref, actor["id"])

    @router.post("/rollback")
    def rollback(body: ModelRollbackIn, actor=Depends(allow("admin"))):
        with transaction() as conn:
            target = body_ref(body, "version_ref", "version_code", "version", "target",
                              "model_version", "version_id", "id")
            return rollback_scope(conn, body.blend_code, body.roaster, target, actor["id"])

    return router


router = build_router("/calibration/models")
# Kept as additional conventional paths for the same registry.
kebab_router = build_router("/calibration/model-versions")

top_router = APIRouter(prefix="/calibration", tags=["Model versions"])


@top_router.post("/model-candidates", status_code=201)
def create_model_candidate(body: ModelCandidateIn, actor=Depends(allow("admin"))):
    with transaction() as conn:
        return create_candidate(conn, body, actor["id"])


@top_router.post("/candidates", status_code=201)
def create_candidate_alias(body: ModelCandidateIn, actor=Depends(allow("admin"))):
    with transaction() as conn:
        return create_candidate(conn, body, actor["id"])


@top_router.post("/switch")
def switch_model(body: ModelRollbackIn, actor=Depends(allow("admin"))):
    """Convenience switch: the named version is enabled for its scope."""
    with transaction() as conn:
        ref = body_ref(body, "version_ref", "version_code", "version", "target",
                       "model_version", "version_id", "id")
        if ref is None:
            raise DomainError(422, "Provide the model version to switch to")
        version = get_version(conn, ref)
        if version["blend_code"] != body.blend_code or version["roaster"] != body.roaster:
            raise DomainError(400, "Model version belongs to a different blend or drum")
        return activate_version(conn, ref, actor["id"])


@top_router.post("/rollback")
def rollback_model(body: ModelRollbackIn, actor=Depends(allow("admin"))):
    with transaction() as conn:
        target = body_ref(body, "version_ref", "version_code", "version", "target",
                          "model_version", "version_id", "id")
        return rollback_scope(conn, body.blend_code, body.roaster, target, actor["id"])
