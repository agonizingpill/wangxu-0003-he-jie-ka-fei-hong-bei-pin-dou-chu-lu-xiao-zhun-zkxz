"""Group-separated calibration and deterministic forest scoring."""
from collections import defaultdict
from dataclasses import dataclass
import hashlib
import json

from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import balanced_accuracy_score
from sklearn.model_selection import GroupKFold

from core.errors import DomainError
from domain.contracts import CupClass
from domain.features import FEATURE_NAMES, RoastFeatures, from_record

MIN_SAMPLE_DAYS = 3
MIN_REFERENCES_PER_DAY = 6
MIN_VALIDATION = 0.70
MIN_RELEASE_CONFIDENCE = 0.65
RANDOM_SEED = 89


def model():
    return RandomForestClassifier(
        n_estimators=72,
        max_depth=5,
        min_samples_leaf=2,
        class_weight="balanced",
        random_state=RANDOM_SEED,
        n_jobs=1,
    )


def complete_days(archive: list[dict]):
    """Return the days whose references cover every cup class, plus their rows."""
    daily_labels = defaultdict(set)
    for row in archive:
        daily_labels[row["roast_day"]].add(row["cup_class"])
    required = {classification.value for classification in CupClass}
    days = {day for day, labels in daily_labels.items() if labels == required}
    usable = [row for row in archive if row["roast_day"] in days]
    return days, usable


def _fingerprint(usable, groups, vectors, labels):
    return hashlib.sha256(json.dumps(
        [(row["reference_code"], day, values, label)
         for row, day, values, label in zip(usable, groups, vectors, labels)],
        separators=(",", ":"),
    ).encode()).hexdigest()


@dataclass
class TrainingBundle:
    complete_days: set
    usable: list[dict]
    vectors: list[tuple]
    labels: list[str]
    groups: list[str]
    folds: list[dict]
    cv_quality: float
    fingerprint: str
    fitted: RandomForestClassifier


def build_bundle(archive: list[dict]) -> TrainingBundle:
    """Fit the deterministic forest on complete days and record grouped CV evidence."""
    days, usable = complete_days(archive)
    if len(days) < MIN_SAMPLE_DAYS or len(usable) < MIN_SAMPLE_DAYS * MIN_REFERENCES_PER_DAY:
        raise DomainError(409, "Need three prior roast days with all three cup classes and at least 18 references")

    vectors = [from_record(row).row() for row in usable]
    labels = [row["cup_class"] for row in usable]
    groups = [row["roast_day"].isoformat() for row in usable]
    cv = GroupKFold(n_splits=MIN_SAMPLE_DAYS)
    folds = []
    for train, test in cv.split(vectors, labels, groups):
        fitted = model().fit([vectors[i] for i in train], [labels[i] for i in train])
        predictions = fitted.predict([vectors[i] for i in test])
        folds.append({
            "test_days": sorted({groups[i] for i in test}),
            "balanced_accuracy": round(float(balanced_accuracy_score([labels[i] for i in test], predictions)), 5),
        })

    quality = sum(fold["balanced_accuracy"] for fold in folds) / len(folds)
    fitted = model().fit(vectors, labels)
    return TrainingBundle(
        complete_days=days,
        usable=usable,
        vectors=vectors,
        labels=labels,
        groups=groups,
        folds=folds,
        cv_quality=round(quality, 5),
        fingerprint=_fingerprint(usable, groups, vectors, labels),
        fitted=fitted,
    )


def acceptance_report(bundle: TrainingBundle, validation_rows: list[dict]) -> dict:
    """Score a candidate on later, complete cupping days it never trained on."""
    if not validation_rows:
        return {
            "reference_count": 0,
            "roast_days": [],
            "per_day": [],
            "balanced_accuracy": None,
            "passed": False,
            "line": MIN_VALIDATION,
            "reason": "No complete cupping day after the cutoff",
        }
    vectors = [from_record(row).row() for row in validation_rows]
    labels = [row["cup_class"] for row in validation_rows]
    predictions = bundle.fitted.predict(vectors)
    quality = float(balanced_accuracy_score(labels, predictions))
    per_day = []
    for day in sorted({row["roast_day"] for row in validation_rows}):
        indexes = [i for i, row in enumerate(validation_rows) if row["roast_day"] == day]
        day_labels = [labels[i] for i in indexes]
        day_predictions = [predictions[i] for i in indexes]
        per_day.append({
            "roast_day": day.isoformat(),
            "reference_count": len(indexes),
            "balanced_accuracy": round(float(balanced_accuracy_score(day_labels, day_predictions)), 5),
        })
    return {
        "reference_count": len(validation_rows),
        "roast_days": sorted({row["roast_day"].isoformat() for row in validation_rows}),
        "per_day": per_day,
        "balanced_accuracy": round(quality, 5),
        "passed": quality >= MIN_VALIDATION,
        "line": MIN_VALIDATION,
    }


def train_and_grade(archive: list[dict], trace: RoastFeatures):
    bundle = build_bundle(archive)
    probabilities = {str(label): round(float(weight), 5)
                     for label, weight in zip(bundle.fitted.classes_,
                                              bundle.fitted.predict_proba([trace.row()])[0])}
    predicted = max(probabilities, key=probabilities.get)
    return {
        "predicted_class": predicted,
        "confidence": probabilities[predicted],
        "balanced_accuracy": bundle.cv_quality,
        "evidence": {
            "model": "balanced random forest",
            "random_seed": RANDOM_SEED,
            "reference_count": len(bundle.usable),
            "roast_days": sorted(day.isoformat() for day in bundle.complete_days),
            "reference_sha256": bundle.fingerprint,
            "validation": bundle.folds,
            "probabilities": probabilities,
            "feature_values": trace.describe(),
            "feature_importance": {key: round(float(value), 5)
                                   for key, value in zip(FEATURE_NAMES, bundle.fitted.feature_importances_)},
            "meets_validation_threshold": bundle.cv_quality >= MIN_VALIDATION,
        },
    }
