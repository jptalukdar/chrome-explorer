"""Phase 2 analytics: graph projection (DuckDB + Kùzu) over the immutable event log.

The projection is a pure, re-derivable function of the Phase-1 NDJSON logs; outputs
live under ``sessions/<id>/analysis/`` and can be deleted and rebuilt at any time.
"""
