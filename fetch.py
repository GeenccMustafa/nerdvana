"""Fetch videos for every channel in channels.json with yt-dlp, then build videos.json.

Usage:
  python3 fetch.py          # fetch channels not yet in raw/, then build
  python3 fetch.py --build  # only rebuild videos.json from raw/
  python3 fetch.py --force  # re-fetch everything

Balancing rules (so a few prolific channels can't drown out the rest):
  - only channels with >= MIN_SUBS subscribers are kept, at most MAX_CHANNELS of them
    (picked by tier first, then subscriber count)
  - channels marked "pin": true in channels.json skip both limits and don't use up a slot
  - each channel keeps at most TOP_BY_VIEWS most-viewed + NEWEST most-recent videos
  - clips of 60s or shorter (Shorts) are dropped, and so are members-only videos and upcoming premieres

YouTube often leaves the subscriber count off a channel page. subs.json keeps the last count seen for each
channel, so a missing one doesn't read as 0 and drop the channel.

Videos found by keyword search (discover.py -> raw/_discovered.json) are added too: to their channel
if it's already listed, otherwise under a "D" (Discovered) channel of their own, which the site
keeps out of the sidebar and the Home mix.

Playlists used as learning paths (playlist_paths.json) and the exam-prep playlists of learn_courses.json
are fetched to raw/_playlists/, and every video in them is kept too, past the per-channel limits, so a
course is never missing a lesson. enrich.py turns them into courses.

videos.json  {"channels": [{h, n, t, topic, subs, total, a}],
              "videos": [[id, title, channel index, seconds, views, timestamp], ...],
              "discovered": [id], "craft": [id], "hubs": {hub: [id]}, "fields": [column names of a video]}
"""
import json, subprocess, sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RAW = ROOT / "raw"
PLAYLISTS = RAW / "_playlists"
SUBS = ROOT / "subs.json"   # {handle: last known subscriber count}
YTDLP = ["uvx", "--from", "yt-dlp@latest", "yt-dlp"]
FETCH_LIMIT = 3000      # newest N uploads read per channel
MIN_SUBS = 250_000
MAX_CHANNELS = 100
TOP_BY_VIEWS = 300
NEWEST = 100
SUBS_TRIES = 4          # extra requests for the subscriber count of a channel that isn't in subs.json yet
TIER_RANK = {"S": 0, "A": 1, "B": 2, "C": 3}
# can't be watched without a membership, YouTube Premium or a login; upcoming premieres can't be watched yet
UNWATCHABLE = {"subscriber_only", "premium_only", "needs_auth"}


def watchable(e):
    """True if a yt-dlp entry can be watched: not members-, Premium- or login-only, and not an upcoming premiere."""
    return e.get("availability") not in UNWATCHABLE and e.get("live_status") != "is_upcoming"


def load_subs():
    """The last known subscriber count of each channel, by handle."""
    return json.loads(SUBS.read_text()) if SUBS.exists() else {}


def ask_subs(url):
    """Ask again for just a channel's subscriber count: YouTube leaves it off some responses, not all.
    Returns None if every try came back without one."""
    for _ in range(SUBS_TRIES):
        r = subprocess.run(YTDLP + ["--flat-playlist", "-J", "--playlist-end", "1", url], capture_output=True, text=True)
        if r.returncode == 0 and r.stdout.strip():
            subs = (json.loads(r.stdout) or {}).get("channel_follower_count")
            if subs:
                return subs
    return None


def fetch(ch, known, force=False):
    """Save a channel's newest FETCH_LIMIT uploads (yt-dlp's flat list) to raw/<handle>.json.

    A channel already in raw/ is skipped unless force. known is load_subs(); a channel that isn't in it and
    came without a subscriber count is asked again. Returns (handle, status line for the log, the subscriber
    count just read or None)."""
    out = RAW / f"{ch['handle']}.json"
    if out.exists() and not force:
        return ch["handle"], "cached", None
    url = ch.get("url") or f"https://www.youtube.com/@{ch['handle']}/videos"
    cmd = YTDLP + ["--flat-playlist", "-J", "--playlist-end", str(FETCH_LIMIT),
                   "--extractor-args", "youtubetab:approximate_date", url]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0 or not r.stdout.strip():
        return ch["handle"], "FAILED: " + (r.stderr.strip().splitlines() or ["?"])[-1][-200:], None
    tmp = out.with_suffix(".part")
    tmp.write_text(r.stdout)
    tmp.rename(out)  # atomic: a concurrent build never sees half a file
    d = json.loads(r.stdout)
    subs = d.get("channel_follower_count")
    if not subs and ch["handle"] not in known:
        subs = ask_subs(url)
    return ch["handle"], f"{len(d.get('entries') or [])} videos, {subs} subs", subs


