"""A small local Xtream Codes server.

IPTV apps (IPTVnator, UHF, OneTV...) log into it like any Xtream provider and get your *edited*
list, split into Live / Movies / Series with categories. When you press play, they are sent to
the real provider (or the stream is relayed through this PC, if you pick that mode).
"""
from __future__ import annotations

import base64
import calendar
import collections
import gzip
import json
import logging
import logging.handlers
import os
import re
import sys
import threading
import time
import traceback
import urllib.parse
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

from . import epg, placeholder
from .common import APP_DIR
from .exporter import _extinf
from .models import KINDS
from .xtream import DEFAULT_UA, XtreamClient, stream_url, timeshift_php_url, timeshift_url, xmltv_url

SERVER_DIR = APP_DIR / "xtream_server"
# each server keeps its own guide and log files (named after its port), so two servers on one PC never collide
STREAM_RE = re.compile(r"^/(live|movie|series)/([^/]+)/([^/]+)/([^/.]+)(?:\.(\w+))?$")
TIMESHIFT_RE = re.compile(r"^/timeshift/([^/]+)/([^/]+)/([^/]+)/([^/]+)/([^/.]+)(?:\.(\w+))?$")

LIST_ACTIONS = {
    "get_live_categories": ("cats", "live"), "get_vod_categories": ("cats", "vod"),
    "get_series_categories": ("cats", "series"),
    "get_live_streams": ("rows", "live"), "get_vod_streams": ("rows", "vod"),
    "get_series": ("rows", "series"),
}
CAT_ID_PARAM = "category_id"
GUIDE_RETRY_DELAYS = (300, 900, 1800, 7200)   # after a failed guide download: retry in 5 min, 15 min, 30 min, 2 h, then wait for the next cycle
GUIDE_FRESH_SECONDS = 600              # a guide downloaded in the last 10 minutes is reused (a restart or second server doesn't fetch it again)


def _hide_login(text):
    """Hides the account login that provider web addresses carry, for logs and status messages."""
    return re.sub(r"(username|password)=[^&\s]*", r"\1=***", str(text))
FAV_NAME = "\u2605 Favorites"
FAV_BASE = 1_000_000_000          # a favorite's copy gets id FAV_BASE + real id, so apps never see two items with one id


def fav_id(v):
    return FAV_BASE + int(v) if str(v).isdigit() else "fav-" + str(v)


def unfav(v):
    """Map a favorite-copy id back to the provider's real id (real ids pass through)."""
    v = str(v)
    if v.startswith("fav-"):
        return v[4:]
    if v.isdigit() and int(v) >= FAV_BASE:
        return str(int(v) - FAV_BASE)
    return v


# ======================================================================
# Snapshot: the edited library, frozen into what the API will serve
# ======================================================================
def _sid(v):
    return int(v) if str(v).isdigit() else str(v)


def _rating5(r):
    try:
        return round(float(r) / 2, 1)
    except (TypeError, ValueError):
        return 0


def category_ids(names, kind):
    """Stable numeric ids from the category name, so apps keep their caches/favorites
    when other categories come and go."""
    out, used = {}, set()
    for name in sorted(names, key=str.lower):
        cid = 100000 + zlib.crc32(f"{kind}|{name}".encode("utf-8")) % 900000
        while cid in used:
            cid += 1
        used.add(cid)
        out[name] = cid
    return out


def _entry(kind, it, n, cid, epg=None):
    cat = {"category_id": cid, "category_ids": [int(cid)]}
    if kind == "live":
        return {"num": n, "name": it.name, "stream_type": "live", "stream_id": _sid(it.id),
                "stream_icon": it.logo, "epg_channel_id": (epg if epg is not None else it.epg_id) or None,
                "added": it.added or "0", "is_adult": "0", "custom_sid": "", "tv_archive": 1 if it.arch else 0,
                "direct_source": "", "tv_archive_duration": it.arch or 0, **cat}
    if kind == "vod":
        return {"num": n, "name": it.name, "stream_type": "movie", "stream_id": _sid(it.id),
                "stream_icon": it.logo, "rating": it.rating or "0", "rating_5based": _rating5(it.rating),
                "added": it.added or "0", "is_adult": "0", "container_extension": it.ext or "mp4",
                "custom_sid": "", "direct_source": "", **cat}
    return {"num": n, "name": it.name, "series_id": _sid(it.id), "cover": it.logo, "plot": it.plot,
            "cast": "", "director": "", "genre": "", "releaseDate": "", "last_modified": it.added or "0",
            "rating": it.rating or "0", "rating_5based": _rating5(it.rating), "backdrop_path": [],
            "youtube_trailer": "", "episode_run_time": "0", **cat}


