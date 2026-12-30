import pytest

from tests.unit.test_model_lifecycle import (
    Reviewer, ReviewRejected, SEGMENT_ID, review_flagged, segment, translation, validator,
)


def test_repeat_review() -> None:
    reviewer = Reviewer({SEGMENT_ID: "accept"})
    row = translation(actual_model=None, quality_flags=["model_unverified"])
    other = dict(row, occurrence_id="b" * 64)
    segments = [segment(), segment(occurrence_id=other["occurrence_id"])]
    outcome = review_flagged([row, other], segments, reviewer, validator)
    assert len(reviewer.calls) == 1
    second = outcome.translations[1]
    evidence = second["v5_provenance"]["review_evidence"]
    assert evidence["occurrence_id"] == other["occurrence_id"]
    assert evidence["actual_model"] == reviewer.model
    assert second["actual_model"] == reviewer.model


def test_same_source_different_target_not_approved() -> None:
    reviewer = Reviewer({SEGMENT_ID: "accept"})
    row = translation(actual_model=None, quality_flags=["model_unverified"])
    other = dict(row, occurrence_id="b" * 64, target="能量为 9 MeV。")
    segments = [segment(), segment(occurrence_id=other["occurrence_id"])]
    with pytest.raises(ReviewRejected, match="review_input_conflict"):
        review_flagged([row, other], segments, reviewer, validator)


def test_legacy_receipts_require_exact_match(tmp_path) -> None:
    import json
    from paper_auto.job_runner import restore_repeat_evidence, _json_sha
    from tests.unit.test_model_lifecycle import SOURCE, TARGET, OCCURRENCE

    folder = tmp_path / "review-events"
    folder.mkdir()
    second = "b" * 64
    segments = [segment(), segment(occurrence_id=second)]
    first = dict(occurrence_id=OCCURRENCE, segment_id=SEGMENT_ID, status="succeeded",
                 provider="stepfun", actual_model="verified", requested_model="verified",
                 decision="accept", issues=[], latency_ms=10)
    duplicate = dict(first, occurrence_id=second, latency_ms=0)
    for event in (first, duplicate):
        (folder / (event["occurrence_id"] + ".json")).write_text(json.dumps(event))
    proof = dict(source=SOURCE, target=TARGET)
    rows = [
        translation(v5_provenance=dict(proof, review_evidence=first)),
        translation(occurrence_id=second, actual_model=None, v5_provenance=proof),
    ]
    saved = dict(status="passed", responses=[first, duplicate], translations=rows,
                 translations_sha256=_json_sha(rows))
    from copy import deepcopy
    from paper_auto.job_runner import _matches_review_checkpoint

    previous = deepcopy(saved)
    assert restore_repeat_evidence(tmp_path, saved, segments) == 1
    assert _matches_review_checkpoint(tmp_path, deepcopy(previous), segments, rows)
    changed = deepcopy(rows)
    changed[1]["target"] += "!"
    assert not _matches_review_checkpoint(tmp_path, deepcopy(previous), segments, changed)
    assert rows[1]["v5_provenance"]["review_evidence"] == duplicate
    rows[1]["v5_provenance"] = proof
    assert not restore_repeat_evidence(tmp_path, dict(saved, status="manual_review"), segments)
    assert not restore_repeat_evidence(tmp_path, saved, [segments[0], dict(segments[1], source="X")])
    (folder / (second + ".json")).write_text(json.dumps(dict(duplicate, decision="reject")))
    assert not _matches_review_checkpoint(tmp_path, previous, segments, changed)
    assert not restore_repeat_evidence(tmp_path, saved, segments)
