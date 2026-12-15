"""Logo import: turns a channel -> logo file list (the CSV grab_logos.py writes) into logo URLs for your channels.
Pure logic, no UI, so it can be tested headless."""
from __future__ import annotations

import csv
import io
from urllib.parse import quote

from . import matcher

EXACT, GOOD, NO_MATCH, SAME = "Exact", "Good", "No match", "Already set"


def parse_map(text):
    """[(channel, logo file)] from a CSV with 'channel' and 'logo_file' columns (extra columns are ignored).
    Rows with no logo file are skipped. Handles a UTF-8 byte-order mark."""
    text = text.lstrip("﻿")
    out, seen = [], set()
    for row in csv.DictReader(io.StringIO(text)):
        low = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        name = low.get("channel") or low.get("name") or ""
        fname = low.get("logo_file") or low.get("file") or ""
        if name and fname and (name.lower(), fname) not in seen:
            seen.add((name.lower(), fname))
            out.append((name, fname))
    return out


def logo_url(base, filename):
    """base + file name, with spaces and symbols (like & or +) made safe for a web address."""
    base = (base or "").strip()
    if not base:
        return ""
    return base.rstrip("/") + "/" + quote(filename, safe="")


def plan(rows, items, base):
    """One entry per (list row, matching channel): dict(channel, file, url, item, score, status).
    Channels that match nothing get one entry with item=None. Only live channels that aren't deleted or gone are
    candidates. A name that matches exactly (ignoring HD/FHD, case, prefixes) takes every channel with that name;
    otherwise the best close match is used when it's good enough."""
    live = [it for it in items if it.kind == "live" and not it.deleted and not it.gone]
    idx = matcher.NameIndex(live)
    out = []
    for name, fname in rows:
        url = logo_url(base, fname)
        hits = idx.search(name)
        exact = [it for s, it in hits if s >= 1.0]
        if exact:
            pairs = [(1.0, it) for it in exact]
        elif hits and hits[0][0] >= matcher.GOOD:
            pairs = [hits[0]]
        else:
            out.append(dict(channel=name, file=fname, url=url, value=url, item=None, score=0.0, status=NO_MATCH))
            continue
        for s, it in pairs:
            status = SAME if it.logo == url else (EXACT if s >= 1.0 else GOOD)
            out.append(dict(channel=name, file=fname, url=url, value=url, item=it, score=s, status=status))
    return out
