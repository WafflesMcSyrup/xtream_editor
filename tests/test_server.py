"""Checks the local Xtream server against the mock provider.
Run:  python tests/test_server.py
"""
import gzip
import json
import os
os.environ.setdefault("PYTHONUNBUFFERED", "1")   # child programs print straight away, so killing them loses nothing
import subprocess
import sys
import tempfile
import time

TMP = tempfile.mkdtemp()
os.environ["HOME"] = TMP                    # keep cache/settings/logs out of the real home
os.environ["USERPROFILE"] = TMP
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import requests                                                  # noqa: E402

from core.models import Library                                  # noqa: E402
from core.xtream import XtreamClient, fetch_all, fetch_episodes  # noqa: E402
from core.xtream_server import XtreamServer, category_ids        # noqa: E402

PROV, LOCAL = 18090, 18091
LIVE, VOD, SER = 5000, 2000, 90
fails = 0


def check(cond, msg):
    global fails
    print(("PASS  " if cond else "FAIL  ") + msg)
    if not cond:
        fails += 1


def api(action=None, user="u1", pw="p1", **kw):
    params = {"username": user, "password": pw, **kw}
    if action:
        params["action"] = action
    r = requests.get(f"http://127.0.0.1:{LOCAL}/player_api.php", params=params, timeout=30)
    return r.json()


prov = subprocess.Popen([sys.executable, os.path.join(ROOT, "mock_server.py"), "--port", str(PROV),
                         "--live", str(LIVE), "--vod", str(VOD), "--series", str(SER)],
                        stdout=subprocess.DEVNULL)
