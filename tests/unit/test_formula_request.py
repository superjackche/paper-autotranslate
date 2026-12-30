import pytest

from paper_auto.engines.babeldoc import BabelDocEngineError, map_stage_capture
from tests.unit.test_engines import _event, _row, _stages

REFERENCE = "12] Doe, J. Scientific result. DOI: 10.1234/example. 2022."


def _formula_capture() -> tuple[dict, dict]:
    row = _row(1, "Nosteering2436.8")
    row["unicode"] = "No steering 2436.8"
    glyphs = row["source_content"][0]["StyledSourceText"]["value"]["characters"]
    translation = _row(1, "无转向 ")
    translation["unicode"] = "无转向 <b1>"
    translation["content"] = [{"TranslatedText": {"value": {"unicode": "无转向 "}}},
                              {"Formula": {"id": 0}}]
    translation["_formulas"] = [{"characters": glyphs[10:]}]
    translation["translation_outcome"] = {
        "Translated": {"path": "Ordinary", "formulas": [[0, {"Retained": {"occurrences": 1}}]]}}
    return row, translation


def _capture(row: dict, translation: dict, events: list[dict]):
    return map_stage_capture(_stages([row], [translation]), [(200, 800)], "a" * 64, events)


def test_formula_request_matches_only_its_own_call() -> None:
    row, translation = _formula_capture()
    events = [
        _event("No steering <b1>", "无转向 <b1>"),
        _event("No steering", "无转向"),
        {"status": "succeeded", "occurrences": [
            {"status": "succeeded", "source_sha256": "0" * 64, "target": "无转向 <b1>",
             "requested_model": "35B", "actual_model": "35B"}]},
    ]
    document = _capture(row, translation, events)
    assert document.segments[0]["kind"] == "body"
    assert document.translations[0]["target"] == "无转向 2436.8"
    assert document.translations[0]["actual_model"] == "35B"
    assert document.translations[0]["v5_provenance"]["source"] == "No steering <b1>"


def test_formula_request_ignores_whitespace_next_to_the_placeholder() -> None:
    row, translation = _formula_capture()
    row["unicode"] = "No steering2436.8"
    translation["unicode"] = "无转向<b1>"
    events = [_event("No steering<b1>", "无转向<b1>"), _event("No steering <b2>", "无转向 <b2>")]
    with pytest.raises(BabelDocEngineError):
        _capture(row, translation, events)
    document = _capture(row, translation, events[:1])
    assert document.translations[0]["target"] == "无转向 2436.8"


def test_delivered_target_carries_the_reinserted_formula() -> None:
    """The IR target must show what the page shows, not the pre-typeset text."""
    row, translation = _formula_capture()
    document = _capture(row, translation, [_event("No steering <b1>", "无转向 <b1>")])
    assert document.segments[0]["source"] == "No steering 2436.8"
    assert document.translations[0]["target"] == "无转向 2436.8"


def test_unresolvable_formula_id_keeps_the_flat_target() -> None:
    row, translation = _formula_capture()
    translation["content"] = [{"TranslatedText": {"value": {"unicode": "无转向 "}}},
                              {"Formula": {"id": 7}}]
    document = _capture(row, translation, [_event("No steering <b1>", "无转向 <b1>")])
    assert document.translations[0]["target"] == "无转向 "


def test_formula_request_with_conflicting_calls_is_rejected() -> None:
    row, translation = _formula_capture()
    events = [_event("No steering <b1>", "无转向 <b1>"), _event("No steering <b2>", "无操纵 <b2>")]
    with pytest.raises(BabelDocEngineError, match="conflicting models"):
        _capture(row, translation, events)


def test_reference_pieces_come_only_from_preserved_calls() -> None:
    row = _row(1, REFERENCE, outcome="Passthrough", target=REFERENCE)
    events = [
        {"source": "<b1>Doe, J. Scientific result. DOI: 10.1234/example. 2022.",
         "target": "<b1>Doe, J. Scientific result. DOI: 10.1234/example. 2022.",
         "status": "reference_preserved", "requested_model": "35B", "actual_model": None,
         "route_reason": "reference_preserved", "created_at": ""},
        _event("2.", "2."),
    ]
    document = map_stage_capture(_stages([row]), [(200, 800)], "a" * 64, events,
                                 (REFERENCE,), ref_start_page=1)
    assert document.segments[0]["kind"] == "reference"
    assert document.translations[0]["target"] == REFERENCE
    assert document.translations[0]["v5_provenance"]["status"] == "reference_preserved"


def _marker_variant_capture() -> tuple[dict, dict]:
    row = _row(1, "Example")
    row["unicode"] = "Example"
    translation = _row(1, "示例", target="示例")
    translation["unicode"] = "示例"
    return row, translation


def test_marker_variants_from_one_model_are_not_a_conflict() -> None:
    """Two paragraphs share the de-marked source; only one produced the delivery."""
    row, translation = _marker_variant_capture()
    events = [_event("Example", "示例"), _event("Example<b1>", "示例<b1>")]
    document = _capture(row, translation, events)
    assert document.translations[0]["target"] == "示例"
    assert document.translations[0]["actual_model"] == "35B"
    assert document.translations[0]["v5_provenance"]["source"] == "Example"


def test_two_models_producing_the_delivery_still_conflict() -> None:
    row, translation = _marker_variant_capture()
    events = [_event("Example", "示例", model="35B"), _event("Example", "示例", model="9B")]
    with pytest.raises(BabelDocEngineError) as error:
        _capture(row, translation, events)
    assert "conflicting models" in str(error.value)


def test_conflicting_outcomes_still_conflict() -> None:
    row, translation = _marker_variant_capture()
    events = [_event("Example", "示例"),
              {**_event("Example", "示例"), "status": "reference_preserved"}]
    with pytest.raises(BabelDocEngineError) as error:
        _capture(row, translation, events)
    assert "conflicting models" in str(error.value)
