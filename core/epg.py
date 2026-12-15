"""XMLTV handling: download, scan channel ids, name-matching, streaming merge."""
from __future__ import annotations

import collections
import gzip
import hashlib
import json
import os
import re
import tempfile
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape, quoteattr
from pathlib import Path

import requests

from .common import CACHE_DIR, Cancelled, never_cancelled, noop_progress

try:                                   # optional, much faster on huge guides
    from lxml import etree as LET
except ImportError:                    # pragma: no cover
    LET = None


class EpgError(Exception):
    pass


# ---- files -------------------------------------------------------------
def local_path(src):
    """If `src` names a file on this PC (D:\\guides\\x.xml, a UNC path, or file:///D:/guides/x.xml)
    return it as a Path, else None (it's a web address)."""
    s = (src or "").strip().strip('"').strip("'").strip()
    if not s:
        return None
    if s.lower().startswith("file:"):
        u = urllib.parse.urlparse(s)
        p = urllib.request.url2pathname(urllib.parse.unquote(u.path))
        if u.netloc and u.netloc.lower() != "localhost":          # file://server/share/x.xml
            p = "\\\\" + u.netloc + p.replace("/", "\\")
        return Path(p)
    if "://" in s:
        return None
    if re.match(r"^[A-Za-z]:[\\/]", s) or s.startswith(("\\\\", "/", "~")) or os.path.exists(s):
        return Path(os.path.expanduser(s))
    return None


def normalize_source(src):
    """Tidy what the user typed or dropped: drop quotes, turn file:// addresses into plain paths."""
    s = (src or "").strip().strip('"').strip("'").strip()
    lp = local_path(s) if s.lower().startswith("file:") else None
    return str(lp) if lp else s


def label_for(src):
    lp = local_path(src)
    if lp:
        return lp.name or str(lp)
    return urllib.parse.urlparse(src).netloc or src


def local_stamp(src):
    """(mtime, size) of a local guide file, or None for web addresses / missing files."""
    lp = local_path(src)
    try:
        st = lp.stat() if lp else None
    except OSError:
        return None
    return [st.st_mtime_ns, st.st_size] if st else None


def _cache_key(url):
    return hashlib.sha1(url.encode()).hexdigest()[:16]


def shared_key_url(url):
    """The provider's own guide (.../xmltv.php?username=..&password=..) is the same for every login on that
    provider, so the saved copy is named from the address WITHOUT the login. A new or second account then
    reuses the copy that is already there instead of starting empty."""
    parts = urllib.parse.urlsplit(url)
    if parts.path.endswith("/xmltv.php"):
        return urllib.parse.urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path, "", ""))
    return url


def cache_path(url):
    """Each login keeps its own saved copy. (They were once shared per provider, but a provider's guide depends on the
    login: a smaller account returns fewer channels, and whichever server fetched last then replaced the good copy.)"""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return CACHE_DIR / (_cache_key(url) + ".xml")


def is_fresh(url, max_age_seconds):
    """True if a downloaded copy of this guide is newer than max_age_seconds (so no need to fetch it again)."""
    if local_path(url):
        return False
    try:
        import time
        return time.time() - cache_path(url).stat().st_mtime < max_age_seconds
    except OSError:
        return False


def source_path(src):
    """Where to read this guide from: the file itself if it's local, else its cached download."""
    return local_path(src) or cache_path(src)


def open_maybe_gz(path):
    with open(path, "rb") as f:
        magic = f.read(2)
    return gzip.open(path, "rb") if magic == b"\x1f\x8b" else open(path, "rb")


def download(url, dest, ua, progress=None, cancelled=never_cancelled):
    lp = local_path(url)
    if lp:                                  # nothing to download, just make sure it's really there
        if not lp.is_file():
            raise EpgError(f"file not found: {lp}")
        return
    try:
        with requests.get(url, stream=True, headers={"User-Agent": ua},
                          timeout=(15, 120)) as r:
            r.raise_for_status()
            total = int(r.headers.get("Content-Length") or 0)
            done = 0
            tmp = f"{dest}.{os.getpid()}.part"      # own temp name, so two servers fetching the same guide don't mix
            try:
                with open(tmp, "wb") as f:
                    for chunk in r.iter_content(1 << 16):
                        if cancelled():
                            raise Cancelled()
                        f.write(chunk)
                        done += len(chunk)
                        if progress:
                            progress(done, total)
                os.replace(tmp, dest)
            finally:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
    except requests.RequestException as e:
        raise EpgError(f"{url}: {e}")


