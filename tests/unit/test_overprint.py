from copy import deepcopy

import pytest

from paper_auto.engines.babeldoc import map_stage_capture
from paper_auto.ir import IRValidationError
from tests.unit.test_engines import _event, _row, _stages


def test_distinct_paint_operations_preserve_both_captures() -> None:
    first = _row(1, "Labels", target="标签")
    first["render_order"] = 10
    first["origin"]["DocumentText"]["raw_layout_label"] = "fallback_line"
    second = deepcopy(first)
    second.update(id=2, render_order=20)

    def capture() -> list[dict]:
        doc = map_stage_capture(_stages([first, second]), [(200, 800)], "a" * 64,
                                [_event("Labels", "标签")])
        doc.validate()
        assert len(doc.translations) == 2
        return doc.segments

    a, b = capture()
    assert a["occurrence_id"] != b["occurrence_id"]
    assert a["segment_id"] == b["segment_id"]
    assert [a, b] == capture()
    second["render_order"] = 10
    with pytest.raises(IRValidationError):
        capture()
    second["render_order"] = 20
    second["content"] = _row(2, "Labels", target="其他")["content"]
    with pytest.raises(IRValidationError):
        capture()
