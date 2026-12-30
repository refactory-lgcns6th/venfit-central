"""Read Phase 3-B observations as version-scoped evidence, without assigning specs."""

import json
import re
import sqlite3
from contextlib import closing, contextmanager, nullcontext
from itertools import groupby
from pathlib import Path

DB = Path(__file__).resolve().parents[1] / "outputs/phase3b/phase3b_media.sqlite"
DRAWING = re.compile(r"도면|외형도|치수도|\bdrawings?\b", re.I)

# Only a unique parent version can supply evidence. Never join on listing alone.
_LINKS = """
SELECT r.snapshot, r.listing, r.parent_sha256, json_extract(r.candidates,'$[0].url') AS url,
       r.candidates, r.ref, r.id, r.media_sha256, u.observation_id,
       json_extract(r.classification,'$.area') AS area
FROM media_references r JOIN media_reference_units u ON r.id = u.reference_id
WHERE r.link_state = '단일 후보' AND json_array_length(r.candidates) = 1
  AND json_extract(r.candidates,'$[0].listing') = r.listing
  AND json_extract(r.candidates,'$[0].sha256') = r.parent_sha256
  AND r.parent_sha256 <> '' AND json_extract(r.candidates,'$[0].url') IS NOT NULL
  {filters}
ORDER BY r.snapshot, r.listing, r.parent_sha256, url, u.observation_id, r.id
"""


@contextmanager
def media_db(path=DB, *, indexed=False):
    uri = Path(path).resolve().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        if indexed:
            # Shadow only the unindexed table for the lifetime of this connection.
            db.executescript("""
                PRAGMA temp_store=MEMORY;
                CREATE TEMP TABLE media_references AS SELECT * FROM main.media_references;
                CREATE INDEX temp.by_version ON media_references(listing,parent_sha256,media_sha256);
                PRAGMA query_only=ON;
            """)
        yield db


def links(db, listing=None, sha256=None, url=None):
    filters = []
    if listing is not None:
        filters.append("AND r.listing = :listing")
    if sha256 is not None:
        filters.append("AND r.parent_sha256 = :sha256")
    if url is not None:
        filters.append("AND json_extract(r.candidates,'$[0].url') = :url")
    return db.execute(
        _LINKS.format(filters=" ".join(filters)), dict(listing=listing, sha256=sha256, url=url)
    )


def _ocr(lines):
    return "\n".join(" ".join(word for word, box in line) for line in lines).strip()


def _candidate(row, refs):
    item = dict(row)
    obs = item["observation"] = json.loads(row["observation"])
    classification = json.loads(item.pop("classification"))
    item["refs"] = refs
    native = " ".join(word for word, box in obs.get("words", [])).strip()
    if item["kind"] == "PDF":
        item["native_text"] = native
        ocr = item["ocr_text"] = _ocr(obs.get("ocr", []))
    else:
        frames = item["frame_text"] = [
            {"frame": f["frame"], "text": _ocr(f["ocr"])}
            for f in obs.get("frames", [])
            if f.get("ocr")
        ]
        ocr = "\n".join(f["text"] for f in frames)
    cells = [cell[2] for table in obs.get("tables", []) for cell in table["cells"] if cell[2]]
    drawing = any(
        DRAWING.search(text) for text in [native, ocr, *cells, *(r["area"] or "" for r in refs)]
    )
    item["has_text"] = bool(native or ocr or cells)
    item["flags"] = dict(
        drawing=drawing,
        low_confidence=bool(
            obs.get("review")
            or obs.get("outside")
            or obs.get("native_error")
            or obs.get("reason")
            or item["state"] in ("image_hold", "filtered")
            or not item["has_text"]
        ),
        shared=classification.get("product_count", 0) > 1,
        check_native_ocr=bool(native and ocr),
    )
    return item


def load_media(path=DB, *, listing=None, sha256=None, url=None, db=None):
    """Yield one group per snapshot and (listing, parent SHA-256, URL).

    Keep coordinates and raw tables in observation. Flags require review.
    A repeated reference adds provenance, never a duplicate page or frame.
    """
    with media_db(path, indexed=listing is not None) if db is None else nullcontext(db) as db:
        for key, group in groupby(links(db, listing, sha256, url), lambda r: r[:4]):
            items = []
            version = None
            for oid, edges in groupby(group, lambda r: r["observation_id"]):
                row = db.execute("SELECT * FROM media_observations WHERE id=?", (oid,)).fetchone()
                refs = []
                for edge in edges:
                    if row is None or row["sha256"] != edge["media_sha256"]:
                        raise ValueError(f"broken media link: {edge['ref']}")
                    (candidate,) = json.loads(edge["candidates"])
                    if version is not None and candidate != version:
                        raise ValueError(f"inconsistent version: {edge['ref']}")
                    version = candidate
                    refs.append({k: edge[k] for k in ("id", "ref", "area")})
                items.append(_candidate(row, refs))
            yield dict(snapshot=key[0], version=version, observations=items)