def playlist_ids():
    """Playlists of the learning paths, plus the exam-prep playlists of the Microsoft Learn courses (learn.py)."""
    defs = json.loads((ROOT / "playlist_paths.json").read_text()) if (ROOT / "playlist_paths.json").exists() else []
    learn = json.loads((ROOT / "learn_courses.json").read_text())["courses"] if (ROOT / "learn_courses.json").exists() else []
    return list(dict.fromkeys([pl["list"] for c in defs for pl in c["playlists"]] + [c["exam"] for c in learn if c.get("exam")]))


def fetch_playlist(pid, force=False):
    """Save a playlist's entries to raw/_playlists/<id>.json, like fetch() does for a channel.

    Returns (playlist id, status line for the log)."""
    out = PLAYLISTS / f"{pid}.json"
    if out.exists() and not force:
        return pid, "cached"
    r = subprocess.run(YTDLP + ["--flat-playlist", "-J", f"https://www.youtube.com/playlist?list={pid}"],
                       capture_output=True, text=True)
    if r.returncode != 0 or not r.stdout.strip():
        return pid, "FAILED: " + (r.stderr.strip().splitlines() or ["?"])[-1][-200:]
    tmp = out.with_suffix(".part")
    tmp.write_text(r.stdout)
    tmp.rename(out)
    d = json.loads(r.stdout)
    return pid, f"{len(d.get('entries') or [])} videos: {d.get('title')}"


def pick_videos(entries):
    """Apply the per-channel limit to a channel's uploads.

    Private, deleted and unwatchable videos and Shorts are dropped; of the rest, the TOP_BY_VIEWS
    most-viewed and the NEWEST most-recent are kept. Returns (rows, number of watchable videos),
    each row [id, title, seconds, views, timestamp]."""
    vids = []
    for e in entries or []:
        if not e.get("id") or e.get("title") in ("[Private video]", "[Deleted video]") or not watchable(e):
            continue
        dur = e.get("duration")
        if dur is not None and dur <= 60:
            continue
        vids.append([e["id"], e.get("title", ""), int(dur or 0),
                     int(e.get("view_count") or 0), int(e.get("timestamp") or 0)])
    keep = {v[0]: v for v in sorted(vids, key=lambda v: -v[3])[:TOP_BY_VIEWS]}
    keep.update({v[0]: v for v in sorted(vids, key=lambda v: -v[4])[:NEWEST]})
    return list(keep.values()), len(vids)


def build(channels):
    """Write videos.json from raw/: pick the channels by the balancing rules, then their videos, then add
    the keyword-search results and the learning-path playlists. Prints every channel left out and why."""
    known = load_subs()
    loaded, skipped = [], []
    for ch in channels:
        f = RAW / f"{ch['handle']}.json"
        if not f.exists():
            skipped.append((ch["handle"], "not fetched")); continue
        d = json.loads(f.read_text())
        subs = known.get(ch["handle"]) or d.get("channel_follower_count") or 0
        if subs < MIN_SUBS and not ch.get("pin"):
            skipped.append((ch["handle"], f"{subs:,} subs" if subs else "subscriber count unknown")); continue
        loaded.append((ch, d, subs))
    pinned = [x for x in loaded if x[0].get("pin")]
    ranked = sorted((x for x in loaded if not x[0].get("pin")),
                    key=lambda x: (TIER_RANK.get(x[0]["tier"], 9), -x[2]))
    for ch, _, subs in ranked[MAX_CHANNELS:]:
        skipped.append((ch["handle"], f"over {MAX_CHANNELS} limit ({subs:,} subs)"))
    loaded = sorted(ranked[:MAX_CHANNELS] + pinned, key=lambda x: -x[2])

    chans, vids = [], []
    for ch, d, subs in loaded:
        picked, total = pick_videos(d.get("entries"))
        avatar = next((t["url"] for t in d.get("thumbnails") or [] if t.get("id") == "avatar_uncropped"), "")
        if avatar:
            avatar = avatar.rsplit("=", 1)[0] + "=s88-c-k-c0x00ffffff-no-rj"  # 88px square
        chans.append({"h": ch["handle"], "n": d.get("channel") or ch["handle"], "t": ch["tier"],
                      "topic": ch["topic"], "subs": subs, "total": total, "a": avatar})
        ci = len(chans) - 1
        vids += [[v[0], v[1], ci, v[2], v[3], v[4]] for v in picked]
    disc, craft, hubs = add_discovered(chans, vids)
    add_playlists(chans, vids, {ch["handle"]: d.get("entries") or [] for ch, d, _ in loaded})
    data = {"channels": chans, "videos": vids, "discovered": disc, "craft": craft, "hubs": hubs,
            "fields": ["id", "title", "channel", "duration", "views", "timestamp"]}
    (ROOT / "videos.json").write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    for h, why in skipped:
        print(f"  skipped {h:28} {why}")
    print(f"videos.json: {len(chans)} channels, {len(vids)} videos ({len(disc)} found by keyword search)")