class Snapshot:
    def __init__(self, lib, placeholders=False, account=1):
        self.placeholders = placeholders
        self.fill = {}                 # {guide id: channel name} for placeholder guide entries (when on)
        self.names = {}                # {guide id: channel name} for every live channel that has an id (for name matching)
        self.conn = dict(lib.login_for(account))
        # The project's other login. A provider's guide depends on the login (a bigger package has more channels), so a
        # channel this login's guide lacks is looked for in the other login's guide too.
        self.alt_conn = dict(lib.connection if account in (2, 3) else lib.connection2)
        self.logins = lib.logins()          # every provider this list draws on (a master list has several)
        self.route = {}                     # master lists: {(kind, id): (login, the provider's own id)}
        self.use_provider_epg = lib.use_provider_epg
        self.extra_epg = list(lib.epg_sources)
        self.cats, self.rows, self.meta = {}, {}, {}
        self.wanted_epg = set()
        for kind in KINDS:
            active = [it for it in lib.ordered(kind) if not it.deleted and not it.gone]
            favs = [(n, it) for n, it in enumerate(active, 1) if it.fav]
            names = {it.category for it in active}
            if favs:
                names.add(FAV_NAME)
            ids = category_ids(names, kind)
            order = sorted(ids, key=lambda n: (n != FAV_NAME, n.lower()))      # favorites first
            self.cats[kind] = [{"category_id": str(ids[n]), "category_name": n, "parent_id": 0}
                               for n in order]
            rows, meta = [], {}
            for n, it in enumerate(active, 1):
                cid = str(ids[it.category])
                gid = placeholder.guide_id(it, placeholders) if kind == "live" else it.epg_id
                rows.append((cid, _entry(kind, it, n, cid, gid)))
                if lib.is_master:
                    self.route[(kind, it.id)] = (lib.conn_for(it), it.sid)
                if kind == "live" and placeholders:
                    self.fill.setdefault(gid, it.name)
                if kind == "live" and gid:
                    self.names.setdefault(gid, it.name)
                m = {"name": it.name, "cid": cid, "logo": it.logo, "epg": gid, "ext": it.ext,
                     "plot": it.plot}
                if kind == "series":
                    m["skip"] = {e["id"] for e in (it.episodes or []) if e.get("skip")}
                    m["eps"] = it.episodes
                meta[it.id] = m
                if kind == "live" and it.epg_id:
                    self.wanted_epg.add(it.epg_id)
            fcid = str(ids[FAV_NAME]) if favs else None
            for n, it in favs:                       # copies, listed again under "Favorites"
                copy = _entry(kind, it, n, fcid, placeholder.guide_id(it, placeholders) if kind == "live" else it.epg_id)
                copy["series_id" if kind == "series" else "stream_id"] = _sid(fav_id(it.id))
                rows.append((fcid, copy))
            self.rows[kind], self.meta[kind] = rows, meta
        self._cache, self._lock = {}, threading.Lock()

    def counts(self):
        return {k: len(self.rows[k]) for k in KINDS}

    def target(self, kind, sid):
        """(provider login, the provider's own id) for a channel id as players see it."""
        return self.route.get((kind, str(sid)), (self.conn, sid))

    def payload(self, what, kind, cid=None):
        """(raw_json, gzipped_json) for a category list or stream list, cached."""
        key = (what, kind, cid)
        with self._lock:
            hit = self._cache.get(key)
        if hit:
            return hit
        if what == "cats":
            data = self.cats[kind]
        else:
            data = [e for c, e in self.rows[kind] if cid in (None, "") or c == cid]
        raw = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        hit = (raw, gzip.compress(raw, 5))
        with self._lock:
            self._cache[key] = hit
        return hit

    def epg_sources(self):
        out = []
        if self.use_provider_epg:
            if self.route:
                for n, c in enumerate(self.logins, 1):
                    out.append((f"Provider guide {n}", xmltv_url(c)))
            elif self.conn.get("server"):
                out.append(("Provider guide", xmltv_url(self.conn)))
                alt = self.alt_conn
                if alt.get("server") and alt.get("username") and xmltv_url(alt) != xmltv_url(self.conn):
                    out.append(("Provider guide (other login)", xmltv_url(alt)))
        for u in self.extra_epg:
            out.append((epg.label_for(u), u))
        return out


# ======================================================================
# Guide handling
# ======================================================================
def _xmltv_ts(s):
    if not s:
        return None
    parts = s.strip().split()
    try:
        t = calendar.timegm(time.strptime(parts[0][:14], "%Y%m%d%H%M%S"))
    except ValueError:
        return None
    if len(parts) > 1 and re.fullmatch(r"[+-]\d{4}", parts[1]):
        sign = 1 if parts[1][0] == "+" else -1
        t -= sign * (int(parts[1][1:3]) * 3600 + int(parts[1][3:5]) * 60)
    return t


def _b64(s):
    return base64.b64encode((s or "").encode("utf-8")).decode("ascii")


