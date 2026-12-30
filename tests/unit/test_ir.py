import pytest

from paper_auto.ir import (
    CanonicalDocument,
    IRValidationError,
    artifact_record,
    geometry_occurrence_id,
    map_paperlocale,
    occurrence_id,
    read_jsonl,
    resolve_artifact,
    segment_id,
    validate_segment,
    validate_translation,
    verify_artifacts,
    write_json,
    write_jsonl,
)


def test_occurrence_uses_glyph_instances_not_text_hash(tmp_path):
    text = "Repeated paragraph"
    first = [[1, 10.0, 20.0, ord(c)] for c in text]
    second = [[1, 10.0, 40.0, ord(c)] for c in text]
    a = occurrence_id("a" * 64, first + first)
    b = occurrence_id("a" * 64, second)
    assert a != b
    assert occurrence_id("a" * 64, list(reversed(first))) == a
    assert segment_id(" A\r\nB ") == segment_id("A\nB")


def test_geometry_identity_is_page_sensitive():
    assert geometry_occurrence_id("a" * 64, 1, [0, 0, 10, 10], "x", "body") != geometry_occurrence_id(
        "a" * 64, 2, [0, 0, 10, 10], "x", "body")


def test_path_escape_and_symlink_escape(tmp_path):
    root = tmp_path / "job"
    root.mkdir()
    for path in ("../x", "/x", "a/../../x", "a\\x", "C:x"):
        with pytest.raises(IRValidationError):
            resolve_artifact(root, path)
    outside = tmp_path / "outside"
    outside.write_text("x")
    (root / "link").symlink_to(outside)
    with pytest.raises(IRValidationError):
        resolve_artifact(root, "link")


def test_bad_jsonl_and_duplicate_occurrence_fail(tmp_path):
    (tmp_path / "bad.jsonl").write_text('{"ok":1}\n{broken\n')
    with pytest.raises(IRValidationError, match="bad JSONL"):
        read_jsonl(tmp_path / "bad.jsonl")
    write_jsonl(tmp_path / "bad.jsonl", [{"ok": 1}, {"ok": 2}])
    assert len(read_jsonl(tmp_path / "bad.jsonl")) == 2
    row = {"schema_version": "1.0", "document_sha256": "a" * 64, "segment_id": segment_id("x"),
           "occurrence_id": "b" * 64, "kind": "body", "source": "x",
           "locations": [{"page": 1, "bbox": [0, 0, 1, 1], "frame_id": "b" * 64}],
           "protected_objects": [], "font_style": {}, "glossary_version": ""}
    validate_segment(row)
    with pytest.raises(IRValidationError, match="duplicate occurrence"):
        CanonicalDocument("a" * 64, [row, row]).validate()


def test_artifact_hash_mismatch_fails(tmp_path):
    path = tmp_path / "artifact.json"
    write_json(path, {"x": 1})
    record = artifact_record(tmp_path, "artifact.json")
    verify_artifacts(tmp_path, [record])
    path.write_text('{"x":2}')
    with pytest.raises(IRValidationError, match="mismatch"):
        verify_artifacts(tmp_path, [record])


def test_missing_actual_model_requires_unverified_flag():
    row = {"schema_version": "1.0", "document_sha256": "a" * 64, "occurrence_id": "b" * 64,
           "segment_id": segment_id("x"), "target": "译", "provider": "index",
           "requested_model": "35B", "actual_model": None, "route_reason": "missing",
           "validation_status": "passed", "quality_flags": [],
           "translation_sha256": sha256_file_text("译"), "updated_at": ""}
    with pytest.raises(IRValidationError, match="quality_flags|model_unverified"):
        validate_translation(row)
    row["quality_flags"] = ["model_unverified"]
    validate_translation(row)


def sha256_file_text(text):
    import hashlib
    return hashlib.sha256(text.encode()).hexdigest()


def test_paperlocale_mapping_keeps_duplicate_occurrences(tmp_path):
    plan = {"blocks": [], "groups": []}
    locations = []
    segments = []
    translations = []
    for index, y in enumerate((10, 40)):
        text = "Same text"
        block = {"id": f"block-{index}", "page": 1, "rect": [0, y, 100, y + 10], "kind": "body",
                 "text": text, "parts": [{"page": 1, "chars": [
                     {"text": c, "origin": [0, y]} for c in text]}]}
        plan["blocks"].append(block)
        plan["groups"].append([block["id"]])
        unit_id = f"unit-{index}"
        locations.append({"id": unit_id, "source": text,
                          "regions": [{"page": 1, "rect": block["rect"]}]})
        segments.append({"id": unit_id, "source": text})
        translations.append({"id": unit_id, "source": text, "target": "相同文本",
                             "provider": {"provider": "index", "model": "35B"}})
    write_json(tmp_path / "layout_plan.json", plan)
    write_json(tmp_path / "source_locations.json", locations)
    write_jsonl(tmp_path / "segments.jsonl", segments)
    write_jsonl(tmp_path / "translations.jsonl", translations)
    doc = map_paperlocale(tmp_path, "a" * 64)
    doc.validate()
    assert len(doc.segments) == 2
    assert len(doc.translations) == 2
    assert len({s["occurrence_id"] for s in doc.segments}) == 2
    assert len({s["segment_id"] for s in doc.segments}) == 1


