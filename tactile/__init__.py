"""Tactile transfer-leaflet layout, review and release service.

The package deliberately does not translate natural language.  Route content is
expressed as token sequences that reference a versioned, phrase-to-braille-cell
table.  Everything here is deterministic and standard-library only.
"""

from .layout import allowed_breaks, encode_number, layout_all, layout_orientation
from .model import (
    ORIENTATIONS,
    ORIENTATION_LABELS,
    Geometry,
    Route,
    Table,
    TactileError,
    canonical_json,
    digest_of,
    page_digest,
)
from .samples import SAMPLE_TABLES, demo_payload, sample_route
from .store import Store, diff_layouts

__all__ = [
    "ORIENTATIONS",
    "ORIENTATION_LABELS",
    "Geometry",
    "Route",
    "SAMPLE_TABLES",
    "Store",
    "Table",
    "TactileError",
    "allowed_breaks",
    "canonical_json",
    "demo_payload",
    "diff_layouts",
    "digest_of",
    "encode_number",
    "layout_all",
    "layout_orientation",
    "page_digest",
    "sample_route",
]
