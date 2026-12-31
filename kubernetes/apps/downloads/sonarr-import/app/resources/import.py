"""Do what Sonarr has no setting for.

1. Import the downloads it blocks because the release was matched to the series by ID. A download is
   imported only when its files are exactly the episodes Sonarr grabbed and none of them has a file
   yet. Everything else (upgrades, double episodes, another numbering) stays in the queue for a
   manual import.
2. Stop upgrades for ended and complete series. Upgrades replaced good seasons with releases that
   number the episodes in another way.
3. Alert when a new file is much shorter or longer than its episode, as it is often the wrong one.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

URL = os.environ["SONARR_URL"].rstrip("/") + "/api/v3/"
API_KEY = os.environ["SONARR_API_KEY"]
ALERTS_URL = os.environ["ALERTMANAGER_URL"].rstrip("/") + "/api/v2/alerts"
DRY_RUN = os.environ.get("DRY_RUN") == "true"
BLOCKED = "release was matched to series by ID"
FIELDS = ("path", "folderName", "quality", "languages", "releaseGroup", "indexerFlags", "releaseType")
FINISHED = "1080p - Finished"
DEFAULT = "1080p - Bluray/WEB"
LENGTH_RANGE = (0.62, 1.6)


def api(path, body=None, method=None):
    request = urllib.request.Request(
        URL + path,
        data=None if body is None else json.dumps(body).encode(),
        headers={"X-Api-Key": API_KEY, "Content-Type": "application/json"},
        method=method,
    )
    with urllib.request.urlopen(request, timeout=300) as response:
        return json.load(response)


def blocked_downloads():
    downloads = {}
    for row in api("queue?pageSize=10000&includeEpisode=true")["records"]:
        messages = [m for status in row.get("statusMessages", []) for m in status["messages"]]
        if row.get("trackedDownloadState") == "importBlocked" and any(BLOCKED in m for m in messages):
            downloads.setdefault(row["downloadId"], []).append(row)
    return downloads


def problem(rows, files):
    """Return why the download is not safe to import, or None."""
    if any(file["rejections"] for file in files):
        return "Sonarr rejects some files"
    if any((file.get("series") or {}).get("id") != rows[0]["seriesId"] for file in files):
        return "some files belong to another series"
    found = sorted(episode["id"] for file in files for episode in file.get("episodes") or [])
    if not found or found != sorted({row["episodeId"] for row in rows}):
        return "the files are not exactly the grabbed episodes"
    return None


def run_import(download_id, files):
    body = [
        {field: file.get(field) for field in FIELDS}
        | {
            "seriesId": file["series"]["id"],
            "episodeIds": [episode["id"] for episode in file["episodes"]],
            "downloadId": download_id,
        }
        for file in files
    ]
    command = api("command", {"name": "ManualImport", "importMode": "auto", "files": body})
    for _ in range(120):
        if command["status"] not in ("queued", "started"):
            break
        time.sleep(5)
        command = api(f"command/{command['id']}")
    return command["status"] == "completed" and command.get("result") == "successful"


def import_blocked():
    failed = False
    for download_id, rows in blocked_downloads().items():
        title = rows[0]["title"]
        if any((row.get("episode") or {}).get("hasFile", True) for row in rows):
            print(f"skip: {title}: some episodes already have a file")
            continue
        try:
            files = api(f"manualimport?downloadId={download_id}&filterExistingFiles=false")
        except TimeoutError:
            print(f"skip: {title}: Sonarr took too long to read the files")
            continue
        reason = problem(rows, files)
        if reason:
            print(f"skip: {title}: {reason}")
        elif DRY_RUN:
            print(f"would import: {title} ({len(files)} files)")
        elif run_import(download_id, files):
            print(f"imported: {title} ({len(files)} files)")
        else:
            print(f"failed: {title}")
            failed = True
    return failed


def set_profile(series, profile_id, text):
    if not series:
        return
    for show in series:
        print(f"{'dry run: ' if DRY_RUN else ''}{text}: {show['title']}")
    if not DRY_RUN:
        body = {"seriesIds": [show["id"] for show in series], "qualityProfileId": profile_id}
        api("series/editor", body, "PUT")


def update_profiles(series):
    profiles = {profile["name"]: profile["id"] for profile in api("qualityprofile")}
    finished = profiles[FINISHED]
    ended, returned = [], []
    for show in series:
        stats = show["statistics"]
        if show["status"] != "ended":
            if show["qualityProfileId"] == finished:
                returned.append(show)
        elif show["qualityProfileId"] != finished and 0 < stats["episodeCount"] <= stats["episodeFileCount"]:
            ended.append(show)
    set_profile(ended, finished, "upgrades off")
    set_profile(returned, profiles[DEFAULT], "upgrades on")


def minutes(run_time):
    seconds = 0
    for part in run_time.split(":"):
        seconds = seconds * 60 + int(part)
    return seconds / 60


def wrong_lengths(show, since):
    """Return {season: [description]} for the files added since then that do not fit."""
    episodes = {}
    for episode in api(f"episode?seriesId={show['id']}"):
        episodes.setdefault(episode["episodeFileId"], []).append(episode)
    wrong = {}
    for file in api(f"episodefile?seriesId={show['id']}"):
        run_time = (file.get("mediaInfo") or {}).get("runTime")
        if datetime.fromisoformat(file["dateAdded"]) < since or not run_time or file["id"] not in episodes:
            continue
        actual = minutes(run_time)
        expected = sum(episode.get("runtime") or show["runtime"] for episode in episodes[file["id"]])
        if expected and not LENGTH_RANGE[0] <= actual / expected <= LENGTH_RANGE[1]:
            numbers = "".join(f"E{n:02}" for n in sorted(e["episodeNumber"] for e in episodes[file["id"]]))
            wrong.setdefault(file["seasonNumber"], []).append(
                f"S{file['seasonNumber']:02}{numbers} lasts {actual:.0f} min, not {expected} min"
            )
    return wrong


def check_lengths(series):
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=1)
    changed = {row["seriesId"] for row in api(f"history/since?date={since:%Y-%m-%dT%H:%M:%SZ}")}
    alerts = []
    for show in series:
        if show["id"] not in changed:
            continue
        for season, texts in wrong_lengths(show, since).items():
            print(f"wrong length: {show['title']}: {', '.join(sorted(texts))}")
            alerts.append(
                {
                    "labels": {
                        "alertname": "SonarrEpisodeLength",
                        "severity": "warning",
                        "series": show["title"],
                        "season": str(season),
                    },
                    "annotations": {
                        "description": f"{show['title']}: {', '.join(sorted(texts))}. It may be the wrong episode."
                    },
                    # the next runs send it again for a day
                    "startsAt": now.isoformat(),
                    "endsAt": (now + timedelta(hours=2)).isoformat(),
                }
            )
    if alerts and not DRY_RUN:
        request = urllib.request.Request(
            ALERTS_URL, data=json.dumps(alerts).encode(), headers={"Content-Type": "application/json"}
        )
        urllib.request.urlopen(request, timeout=30).close()


def main():
    failed = import_blocked()
    series = api("series")
    update_profiles(series)
    check_lengths(series)
    return failed


if __name__ == "__main__":
    try:
        sys.exit(main())
    except urllib.error.HTTPError:
        raise
    except urllib.error.URLError as error:
        # Sonarr is scaled to zero while the NAS is down
        print(f"Sonarr or Alertmanager is not reachable: {error.reason}")