# ---- streaming iteration ---------------------------------------------------
def iter_top(f):
    """Yield <channel> and <programme> elements one at a time, freeing memory as we go."""
    if LET is not None:
        for _, el in LET.iterparse(f, events=("end",), tag=("channel", "programme"),
                                   recover=True, huge_tree=True):
            yield el
            el.clear()
            while el.getprevious() is not None:
                del el.getparent()[0]
    else:
        root = None
        for ev, el in ET.iterparse(f, events=("start", "end")):
            if ev == "start":
                if root is None:
                    root = el
            elif el.tag in ("channel", "programme"):
                yield el
                root.clear()


def _to_str(el):
    if LET is not None:
        return LET.tostring(el, encoding="unicode", with_tail=False)
    el.tail = None
    return ET.tostring(el, encoding="unicode")


def scan_channels(path):
    """{channel_id: [display names]} from one XMLTV file."""
    chans = {}
    try:
        with open_maybe_gz(path) as f:
            for el in iter_top(f):
                if el.tag == "channel":
                    cid = el.get("id") or ""
                    if cid:
                        chans[cid] = [(d.text or "").strip()
                                      for d in el.findall("display-name") if d.text]
                elif chans:                 # first program and we already have channels
                    break
    except (ET.ParseError, OSError, EOFError) as e:
        if not chans:
            raise EpgError(f"Could not read guide: {e}")
    return chans


# ---- name matching -------------------------------------------------------
_QUAL = re.compile(r"\b(uhd|fhd|hd|sd|4k|8k|hevc|h265|h264|raw|backup|multi|vip)\b")


def norm(s):
    s = (s or "").lower()
    s = re.sub(r"^\s*\|[a-z]{2,3}\|\s*", "", s)
    s = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", s)
    s = re.sub(r"^\s*[a-z]{2,3}\s*[:|]\s*", "", s)
    s = _QUAL.sub(" ", s)
    return re.sub(r"[^a-z0-9]+", "", s)


class EpgIndex:
    def __init__(self):
        self.sources = []            # [(label, channel_count)]
        self.ids = set()
        self.by_name = {}

    def add(self, label, channels):
        self.sources.append((label, len(channels)))
        for cid, names in channels.items():
            self.ids.add(cid)
            for n in [cid] + list(names):
                k = norm(n)
                if k and k not in self.by_name:
                    self.by_name[k] = cid

    def has(self, cid):
        return cid in self.ids

    def match(self, name):
        k = norm(name)
        return self.by_name.get(k) if k else None


def refresh_sources(sources, ua, progress=noop_progress, cancelled=never_cancelled):
    """sources: [(label, url)]. Downloads each into the cache and scans it.
    Returns (EpgIndex, [error strings])."""
    idx, errors = EpgIndex(), []
    n = max(1, len(sources))
    for i, (label, url) in enumerate(sources):
        lo = int(100 * i / n)
        span = 100 / n

        def prog(done, total, lo=lo, span=span, label=label):
            frac = (done / total) if total else 0.5
            progress(int(lo + span * 0.9 * frac), f"Downloading {label} ({done // 1048576} MB)...")

        try:
            dest = source_path(url)
            download(url, dest, ua, prog, cancelled)
            progress(int(lo + span * 0.9), f"Scanning {label}...")
            idx.add(label, scan_channels(dest))
        except EpgError as e:
            errors.append(f"{label}: {e}")
    progress(100, "Done")
    return idx, errors


# ---- name bridge -------------------------------------------------------------
# A channel whose guide id isn't in any guide (or has no shows there) can still be matched by its NAME: another app does
# that, and it is why a provider's own guide can look complete elsewhere. Bridged shows are copied under the channel's
# own id, so nothing changes for the players.
BRIDGE_VERSION = 2
BRIDGE_MAX_CANDIDATES = 4
BRIDGE_SPOOL_LIMIT = 400 * 1048576


