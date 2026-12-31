#!/usr/bin/env python3
"""Keep upgrading Sonarr/Radarr until a file in your language exists, and make multi-season packs work in Sonarr.

Three jobs, each optional (see README):

upgrade: Sonarr's and Radarr's "Cutoff Unmet" only looks at quality, not at language or custom format score, so an
  English 720p file is never searched again once it meets the quality cutoff. This job searches a few items per run
  whose file is not in LANGUAGE, least recently searched first. A season finale in LANGUAGE often only comes out in a
  season pack, which Sonarr never grabs while the other episodes already meet the cutoff; for a finale the job grabs
  the best season pack matching RELEASE_REGEX whose only rejections are "Existing file ..." (import only replaces
  the files it should).

multi-season import: Sonarr v4 ties a multi-season release ("Show.S01-S09") to its first season only: it imports
  S01 and the rest is later deleted with "remove completed downloads". Once Sonarr is done with the download this job
  runs a manual import per season subfolder (a root folder named "S01-S09" makes Sonarr reject every S02+ file, and
  passing seriesId makes it ignore the folder). It imports only files Sonarr does not reject and only where the
  episode has no file, or the existing file is not in LANGUAGE and the new one is (manual import does not reject
  "not an upgrade" by itself).

multi-season grab: Sonarr never grabs a multi-season pack by itself. For series with at least two seasons at least
  GRAB_MIN_SHARE missing (or not in LANGUAGE) it runs one season search and grabs the best pack that covers two such
  seasons, at least GRAB_MIN_SHARE of whose episodes are wanted, rejected only for multi-season reasons.
"""
import json, os, re, sys, time, traceback, urllib.error, urllib.parse, urllib.request

env = os.environ.get
flag = lambda name, default: env(name, default).lower() in ("1", "true", "yes")
APPS = {app: (env(f"{app.upper()}_URL", "").rstrip("/"), env(f"{app.upper()}_API_KEY", "")) for app in ("sonarr", "radarr")}
APPS = {app: v for app, v in APPS.items() if all(v)}
STATE = env("STATE_FILE", "/data/state.json")
INTERVAL = int(env("INTERVAL", "600"))
DRY_RUN = flag("DRY_RUN", "false")
VERSION = env("VERSION", "dev")  # set by the image build
WEBHOOK = env("DISCORD_WEBHOOK_URL", "")
NOTIFY_AFTER = int(env("NOTIFY_AFTER", "3"))  # consecutive failed runs before a Discord alert (apps restart at night)
LANGUAGE = env("LANGUAGE", "")  # Sonarr/Radarr language name, e.g. Hungarian
LANGUAGE_AUDIO = env("LANGUAGE_AUDIO", "").lower()  # also counts as LANGUAGE if in the file's audio tracks, e.g. hun
RELEASE_RE = re.compile(env("RELEASE_REGEX"), re.I) if env("RELEASE_REGEX") else None  # e.g. (?<![a-z])hun(?![a-z])
PROFILE_RE = re.compile(env("QUALITY_PROFILE_REGEX", ""))  # empty: every profile

UPGRADE = flag("UPGRADE_ENABLED", "false")
UPGRADE_INTERVAL = int(env("UPGRADE_INTERVAL", "86400"))
UPGRADE_PER_RUN = {"sonarr": int(env("UPGRADE_EPISODES", "20")), "radarr": int(env("UPGRADE_MOVIES", "10"))}
IMPORT = flag("IMPORT_ENABLED", "true")
DOWNLOADS = env("DOWNLOADS_PATH", "/downloads/").rstrip("/") + "/"  # download client save path, as Sonarr sees it
IMPORT_DAYS = int(env("IMPORT_DAYS", "14"))  # grabs older than this are ignored
GRAB = flag("GRAB_ENABLED", "false")
GRAB_INTERVAL = int(env("GRAB_INTERVAL", "86400"))
GRAB_PER_RUN = int(env("GRAB_PER_RUN", "5"))  # one season search per series, spares the indexers
MIN_SHARE = float(env("GRAB_MIN_SHARE", "0.5"))

