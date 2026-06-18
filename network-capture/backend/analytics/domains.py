"""Registrable-domain (eTLD+1) classification for first-/third-party analysis.

Uses ``tldextract`` with its bundled public-suffix snapshot (no network). Falls
back to a last-two-labels heuristic if tldextract is unavailable. IP literals and
hosts without a public suffix (e.g. ``localhost``, ``127.0.0.1``) fall back to the
bare host so they still classify consistently.
"""

from __future__ import annotations

from urllib.parse import urlsplit

try:
    import tldextract

    # suffix_list_urls=() forces the offline bundled snapshot.
    _extract = tldextract.TLDExtract(suffix_list_urls=())
except Exception:  # pragma: no cover - dependency missing
    _extract = None


def host_of(url: str | None) -> str:
    """Hostname without port, lowercased. Empty string if unparseable."""
    if not url:
        return ""
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def registrable(url: str | None) -> str:
    """eTLD+1 of ``url`` (e.g. ``ads.doubleclick.net`` -> ``doubleclick.net``).

    Returns the bare host for IPs / suffix-less hosts, and "" if unparseable.
    """
    host = host_of(url)
    if not host:
        return ""
    if _extract is not None:
        r = _extract(host)
        # `top_domain_under_public_suffix` == registered domain (eTLD+1); empty
        # for IPs / private hosts, where we fall back to the host itself.
        reg = getattr(r, "top_domain_under_public_suffix", "") or r.registered_domain
        if reg:
            return reg.lower()
        return host  # IP literal, localhost, etc.
    # Fallback: last two labels.
    parts = host.split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


def is_third_party(request_url: str | None, first_party: str | None) -> bool:
    """True if ``request_url``'s registrable domain differs from ``first_party``."""
    if not first_party:
        return False
    tgt = registrable(request_url)
    return bool(tgt) and tgt != first_party