def _region_of_id(cid):
    m = re.search(r"\.([a-z]{2})$", (cid or "").lower())
    return m.group(1) if m else ""


def _region_of_name(name):
    m = re.match(r"^\s*\|?\s*([A-Za-z]{2,3})\s*[|:]", name or "")
    r = m.group(1).lower() if m else ""
    return {"gb": "uk"}.get(r, r)


def _index_channel(by_key, i, cid, names):
    """Remember a guide channel under its names (best), and under its id without the country ending."""
    keys = []
    for n in names:
        k = norm(n)
        if len(k) >= 3:
            keys.append((0, k))
    base = norm(cid.rsplit(".", 1)[0] if re.search(r"\.[a-z]{2}$", cid.lower()) else cid)
    if len(base) >= 3:
        keys.append((1, base))
    for rank, k in keys:
        lst = by_key.setdefault(k, [])
        if not any(h[2] == cid for h in lst):
            lst.append((rank, i, cid))


def bridge_candidates(names, by_key):
    """{your channel's guide id: [guide channel ids that carry the same name]}, best first: same country, then names
    before ids, then the earlier guide."""
    out = {}
    for w, name in (names or {}).items():
        k = norm(name)
        hits = by_key.get(k) if len(k) >= 3 else None
        if not hits and len(k) >= 3:
            # "Bravo West" / "Discovery East" with no guide of its own: use the plain channel's shows
            k2 = re.sub(r"(west|east|pacific)$", "", k)
            hits = by_key.get(k2) if k2 != k and len(k2) >= 3 else None
        if not hits:
            continue
        region = _region_of_id(w) or _region_of_name(name)
        ranked = sorted(hits, key=lambda h: (0 if region and _region_of_id(h[2]) == region else 1, h[0], h[1]))
        ids = []
        for _, _, g in ranked:
            if g != w and g not in ids:
                ids.append(g)
        if ids:
            out[w] = ids[:BRIDGE_MAX_CANDIDATES]
    return out


