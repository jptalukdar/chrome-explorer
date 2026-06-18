"""Cross-domain value-flow (taint) matching.

Collects first-party "candidate" values observed on a page (storage / cookie
writes and Set-Cookie values, with provenance) and searches for them — under a
small set of encodings trackers commonly use — inside third-party outbound
requests on the same page.

This is an *indicator*, not proof: substring matching can yield false positives
(short/common values are filtered out) and misses values transformed in ways not
enumerated here (custom hashing, encryption, chunking).
"""

from __future__ import annotations

import base64
import hashlib
from urllib.parse import parse_qsl, quote, urlsplit

MIN_VALUE_LEN = 8  # ignore short/common values to limit false positives


def _looks_significant(value: str) -> bool:
    if not value or len(value) < MIN_VALUE_LEN:
        return False
    if value.isdigit():  # bare counters/timestamps are too noisy
        return False
    return True


def _transforms(value: str) -> dict[str, str]:
    """Map of transform-name -> transformed representation to search for."""
    out = {"identity": value}
    try:
        out["urlencode"] = quote(value, safe="")
    except Exception:
        pass
    try:
        out["base64"] = base64.b64encode(value.encode("utf-8")).decode("ascii").rstrip("=")
    except Exception:
        pass
    b = value.encode("utf-8")
    out["md5"] = hashlib.md5(b).hexdigest()
    out["sha1"] = hashlib.sha1(b).hexdigest()
    out["sha256"] = hashlib.sha256(b).hexdigest()
    # Drop transforms that collapse to something too short to be meaningful.
    return {k: v for k, v in out.items() if v and len(v) >= MIN_VALUE_LEN}


def candidate_values(storage_writes: list[dict], cookies_set: list[dict]) -> list[dict]:
    """Build the de-duplicated candidate list for one page.

    ``storage_writes`` rows: dicts with area/key/value/source/writer_script.
    ``cookies_set`` rows: dicts with name/value (from Set-Cookie).
    """
    seen: dict[str, dict] = {}
    for w in storage_writes:
        v = w.get("value")
        if not (v and _looks_significant(str(v))):
            continue
        key = str(v)
        if key not in seen:
            seen[key] = {
                "value": key,
                "value_origin": w.get("area") or "storage",
                "origin_key": w.get("key"),
                "origin_script": w.get("writer_script"),
            }
        elif not seen[key]["origin_script"] and w.get("writer_script"):
            # The same value is captured twice (CDP fact + hook perpetrator);
            # keep the richer provenance (the hook record carries the script).
            seen[key]["origin_script"] = w.get("writer_script")
    for c in cookies_set:
        v = c.get("value")
        if v and _looks_significant(str(v)) and str(v) not in seen:
            seen[str(v)] = {
                "value": str(v),
                "value_origin": "cookie",
                "origin_key": c.get("name"),
                "origin_script": None,
            }
    return list(seen.values())


def _searchable_fields(req: dict) -> list[tuple[str, str, str]]:
    """Yield (location, param_name, haystack) tuples for one request, ordered
    most-specific first so the first match is the most informative.

    Locations: query (per param), header (referer/origin/cookie/custom), body,
    then a whole-URL fallback that only fires if nothing finer matched.
    """
    fields: list[tuple[str, str, str]] = []
    url = req.get("url") or ""
    try:
        for k, v in parse_qsl(urlsplit(url).query, keep_blank_values=True):
            fields.append(("query", k, v))
    except ValueError:
        pass

    headers = req.get("headers") or {}
    for hk, hv in headers.items():
        lk = hk.lower()
        if lk in ("referer", "origin", "cookie") or lk.startswith("x-"):
            fields.append(("header", hk, str(hv)))

    body = req.get("postData")
    if body:
        fields.append(("body", "", str(body)))

    # Fallback: the whole URL (catches values in the path or spanning params).
    if url:
        fields.append(("url", "", url))
    return fields


def find_flows(page: dict, candidates: list[dict], third_party_requests: list[dict]) -> list[dict]:
    """Match candidates against third-party requests; return value_flow rows."""
    rows: list[dict] = []
    if not candidates or not third_party_requests:
        return rows

    # Precompute transform sets once per candidate.
    cand_transforms = [(c, _transforms(c["value"])) for c in candidates]

    for req in third_party_requests:
        fields = _searchable_fields(req)
        if not fields:
            continue
        for cand, transforms in cand_transforms:
            hit = None
            for location, param_name, haystack in fields:
                if not haystack:
                    continue
                for tname, tval in transforms.items():
                    if tval in haystack:
                        hit = (location, param_name, tname)
                        break
                if hit:
                    break  # most-specific field already matched; stop searching
            if hit:
                location, param_name, tname = hit
                rows.append({
                    "seq": req.get("seq"),
                    "session_id": page.get("session_id"),
                    "urlstub": page.get("urlstub"),
                    "first_party": page.get("first_party"),
                    "value": cand["value"],
                    "value_origin": cand["value_origin"],
                    "origin_key": cand["origin_key"],
                    "origin_script": cand["origin_script"],
                    "sink_host": req.get("target_host"),
                    "sink_domain": req.get("target_domain"),
                    "sink_request_seq": req.get("seq"),
                    "location": location,
                    "param_name": param_name or None,
                    "transform": tname,
                })
    return rows