def add_discovered(chans, vids):
    """Keyword-search results: onto their channel if listed, else a "D" channel.
    Returns the ids of every discovered video (also ones the channel lists already had), the ids found by
    the Code craft queries (python, general), and {hub: ids} for the ones found by a hub's queries."""
    f = RAW / "_discovered.json"
    if not f.exists():
        return [], [], {}
    have = {v[0] for v in vids}
    by_handle = {c["h"].lower(): i for i, c in enumerate(chans)}
    ids, craft, hubs = [], [], {}
    for e in json.loads(f.read_text()).get("entries") or []:
        handle = (e.get("uploader_id") or "").removeprefix("@")
        if e["id"] not in have:
            if not handle:
                continue
            ci = by_handle.get(handle.lower())
            if ci is None:
                chans.append({"h": handle, "n": e.get("channel") or handle, "t": "D", "topic": e.get("topic") or "Programming",
                              "subs": 0, "total": 0, "a": ""})
                ci = by_handle[handle.lower()] = len(chans) - 1
            if chans[ci]["t"] == "D":
                chans[ci]["total"] += 1
            vids.append([e["id"], e.get("title") or "", ci, int(e.get("duration") or 0), int(e.get("view_count") or 0), 0])
            have.add(e["id"])
        ids.append(e["id"])
        for g in e.get("groups") or ["python"]:   # results from before groups were recorded came from craft queries
            (craft if g in ("python", "general") else hubs.setdefault(g, [])).append(e["id"])
    once = lambda xs: list(dict.fromkeys(xs))
    return once(ids), once(craft), {h: once(x) for h, x in hubs.items()}


def add_playlists(chans, vids, uploads):
    """Every watchable video of a learning-path playlist, onto its channel (a "D" channel if it isn't listed).
    The upload date comes from the channel's own list when it has the video (playlists don't carry it)."""
    have = {v[0] for v in vids}
    by_handle = {c["h"].lower(): i for i, c in enumerate(chans)}
    dates = {e["id"]: int(e.get("timestamp") or 0) for es in uploads.values() for e in es if e.get("id")}
    added = 0
    for pid in playlist_ids():
        f = PLAYLISTS / f"{pid}.json"
        if not f.exists():
            continue
        d = json.loads(f.read_text())
        for e in d.get("entries") or []:
            if not e.get("id") or e["id"] in have or not watchable(e) or e.get("title") in ("[Private video]", "[Deleted video]"):
                continue
            if e.get("duration") is not None and e["duration"] <= 60:
                continue
            handle = (e.get("uploader_id") or d.get("uploader_id") or "").removeprefix("@")
            if not handle:
                continue
            ci = by_handle.get(handle.lower())
            if ci is None:
                chans.append({"h": handle, "n": e.get("channel") or d.get("channel") or handle, "t": "D",
                              "topic": "Programming", "subs": 0, "total": 0, "a": ""})
                ci = by_handle[handle.lower()] = len(chans) - 1
            vids.append([e["id"], e.get("title") or "", ci, int(e.get("duration") or 0),
                         int(e.get("view_count") or 0), dates.get(e["id"], 0)])
            have.add(e["id"]); added += 1
    if added:
        print(f"  added {added} videos from learning-path playlists")


if __name__ == "__main__":
    channels = json.loads((ROOT / "channels.json").read_text())
    if "--build" not in sys.argv:
        RAW.mkdir(exist_ok=True)
        known = load_subs()
        seen = {}
        with ThreadPoolExecutor(8) as ex:
            for h, status, subs in ex.map(lambda c: fetch(c, known, "--force" in sys.argv), channels):
                print(f"{h:28} {status}", flush=True)
                if subs:
                    seen[h] = subs
            counts = {c["handle"]: n for c in channels if (n := seen.get(c["handle"]) or known.get(c["handle"]))}
            SUBS.write_text(json.dumps(dict(sorted(counts.items(), key=lambda x: x[0].lower())), indent=1) + "\n")
            print(f"subs.json: {len(seen)} counts read, {len(counts) - len(seen)} kept from before", flush=True)
            PLAYLISTS.mkdir(exist_ok=True)
            for pid, status in ex.map(lambda p: fetch_playlist(p, "--force" in sys.argv), playlist_ids()):
                print(f"playlist {pid} {status}", flush=True)
    build(channels)
