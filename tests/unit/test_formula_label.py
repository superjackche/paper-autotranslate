import pytest

from paper_auto.engines.babeldoc import BabelDocEngineError, map_stage_capture
from tests.unit.test_engines import _event, _row, _stages


def test_retained_label_cannot_borrow_other_paragraph_models() -> None:
    row = _row(1, "(1)", outcome="Passthrough")
    left, right = [_row(1, ch)["source_content"][0] for ch in "()"]
    formula = _row(1, "𝟏")["source_content"][0]["StyledSourceText"]["value"]
    captured = dict(row, unicode="(1)", content=[left, {"Formula": {"id": 0}}, right],
                    _formulas=[formula])
    captured["translation_outcome"]["Passthrough"]["formulas"] = [
        [0, {"Retained": {"occurrences": 1}}]
    ]
    events = [_event("(<b1>)", "(<b1>)"), _event("<b1>(<b2>)", "<b1>(<b2>)")]
    stages = _stages([row], [captured])
    doc = map_stage_capture(stages, [(200, 800)], "a" * 64, events)
    assert doc.segments[0]["kind"] == "body"
    assert doc.translations[0]["target"] == "(1)"
    assert doc.translations[0]["actual_model"] is None
    assert "model_unverified" in doc.translations[0]["quality_flags"]
    captured["_formulas"] = [_row(1, "2")["source_content"][0]["StyledSourceText"]["value"]]
    with pytest.raises(BabelDocEngineError):
        map_stage_capture(stages, [(200, 800)], "a" * 64, events)
