"""Project a captured session's NDJSON log into a queryable graph.

Builds the canonical DuckDB projection (``analysis/graph.duckdb``) and, when the
optional ``kuzu`` package is available, a graph export (``analysis/kuzu/``). The
projection is a pure function of the immutable log and can be rebuilt at any time.

    python -m analytics.projector --session <session_id>
    python -m analytics.projector --all
    python -m analytics.projector --session <id> --no-kuzu
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from pathlib import Path

import pandas as pd

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

import config  # noqa: E402
from analytics import domains, schema, valueflow  # noqa: E402

_FRAME_RE = re.compile(r"^(.*?):\d+:\d+$")


def _script_of(frame: str | None) -> str | None:
    """`https://h/app.js:12:3` -> `https://h/app.js`."""
    if not frame:
        return None
    m = _FRAME_RE.match(frame)
    return m.group(1) if m else frame


# -- load --------------------------------------------------------------------

def load_events(session_dir: Path) -> list[dict]:
    events: list[dict] = []
    for f in sorted(session_dir.glob("pages-*.ndjson")):
        with f.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    events.append(json.loads(line))
    events.sort(key=lambda r: r.get("seq", 0))
    return events


# -- build tables ------------------------------------------------------------

def build(events: list[dict], session_id: str):
    pages: dict[str, dict] = {}          # urlstub -> {first_party, url, session_id, urlstub}
    requests: dict[str, dict] = {}       # request_id -> merged request/response row
    storage_writes: list[dict] = []

    def page_for(rec) -> dict:
        stub = rec.get("urlstub") or "_unknown"
        if stub not in pages:
            pages[stub] = {
                "urlstub": stub,
                "session_id": session_id,
                "page_url": rec.get("page_url"),
                "first_party": domains.registrable(rec.get("page_url")),
            }
        return pages[stub]

    for rec in events:
        t = rec.get("type")
        page = page_for(rec)
        seq = rec.get("seq")
        p = rec.get("payload") or {}

        if t == "network.requestWillBeSent":
            rid = rec.get("request_id") or f"_noid_{seq}"
            url = p.get("url")
            requests[rid] = {
                "seq": seq, "session_id": session_id, "urlstub": page["urlstub"],
                "first_party": page["first_party"],
                "target_host": domains.host_of(url), "target_domain": domains.registrable(url),
                "is_third_party": domains.is_third_party(url, page["first_party"]),
                "method": p.get("method"), "url": url,
                "headers": p.get("headers") or {}, "postData": p.get("postData"),
                "query_params": _query_params(url),
                "has_body": bool(p.get("postData")),
                "body_len": len(p.get("postData") or ""),
                "cookies_sent": None, "cookies_set": None,
                "referer": _hdr(p.get("headers"), "referer"),
                "origin": _hdr(p.get("headers"), "origin"),
                "status": None,
                "frame_id": rec.get("frame_id"), "navigation_id": rec.get("navigation_id"),
                "ts": rec.get("ts_native"),
            }

        elif t in ("network.responseReceived", "network.loadingFailed"):
            rid = rec.get("request_id") or f"_noid_{seq}"
            row = requests.get(rid)
            if row is None:
                url = p.get("url")
                row = requests[rid] = {
                    "seq": seq, "session_id": session_id, "urlstub": page["urlstub"],
                    "first_party": page["first_party"],
                    "target_host": domains.host_of(url), "target_domain": domains.registrable(url),
                    "is_third_party": domains.is_third_party(url, page["first_party"]),
                    "method": None, "url": url, "headers": {}, "postData": None,
                    "query_params": _query_params(url), "has_body": False, "body_len": 0,
                    "referer": None, "origin": None,
                    "frame_id": rec.get("frame_id"), "navigation_id": rec.get("navigation_id"),
                    "ts": rec.get("ts_native"),
                }
            row["status"] = p.get("status")
            if p.get("cookiesSent"):
                row["cookies_sent"] = p["cookiesSent"]
            if p.get("cookiesSet"):
                row["cookies_set"] = p["cookiesSet"]

        elif t in ("dom.storageChange", "dom.storageWrite", "dom.cookieWrite", "idb.write"):
            stack = rec.get("stack") or []
            storage_writes.append({
                "seq": seq, "session_id": session_id, "urlstub": page["urlstub"],
                "area": p.get("area"), "key": p.get("key"), "value": p.get("value"),
                "op": p.get("op"), "source": rec.get("source"),
                "writer_script": _script_of(stack[0]) if stack else None,
                "writer_stack": stack or None,
            })

    return pages, requests, storage_writes


def _hdr(headers, name):
    if not headers:
        return None
    for k, v in headers.items():
        if k.lower() == name:
            return v
    return None


def _query_params(url):
    from urllib.parse import parse_qsl, urlsplit
    if not url:
        return []
    try:
        return [{"name": k, "value": v} for k, v in parse_qsl(urlsplit(url).query, keep_blank_values=True)]
    except ValueError:
        return []


def build_flows(pages, requests, storage_writes):
    flows: list[dict] = []
    by_page_writes: dict[str, list] = {}
    by_page_setcookies: dict[str, list] = {}
    for w in storage_writes:
        by_page_writes.setdefault(w["urlstub"], []).append(w)
    for r in requests.values():
        for c in (r.get("cookies_set") or []):
            by_page_setcookies.setdefault(r["urlstub"], []).append(c)

    by_page_third: dict[str, list] = {}
    for r in requests.values():
        if r.get("is_third_party"):
            by_page_third.setdefault(r["urlstub"], []).append(r)

    for stub, page in pages.items():
        candidates = valueflow.candidate_values(
            by_page_writes.get(stub, []), by_page_setcookies.get(stub, [])
        )
        flows.extend(valueflow.find_flows(page, candidates, by_page_third.get(stub, [])))
    return flows


def build_nodes_edges(pages, requests, storage_writes, flows, session_id):
    nodes: dict[str, dict] = {}
    edges: list[dict] = []

    def node(nid, ntype, label, attrs, seq):
        if nid not in nodes:
            nodes[nid] = {"id": nid, "type": ntype, "label": label,
                          "attrs": json.dumps(attrs), "first_seq": seq, "session_id": session_id}

    for stub, pg in pages.items():
        node(f"page:{stub}", "Page", pg.get("page_url") or stub, pg, None)
        if pg.get("first_party"):
            node(f"domain:{pg['first_party']}", "Domain", pg["first_party"], {"registrable": pg["first_party"]}, None)

    for rid, r in requests.items():
        nid = f"req:{rid}"
        node(nid, "Request", r.get("url"), {"method": r.get("method"), "status": r.get("status")}, r.get("seq"))
        edges.append({"src": f"page:{r['urlstub']}", "dst": nid, "type": "in_frame",
                      "seq": r.get("seq"), "ts": r.get("ts"), "attrs": None})
        if r.get("target_domain"):
            dom = f"domain:{r['target_domain']}"
            node(dom, "Domain", r["target_domain"], {"registrable": r["target_domain"]}, r.get("seq"))
            edges.append({"src": nid, "dst": dom, "type": "targets",
                          "seq": r.get("seq"), "ts": r.get("ts"), "attrs": None})
            if r.get("is_third_party"):
                edges.append({"src": f"page:{r['urlstub']}", "dst": dom, "type": "connects_to",
                              "seq": r.get("seq"), "ts": r.get("ts"), "attrs": None})

    for w in storage_writes:
        sid = f"store:{w['urlstub']}:{w.get('area')}:{w.get('key')}"
        node(sid, "StorageItem", f"{w.get('area')}:{w.get('key')}",
             {"area": w.get("area"), "key": w.get("key")}, w.get("seq"))
        if w.get("writer_script"):
            scr = f"script:{w['writer_script']}"
            node(scr, "Script", w["writer_script"], {"url": w["writer_script"]}, w.get("seq"))
            edges.append({"src": scr, "dst": sid, "type": "wrote",
                          "seq": w.get("seq"), "ts": None, "attrs": None})

    for fl in flows:
        sid = f"store:{fl['urlstub']}:{fl.get('value_origin')}:{fl.get('origin_key')}"
        dom = f"domain:{fl.get('sink_domain')}"
        edges.append({"src": sid, "dst": dom, "type": "flows_to", "seq": fl.get("seq"),
                      "ts": None, "attrs": json.dumps({"via": fl.get("location"), "param": fl.get("param_name"),
                                                       "transform": fl.get("transform")})})
    return list(nodes.values()), edges


# -- write outputs -----------------------------------------------------------

def _df(rows, cols):
    df = pd.DataFrame(rows, columns=cols)
    # JSON-encode any dict/list cells so DuckDB stores them as VARCHAR (JSON).
    for c in df.columns:
        df[c] = df[c].map(lambda v: json.dumps(v) if isinstance(v, (dict, list)) else v)
    return df


def write_duckdb(out_path: Path, pages, requests, storage_writes, flows, nodes, edges, page_glob):
    import duckdb

    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.exists():
        out_path.unlink()
    con = duckdb.connect(str(out_path))
    con.execute("INSTALL json; LOAD json;")

    req_rows = [{k: r.get(k) for k in schema.REQUEST_COLS} for r in requests.values()]
    tables = {
        "nodes": (nodes, schema.NODE_COLS),
        "edges": (edges, schema.EDGE_COLS),
        "requests": (req_rows, schema.REQUEST_COLS),
        "storage_writes": ([{k: w.get(k) for k in schema.STORAGE_WRITE_COLS} for w in storage_writes],
                           schema.STORAGE_WRITE_COLS),
        "value_flows": (flows, schema.VALUE_FLOW_COLS),
    }
    for name, (rows, cols) in tables.items():
        df = _df(rows, cols)  # noqa: F841 (referenced by duckdb)
        con.execute(f"CREATE OR REPLACE TABLE {name} AS SELECT * FROM df")

    schema.create_events_view(con, page_glob)
    con.close()


def write_kuzu(out_dir: Path, pages, requests, flows) -> bool:
    try:
        import kuzu
    except Exception:
        return False
    try:
        if out_dir.exists():
            shutil.rmtree(out_dir, ignore_errors=True)
        db = kuzu.Database(str(out_dir))
        con = kuzu.Connection(db)
        for ddl in schema.KUZU_DDL:
            con.execute(ddl)

        seen_dom, seen_page = set(), set()
        for stub, pg in pages.items():
            if stub in seen_page:
                continue
            seen_page.add(stub)
            con.execute("CREATE (:Page {urlstub:$u, url:$url, first_party:$fp})",
                        {"u": stub, "url": pg.get("page_url") or "", "fp": pg.get("first_party") or ""})

        def ensure_domain(host, reg):
            if host and host not in seen_dom:
                seen_dom.add(host)
                con.execute("CREATE (:Domain {host:$h, registrable:$r})", {"h": host, "r": reg or ""})

        for rid, r in requests.items():
            con.execute("CREATE (:Request {seq:$s, url:$u, method:$m, target:$t})",
                        {"s": int(r.get("seq") or 0), "u": r.get("url") or "",
                         "m": r.get("method") or "", "t": r.get("target_domain") or ""})
            con.execute("MATCH (p:Page {urlstub:$u}), (q:Request {seq:$s}) CREATE (p)-[:REQUESTED {seq:$s}]->(q)",
                        {"u": r.get("urlstub"), "s": int(r.get("seq") or 0)})
            if r.get("target_host"):
                ensure_domain(r["target_host"], r.get("target_domain"))
                con.execute("MATCH (q:Request {seq:$s}), (d:Domain {host:$h}) CREATE (q)-[:TARGETS]->(d)",
                            {"s": int(r.get("seq") or 0), "h": r["target_host"]})
        return True
    except Exception as e:  # pragma: no cover - kuzu API/version variance
        print(f"  kuzu export skipped: {e}")
        return False


# -- orchestration -----------------------------------------------------------

def project_session(session_id: str, do_kuzu: bool = True) -> None:
    sdir = config.SESSIONS_DIR / session_id
    if not sdir.exists():
        print(f"session not found: {sdir}")
        return
    events = load_events(sdir)
    pages, requests, storage_writes = build(events, session_id)
    flows = build_flows(pages, requests, storage_writes)
    nodes, edges = build_nodes_edges(pages, requests, storage_writes, flows, session_id)

    analysis = sdir / "analysis"
    page_glob = str(sdir / "pages-*.ndjson")
    write_duckdb(analysis / "graph.duckdb", pages, requests, storage_writes, flows, nodes, edges, page_glob)
    kuzu_ok = write_kuzu(analysis / "kuzu", pages, requests, flows) if do_kuzu else False

    print(f"projected {session_id}: {len(events)} events, {len(pages)} pages, "
          f"{len(requests)} requests, {len(flows)} value-flows -> {analysis/'graph.duckdb'}"
          + ("  (+kuzu)" if kuzu_ok else ""))


def main() -> None:
    ap = argparse.ArgumentParser(description="Project a session log into a graph (DuckDB + Kùzu).")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--session", help="session_id to project")
    g.add_argument("--all", action="store_true", help="project every session under data/sessions")
    ap.add_argument("--no-kuzu", action="store_true", help="skip the Kùzu graph export")
    args = ap.parse_args()

    if args.all:
        for d in sorted(config.SESSIONS_DIR.glob("*")):
            if d.is_dir():
                project_session(d.name, do_kuzu=not args.no_kuzu)
    else:
        project_session(args.session, do_kuzu=not args.no_kuzu)


if __name__ == "__main__":
    main()
