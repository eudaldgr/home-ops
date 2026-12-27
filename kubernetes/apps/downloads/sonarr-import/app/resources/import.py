"""Import the downloads Sonarr blocks because the release was matched to the series by ID.

Sonarr never imports these by itself and has no setting for it. A download is imported only when
its files are exactly the episodes Sonarr grabbed and none of them has a file yet. Everything else
(upgrades, double episodes, another numbering) stays in the queue for a manual import.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request

URL = os.environ["SONARR_URL"].rstrip("/") + "/api/v3/"
API_KEY = os.environ["SONARR_API_KEY"]
DRY_RUN = os.environ.get("DRY_RUN") == "true"
BLOCKED = "release was matched to series by ID"
FIELDS = ("path", "folderName", "quality", "languages", "releaseGroup", "indexerFlags", "releaseType")


def api(path, body=None):
    request = urllib.request.Request(
        URL + path,
        data=None if body is None else json.dumps(body).encode(),
        headers={"X-Api-Key": API_KEY, "Content-Type": "application/json"},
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


def main():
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


if __name__ == "__main__":
    try:
        sys.exit(main())
    except urllib.error.HTTPError:
        raise
    except urllib.error.URLError as error:
        # Sonarr is scaled to zero while the NAS is down
        print(f"Sonarr is not reachable: {error.reason}")