MULTI_RE = re.compile(r"(?<![a-z0-9])S(\d{1,2})[ ._]*-[ ._]*S?(\d{1,2})(?![0-9E])", re.I)
# Sonarr measures a pack against its first season only; these rejections come from that, not from the release
MULTI_OK = ("Multi-season releases are not supported", "Existing file", "Episode wasn't requested", "Wrong season")
MULTI_OK_RE = re.compile(r"is larger than maximum allowed")


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), ("[dry-run] " if DRY_RUN else "") + msg, flush=True)


def notify(msg):
    log(msg)
    if not WEBHOOK:
        return
    req = urllib.request.Request(WEBHOOK, data=json.dumps({"content": f"**arr-multiseason-upgrade {VERSION}**: {msg}"[:2000]}).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": f"arr-multiseason-upgrade/{VERSION}"})
    try:
        urllib.request.urlopen(req, timeout=30).close()
    except (urllib.error.URLError, TimeoutError) as e:
        log(f"Discord notification failed: {e}")


def api(app, path, body=None):
    url, key = APPS[app]
    req = urllib.request.Request(f"{url}/api/v3/{path}", data=json.dumps(body).encode() if body else None,
                                 headers={"X-Api-Key": key, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=300) as r:
        return json.load(r)


def grab(r, grabbed):
    """Send a release to the download client. False if that failed, so that one bad release does not stop the run."""
    if DRY_RUN:
        return True
    try:
        api("sonarr", "release", {"guid": r["guid"], "indexerId": r["indexerId"]})
    except urllib.error.HTTPError as e:  # e.g. 500 when qBittorrent already has the torrent (409)
        log(f"sonarr: could not grab {r['title']}: {e}")
        return False
    grabbed.append(r["guid"])  # never the same pack again
    return True


def in_language(f):
    """File or manual import item is in LANGUAGE: tag, audio track, or RELEASE_REGEX in the scene name (a release
    with a badly tagged mkv would otherwise be grabbed again and again)."""
    if not LANGUAGE:
        return False
    audio = ((f.get("mediaInfo") or {}).get("audioLanguages") or "").lower()
    return (LANGUAGE in [l.get("name") for l in f.get("languages") or []]
            or bool(LANGUAGE_AUDIO and LANGUAGE_AUDIO in audio)
            or bool(RELEASE_RE and RELEASE_RE.search(f.get("sceneName") or "")))


def pick(keys, seen, n):
    """The n least recently (or never) searched keys."""
    return sorted(keys, key=lambda k: seen.get(k, 0))[:n]


def profiles(app):
    return {p["id"] for p in api(app, "qualityprofile") if PROFILE_RE.search(p["name"])}


def watched_series():
    ids = profiles("sonarr")
    return [s for s in api("sonarr", "series") if s["qualityProfileId"] in ids and s["monitored"]]


def foreign_episodes(series):
    """Monitored episodes whose file is not in LANGUAGE; finale: last episode of its season."""
    out = []
    for s in series:
        bad = {f["id"] for f in api("sonarr", f"episodefile?seriesId={s['id']}") if not in_language(f)}
        if bad:
            eps = api("sonarr", f"episode?seriesId={s['id']}")
            last = {}
            for e in eps:
                last[e["seasonNumber"]] = max(last.get(e["seasonNumber"], 0), e["episodeNumber"])
            out += [dict(e, finale=e["episodeNumber"] == last[e["seasonNumber"]])
                    for e in eps if e["monitored"] and e.get("episodeFileId") in bad]
    return out


# --- upgrade -------------------------------------------------------------------------------------------------------

def season_pack(releases, grabbed):
    """Best full-season release in RELEASE_REGEX held back only by "the existing file is good enough" rejections.
    Not one grabbed before: a pack without the finale would be downloaded again and again."""
    ok = [r for r in releases if r.get("fullSeason") and RELEASE_RE and RELEASE_RE.search(r["title"])
          and r["guid"] not in grabbed and all(x.startswith("Existing file") for x in r.get("rejections") or [])]
    return max(ok, key=lambda r: r.get("customFormatScore") or 0, default=None)


def upgrade(state):
    seen, grabbed = state.setdefault("upgrade_searched", {}), state.setdefault("grabbed", [])
    for app in APPS:
        if app == "radarr":
            ids = profiles("radarr")
            found = {f"radarr:{m['id']}": m for m in api("radarr", "movie") if m["qualityProfileId"] in ids
                     and m["monitored"] and m.get("hasFile") and not in_language(m["movieFile"])}
        else:
            found = {f"sonarr:{e['id']}": e for e in foreign_episodes(watched_series())}
        keys = pick(found, seen, UPGRADE_PER_RUN[app])
        search = []
        for k in keys:
            e = found[k]
            r = e.get("finale") and season_pack(api("sonarr", f"release?seriesId={e['seriesId']}&seasonNumber={e['seasonNumber']}"), grabbed)
            if r and grab(r, grabbed):
                log(f"sonarr: grabbed season pack for a finale: {r['title']}")
            else:
                search.append(e["id"])
        if search and not DRY_RUN:
            api(app, "command", {"name": "MoviesSearch", "movieIds": search} if app == "radarr"
                else {"name": "EpisodeSearch", "episodeIds": search})
        seen.update({k: time.time() for k in keys})
        log(f"{app}: {len(found)} items not in {LANGUAGE}, {len(keys)} searched")


# --- multi-season import -------------------------------------------------------------------------------------------

def root_of(path):
    """/downloads/<release>/... → /downloads/<release>"""
    return DOWNLOADS + path[len(DOWNLOADS):].split("/")[0] if path.startswith(DOWNLOADS) else None


def importable(items, series_id, existing):
    """existing: episodeId → its current episode file (no key: no file)"""
    return [i for i in items if i.get("episodes") and not i.get("rejections")
            and (i.get("series") or {}).get("id") == series_id
            and any(e["id"] not in existing or (not in_language(existing[e["id"]]) and in_language(i))
                    for e in i["episodes"])]


def existing_files(series_id):
    files = {f["id"]: f for f in api("sonarr", f"episodefile?seriesId={series_id}")}
    return {e["id"]: files[e["episodeFileId"]] for e in api("sonarr", f"episode?seriesId={series_id}")
            if e.get("episodeFileId") in files}


def import_packs(state):
    done, failed = set(state.setdefault("imported", [])), []
    since = time.time() - IMPORT_DAYS * 86400
    grabs = {}
    for h in api("sonarr", "history?page=1&pageSize=1000&eventType=1&sortKey=date&sortDirection=descending")["records"]:
        if (h.get("downloadId") and h["downloadId"] not in done and MULTI_RE.search(h["sourceTitle"])
                and time.mktime(time.strptime(h["date"][:19], "%Y-%m-%dT%H:%M:%S")) > since):
            grabs[h["downloadId"]] = h
    if not grabs:
        return
    if any(c["name"] == "ManualImport" and c["status"] in ("queued", "started") for c in api("sonarr", "command")):
        return  # without hardlinks Sonarr copies, which can take hours; don't queue the same import twice
    queue = {q["downloadId"]: q for q in api("sonarr", "queue?pageSize=1000")["records"] if q.get("downloadId") in grabs}
    for did, g in grabs.items():
        q = queue.get(did)
        if q and q.get("trackedDownloadState") not in ("importBlocked", "importFailed"):
            continue  # still downloading, or Sonarr is importing the first season
        if q:
            root = root_of(q.get("outputPath") or "")
        else:
            dropped = [h["data"].get("droppedPath", "") for h in
                       api("sonarr", f"history?page=1&pageSize=50&downloadId={did}")["records"]
                       if h["eventType"] == "downloadFolderImported"]
            root = next(filter(None, map(root_of, dropped)), None)
        if not root:
            log(f"{g['sourceTitle']}: download folder not found under {DOWNLOADS}, skipped")
            continue
        dirs = [d["path"].rstrip("/") for d in
                api("sonarr", f"filesystem?path={urllib.parse.quote(root + '/')}&includeFiles=false")["directories"]] or [root]
        existing = existing_files(g["seriesId"])
        items = [i for d in dirs for i in importable(
            api("sonarr", f"manualimport?folder={urllib.parse.quote(d)}&filterExistingFiles=true"), g["seriesId"], existing)]
        if items and DRY_RUN:
            for i in items:
                log(f"  would import {i['path']}")
        elif items:
            files = [{"path": i["path"], "seriesId": g["seriesId"], "episodeIds": [e["id"] for e in i["episodes"]],
                      "quality": i["quality"], "languages": i["languages"], "releaseGroup": i.get("releaseGroup"),
                      "indexerFlags": i.get("indexerFlags", 0), "releaseType": i.get("releaseType", "singleEpisode")}
                     for i in items]
            cmd = api("sonarr", "command", {"name": "ManualImport", "importMode": "auto", "files": files})
            while cmd["status"] in ("queued", "started"):
                time.sleep(30)
                cmd = api("sonarr", f"command/{cmd['id']}")
            if cmd["status"] != "completed":
                failed.append(f"{g['sourceTitle']}: ManualImport {cmd['status']}: {cmd.get('message')}")
                continue
        log(f"{g['sourceTitle']}: {len(items)} files imported")
        if not DRY_RUN:
            done.add(did)
    state["imported"] = sorted(done)
    if failed:  # retried next run; raised so a lasting failure gets reported
        raise RuntimeError("; ".join(failed))


# --- multi-season grab ---------------------------------------------------------------------------------------------

def wanted_seasons(series, wanted):
    """series id → {season: (wanted episodes, all episodes)}, if at least two seasons are at least MIN_SHARE wanted."""
    want = {}
    for e in wanted:
        want.setdefault((e["seriesId"], e["seasonNumber"]), set()).add(e["id"])
    out = {}
    for s in series:
        se = {x["seasonNumber"]: (len(want.get((s["id"], x["seasonNumber"]), ())), x["statistics"]["totalEpisodeCount"])
              for x in s["seasons"] if x["seasonNumber"] > 0 and x.get("statistics")}
        if sum(t and w >= MIN_SHARE * t for w, t in se.values()) >= 2:
            out[s["id"]] = se
    return out


def multi_pack(releases, seasons, grabbed):
    """Best multi-season release covering at least two wanted seasons, at least MIN_SHARE of its episodes wanted,
    rejected only for multi-season reasons. seasons: season → (wanted, all episodes)."""
    ok = []
    for r in releases:
        m = MULTI_RE.search(r["title"])
        cov = [v for k, v in seasons.items() if m and int(m[1]) <= k <= int(m[2])]
        if (m and (not RELEASE_RE or RELEASE_RE.search(r["title"])) and r["guid"] not in grabbed
                and sum(w > 0 for w, _ in cov) >= 2 and sum(w for w, _ in cov) >= MIN_SHARE * sum(t for _, t in cov)
                and all(x.startswith(MULTI_OK) or MULTI_OK_RE.search(x) for x in r.get("rejections") or [])):
            ok.append(r)
    return max(ok, key=lambda r: (r.get("customFormatScore") or 0, r.get("seeders") or 0), default=None)


def grab_packs(state):
    searched, grabbed = state.setdefault("grab_searched", {}), state.setdefault("grabbed", [])
    series = watched_series()
    ids = {s["id"] for s in series}
    wanted = [e for e in api("sonarr", "wanted/missing?page=1&pageSize=100000&monitored=true")["records"] if e["seriesId"] in ids]
    multi = wanted_seasons(series, wanted + (foreign_episodes(series) if LANGUAGE else []))
    log(f"sonarr: {len(multi)} series with several wanted seasons")
    for sid in pick(multi, {int(k): v for k, v in searched.items()}, GRAB_PER_RUN):
        searched[str(sid)] = time.time()  # also on timeout, else the same series blocks every run
        try:
            rels = api("sonarr", f"release?seriesId={sid}&seasonNumber={min(k for k, (w, _) in multi[sid].items() if w)}")
        except (TimeoutError, urllib.error.URLError) as e:
            log(f"sonarr: season search for series {sid} skipped: {e}")
            continue
        r = multi_pack(rels, multi[sid], set(grabbed))
        if r and grab(r, grabbed):
            log(f"sonarr: grabbed multi-season pack: {r['title']}")


# --- loop ----------------------------------------------------------------------------------------------------------

def load_state():
    try:
        return json.load(open(STATE))
    except FileNotFoundError:
        return {}


def save_state(state):
    os.makedirs(os.path.dirname(STATE) or ".", exist_ok=True)
    json.dump(state, open(STATE + ".tmp", "w"))
    os.replace(STATE + ".tmp", STATE)


def jobs():
    sonarr = "sonarr" in APPS
    return [(f, every) for f, on, every in ((import_packs, IMPORT and sonarr, 0), (upgrade, UPGRADE, UPGRADE_INTERVAL),
                                            (grab_packs, GRAB and sonarr, GRAB_INTERVAL)) if on]


def run_once(state):
    for job, every in jobs():
        last = f"last_{job.__name__}"
        if time.time() - state.get(last, 0) >= every:
            state[last] = time.time()  # also on failure: no indexer hammering every INTERVAL
            job(state)
            save_state(state)


def main():
    if not APPS:
        sys.exit("config error: set SONARR_URL + SONARR_API_KEY and/or RADARR_URL + RADARR_API_KEY")
    if UPGRADE and not LANGUAGE:
        sys.exit("config error: UPGRADE_ENABLED needs LANGUAGE")
    if not jobs():
        sys.exit("config error: nothing to do (import and grab need Sonarr, or set UPGRADE_ENABLED)")
    log(f"started {VERSION}: apps={','.join(APPS)} language={LANGUAGE or '-'} "
        f"jobs={','.join(j.__name__ for j, _ in jobs())} interval={INTERVAL}s notify={'on' if WEBHOOK else 'off'}")
    fails = 0
    while True:
        state = load_state()
        try:
            run_once(state)
            if fails >= NOTIFY_AFTER:
                notify(f"recovered after {fails} failed runs")
            fails = 0
        except Exception as e:  # keep running: an app restart or a bad item must not stop the loop
            fails += 1
            log(f"run failed ({fails}): {e}\n{traceback.format_exc()}")
            if fails == NOTIFY_AFTER:
                notify(f"{fails} runs failed in a row, last error: {type(e).__name__}: {e}")
        if "--once" in sys.argv:
            return
        time.sleep(INTERVAL)


def selftest():
    global LANGUAGE, LANGUAGE_AUDIO, RELEASE_RE, DOWNLOADS, api
    DOWNLOADS = "/downloads/"
    for t in ("How.I.Met.Your.Mother.S01-S09.COMPLETE.720p.MIXED.HUN.ENG-MIXGROUP", "Show S01 - S03 1080p", "X.S1-5.HUN"):
        assert MULTI_RE.search(t), t
    for t in ("The.Rings.of.Power.S03E05-E06.720p", "Tulsa.King.S04.720p-PTHD", "The.Rookie.S07E18.720p-PTHD", "X.S01.x264-S2"):
        assert not MULTI_RE.search(t), t
    assert root_of("/downloads/A.S01-S02/A.S02/a.s02e01.mkv") == "/downloads/A.S01-S02"
    assert root_of("/tv/A/a.mkv") is None
    assert pick(["a", "b", "c"], {"a": 5, "b": 1}, 2) == ["c", "b"]

    s, H, E = {"id": 7}, [{"name": "Hungarian"}], [{"name": "English"}]
    ok = {"episodes": [{"id": 1}], "rejections": [], "series": s, "languages": H}
    LANGUAGE = ""  # language ignored: only missing episodes
    assert importable([ok], 7, {}) == [ok]
    assert importable([ok], 7, {1: {"languages": E}}) == []
    LANGUAGE, LANGUAGE_AUDIO, RELEASE_RE = "Hungarian", "hun", re.compile(r"(?<![a-z])hun(?![a-z])", re.I)
    assert importable([ok,
                       {"episodes": [], "rejections": [], "series": s},  # sample
                       {"episodes": [{"id": 1}], "rejections": [{"reason": "Sample"}], "series": s},
                       {"episodes": [{"id": 1}], "rejections": [], "series": {"id": 8}}], 7, {}) == [ok]
    assert importable([ok], 7, {1: {"languages": E}}) == [ok]  # English file → replaced
    assert importable([ok], 7, {1: {"languages": H}}) == []  # existing file in LANGUAGE stays
    assert importable([ok], 7, {1: {"languages": E, "mediaInfo": {"audioLanguages": "hun/eng"}}}) == []
    assert importable([dict(ok, languages=E)], 7, {1: {"languages": E}}) == []
    assert in_language({"languages": E, "sceneName": "Pappa.pia.2017.WEB-DL.720p.x264.HUN-nubira"})
    assert in_language({"languages": [{"name": "Unknown"}], "mediaInfo": {"audioLanguages": "hun/eng"}})
    assert not in_language({"languages": E, "sceneName": "Some.Hunter.2020.720p"})

    ex = "Existing file meets cutoff: 720p"
    rels = [{"title": "X.S03.720p.WEB-DL.HUN.ENG-PTHD", "guid": "a", "fullSeason": True, "rejections": [ex], "customFormatScore": 18},
            {"title": "X.S03.2160p.WEB-DL.HUN.ENG-PTHD", "guid": "b", "fullSeason": True, "rejections": ["WEBDL-2160p is not wanted in profile", ex]},
            {"title": "X.S03.720p.WEB-DL-FLUX", "guid": "c", "fullSeason": True, "rejections": []},
            {"title": "X.S03E10.720p.HUN-No1", "guid": "d", "fullSeason": False, "rejections": []}]
    assert season_pack(rels, [])["title"] == "X.S03.720p.WEB-DL.HUN.ENG-PTHD"
    assert season_pack(rels, ["a"]) is None
    assert season_pack(rels[1:], []) is None

    real_api, grabbed, rel = api, [], {"title": "X", "guid": "a", "indexerId": 1}
    def api(*_):
        raise urllib.error.HTTPError("", 500, "Internal Server Error", {}, None)
    assert not grab(rel, grabbed) and grabbed == []
    api = lambda *_: {}
    assert grab(rel, grabbed) and grabbed == ["a"]
    api = real_api

    mr = ["Multi-season releases are not supported", "141.6 GB is larger than maximum allowed 67.1 GB (for 22x 550min)",
          "Existing file meets cutoff: 720p", "Episode wasn't requested: 1x1-22", "Wrong season"]
    packs = [{"title": "X.S01-S09.COMPLETE.720p.MIXED.HUN.ENG-MIX", "guid": "a", "rejections": mr, "customFormatScore": 18},
             {"title": "X.S01-S09.COMPLETE.2160p.HUN.ENG-MIX", "guid": "b", "rejections": mr + ["WEBDL-2160p is not wanted in profile"], "customFormatScore": 30},
             {"title": "X.S01-S09.COMPLETE.720p.ENG-MIX", "guid": "c", "rejections": mr, "customFormatScore": 20},
             {"title": "X.S03.720p.HUN-RJ", "guid": "d", "rejections": [], "customFormatScore": 50},
             {"title": "X.S01-S02.720p.HUN-RJ", "guid": "e", "rejections": mr, "customFormatScore": 40}]
    himym = {1: (0, 22), 2: (21, 22), 3: (17, 20), 4: (12, 24), 5: (17, 24), 6: (12, 24), 7: (14, 24), 8: (15, 24), 9: (15, 24)}
    assert multi_pack(packs, himym, set())["guid"] == "a"
    assert multi_pack(packs, himym, {"a"}) is None
    assert multi_pack(packs, {1: (20, 22), 2: (10, 22)}, set())["guid"] == "e"
    assert multi_pack(packs, {1: (0, 22), 2: (0, 22), 10: (5, 5), 11: (5, 5)}, set()) is None  # outside the pack
    assert multi_pack(packs, {s: (1 if s in (3, 7) else 0, 24) for s in range(1, 10)}, set()) is None  # 2 of 216
    assert multi_pack(packs, {1: (22, 22), 2: (0, 22)}, set()) is None  # only one season wanted
    assert multi_pack([dict(packs[0], rejections=mr + ["Release in queue already meets cutoff: HDTV-720p v1"])], himym, set()) is None
    RELEASE_RE = None  # no release filter: the English pack with the higher score wins; no finale season packs
    assert multi_pack(packs, himym, set())["guid"] == "c"
    assert season_pack(rels, []) is None

    ser = [{"id": 1, "seasons": [{"seasonNumber": 0, "statistics": {"totalEpisodeCount": 3}},
                                 {"seasonNumber": 1, "statistics": {"totalEpisodeCount": 4}},
                                 {"seasonNumber": 2, "statistics": {"totalEpisodeCount": 4}},
                                 {"seasonNumber": 3, "statistics": {"totalEpisodeCount": 4}}]},
           {"id": 2, "seasons": [{"seasonNumber": s, "statistics": {"totalEpisodeCount": 20}} for s in range(1, 33)]}]
    miss = [{"id": i, "seriesId": 1, "seasonNumber": 1 + (i > 2)} for i in range(5)] + [
        {"id": 100 + s, "seriesId": 2, "seasonNumber": s} for s in (4, 17)]
    assert wanted_seasons(ser, miss) == {1: {1: (3, 4), 2: (2, 4), 3: (0, 4)}}
    print("ok")


if __name__ == "__main__":
    selftest() if sys.argv[1:] == ["--test"] else main()