class LocalEpg:
    """Short-EPG lookups from the merged guide file (only a window around 'now' is kept in memory)."""

    def __init__(self, path, back_hours=2, fwd_hours=36):
        self.path, self.back, self.fwd = path, back_hours, fwd_hours
        self._idx, self._mtime, self._lock = None, None, threading.Lock()

    def _ensure(self):
        try:
            m = os.path.getmtime(self.path)
        except OSError:
            return False
        with self._lock:
            if self._idx is not None and self._mtime == m:
                return True
            now = time.time()
            lo, hi = now - 3600 * self.back, now + 3600 * self.fwd
            idx = collections.defaultdict(list)
            with epg.open_maybe_gz(self.path) as f:
                for el in epg.iter_top(f):
                    if el.tag != "programme":
                        continue
                    st, sp = _xmltv_ts(el.get("start")), _xmltv_ts(el.get("stop"))
                    if st is None or sp is None or sp < lo or st > hi:
                        continue
                    idx[el.get("channel")].append(
                        (st, sp, el.findtext("title") or "", (el.findtext("desc") or "")[:300]))
            for lst in idx.values():
                lst.sort()
            self._idx, self._mtime = idx, m
            return True

    def listings(self, epg_id, limit):
        if not epg_id or not self._ensure():
            return []
        now = time.time()
        out = []
        for st, sp, title, desc in self._idx.get(epg_id, ()):
            if sp <= now:
                continue
            fmt = lambda t: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))   # noqa: E731
            out.append({"id": str(st), "epg_id": epg_id, "title": _b64(title), "lang": "",
                        "start": fmt(st), "end": fmt(sp), "description": _b64(desc),
                        "channel_id": epg_id, "start_timestamp": str(st), "stop_timestamp": str(sp)})
            if len(out) >= limit:
                break
        return out