# ---- merge -------------------------------------------------------------------
def merge_xmltv(sources, wanted_ids, out_path, ua, gz=False,
                progress=noop_progress, cancelled=never_cancelled, fill=None, names=None):
    """Merge cached guides into one file holding only `wanted_ids`.
    Earlier sources win when two have the same channel id.
    sources: [(label, url)] in priority order. Downloads any that aren't cached yet.
    fill: optional {guide id: channel name}; any of those the guides don't have get placeholder programs.
    names: optional {guide id: channel name}; a channel the guides have no shows for under its id is matched by name."""
    if not wanted_ids and not fill:
        raise EpgError("No EPG IDs on the channels being exported, nothing to merge.")
    paths = []
    for i, (label, url) in enumerate(sources):
        p = source_path(url)
        if not p.exists():
            progress(int(20 * i / max(1, len(sources))), f"Downloading {label}...")
            download(url, p, ua, None, cancelled)
        if not p.exists():
            raise EpgError(f"{label}: file not found: {p}")
        paths.append(p)

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    opener = gzip.open if gz else open
    chosen, stats = {}, {"channels": 0, "programs": 0, "placeholder_programs": 0}
    by_key, gdisp, spool = {}, {}, None
    with opener(out_path, "wt", encoding="utf-8") as out:
        out.write('<?xml version="1.0" encoding="UTF-8"?>\n'
                  '<tv generator-info-name="Xtream Editor">\n')
        # pass 1: channels
        for i, p in enumerate(paths):
            progress(20 + int(30 * i / len(paths)), f"Merging channels from {sources[i][0]}...")
            seen_channel = False
            with open_maybe_gz(p) as f:
                for el in iter_top(f):
                    if cancelled():
                        raise Cancelled()
                    if el.tag == "channel":
                        seen_channel = True
                        cid = el.get("id")
                        if names and cid:
                            shown = [(d.text or "").strip() for d in el.findall("display-name") if d.text]
                            _index_channel(by_key, i, cid, shown)
                            gdisp.setdefault(cid, shown[0] if shown else cid)
                        if cid in wanted_ids and cid not in chosen:
                            chosen[cid] = i
                            out.write(_to_str(el) + "\n")
                    elif seen_channel:
                        break
        cand = bridge_candidates(names, by_key)
        bridge_from = collections.defaultdict(list)
        for w, gs in cand.items():
            for g in gs:
                bridge_from[g].append(w)
        for w in cand:                               # not in any guide's channel list: give it a channel entry now
            if w not in chosen:
                out.write(f"<channel id={quoteattr(w)}><display-name>{escape(names[w])}</display-name></channel>\n")
                chosen[w] = -1
        need = {g: n for g, n in (fill or {}).items() if g not in chosen}
        if need:
            from . import placeholder
            placeholder.write_channels(out, need)
        stats["placeholders"] = len(need)
        # pass 2: programs. A channel takes its shows from the first guide that has any for it (a guide can list a channel
        # without carrying its shows; the next guide is then the one to use).
        served = {}
        seen_by = [set() for _ in paths]            # per guide: which of your channels it has shows for
        src_of, got, spooled = {}, collections.defaultdict(set), 0
        if bridge_from:
            spool = tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False, suffix=".spool",
                                                dir=os.path.dirname(os.path.abspath(out_path)))
        try:
            for i, p in enumerate(paths):
                progress(50 + int(48 * i / len(paths)), f"Merging programs from {sources[i][0]}...")
                n = 0
                with open_maybe_gz(p) as f:
                    for el in iter_top(f):
                        if el.tag != "programme":
                            continue
                        cid = el.get("channel")
                        if cid in chosen:
                            seen_by[i].add(cid)
                        if cid in chosen and served.setdefault(cid, i) == i:
                            out.write(_to_str(el) + "\n")
                            stats["programs"] += 1
                        targets = bridge_from.get(cid) if spool else None
                        if targets and spooled < BRIDGE_SPOOL_LIMIT:
                            for w in targets:           # shows for a channel that carries the same name as one of yours
                                if w in served or src_of.setdefault((w, cid), i) != i:
                                    continue
                                got[w].add(cid)
                                el.set("channel", w)
                                line = json.dumps([w, cid, _to_str(el)], ensure_ascii=False) + "\n"
                                el.set("channel", cid)
                                spool.write(line)
                                spooled += len(line)
                        n += 1
                        if n % 20000 == 0 and cancelled():
                            raise Cancelled()
        except BaseException:
            if spool:
                spool.close()
                try:
                    os.remove(spool.name)
                except OSError:
                    pass
            raise
        bridged, pick = [], {}
        if spool:
            spool.close()
            try:
                # Each channel takes the best-ranked same-named guide channel that has shows.
                for w, have in got.items():
                    if w not in served:
                        pick[w] = next((g for g in cand[w] if g in have), None)
                with open(spool.name, encoding="utf-8") as f:
                    for line in f:
                        w, g, xml = json.loads(line)
                        if w in served or pick.get(w) != g:   # a real id match (even from a later guide) beats a name match
                            continue
                        out.write(xml + "\n")
                        stats["programs"] += 1
                bridged = sorted(w for w, g in pick.items() if g)
            finally:
                try:
                    os.remove(spool.name)
                except OSError:
                    pass
        stats["sources"] = [{"label": sources[i][0], "with_shows": len(seen_by[i]),
                             "used": sum(1 for g, s in served.items() if s == i)} for i in range(len(paths))]
        stats["bridged"] = len(bridged)
        stats["bridge_candidates"] = len(cand)
        stats["bridge_samples"] = [(names[w], f"{gdisp.get(pick[w], pick[w])} [{pick[w]}]") for w in bridged[:12]]
        for w in bridged:
            served[w] = -1
        stats["channels"] = sum(1 for c, v in chosen.items() if v != -1 or c in served)
        # Channels some guide listed but none had shows for also get the placeholder entries, when those are on.
        for g, name in (fill or {}).items():
            if g in chosen and g not in served:
                need[g] = name
        stats["placeholders"] = len(need)
        if need:
            from . import placeholder
            made = placeholder.write_programs(out, need)
            stats["placeholder_programs"] = made
            stats["programs"] += made
        out.write("</tv>\n")
    progress(100, "Done")
    return stats
