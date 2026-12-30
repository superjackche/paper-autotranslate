"""Resolve a PDF font by its embedded PostScript name, including TTC files."""
from io import BytesIO
import re

from fontTools.ttLib import TTCollection, TTFont, TTLibError


def embedded_face(data: bytes, base_name: str) -> TTFont:
    if not data.startswith(b"ttcf"):
        return TTFont(BytesIO(data))
    expected = re.sub(r"^[A-Z]{6}\+", "", base_name.lstrip("/"))
    collection = TTCollection(BytesIO(data), lazy=True)
    try:
        matches = [
            index for index, face in enumerate(collection.fonts)
            if "name" in face and face["name"].getDebugName(6) == expected
        ]
    finally:
        collection.close()
    if len(matches) != 1:
        raise TTLibError("PDF font does not identify a unique collection face")
    return TTFont(BytesIO(data), fontNumber=matches[0])