class EpgKeeper(threading.Thread):
    """Keeps one merged guide file (epg.xml.gz) fresh in the background."""

    def __init__(self, owner, hours):
        super().__init__(daemon=True)
        self.owner, self.hours = owner, max(1, hours)
        self.stop_evt, self.kick_evt = threading.Event(), threading.Event()
        self.status = "waiting"
        self.retries, self.retry_at, self.hold_until = 0, None, 0.0
        self.last_error, self.last_ok = "", 0.0
        self.failed_labels = []                       # which sources failed on the last attempt

    def kick(self):
        self.kick_evt.set()

    def stop(self):
        self.stop_evt.set()
        self.kick_evt.set()

    def _meta(self):
        try:
            return json.loads(self.owner.epg_meta.read_text())
        except (OSError, ValueError):
            return {}

    def _sig(self, snap):
        urls = [u for _, u in snap.epg_sources()]
        fill = "\n".join(f"{g}\t{n}" for g, n in sorted(snap.fill.items()))
        names = "\n".join(f"{g}\t{n}" for g, n in sorted(snap.names.items()))
        return {"ids": zlib.crc32("\n".join(sorted(snap.wanted_epg)).encode()), "sources": urls,
                "bridge": epg.BRIDGE_VERSION, "names": zlib.crc32(names.encode()),
                "local": [epg.local_stamp(u) for u in urls], "fill": zlib.crc32(fill.encode()) if fill else 0,
                "ph": bool(snap.placeholders)}

    def _due(self, snap, force):
        if force or not self.owner.epg_file.exists():
            return True
        meta = self._meta()
        age = time.time() - meta.get("ts", 0)
        if age > self.hours * 3600:
            return True
        if meta.get("failed") and age > 300:                # last build was missing a guide that failed to download: try again
            return True
        sig = self._sig(snap)
        if meta.get("bridge") != sig["bridge"]:             # the name matching was added or changed: rebuild once
            return True
        if meta.get("ph", False) != sig["ph"]:              # placeholders switched on or off: rebuild right away
            return True
        if meta.get("local") != sig["local"]:               # a guide file on this PC was replaced/edited
            return True
        return age > 900 and (meta.get("ids") != sig["ids"] or meta.get("sources") != sig["sources"]
                              or meta.get("fill", 0) != sig["fill"] or meta.get("names") != sig["names"])

    def _publish(self, tmp):
        """Puts the new guide in place. On Windows the swap fails while something has the old file open (an app still
        downloading it, or antivirus scanning the new one), so it is retried for a while; if the old file stays busy the
        new guide is saved under a fresh name and served from there."""
        dest = self.owner.epg_file
        for attempt in range(10):
            if not os.path.exists(tmp):
                # Something else took or removed the new file (antivirus, or another build): nothing is left to publish.
                self.owner.log("guide: the new guide file disappeared before it could be put in place; it will be built again")
                raise OSError("the new guide file disappeared")
            try:
                os.replace(tmp, dest)
                return
            except OSError as e:
                if attempt == 0:
                    self.owner.log(f"guide file is busy ({_hide_login(e)}); trying again")
                if self.stop_evt.wait(min(4, 0.5 * (attempt + 1))):
                    break
        base = dest.name[:-len(".xml.gz")].split("-v")[0]
        alt = dest.with_name(f"{base}-v{int(time.time())}.xml.gz")
        os.replace(tmp, alt)                          # a new name can't be busy
        self.owner.epg_file = alt
        self.owner.log(f"guide file stayed busy; serving the new guide from {alt.name}")
        for old in dest.parent.glob(f"{base}*.xml.gz"):       # tidy up the older copies that can be removed
            if old != alt:
                try:
                    old.unlink()
                except OSError:
                    pass

    def rebuild(self, snap, force=False):
        sources = snap.epg_sources()
        if not sources and not snap.fill:
            self.status = "no guide sources"
            return
        self.status = "reading guides..."
        usable, failed = [], 0
        self.failed_labels = []
        for label, url in sources:
            p = epg.source_path(url)
            try:
                if force or not epg.is_fresh(url, GUIDE_FRESH_SECONDS):
                    epg.download(url, p, self.owner.ua)
            except Exception as e:                              # noqa: BLE001
                failed += 1
                self.failed_labels.append(label)
                self.last_error = f"{time.strftime('%H:%M')} {label}: {_hide_login(e)}"
                have = "; using the last saved copy" if p.exists() else "; no saved copy to fall back on"
                self.owner.log(f"guide download failed ({label}): {_hide_login(e)}{have}")
            if p.exists():
                usable.append((label, url))
        if not usable and not snap.fill:
            self.status = "failed: no guide could be downloaded"
            return failed or 1
        self.status = "merging guides..."
        SERVER_DIR.mkdir(parents=True, exist_ok=True)
        # Its own temporary name each time, so two builds (or a leftover) can never write the same file.
        tmp = f"{self.owner.epg_file}.{os.getpid()}.{int(time.time())}.tmp"
        stats = epg.merge_xmltv(usable, snap.wanted_epg, tmp, self.owner.ua, gz=True, fill=snap.fill, names=snap.names)
        # A guide with far fewer channels than the last good one is almost certainly a smaller or partial download (for
        # example a login with a smaller package): keep serving the good one instead of replacing it.
        before = self._meta().get("channels", 0)
        if not force and before >= 200 and stats["channels"] < before * 0.5 and self.owner.epg_file.exists():
            try:
                os.remove(tmp)
            except OSError:
                pass
            self.last_error = (f"{time.strftime('%H:%M')} the new guide had only {stats['channels']:,} channels "
                               f"(was {before:,}); kept the previous one")
            self.owner.log(f"guide: {self.last_error}")
            if stats.get("bridge_candidates"):
                self.owner.log(f"guide: (not used) matched {stats.get('bridged', 0):,} more channels to shows by name "
                               f"({stats['bridge_candidates']:,} had a same-named channel in a guide)")
                for mine, theirs in stats.get("bridge_samples", []):
                    self.owner.log(f"guide: by name: '{mine}' -> '{theirs}'")
            self.owner.log("guide: to use the new guide anyway, press 'rebuild guide' by hand")
            for src in stats.get("sources", []):         # which source came up short
                self.owner.log(f"guide source '{src['label']}' (not used): shows for {src['with_shows']:,} of your channels")
            for label, url in usable:
                try:
                    self.owner.log(f"guide file '{label}': {epg.source_path(url).stat().st_size / 1048576:,.1f} MB saved")
                except OSError:
                    pass
            self.status = f"guide ready: {before:,} channels (kept the previous one; the new download had {stats['channels']:,})"
            return failed or 1
        self._publish(tmp)
        meta = self._sig(snap)
        meta.update(ts=time.time(), failed=failed, file=self.owner.epg_file.name, **stats)
        self.owner.epg_meta.write_text(json.dumps(meta))
        self.owner.local_epg = LocalEpg(str(self.owner.epg_file))
        extra = f", plus {stats['placeholders']:,} placeholders" if stats.get("placeholders") else ""
        self.status = (f"guide ready: {stats['channels']:,} channels{extra}, {stats['programs']:,} programs "
                       f"(updated {time.strftime('%H:%M')})")
        self.last_ok = time.time()
        self.owner.log(self.status)
        if stats.get("bridge_candidates"):
            self.owner.log(f"guide: matched {stats.get('bridged', 0):,} more channels to shows by name "
                           f"({stats['bridge_candidates']:,} had a same-named channel in a guide)")
            for mine, theirs in stats.get("bridge_samples", []):
                self.owner.log(f"guide: by name: '{mine}' -> '{theirs}'")
        for src in stats.get("sources", []):
            self.owner.log(f"guide source '{src['label']}': shows for {src['with_shows']:,} of your channels, "
                           f"{src['used']:,} of them used")
        return failed

    @staticmethod
    def _human(secs):
        return f"{secs // 3600} hour{'s' if secs // 3600 != 1 else ''}" if secs >= 3600 else f"{max(1, round(secs / 60))} minutes"

    def _after_attempt(self, failed):
        """A source failing to download schedules a couple of gentle retries, then waits for the normal cycle."""
        now = time.time()
        if not failed:
            self.retries, self.retry_at, self.hold_until = 0, None, 0.0
            return
        if self.retries < len(GUIDE_RETRY_DELAYS):
            delay = GUIDE_RETRY_DELAYS[self.retries]
            self.retries += 1
            self.retry_at = self.hold_until = now + delay
            if self.failed_labels:
                what = "couldn't download " + ", ".join(f"'{n}'" for n in self.failed_labels)
            else:       # nothing failed to download: the new guide was turned down (see the line just before this)
                what = f"didn't use the new guide ({self.last_error or 'reason not recorded'})"
            self.owner.log(f"guide: {what}; trying again in {self._human(delay)} "
                           f"(retry {self.retries} of {len(GUIDE_RETRY_DELAYS)})")
        else:
            self.retries, self.retry_at = 0, None
            self.hold_until = now + self.hours * 3600
            which = ", ".join(f"'{n}'" for n in self.failed_labels)
            self.owner.log(f"guide: still can't download {which or 'everything'}; giving up for now and trying again at the "
                           f"next regular refresh (in about {self._human(self.hours * 3600)})")

    def run(self):
        force = False
        while not self.stop_evt.is_set():
            snap = self.owner.snap
            now = time.time()
            try:
                retrying = self.retry_at is not None and now >= self.retry_at
                if snap and (force or retrying or (now >= self.hold_until and self._due(snap, False))):
                    if force:
                        self.retries, self.retry_at, self.hold_until = 0, None, 0.0
                    self._after_attempt(self.rebuild(snap, force))
                elif snap and self.status == "waiting":
                    m = self._meta()
                    self.status = f"guide ready ({m.get('channels', 0):,} channels)"
            except Exception as e:                              # noqa: BLE001
                self.status = f"failed: {_hide_login(e)}"
                self.last_error = f"{time.strftime('%H:%M')} {_hide_login(e)}"
                self.owner.log(f"guide rebuild failed: {_hide_login(e)}")
                self._after_attempt(1)
            wait = 900
            if self.retry_at:
                wait = max(1, min(900, self.retry_at - time.time()))
            self.kick_evt.wait(wait)
            force = self.kick_evt.is_set() and not self.stop_evt.is_set()
            self.kick_evt.clear()