time.sleep(1.5)
srv = XtreamServer()
try:
    conn = {"server": f"http://127.0.0.1:{PROV}", "username": "demo", "password": "demo", "ua": "t"}
    lib = Library()
    lib.connection = dict(conn)
    lib.merge_server(fetch_all(XtreamClient(**conn))["items"])
    lib.epg_sources = [f"http://127.0.0.1:{PROV}/extra_epg.xml.gz"]
    live = lib.ordered("live")

    # edits: rename, delete, recategorize, EPG id borrowed from the extra guide
    lib.change([(live[0], "name", "Edited One"), (live[1], "deleted", True),
                (live[2], "category", "My Faves"), (live[3], "category", "My Faves")], "edits")
    # the mock's extra guide only covers even-numbered channels that have no ID of their own
    gap = next(i for i in live if not i.epg_id and not i.deleted and (int(i.id) - 1000) % 2 == 0)
    lib.change([(gap, "epg_id", "extra-%d" % (int(gap.id) - 1000))], "epg")
    fast = next(i for i in live if i.epg_id and not i.deleted and i.epg_id.startswith("ch"))

    srv.start(lib, LOCAL, "u1", "p1", "redirect", "merged", 12, host="127.0.0.1")
    check(srv.running, "server started")

    # --- auth
    check(api(user="u1", pw="nope")["user_info"]["auth"] == 0, "wrong password -> auth 0")
    ai = api()
    check(ai["user_info"]["auth"] == 1 and ai["server_info"]["port"] == str(LOCAL), "account info, port from Host header")
    check(requests.get(f"http://127.0.0.1:{LOCAL}/live/u1/bad/1001.ts", allow_redirects=False).status_code == 403,
          "stream URL with wrong password is refused")

    # --- sections like a real provider
    lc, vc, sc = api("get_live_categories"), api("get_vod_categories"), api("get_series_categories")
    check(len(lc) > 10 and len(vc) == 8 and len(sc) == 8, f"three sections with categories ({len(lc)}/{len(vc)}/{len(sc)})")
    check(all(set(c) >= {"category_id", "category_name", "parent_id"} and isinstance(c["category_id"], str) for c in lc),
          "category fields look like Xtream")
    ls = api("get_live_streams")
    check(len(ls) == LIVE - 1, f"all live streams, deleted one hidden ({len(ls)})")
    check(ls[0]["name"] == "Edited One" and ls[0]["stream_id"] == int(live[0].id), "renamed channel served, original stream id kept")
    check(all(live[1].name != e["name"] for e in ls), "deleted channel not served")
    check([e["num"] for e in ls[:3]] == [1, 2, 3], "order numbers follow your order")
    check(len(api("get_vod_streams")) == VOD and len(api("get_series")) == SER, "movies and series lists")

    fav = next(c for c in lc if c["category_name"] == "My Faves")
    in_fav = api("get_live_streams", category_id=fav["category_id"])
    check(len(in_fav) == 2 and {e["name"] for e in in_fav} == {live[2].name, live[3].name}, "category_id filter works + your new category exists")
    check(fav["category_id"] == str(category_ids({"My Faves", "x"}, "live")["My Faves"]), "category ids are stable by name")
    first_cat = next(c for c in lc if c["category_name"].startswith("US | News"))
    sub = api("get_live_streams", category_id=first_cat["category_id"])
    check(sub and all(e["category_id"] == first_cat["category_id"] for e in sub), "streams carry their category id")
    check(api("get_live_streams", category_id="999")[:1] == [], "unknown category -> empty list")

    # gzip
    r = requests.get(f"http://127.0.0.1:{LOCAL}/player_api.php",
                     params={"username": "u1", "password": "p1", "action": "get_live_streams"},
                     headers={"Accept-Encoding": "gzip"})
    check(r.headers.get("Content-Encoding") == "gzip" and len(r.json()) == LIVE - 1, "gzip responses decode fine")

    # --- series: passthrough + skipped episodes hidden + edits shown
    s0 = lib.ordered("series")[0]
    s0.episodes = fetch_episodes(XtreamClient(**conn), s0.id)
    s0.episodes[0]["skip"] = True
    lib.change([(s0, "name", "My Show")], "rename show")
    srv.update(lib)
    si = api("get_series_info", series_id=s0.id)
    ids = [e["id"] for lst in si["episodes"].values() for e in lst]
    check(len(ids) == len(s0.episodes) - 1 and s0.episodes[0]["id"] not in ids, "skipped episodes are hidden")
    check(si["info"]["name"] == "My Show", "edited show name appears in details")

    # --- vod info
    v0 = lib.ordered("vod")[0]
    vi = api("get_vod_info", vod_id=v0.id)
    check(vi["info"]["plot"] == "Provider plot", "movie details come from the provider")

    # --- playback goes to the real provider
    r = requests.get(f"http://127.0.0.1:{LOCAL}/live/u1/p1/{live[0].id}.ts", allow_redirects=False)
    check(r.status_code == 302 and r.headers["Location"] == f"http://127.0.0.1:{PROV}/live/demo/demo/{live[0].id}.ts",
          "live play -> redirect to provider URL")
    r = requests.get(f"http://127.0.0.1:{LOCAL}/movie/u1/p1/{v0.id}.mkv", allow_redirects=False)
    check(r.headers["Location"].endswith(f"/movie/demo/demo/{v0.id}.mkv"), "movie play -> redirect")
    ep = s0.episodes[1]
    r = requests.get(f"http://127.0.0.1:{LOCAL}/series/u1/p1/{ep['id']}.mkv", allow_redirects=False)
    check(r.headers["Location"].endswith(f"/series/demo/demo/{ep['id']}.mkv"), "episode play -> redirect")

    # --- proxy mode (with Range)
    srv.stream_mode = "proxy"
    r = requests.get(f"http://127.0.0.1:{LOCAL}/live/u1/p1/{live[0].id}.ts", allow_redirects=False)
    check(r.status_code == 200 and r.content.startswith(b"STREAM /live/demo/demo/"), "proxy mode relays the stream")
    r = requests.get(f"http://127.0.0.1:{LOCAL}/movie/u1/p1/{v0.id}.mp4", headers={"Range": "bytes=0-9"})
    check(r.status_code == 206 and len(r.content) == 10, "proxy mode passes Range requests")
    srv.stream_mode = "redirect"

    # --- live edits show up after update()
    lib.change([(live[5], "name", "Changed After Start")], "late edit")
    t = srv.update(lib)
    check(any(e["name"] == "Changed After Start" for e in api("get_live_streams")), f"update() picks up edits ({t*1000:.0f} ms)")

    # --- catch-up (timeshift)
    arch_ch = next(i for i in live if i.arch and not i.deleted)
    no_arch = next(i for i in live if not i.arch and not i.deleted)
    es = {e["stream_id"]: e for e in api("get_live_streams")}
    check(es[int(arch_ch.id)]["tv_archive"] == 1 and es[int(arch_ch.id)]["tv_archive_duration"] == 7, "catch-up flag and days are served")
    check(es[int(no_arch.id)]["tv_archive"] == 0, "channels without catch-up say so")
    r = requests.get(f"http://127.0.0.1:{LOCAL}/timeshift/u1/p1/60/2026-10-14:12-00/{arch_ch.id}.ts", allow_redirects=False)
    check(r.status_code == 302 and r.headers["Location"] == f"http://127.0.0.1:{PROV}/timeshift/demo/demo/60/2026-10-14%3A12-00/{arch_ch.id}.ts",
          f"timeshift (path style) redirects to the provider ({r.headers.get('Location')})")
    r = requests.get(f"http://127.0.0.1:{LOCAL}/streaming/timeshift.php", params={"username": "u1", "password": "p1", "stream": arch_ch.id,
                                                                                  "start": "2026-10-14:12-00", "duration": "60"}, allow_redirects=False)
    loc = r.headers.get("Location", "")
    check(r.status_code == 302 and loc.startswith(f"http://127.0.0.1:{PROV}/streaming/timeshift.php?username=demo&password=demo")
          and f"stream={arch_ch.id}" in loc and "duration=60" in loc, "timeshift (php style) redirects to the provider")
    check(requests.get(f"http://127.0.0.1:{LOCAL}/timeshift/u1/WRONG/60/2026-10-14:12-00/{arch_ch.id}.ts", allow_redirects=False).status_code == 403,
          "timeshift needs the local login")
    srv.stream_mode = "proxy"
    r = requests.get(f"http://127.0.0.1:{LOCAL}/timeshift/u1/p1/60/2026-10-14:12-00/{arch_ch.id}.ts")
    check(r.status_code == 200 and r.content.startswith(b"TIMESHIFT /timeshift/demo/demo/60/"), "timeshift is relayed in relay mode")
    r = requests.get(f"http://127.0.0.1:{LOCAL}/streaming/timeshift.php", params={"username": "u1", "password": "p1", "stream": arch_ch.id,
                                                                                  "start": "S", "duration": "5"})
    check(r.content.startswith(b"TIMESHIFT-PHP stream=" + arch_ch.id.encode()), "php-style timeshift is relayed in relay mode")
    srv.stream_mode = "redirect"
    check(not any("p1" in l.split("timeshift")[-1] and "/p1/" in l for l in srv.lines if "timeshift" in l), "timeshift log lines hide the password")
    dt = api("get_simple_data_table", stream_id=str(arch_ch.id))
    check(dt.get("epg_listings") is not None, "get_simple_data_table answers")

    # --- favorites: a "★ Favorites" category with copies that have their own ids
    from core.xtream_server import FAV_BASE, FAV_NAME
    check(not any(c["category_name"] == FAV_NAME for c in api("get_live_categories")), "no favorites -> no category")
    fl = [live[6], live[7]]
    fv = lib.ordered("vod")[2]
    fs = lib.ordered("series")[2]
    lib.change([(i, "fav", True) for i in fl + [fv, fs]], "fav")
    srv.update(lib)
    cats = api("get_live_categories")
    check(cats[0]["category_name"] == FAV_NAME, "Favorites is the first live category")
    fcid = cats[0]["category_id"]
    got = api("get_live_streams", category_id=fcid)
    check([e["name"] for e in got] == [i.name for i in fl], "favorites category lists the starred channels")
    check(all(e["stream_id"] == FAV_BASE + int(i.id) and e["category_id"] == fcid for e, i in zip(got, fl)),
          "copies get distinct ids and the favorites category id")
    check(any(e["stream_id"] == int(fl[0].id) and e["category_id"] != fcid for e in api("get_live_streams")),
          "original stays in its normal category")
    ids = [e["stream_id"] for e in api("get_live_streams")]
    check(len(ids) == len(set(ids)), "no duplicate stream ids in the full list")
    from core.xtream_server import _mask
    check("p1" not in _mask("/timeshift/u1/p1/60/2026-10-14:12-00/5.ts") and "secret" not in _mask("/streaming/timeshift.php?username=u&password=secret&stream=5"),
          "timeshift addresses are masked in the log")
    r = requests.get(f"http://127.0.0.1:{LOCAL}/timeshift/u1/p1/60/2026-10-14:12-00/{got[0]['stream_id']}.ts", allow_redirects=False)
    check(r.headers["Location"].split("/")[-1] == f"{fl[0].id}.ts", "catch-up on a starred copy goes to the real channel")
    r = requests.get(f"http://127.0.0.1:{LOCAL}/live/u1/p1/{got[0]['stream_id']}.ts", allow_redirects=False)
    check(r.headers["Location"].endswith(f"/live/demo/demo/{fl[0].id}.ts"), "favorite copy plays the real stream")
    vf = api("get_vod_streams", category_id=api("get_vod_categories")[0]["category_id"])
    check(len(vf) == 1 and vf[0]["name"] == fv.name, "movies get a favorites category too")
    r = requests.get(f"http://127.0.0.1:{LOCAL}/movie/u1/p1/{vf[0]['stream_id']}.mp4", allow_redirects=False)
    check(r.headers["Location"].endswith(f"/movie/demo/demo/{fv.id}.mp4"), "favorite movie plays the real file")
    check(api("get_vod_info", vod_id=vf[0]["stream_id"])["movie_data"]["name"] == fv.name, "favorite movie info resolves")
    sf = api("get_series", category_id=api("get_series_categories")[0]["category_id"])
    check(len(sf) == 1 and api("get_series_info", series_id=sf[0]["series_id"])["episodes"], "favorite series opens with episodes")
    check(api("get_short_epg", stream_id=got[0]["stream_id"]) is not None, "favorite channel guide lookup works")
    m3u = requests.get(f"http://127.0.0.1:{LOCAL}/get.php?username=u1&password=p1").text
    check(f'group-title="{FAV_NAME}"' in m3u, "get.php lists the favorites group")
    lib.change([(i, "fav", False) for i in fl + [fv, fs]], "unfav")
    srv.update(lib)
    check(not any(c["category_name"] == FAV_NAME for c in api("get_live_categories")), "unstarring removes the category")
    lib.change([(fl[0], "fav", True)], "fav")
    p_fav = os.path.join(tempfile.mkdtemp(), "f.xtp")
    lib.save(p_fav)
    l_back = Library()
    l_back.load(p_fav)
    check(l_back.index[fl[0].key].fav and not l_back.index[fl[1].key].fav, "favorites survive save/load")
    l_back.merge_server(fetch_all(XtreamClient(**conn))["items"])
    check(l_back.index[fl[0].key].fav, "favorites survive re-sync")
    lib.change([(fl[0], "fav", False)], "unfav")
    srv.update(lib)

    # --- guide: merged file built in the background
    t0 = time.time()
    while not os.path.exists(os.path.join(TMP, ".xtream_editor", "xtream_server", f"epg-{LOCAL}.xml.gz")) and time.time() - t0 < 30:
        time.sleep(0.2)
    time.sleep(0.5)
    check("guide ready" in srv.epg_status(), f"guide built ({srv.epg_status()})")
    r = requests.get(f"http://127.0.0.1:{LOCAL}/xmltv.php", params={"username": "u1", "password": "p1"},
                     headers={"Accept-Encoding": "identity"})
    check(r.content.startswith(b"<?xml") and f'id="{fast.epg_id}"'.encode() in r.content, "xmltv.php serves the merged guide (plain)")
    check(f'id="{gap.epg_id}"'.encode() in r.content, "guide includes the ID you borrowed from your extra guide")
    r2 = requests.get(f"http://127.0.0.1:{LOCAL}/xmltv.php", params={"username": "u1", "password": "p1"},
                      headers={"Accept-Encoding": "gzip"}, stream=True)
    check(r2.headers.get("Content-Encoding") == "gzip" and r2.raw.read(2) == b"\x1f\x8b", "xmltv.php serves gzip when asked")
    check(requests.get(f"http://127.0.0.1:{LOCAL}/xmltv.php", params={"username": "x", "password": "y"}).status_code == 403,
          "xmltv.php needs the login")

    # --- a guide file on this PC feeds the server's guide too, and replacing it triggers a rebuild
    import xml.etree.ElementTree as ET
    lf = os.path.join(TMP, "my local guide.xml")
    nowh = int(time.time() // 3600) * 3600
    fm = lambda t: time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(t))
    open(lf, "w", encoding="utf-8").write(
        "<?xml version='1.0'?><tv><channel id='extra-1'><display-name>X</display-name></channel>"
        f"<programme start='{fm(nowh)}' stop='{fm(nowh + 3600)}' channel='extra-1'><title>Local show</title></programme></tv>")
    lib.epg_sources = list(lib.epg_sources) + [lf]
    lib.change([(next(i for i in lib.ordered("live") if not i.epg_id and not i.deleted and i.id != gap.id), "epg_id", "extra-1")], "borrow")
    srv.update(lib)
    srv.keeper.kick()
    t0 = time.time()
    got_local = False
    while time.time() - t0 < 30 and not got_local:
        time.sleep(0.5)
        try:
            import gzip as _gz
            got_local = b'id="extra-1"' in _gz.open(os.path.join(TMP, ".xtream_editor", "xtream_server", f"epg-{LOCAL}.xml.gz")).read()
        except OSError:
            pass
    check(got_local, "server guide includes a channel that only exists in a local guide file")
    meta_path = os.path.join(TMP, ".xtream_editor", "xtream_server", f"epg-{LOCAL}.meta.json")
    meta_before = json.load(open(meta_path))
    open(lf, "a").write("\n")
    from core.xtream_server import EpgKeeper
    check(srv.keeper._due(srv.snap, False), "replacing the local guide file makes the server rebuild the guide")

    # --- failed guide downloads: retry in 5, 15, 30 min, then 2 h, then wait for the normal cycle
    logs = []
    class _Own:                                   # minimal stand-in for the server
        ua = "t"
        def log(self, m): logs.append(m)
    k = EpgKeeper(_Own(), 12)
    t0 = time.time()
    k.failed_labels = ["epg.lat"]
    k._after_attempt(1)
    check("'epg.lat'" in logs[-1], "the retry message names the source that failed")
    k.retries, k.retry_at, k.hold_until = 0, None, 0.0
    k.failed_labels, k.last_error = [], "16:05 the new guide had only 10 channels (was 900); kept the previous one"
    k._after_attempt(1)
    check("only 10 channels" in logs[-1] and "couldn't download" not in logs[-1], "a rejected guide says why, not 'source(s)'")
    k.retries, k.retry_at, k.hold_until, k.last_error = 0, None, 0.0, ""
    for n, (secs, word) in enumerate([(300, "5 minutes"), (900, "15 minutes"), (1800, "30 minutes"), (7200, "2 hours")], 1):
        k._after_attempt(1)
        check(k.retries == n and secs - 10 < k.retry_at - t0 < secs + 10 and word in logs[-1], f"failure {n}: retry in {word}")
    k._after_attempt(1)
    check(k.retry_at is None and k.retries == 0 and k.hold_until - t0 > 12 * 3600 - 10 and "giving up" in logs[-1],
          "last failure: stop and wait for the regular refresh")
    k._after_attempt(1)
    check(k.retries == 1, "a new cycle starts the retry ladder again")
    k._after_attempt(0)
    check(k.retries == 0 and k.retry_at is None and k.hold_until == 0.0, "a success clears the retry state")

    # --- short EPG: local merged guide first (covers borrowed IDs), provider otherwise
    se = api("get_short_epg", stream_id=gap.id, limit=2)
    check(se["epg_listings"] and se["epg_listings"][0]["epg_id"] == gap.epg_id, "short EPG works for an ID borrowed from another guide")
    se2 = api("get_short_epg", stream_id=fast.id)
    check(se2["epg_listings"], "short EPG works for provider-guide channels")
    check(api("get_short_epg", stream_id="424242")["epg_listings"] == [], "unknown channel -> empty listing")

    # --- get.php fallback playlist
    m = requests.get(f"http://127.0.0.1:{LOCAL}/get.php", params={"username": "u1", "password": "p1", "type": "m3u_plus"})
    lines = m.text.splitlines()
    check(lines[0] == "#EXTM3U" and sum(l.startswith("#EXTINF") for l in lines) == (LIVE - 1) + VOD, "get.php playlist (live+movies)")
    check(f"http://127.0.0.1:{LOCAL}/live/u1/p1/{live[0].id}.ts" in lines, "playlist URLs point at the local server")

    # --- launcher status / guide rebuild (this PC only), and shared guide copies
    ad = requests.get(f"http://127.0.0.1:{LOCAL}/_admin/status").json()
    check("guide" in ad and ad["live"] > 0 and "p1" not in json.dumps(ad), "admin status: guide state and counts, no password")
    check(requests.get(f"http://127.0.0.1:{LOCAL}/_admin/rebuild-guide").json().get("ok") is True, "admin: rebuild guide on request")
    from core import epg as _epg
    check(_epg.cache_path("http://p.test/xmltv.php?username=a&password=b") != _epg.cache_path("http://p.test/xmltv.php?username=c&password=d"),
          "each login keeps its own saved guide (a smaller account must not replace the full one)")
    check(_epg.cache_path("http://p.test/other.xml") != _epg.cache_path("http://p.test/xmltv.php?username=a&password=b"),
          "other guide addresses keep their own saved copy")

    # --- the other login's guide fills in channels this login's guide lacks
    from core.xtream_server import Snapshot as _Snapshot
    both = Library()
    both.connection = {"server": "http://p.test", "username": "main", "password": "m1"}
    both.connection2 = {"server": "http://p.test", "username": "second", "password": "s2"}
    both.use_provider_epg = True
    urls = [u for _, u in _Snapshot(both).epg_sources()]
    check(len(urls) == 2 and "username=main" in urls[0] and "username=second" in urls[1],
          "the main server reads its own login's guide first, then the other login's")
    only = Library()
    only.connection = {"server": "http://p.test", "username": "main", "password": "m1"}
    only.use_provider_epg = True
    check(len(_Snapshot(only).epg_sources()) == 1, "a project with one login reads one guide")

    # --- a busy guide file (Windows) is retried, then the guide is saved under a new name
    from pathlib import Path as _Path
    from core.xtream_server import EpgKeeper as _Keeper
    import core.xtream_server as _xs

    class _Owner:
        def __init__(self, folder):
            self.epg_file = _Path(folder) / "epg-9.xml.gz"
            self.lines = []
        def log(self, line):
            self.lines.append(line)

    folder = tempfile.mkdtemp()
    owner = _Owner(folder)
    owner.epg_file.write_bytes(b"old")
    keeper = _Keeper(owner, 12)
    new1 = _Path(folder) / "n1.tmp"
    new1.write_bytes(b"new1")
    real_replace, calls = os.replace, {"n": 0}

    def flaky(src, dst):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise PermissionError(32, "The process cannot access the file because it is being used by another process")
        return real_replace(src, dst)
    _xs.os.replace = flaky
    try:
        keeper._publish(str(new1))
    finally:
        _xs.os.replace = real_replace
    check(owner.epg_file.read_bytes() == b"new1" and owner.epg_file.name == "epg-9.xml.gz", "a busy guide file is retried and then replaced")
    new2 = _Path(folder) / "n2.tmp"
    new2.write_bytes(b"new2")

    def always_busy(src, dst):
        if str(dst).endswith("epg-9.xml.gz"):
            raise PermissionError(32, "in use")
        return real_replace(src, dst)
    _xs.os.replace = always_busy
    _real_wait = keeper.stop_evt.wait
    keeper.stop_evt.wait = lambda t=None: False
    try:
        keeper._publish(str(new2))
    finally:
        _xs.os.replace = real_replace
        keeper.stop_evt.wait = _real_wait
    check(owner.epg_file.name.startswith("epg-9-v") and owner.epg_file.read_bytes() == b"new2",
          "a guide file that stays busy is saved under a new name and served from there")

    # --- a connection that isn't HTTP at all (a browser trying https on this port) leaves no traceback
    import socket as _socket
    junk = _socket.create_connection(("127.0.0.1", LOCAL), timeout=5)
    junk.sendall(b"\x16\x03\x01\x02\x00\x01\x00\x01\xfc\x03\x03 not http at all\r\n\r\n")
    junk.close()
    time.sleep(0.5)
    check(requests.get(f"http://127.0.0.1:{LOCAL}/_admin/status").json().get("guide") is not None, "the server still answers after a junk connection")
    from core.xtream_server import _HTTPD as _H
    quiet = _H.__new__(_H)
    import io as _io, contextlib as _cl
    err = _io.StringIO()
    with _cl.redirect_stderr(err):
        try:
            raise ValueError("not http")
        except ValueError:
            quiet.handle_error(None, ("127.0.0.1", 1))
    check(err.getvalue() == "", "a request that isn't HTTP is dropped without a traceback")

    # --- log masks the password
    check(srv.lines and not any("p1" == w for l in srv.lines for w in l.replace("/", " ").split()), "request log doesn't show passwords")


    # --- placeholder guide entries (opt-in)
    nog = next(i for i in lib.ordered("live") if not i.epg_id and not i.deleted and (int(i.id) - 1000) % 2 == 1)
    srv.start(lib, LOCAL, "u1", "p1", "redirect", "merged", 12, host="127.0.0.1", placeholders=True)
    t0 = time.time()
    while "placeholders" not in srv.epg_status() and time.time() - t0 < 40:
        time.sleep(0.3)
    check("placeholders" in srv.epg_status(), f"guide rebuilt right away with placeholders on ({srv.epg_status()})")
    row = next(e for e in api("get_live_streams") if e["stream_id"] == int(nog.id) or str(e["stream_id"]) == nog.id)
    check(row["epg_channel_id"] == "xe." + nog.id, f"a channel with no EPG ID is handed a placeholder guide ID ({row['epg_channel_id']})")
    gx = requests.get(f"http://127.0.0.1:{LOCAL}/xmltv.php", params={"username": "u1", "password": "p1"},
                      headers={"Accept-Encoding": "identity"}).content
    check(f'<channel id="xe.{nog.id}">'.encode() in gx and f"<title>{nog.name}</title>".encode() in gx,
          "xmltv.php has a placeholder channel and shows named after the channel")
    check(gx.count(f'<channel id="{fast.epg_id}">'.encode()) == 1 and f'channel="{fast.epg_id}"><title>{fast.name}'.encode() not in gx,
          "channels with real guide data are left alone")
    se3 = api("get_short_epg", stream_id=nog.id, limit=2)
    check(se3["epg_listings"] and se3["epg_listings"][0]["epg_id"] == "xe." + nog.id, "short EPG answers for a placeholder channel")
    mp = requests.get(f"http://127.0.0.1:{LOCAL}/get.php", params={"username": "u1", "password": "p1", "type": "m3u_plus"}).text
    check(f'tvg-id="xe.{nog.id}"' in mp, "the get.php playlist carries the placeholder ID too")
    srv.start(lib, LOCAL, "u1", "p1", "redirect", "merged", 12, host="127.0.0.1")
    row = next(e for e in api("get_live_streams") if str(e["stream_id"]) == nog.id)
    check(row["epg_channel_id"] is None, "with placeholders off, nothing is invented")
    t0 = time.time()
    while "placeholders" in srv.epg_status() and time.time() - t0 < 40:
        time.sleep(0.3)
    check("placeholders" not in srv.epg_status(), "switching them off rebuilds the guide without them")

    # --- speed on a big list
    big = Library()
    big.connection = dict(conn)
    from core.models import Item
    big.merge_server([Item("live", 900000 + i, f"Chan {i}", f"Cat {i % 300}", epg_id=f"x{i}") for i in range(60000)]
                     + [Item("vod", 100 + i, f"Movie {i}", f"M {i % 50}") for i in range(30000)])
    t = srv.update(big)
    t0 = time.time()
    big_live = api("get_live_streams")
    t1 = time.time() - t0
    t0 = time.time()
    api("get_live_streams")
    check(len(big_live) == 60000, f"60k live channels served (snapshot {t:.2f}s, first call {t1:.2f}s, cached {time.time()-t0:.2f}s)")
    srv.update(lib)
