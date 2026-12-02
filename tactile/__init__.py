"""Tactile transfer-leaflet layout, review and release service.

The package deliberately does not translate natural language.  Route content is
expressed as token sequences that reference a versioned, phrase-to-braille-cell
table.  Everything here is deterministic and standard-library only.
"""

from .fulfillment import Fulfillment, kit_sort_key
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
from .recovery import Recovery
from .samples import SAMPLE_TABLES, demo_payload, sample_route
from .service import Service
from .shuttle import Shuttle
from .store import Store, diff_layouts

__all__ = [
    "Fulfillment",
    "ORIENTATIONS",
    "ORIENTATION_LABELS",
    "Geometry",
    "Recovery",
    "Route",
    "SAMPLE_TABLES",
    "Service",
    "Shuttle",
    "Store",
    "Table",
    "TactileError",
    "allowed_breaks",
    "canonical_json",
    "demo_payload",
    "diff_layouts",
    "digest_of",
    "encode_number",
    "kit_sort_key",
    "layout_all",
    "layout_orientation",
    "page_digest",
    "sample_route",
]
