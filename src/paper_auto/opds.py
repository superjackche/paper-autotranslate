"""Open-standard catalog & citation metadata exporters (OPDS 1.2 Atom/XML + CSL-JSON).

Allows any OPDS-compatible reader (KOReader, Readest, Thorium, Calibre, KyBook,
Panels, etc.) to browse, search, and download translated PDFs without coupling
to Zotero.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Iterable, Mapping
from urllib.parse import quote

ATOM_NS = "http://www.w3.org/2005/Atom"
OPDS_NS = "http://opds-spec.org/2010/catalog"
DC_NS = "http://purl.org/dc/terms/"

ET.register_namespace("", ATOM_NS)
ET.register_namespace("opds", OPDS_NS)
ET.register_namespace("dc", DC_NS)


def _iso(value: datetime | str | None) -> str:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, str) and value:
        return value
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_csl_json(entry: Mapping[str, object]) -> dict[str, object]:
    """Build a standard CSL-JSON citation record for a translated document."""
    job_id = str(entry["job_id"])
    title = str(entry.get("title") or entry.get("source_key") or job_id[:12])
    created = _iso(entry.get("created_at"))
    year = int(created[:4]) if len(created) >= 4 and created[:4].isdigit() else None
    record: dict[str, object] = {
        "id": job_id,
        "type": "article",
        "title": title,
        "language": "zh-CN",
        "note": f"Paper AutoTranslate job={job_id} engine={entry.get('engine', '')}",
    }
    if year is not None:
        record["issued"] = {"date-parts": [[year]]}
    if entry.get("source_sha256"):
        record["source_sha256"] = str(entry["source_sha256"])
    return record


def build_opds_feed(
    entries: Iterable[Mapping[str, object]],
    *,
    base_url: str = "",
    feed_title: str = "Paper AutoTranslate Library",
    query: str | None = None,
) -> bytes:
    """Render an OPDS 1.2 Acquisition Feed (Atom XML) for translated papers."""
    base = base_url.rstrip("/")
    needle = (query or "").strip().casefold()

    filtered = []
    for item in entries:
        title = str(item.get("title") or item.get("source_key") or str(item["job_id"])[:12])
        if needle and needle not in title.casefold() and needle not in str(item["job_id"]).casefold():
            continue
        filtered.append((title, item))

    feed = ET.Element(f"{{{ATOM_NS}}}feed")
    ET.SubElement(feed, f"{{{ATOM_NS}}}id").text = "urn:paper-autotranslate:opds:all"
    ET.SubElement(feed, f"{{{ATOM_NS}}}title").text = (
        f"{feed_title} (search: {query})" if needle else feed_title
    )
    updated_ts = _iso(filtered[0][1].get("updated_at") or filtered[0][1].get("created_at")) if filtered else _iso(None)
    ET.SubElement(feed, f"{{{ATOM_NS}}}updated").text = updated_ts

    self_href = f"{base}/opds" + (f"?q={quote(query)}" if needle else "")
    ET.SubElement(
        feed,
        f"{{{ATOM_NS}}}link",
        {
            "rel": "self",
            "href": self_href,
            "type": "application/atom+xml;profile=opds-catalog;kind=acquisition",
        },
    )
    ET.SubElement(
        feed,
        f"{{{ATOM_NS}}}link",
        {
            "rel": "start",
            "href": f"{base}/opds",
            "type": "application/atom+xml;profile=opds-catalog;kind=acquisition",
        },
    )

    for title, item in filtered:
        job_id = str(item["job_id"])
        entry = ET.SubElement(feed, f"{{{ATOM_NS}}}entry")
        ET.SubElement(entry, f"{{{ATOM_NS}}}id").text = f"urn:paper-autotranslate:job:{job_id}"
        ET.SubElement(entry, f"{{{ATOM_NS}}}title").text = title
        ET.SubElement(entry, f"{{{ATOM_NS}}}updated").text = _iso(
            item.get("updated_at") or item.get("created_at")
        )
        ET.SubElement(entry, f"{{{DC_NS}}}language").text = "zh-CN"
        models = ", ".join(str(m) for m in (item.get("models") or ()))
        summary = f"Engine: {item.get('engine', 'auto')}"
        if models:
            summary += f" | Models: {models}"
        ET.SubElement(entry, f"{{{ATOM_NS}}}summary").text = summary

        artifacts = item.get("available_outputs") or ("outputs/zh.pdf", "outputs/bilingual.pdf")
        if "outputs/bilingual.pdf" in artifacts:
            ET.SubElement(
                entry,
                f"{{{ATOM_NS}}}link",
                {
                    "rel": "http://opds-spec.org/acquisition",
                    "href": f"{base}/api/v1/jobs/{job_id}/artifacts/outputs/bilingual.pdf",
                    "type": "application/pdf",
                    "title": f"{title} (Bilingual)",
                },
            )
        if "outputs/zh.pdf" in artifacts:
            ET.SubElement(
                entry,
                f"{{{ATOM_NS}}}link",
                {
                    "rel": "http://opds-spec.org/acquisition",
                    "href": f"{base}/api/v1/jobs/{job_id}/artifacts/outputs/zh.pdf",
                    "type": "application/pdf",
                    "title": f"{title} (Chinese)",
                },
            )
        ET.SubElement(
            entry,
            f"{{{ATOM_NS}}}link",
            {
                "rel": "alternate",
                "href": f"{base}/api/v1/jobs/{job_id}/csl.json",
                "type": "application/vnd.citationstyles.csl+json",
                "title": "CSL-JSON Metadata",
            },
        )

    return ET.tostring(feed, encoding="utf-8", xml_declaration=True)