# ======================================================================
# HTTP handler
# ======================================================================
def _mask(path):
    path = re.sub(r"(password=)[^&]*", r"\1***", path)
    path = re.sub(r"^(/(?:live|movie|series|timeshift)/[^/]+/)[^/]+/", r"\1***/", path)
    return path


class _Handler(BaseHTTPRequestHandler):
    server_version = "XtreamLocal/1.0"

    # -- plumbing ----------------------------------------------------
    def log_message(self, *a):
        pass

    def log_request(self, code="-", size="-"):
        path = getattr(self, "path", None)
        if path is None:                                    # not a web request at all (junk or a wrong protocol): no line
            return
        if path.startswith("/_admin/status"):               # the launcher asks every few seconds; not worth a log line
            return
        self.srv.log(f"{self.client_address[0]}  {getattr(self, 'command', '?')} {_mask(path)}  ->  {code}")

    @property
    def srv(self):
        return self.server.owner

    def _send(self, code, body=b"", ctype="application/json; charset=utf-8", gz=None, extra=None):
        use_gz = gz is not None and "gzip" in self.headers.get("Accept-Encoding", "")
        data = gz if use_gz else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        if use_gz:
            self.send_header("Content-Encoding", "gzip")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.end_headers()

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        try:
            self._route()
        except (ConnectionError, TimeoutError):                  # the other end hung up: nothing to report
            pass
        except Exception as e:                                  # noqa: BLE001
            self.srv.log(f"ERROR {self.path}: {e}")
            logging.getLogger("xtream_server").error(traceback.format_exc())
            try:
                self._json({"error": str(e)}, 500)
            except OSError:
                pass

    # -- routing -----------------------------------------------------
    def _route(self):
        u = urllib.parse.urlsplit(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query, keep_blank_values=True).items()}
        path = urllib.parse.unquote(u.path)
        srv = self.srv
        m = STREAM_RE.match(path)
        if m:
            kind, user, pw, sid, ext = m.groups()
            if not srv.auth(user, pw):
                return self._send(403, b"forbidden", "text/plain")
            return self._stream(kind, unfav(sid), ext)
        t = TIMESHIFT_RE.match(path)
        if t:                                           # catch-up, path style
            user, pw, dur, start, sid, ext = t.groups()
            if not srv.auth(user, pw):
                return self._send(403, b"forbidden", "text/plain")
            conn, real = srv.snap.target("live", unfav(sid))
            return self._play(timeshift_url(conn, real, dur, start, ext or "ts"), conn)
        if path == "/streaming/timeshift.php":          # catch-up, php style
            if not srv.auth(q.get("username"), q.get("password")):
                return self._send(403, b"forbidden", "text/plain")
            conn, real = srv.snap.target("live", unfav(q.get("stream", "")))
            return self._play(timeshift_php_url(conn, real, q.get("duration", ""), q.get("start", "")), conn)
        if path in ("/player_api.php", "/panel_api.php"):
            if not srv.auth(q.get("username"), q.get("password")):
                return self._json({"user_info": {"auth": 0}, "server_info": {}})
            return self._api(q)
        if path == "/xmltv.php":
            if not srv.auth(q.get("username"), q.get("password")):
                return self._send(403, b"forbidden", "text/plain")
            return self._xmltv()
        if path == "/get.php":
            if not srv.auth(q.get("username"), q.get("password")):
                return self._send(403, b"forbidden", "text/plain")
            return self._m3u()
        if path.startswith("/_admin/"):                 # for a launcher on this same PC only
            if self.client_address[0] not in ("127.0.0.1", "::1"):
                return self._send(403, b"forbidden", "text/plain")
            if path == "/_admin/status":
                return self._json(srv.admin_status())
            if path == "/_admin/rebuild-guide":
                srv.rebuild_guide()
                return self._json({"ok": True, "guide": srv.epg_status()})
            return self._send(404, b"not found", "text/plain")
        if path in ("/", "/index.html"):
            c = srv.snap.counts()
            return self._send(200, (f"Xtream Editor local server is running. Live {c['live']:,}, "
                                    f"Movies {c['vod']:,}, Series {c['series']:,}.").encode(), "text/plain")
        self._send(404, b"not found", "text/plain")

    # -- API ---------------------------------------------------------
    def _api(self, q):
        srv, snap = self.srv, self.srv.snap
        action = q.get("action")
        if not action or action == "get_account_info":
            return self._json(srv.account_info(self.headers.get("Host", "")))
        if action in LIST_ACTIONS:
            what, kind = LIST_ACTIONS[action]
            raw, gz = snap.payload(what, kind, q.get(CAT_ID_PARAM) or None)
            return self._send(200, raw, gz=gz)
        if action == "get_series_info":
            return self._json(srv.series_info(snap, unfav(q.get("series_id", ""))))
        if action == "get_vod_info":
            return self._json(srv.vod_info(snap, unfav(q.get("vod_id", ""))))
        if action == "get_simple_data_table":           # full-day guide incl. past shows (has_archive flags)
            return self._json(srv.day_epg(snap, unfav(q.get("stream_id", ""))))
        if action == "get_short_epg":
            return self._json(srv.short_epg(snap, unfav(q.get("stream_id", "")), int(q.get("limit") or 4)))
        self._json([])

    def _xmltv(self):
        srv = self.srv
        if srv.epg_mode == "provider":
            self.send_response(302)
            self.send_header("Location", xmltv_url((srv.snap.logins or [srv.snap.conn])[0]))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if srv.epg_mode == "none" or not srv.epg_file.exists():
            return self._send(200, b'<?xml version="1.0" encoding="UTF-8"?><tv></tv>', "application/xml")
        size = srv.epg_file.stat().st_size
        gz_ok = "gzip" in self.headers.get("Accept-Encoding", "")
        self.send_response(200)
        self.send_header("Content-Type", "application/xml")
        if gz_ok:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(size))
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(srv.epg_file, "rb") as raw:
            f = raw if gz_ok else gzip.GzipFile(fileobj=raw)
            while True:
                chunk = f.read(1 << 16)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def _m3u(self):
        srv, snap = self.srv, self.srv.snap
        base = f"http://{self.headers.get('Host') or srv.base_url().split('//')[1]}"
        u, p = urllib.parse.quote(srv.user, safe=""), urllib.parse.quote(srv.password, safe="")
        cat = {k: {c["category_id"]: c["category_name"] for c in snap.cats[k]} for k in KINDS}
        lines = ["#EXTM3U"]
        for kind, seg, defext in (("live", "live", "ts"), ("vod", "movie", "mp4")):
            for cid, e in snap.rows[kind]:
                sid = e["stream_id"]
                ext = defext if kind == "live" else e.get("container_extension", defext)
                lines.append(_extinf(e.get("epg_channel_id") or "", e["name"], e["stream_icon"], cat[kind][cid]))
                lines.append(f"{base}/{seg}/{u}/{p}/{sid}.{ext}")
        self._send(200, ("\n".join(lines) + "\n").encode("utf-8"), "audio/x-mpegurl; charset=utf-8")

    # -- playback ----------------------------------------------------
    def _stream(self, kind, sid, ext):
        kind = "vod" if kind == "movie" else kind               # URL says "movie", the library says "vod"
        conn, real = self.srv.snap.target(kind, sid)
        self._play(stream_url(conn, kind, real, ext or ""), conn)

    def _play(self, url, conn):
        if self.srv.stream_mode == "proxy":
            return self._proxy(url, conn.get("ua") or DEFAULT_UA)
        self.send_response(302)
        self.send_header("Location", url)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _proxy(self, url, ua):
        headers = {"User-Agent": ua}
        if self.headers.get("Range"):
            headers["Range"] = self.headers["Range"]
        try:
            r = requests.request("HEAD" if self.command == "HEAD" else "GET", url, headers=headers,
                                 stream=True, timeout=(10, 60), allow_redirects=True)
        except requests.RequestException as e:
            return self._send(502, f"provider unreachable: {e}".encode(), "text/plain")
        try:
            self.send_response(r.status_code)
            for k in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
                if k in r.headers:
                    self.send_header(k, r.headers[k])
            self.end_headers()
            if self.command != "HEAD":
                for chunk in r.iter_content(1 << 16):
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass                                                # player stopped watching
        finally:
            r.close()