finally:
    srv.stop()
    prov.terminate()

# --- no-window mode
prov2 = subprocess.Popen([sys.executable, os.path.join(ROOT, "mock_server.py"), "--port", str(PROV + 5),
                          "--live", "300", "--vod", "100", "--series", "10"], stdout=subprocess.DEVNULL)
time.sleep(1.2)
try:
    c2 = {"server": f"http://127.0.0.1:{PROV + 5}", "username": "demo", "password": "demo", "ua": "t"}
    l2 = Library()
    l2.connection = c2
    l2.merge_server(fetch_all(XtreamClient(**c2))["items"])
    proj = os.path.join(TMP, "cli.xtp")
    l2.save(proj)
    cli = subprocess.Popen([sys.executable, os.path.join(ROOT, "main.py"), "--serve", proj, "--port", str(LOCAL + 1),
                            "--user", "ann", "--password", "secret", "--no-epg"],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    time.sleep(2.5)
    r = requests.get(f"http://127.0.0.1:{LOCAL + 1}/player_api.php",
                     params={"username": "ann", "password": "secret", "action": "get_live_streams"}, timeout=10)
    check(r.status_code == 200 and len(r.json()) == 300, "CLI --serve runs without Qt and serves the project")
    check(requests.get(f"http://127.0.0.1:{LOCAL + 1}/xmltv.php", params={"username": "ann", "password": "secret"}).text.endswith("</tv>"),
          "CLI --no-epg serves an empty guide")

    def cli_live():
        return requests.get(f"http://127.0.0.1:{LOCAL + 1}/player_api.php",
                            params={"username": "ann", "password": "secret", "action": "get_live_streams"}, timeout=10).json()

    def wait_for(pred, secs=10):
        t0 = time.time()
        while time.time() - t0 < secs:
            if pred():
                return True
            time.sleep(0.3)
        return pred()

    # saving in the editor changes what the running CLI server hands out
    first = l2.ordered("live")[0]
    l2.change([(first, "name", "Saved While Running"), (l2.ordered("live")[1], "deleted", True)], "edit")
    l2.save(proj)
    check(wait_for(lambda: any(e["name"] == "Saved While Running" for e in cli_live())),
          "CLI server picks up a saved project on its own")
    check(len(cli_live()) == 299, "...including deletions")
    # a broken/half-written file must not take the server down
    with open(proj, "wb") as f:
        f.write(b"not a project")
    time.sleep(5)
    check(len(cli_live()) == 299, "garbage in the project file: keeps serving the previous list")
    l2.change([(first, "name", "Back To Normal")], "edit2")
    l2.save(proj)
    check(wait_for(lambda: any(e["name"] == "Back To Normal" for e in cli_live())),
          "recovers when a good file is saved again")
    cli.terminate()
    out = cli.communicate(timeout=10)[0]
    check("Username:  ann" in out and "Password:  secret" in out, "CLI prints what to type into the app")

    # --- daily re-sync
    from core import serve_cli
    from core.models import Item
    t0 = time.mktime((2026, 10, 14, 14, 0, 0, 0, 0, -1))
    nr = time.localtime(serve_cli.next_run(t0, "03:00"))
    check((nr.tm_mday, nr.tm_hour, nr.tm_min) == (15, 3, 0), "next 03:00 after 14:00 is tomorrow")
    nr = time.localtime(serve_cli.next_run(time.mktime((2026, 10, 14, 1, 0, 0, 0, 0, -1)), "03:00"))
    check((nr.tm_mday, nr.tm_hour) == (14, 3), "next 03:00 after 01:00 is today")
    nr = time.localtime(serve_cli.next_run(time.mktime((2026, 10, 31, 4, 0, 0, 0, 0, -1)), "3:00"))
    check((nr.tm_mon, nr.tm_mday) == (11, 1), "rolls over the end of the month")
    for bad_t in ("25:00", "3am", "03:60", ""):
        try:
            serve_cli.parse_hhmm(bad_t)
            check(False, f"bad time {bad_t!r} rejected")
        except ValueError:
            check(True, f"bad time {bad_t!r} rejected")

    rp = os.path.join(TMP, "resync.xtp")
    l2.change([(first, "name", "My Edited Name")], "e")
    l2.save(rp)
    base = l2.ordered("live")

    def fake_fetch(extra=(), drop=()):
        def f(client, progress):
            keep = [Item(i.kind, i.id, "Server " + i.name, i.category) for i in l2.items if i.key not in drop]
            return {"items": keep + list(extra), "info": {}, "warnings": []}
        return f
    newbie = Item("live", "777777", "Brand New Channel", "US | News")
    lib3, info = serve_cli.refresh_project(rp, fake_fetch([newbie], {base[5].key}))
    check(info["added"] == 1 and info["gone"] == 1, "re-sync adds new and flags vanished")
    on_disk = Library()
    on_disk.load(rp)
    check(on_disk.index[("live", "777777")].num > base[-1].num, "re-sync is saved to the project file")
    check(on_disk.index[first.key].name == "My Edited Name", "re-sync keeps your edits")
    check(on_disk.index[base[5].key].gone, "vanished channel is flagged gone in the file")
    try:
        serve_cli.refresh_project(rp, lambda c, p: {"items": [i for i in l2.items if i.kind != "live"], "info": {}, "warnings": []})
        check(False, "a half-empty provider answer is refused")
    except RuntimeError:
        again = Library()
        again.load(rp)
        check(not again.index[base[0].key].gone and not again.index[base[1].key].gone,
              "a half-empty provider answer is refused and nothing is marked gone")

    cli2 = subprocess.Popen([sys.executable, os.path.join(ROOT, "main.py"), "--serve", rp, "--port", str(LOCAL + 2),
                             "--user", "ann", "--password", "secret", "--no-epg", "--first-refresh-in", "4"],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    time.sleep(9)
    cli2.terminate()
    out2 = cli2.communicate(timeout=10)[0]
    check("Re-syncing with your provider every day at 03:00" in out2, "CLI announces the daily re-sync time")
    check("daily re-sync done" in out2, "CLI runs the daily re-sync on schedule")
    cli3 = subprocess.Popen([sys.executable, os.path.join(ROOT, "main.py"), "--serve", rp, "--port", str(LOCAL + 3),
                             "--no-epg", "--refresh-at", "99:99"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    check("Bad --refresh-at" in cli3.communicate(timeout=15)[0], "bad --refresh-at is reported")

    # --- second login: one project, two servers
    check(srv.epg_file.name == f"epg-{LOCAL}.xml.gz" and srv.epg_file.exists(), "each server keeps its own guide file, named after its port")
    l2.connection2 = dict(c2, username="second", password="pw2")
    proj2 = os.path.join(TMP, "two.xtp")
    l2.save(proj2)
    back = Library()
    back.load(proj2)
    check(back.connection2["username"] == "second" and back.connection["username"] == c2["username"], "the project file keeps both logins")
    from core.xtream_server import Snapshot as _Snap
    check(_Snap(back, account=2).conn["username"] == "second" and _Snap(back).conn["username"] == c2["username"],
          "a server on account 2 streams with the second login")
    l2.connection3 = dict(c2, username="third", password="pw3")
    l2.save(proj2)
    back = Library()
    back.load(proj2)
    check(back.connection3["username"] == "third" and back.login_for(3)["username"] == "third", "the project file keeps a third login")
    check(_Snap(back, account=3).conn["username"] == "third", "a server on account 3 streams with the third login")
    miss = subprocess.Popen([sys.executable, os.path.join(ROOT, "main.py"), "--serve", proj, "--account", "2", "--no-epg"],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    check("no second login" in miss.communicate(timeout=15)[0] and miss.returncode == 2, "--account 2 without a second login says so")
    cli4 = subprocess.Popen([sys.executable, os.path.join(ROOT, "main.py"), "--serve", proj2, "--account", "2",
                             "--port", str(LOCAL + 5), "--user", "rec", "--password", "pw", "--no-epg"],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    time.sleep(3)
    r = requests.get(f"http://127.0.0.1:{LOCAL + 5}/player_api.php",
                     params={"username": "rec", "password": "pw", "action": "get_live_streams"}, timeout=10)
    sid = r.json()[0]["stream_id"]
    loc = requests.get(f"http://127.0.0.1:{LOCAL + 5}/live/rec/pw/{sid}.ts", allow_redirects=False).headers.get("Location", "")
    cli4.terminate()
    out4 = cli4.communicate(timeout=10)[0]
    check(r.status_code == 200 and len(r.json()) == len([i for i in back.items if i.kind == "live" and not i.deleted]), "the account-2 server serves the same list")
    check("/second/pw2/" in loc, f"and sends its player to the provider with the second login ({loc})")
    check("doesn't re-sync the list itself" in out4 and "Re-syncing with your provider every day" not in out4,
          "the account-2 server leaves the daily re-sync to the first one")
    # --- master list: each channel plays from its own provider
    from core import master as _M
    from core.models import Item as _Item
    pa = Library()
    pa.connection = {"server": "http://prov-a.test:80", "username": "ua", "password": "pa", "ua": "t"}
    pb = Library()
    pb.connection = {"server": "http://prov-b.test:80", "username": "ub", "password": "pb", "ua": "t"}
    pa.items = [_Item("live", "101", "ESPN", "Sports", epg_id="espn.us", num=0), _Item("live", "102", "CNN", "News", num=1)]
    pb.items = [_Item("live", "101", "Fox Sports", "Sports", num=0), _Item("live", "205", "BBC One", "UK", num=1)]
    ms = Library()
    ia, ib = _M.add_source(ms, pa.connection, "ListA"), _M.add_source(ms, pb.connection, "ListB")
    _M.add_items(ms, ia, pa.items)
    _M.add_items(ms, ib, pb.items)
    mproj = os.path.join(TMP, "master.xtp")
    ms.save(mproj)
    mback = Library()
    mback.load(mproj)
    check(mback.is_master and len(mback.sources) == 2 and len({i.id for i in mback.items}) == 4,
          "a master list keeps its sources, and ids from two providers don't clash")
    cli5 = subprocess.Popen([sys.executable, os.path.join(ROOT, "main.py"), "--serve", mproj,
                             "--port", str(LOCAL + 6), "--user", "m", "--password", "pw", "--no-epg"],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    time.sleep(3)
    try:
        rr = requests.get(f"http://127.0.0.1:{LOCAL + 6}/player_api.php",
                          params={"username": "m", "password": "pw", "action": "get_live_streams"}, timeout=10).json()
        ids = {e["name"]: e["stream_id"] for e in rr}
        locs = {n: requests.get(f"http://127.0.0.1:{LOCAL + 6}/live/m/pw/{s}.ts", allow_redirects=False).headers.get("Location", "")
                for n, s in ids.items()}
        check(len(rr) == 4 and len(set(ids.values())) == 4, "the master serves all four channels with distinct ids")
        check(locs["ESPN"] == "http://prov-a.test:80/live/ua/pa/101.ts" and locs["Fox Sports"] == "http://prov-b.test:80/live/ub/pb/101.ts"
              and locs["BBC One"].endswith("/live/ub/pb/205.ts"),
              f"each channel is sent to its own provider with its own id ({locs})")
    finally:
        cli5.terminate()
        out5 = cli5.communicate(timeout=10)[0]
    check("Master list" in out5 and "Re-syncing with your provider every day" not in out5, "a master is never re-synced from a provider")
    from core.xtream_server import Snapshot as _Snap2
    check([n for n, _ in _Snap2(mback).epg_sources()] == ["Provider guide 1", "Provider guide 2"],
          "the guide is read from every provider in the master")
    from core import exporter as _EX
    ex = list(_EX._entries(mback, "live", "ts", "", {"live": 0}))
    check(sorted(u for _, u in ex) == sorted(["http://prov-a.test:80/live/ua/pa/101.ts", "http://prov-a.test:80/live/ua/pa/102.ts",
                                              "http://prov-b.test:80/live/ub/pb/101.ts", "http://prov-b.test:80/live/ub/pb/205.ts"]),
          "an M3U export of a master has each channel's own provider address")
finally:
    prov2.terminate()

print("\nFAILED: %d" % fails if fails else "\nALL PASSED")
sys.exit(1 if fails else 0)
