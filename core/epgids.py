"""EPG ID import: turns a channel -> guide ID list (like mapped_channels_final.csv) into EPG IDs for your channels.
Pure logic, no UI, so it can be tested headless."""
from __future__ import annotations

import csv
import io

from . import matcher

EXACT, GOOD, NO_MATCH, SAME, CONFLICT = "Exact", "Good", "No match", "Already set", "Conflict"
HAS_GOOD = "Has good ID"
# IDs in these styles come from the guide files we build from, so a channel that has one already is left unticked.
GOOD_SUFFIXES = (".us2", ".us_locals1", ".plex")


def has_good_id(eid):
    return (eid or "").strip().lower().endswith(GOOD_SUFFIXES)


def parse_map(text):
    """[(channel, epg id)] from a CSV with a channel-name column (m3u_name, channel or name) and an epg_id column.
    Rows with no guide ID are skipped. Handles a UTF-8 byte-order mark. The same channel and ID twice counts once."""
    text = text.lstrip("﻿")
    out, seen = [], set()
    for row in csv.DictReader(io.StringIO(text)):
        low = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        name = low.get("m3u_name") or low.get("channel") or low.get("name") or ""
        eid = low.get("epg_id") or ""
        if name and eid and (name.lower(), eid) not in seen:
            seen.add((name.lower(), eid))
            out.append((name, eid))
    return out


def plan(rows, items):
    """One entry per (list row, matching channel): dict(channel, value, url, file, item, score, status).
    Same matching as the logo import: live channels only, an exact name (ignoring HD/FHD, case, prefixes) takes every
    channel with that name, otherwise the best close match if it's good enough. If two rows want different IDs for the
    same channel, the first one wins and the later one is marked Conflict so it isn't applied."""
    live = [it for it in items if it.kind == "live" and not it.deleted and not it.gone]
    idx = matcher.NameIndex(live)
    out, claimed = [], {}
    for name, eid in rows:
        hits = idx.search(name)
        exact = [it for s, it in hits if s >= 1.0]
        if exact:
            pairs = [(1.0, it) for it in exact]
        elif hits and hits[0][0] >= matcher.GOOD:
            pairs = [hits[0]]
        else:
            out.append(dict(channel=name, value=eid, url=eid, file="", item=None, score=0.0, status=NO_MATCH))
            continue
        for s, it in pairs:
            if id(it) in claimed and claimed[id(it)] != eid:
                status = CONFLICT
            else:
                claimed.setdefault(id(it), eid)
                if it.epg_id == eid:
                    status = SAME
                elif has_good_id(it.epg_id):
                    status = HAS_GOOD
                else:
                    status = EXACT if s >= 1.0 else GOOD
            out.append(dict(channel=name, value=eid, url=eid, file="", item=it, score=s, status=status))
    return out