def test_paperlocale_cross_page_group_is_one_occurrence_with_all_frames(tmp_path):
    source = "A paragraph spanning two pages"
    blocks = []
    for index, page in enumerate((1, 2)):
        blocks.append({"id": f"frame-{index}", "page": page, "rect": [10, 20, 100, 40],
                       "kind": "caption", "note_kind": "figure_note", "text": source,
                       "parts": [{"page": page, "chars": [
                           {"text": c, "origin": [10, 30]} for c in source]}]})
    write_json(tmp_path / "layout_plan.json", {"blocks": blocks,
               "groups": [[block["id"] for block in blocks]]})
    write_json(tmp_path / "source_locations.json", [{"id": "unit-1", "source": source,
               "regions": [{"page": block["page"], "rect": block["rect"]} for block in blocks]}])
    write_jsonl(tmp_path / "segments.jsonl", [{"id": "unit-1", "source": source}])
    write_jsonl(tmp_path / "translations.jsonl", [{"id": "unit-1", "source": source,
               "target": "跨页段落", "provider": {"provider": "index", "model": "35B"}}])
    doc = map_paperlocale(tmp_path, "a" * 64)
    doc.validate()
    assert len(doc.segments) == 1
    assert doc.segments[0]["kind"] == "figure_note"
    assert [location["page"] for location in doc.segments[0]["locations"]] == [1, 2]
    assert {location["frame_id"] for location in doc.segments[0]["locations"]} == {
        doc.segments[0]["occurrence_id"]}
    assert len(doc.translations) == 1


def test_paperlocale_mapping_matches_merged_list_frame(tmp_path):
    source = "• Vanilla configuration: applied directly to data."
    blocks = []
    for index, (y, text) in enumerate(
        ((91, "• Vanilla configuration:"), (103, "applied directly to data."))
    ):
        blocks.append(
            {
                "id": f"line-{index}",
                "page": 6,
                "rect": [307, y, 538, y + 10],
                "kind": "body",
                "text": text,
                "parts": [
                    {"page": 6, "chars": [{"text": char, "origin": [307, y + 8]} for char in text]}
                ],
            }
        )
    write_json(
        tmp_path / "layout_plan.json",
        {"blocks": blocks, "groups": [[block["id"] for block in blocks]]},
    )
    write_json(
        tmp_path / "source_locations.json",
        [
            {
                "id": "list-unit",
                "source": source,
                "regions": [{"page": 6, "rect": [307, 91, 538, 113]}],
            }
        ],
    )
    write_jsonl(tmp_path / "segments.jsonl", [{"id": "list-unit", "source": source}])
    write_jsonl(
        tmp_path / "translations.jsonl",
        [
            {
                "id": "list-unit",
                "source": source,
                "target": "• 原样配置：直接应用于数据。",
                "provider": {"provider": "index", "model": "35B"},
            }
        ],
    )
    document = map_paperlocale(tmp_path, "a" * 64)
    document.validate()
    assert len(document.segments) == 1
    assert document.segments[0]["paperlocale_segment_id"] == "list-unit"
    assert document.segments[0]["locations"][0]["bbox"] == [307, 91, 538, 113]
    assert document.translations[0]["occurrence_id"] == document.segments[0]["occurrence_id"]


def test_paperlocale_mapping_rejects_ambiguous_merged_frame(tmp_path):
    blocks = []
    for index, y in enumerate((91, 103)):
        blocks.append(
            {
                "id": f"line-{index}",
                "page": 1,
                "rect": [307, y, 538, y + 10],
                "kind": "body",
                "text": f"line {index}",
                "parts": [{"page": 1, "chars": [{"text": "x", "origin": [307, y + 8]}]}],
            }
        )
    write_json(
        tmp_path / "layout_plan.json",
        {"blocks": blocks, "groups": [[block["id"] for block in blocks]]},
    )
    write_json(
        tmp_path / "source_locations.json",
        [
            {"id": unit, "source": source, "regions": [{"page": 1, "rect": [307, 91, 538, 113]}]}
            for unit, source in (("first", "first source"), ("second", "second source"))
        ],
    )
    write_jsonl(
        tmp_path / "segments.jsonl",
        [
            {"id": "first", "source": "first source"},
            {"id": "second", "source": "second source"},
        ],
    )
    with pytest.raises(IRValidationError, match="no unique upstream provider source"):
        map_paperlocale(tmp_path, "a" * 64)