class _HTTPD(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def handle_error(self, request, client_address):
        """A client that hangs up or sends something that isn't HTTP is normal on a home network, not worth a traceback."""
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError, ValueError)):
            return
        super().handle_error(request, client_address)


# ======================================================================
# The server object the app and the CLI use
# ======================================================================
class XtreamServer:
    def __init__(self):
        self.httpd = self.thread = self.snap = self.keeper = self.local_epg = None
        self.port = None
        self.user = self.password = ""
        self.stream_mode = "redirect"
        self.epg_mode = "merged"
        self.placeholders = False
        self.account = 1
        self.epg_file = SERVER_DIR / "epg.xml.gz"
        self.epg_meta = SERVER_DIR / "epg.meta.json"
        self.ua = DEFAULT_UA
        self.lines = collections.deque(maxlen=400)
        self.echo = None                      # optional callable(str), e.g. print for the CLI
        self._local = threading.local()
        self._pcache, self._plock = {}, threading.Lock()
        self._logger = None

    @property
    def running(self):
        return self.httpd is not None

    # -- lifecycle -----------------------------------------------------
    def start(self, lib, port, user, password, stream_mode="redirect", epg_mode="merged",
              epg_hours=12, host="0.0.0.0", placeholders=False, account=1):
        self.stop()
        self.account = account if account in (2, 3) else 1
        login = lib.login_for(self.account)
        if lib.is_master:
            login = (lib.logins() or [{}])[0]
        if not login.get("server"):
            raise ValueError("No second login in this project yet. Add it in the editor (File > Second login)."
                             if self.account == 2 else
                             "No third login in this project yet. Add it in the editor (File > Third login)."
                             if self.account == 3 else
                             "No provider login in this project yet. Fetch from the server first.")
        self.user, self.password = user, password
        self.stream_mode, self.epg_mode = stream_mode, epg_mode
        self.ua = login.get("ua") or DEFAULT_UA
        self.placeholders = bool(placeholders) and epg_mode == "merged"
        self.snap = Snapshot(lib, self.placeholders, self.account)
        self._init_logger(port)
        self.httpd = _HTTPD((host, int(port)), _Handler)
        self.httpd.owner = self
        self.port = self.httpd.server_address[1]
        self.epg_file = SERVER_DIR / f"epg-{self.port}.xml.gz"
        self.epg_meta = SERVER_DIR / f"epg-{self.port}.meta.json"
        try:                                           # a guide that had to be saved under another name last time
            saved = json.loads(self.epg_meta.read_text()).get("file")
            if saved and (SERVER_DIR / saved).exists():
                self.epg_file = SERVER_DIR / saved
        except (OSError, ValueError):
            pass
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.local_epg = LocalEpg(str(self.epg_file)) if epg_mode == "merged" else None
        if epg_mode == "merged":
            self.keeper = EpgKeeper(self, epg_hours)
            self.keeper.start()
        c = self.snap.counts()
        self.log(f"server started on port {self.port}: {c['live']:,} live, {c['vod']:,} movies, "
                 f"{c['series']:,} series ({stream_mode} mode)")

    def update(self, lib):
        """Swap in a fresh snapshot after edits. Cheap enough to call after every burst of changes."""
        if not self.running:
            return 0.0
        t = time.time()
        self.snap = Snapshot(lib, self.placeholders, self.account)
        with self._plock:
            self._pcache.clear()
        return time.time() - t

    def rebuild_guide(self):
        if self.keeper:
            self.keeper.kick()

    def stop(self):
        if self.keeper:
            self.keeper.stop()
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
        self.httpd = self.thread = self.keeper = None

    # -- helpers -------------------------------------------------------
    def _init_logger(self, port=0):
        name = f"xtream_server.{port}"
        if self._logger and self._logger.name == name:
            return
        SERVER_DIR.mkdir(parents=True, exist_ok=True)
        lg = logging.getLogger(name)
        lg.setLevel(logging.INFO)
        if not lg.handlers:
            h = logging.handlers.RotatingFileHandler(SERVER_DIR / f"server-{port}.log", maxBytes=1_000_000,
                                                     backupCount=2, encoding="utf-8")
            h.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))
            lg.addHandler(h)
        self._logger = lg

    def log(self, line):
        stamp = time.strftime("%H:%M:%S")
        self.lines.append(f"{stamp}  {line}")
        if self._logger:
            self._logger.info(line)
        if self.echo:
            try:
                self.echo(f"{stamp}  {line}")
            except Exception:                                   # noqa: BLE001
                pass

    def auth(self, user, pw):
        return user == self.user and pw == self.password

    def base_url(self):
        from .webserver import lan_ip
        return f"http://{lan_ip()}:{self.port}"

    def epg_status(self):
        if self.epg_mode == "provider":
            return "using the provider's own guide"
        if self.epg_mode == "none":
            return "no guide"
        return self.keeper.status if self.keeper else "off"

    def admin_status(self):
        """What the launcher's status window shows (no logins in here)."""
        k, c = self.keeper, self.snap.counts()
        return {"port": self.port, "account": self.account, "mode": self.stream_mode, "epg_mode": self.epg_mode,
                "guide": self.epg_status(), "guide_error": getattr(k, "last_error", "") if k else "",
                "guide_ok_at": getattr(k, "last_ok", 0) if k else 0,
                "live": c["live"], "vod": c["vod"], "series": c["series"], "recent": list(self.lines)[-5:]}

    def account_info(self, host):
        name, _, port = host.partition(":")
        return {
            "user_info": {"username": self.user, "password": self.password, "message": "",
                          "auth": 1, "status": "Active", "exp_date": "4102444800", "is_trial": "0",
                          "active_cons": "0", "created_at": "1600000000", "max_connections": "10",
                          "allowed_output_formats": ["m3u8", "ts"]},
            "server_info": {"url": name or "127.0.0.1", "port": port or str(self.port), "https_port": "",
                            "server_protocol": "http", "rtmp_port": "", "timezone": time.tzname[0],
                            "timestamp_now": int(time.time()),
                            "time_now": time.strftime("%Y-%m-%d %H:%M:%S")},
        }

    # -- calls to the real provider ---------------------------------------
    def _client(self, conn):
        key = tuple(sorted(conn.items()))
        if getattr(self._local, "key", None) != key:
            self._local.client = XtreamClient(**{**conn, "timeout": 25})
            self._local.key = key
        return self._local.client

    def provider_json(self, snap, action, ttl=0, conn=None, **params):
        conn = conn or snap.conn
        key = (conn.get("server"), conn.get("username"), action, tuple(sorted(params.items())))
        now = time.time()
        if ttl:
            with self._plock:
                hit = self._pcache.get(key)
            if hit and now - hit[0] < ttl:
                return hit[1]
        try:
            data = self._client(conn)._api(action, **params)
        except Exception as e:                                  # noqa: BLE001
            self.log(f"provider call {action} failed: {e}")
            return None
        if ttl and data:
            with self._plock:
                if len(self._pcache) > 800:
                    self._pcache.clear()
                self._pcache[key] = (now, data)
        return data

    def series_info(self, snap, sid):
        m = snap.meta["series"].get(sid)
        data = self.provider_json(snap, "get_series_info", ttl=1800, series_id=sid)
        if not isinstance(data, dict) or not data.get("episodes"):
            # provider unreachable: fall back on whatever episodes we already pulled
            eps = {}
            for e in (m or {}).get("eps") or []:
                eps.setdefault(str(e["season"]), []).append(
                    {"id": e["id"], "episode_num": e["ep"], "title": e["title"], "season": e["season"],
                     "container_extension": e.get("ext", "mp4"), "info": {}})
            data = {"seasons": [], "info": {}, "episodes": eps}
        else:
            data = dict(data)
            skip = (m or {}).get("skip") or set()
            raw = data["episodes"]
            if skip:
                if isinstance(raw, dict):
                    data["episodes"] = {s: [e for e in lst if str(e.get("id")) not in skip]
                                        for s, lst in raw.items()}
                elif isinstance(raw, list):
                    data["episodes"] = [[e for e in lst if str(e.get("id")) not in skip]
                                        if isinstance(lst, list) else lst for lst in raw]
        if m:                                                   # show your edits in the details page
            info = dict(data.get("info") or {})
            info.update(name=m["name"], cover=m["logo"], category_id=m["cid"])
            if m["plot"] and not info.get("plot"):
                info["plot"] = m["plot"]
            data["info"] = info
        return data

    def vod_info(self, snap, vid):
        m = snap.meta["vod"].get(vid)
        data = self.provider_json(snap, "get_vod_info", ttl=3600, vod_id=vid)
        if isinstance(data, dict) and data.get("info") is not None:
            data = dict(data)
            if m:
                md = dict(data.get("movie_data") or {})
                md.update(name=m["name"], category_id=m["cid"])
                data["movie_data"] = md
            return data
        return {"info": {"name": (m or {}).get("name", ""), "movie_image": (m or {}).get("logo", "")},
                "movie_data": {"stream_id": _sid(vid), "name": (m or {}).get("name", ""),
                               "category_id": (m or {}).get("cid", ""),
                               "container_extension": (m or {}).get("ext") or "mp4"}}

    def day_epg(self, snap, sid):
        """The provider's own day listing (it marks which past shows can still be watched via catch-up);
        falls back to the local guide's upcoming shows if the provider can't be reached."""
        if sid in snap.meta["live"]:
            conn, real = snap.target("live", sid)
            data = self.provider_json(snap, "get_simple_data_table", ttl=300, conn=conn, stream_id=real)
            if isinstance(data, dict) and data.get("epg_listings"):
                return data
        return self.short_epg(snap, sid, 20)

    def short_epg(self, snap, sid, limit):
        m = snap.meta["live"].get(sid)
        if not m:
            return {"epg_listings": []}
        if self.local_epg and m["epg"]:
            got = self.local_epg.listings(m["epg"], limit)
            if got:
                return {"epg_listings": got}
        conn, real = snap.target("live", sid)
        data = self.provider_json(snap, "get_short_epg", conn=conn, stream_id=real, limit=limit)
        if isinstance(data, dict) and data.get("epg_listings"):
            return data
        return {"epg_listings": []}
