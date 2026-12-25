"""Keep the bot's scan history between GitHub Actions runs.

The history (smart_money.db, about 1.2 GB, plus evm_sources.json and a few
small cache files) is packed into one file and kept as an asset of the
release tagged "scan-state". Each run downloads the newest one and uploads a
new one when it finishes; the two newest are kept, older ones are removed.

  python ci/state.py download            -> writes state.tar.gz (exit 3 if none yet)
  python ci/state.py upload state.tar.gz -> uploads it, then prunes old copies

Needs GITHUB_TOKEN and GITHUB_REPOSITORY (set by GitHub Actions).

Encryption (added 24 Dec 2026, before making the repo public): when the
STATE_KEY secret is set, the file is locked with AES-256 (openssl, PBKDF2)
before upload and saved as state-*.tar.gz.enc; downloads unlock it. Old
unlocked copies can still be read. If the repo is public and STATE_KEY is
missing, the upload is refused so the history is never published unlocked.
"""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

TAG = "state-v2"
KEEP = 2
API = "https://api.github.com"
REPO = os.environ["GITHUB_REPOSITORY"]
TOKEN = os.environ["GITHUB_TOKEN"]
KEY = os.environ.get("STATE_KEY", "")
OPENSSL = ["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "200000", "-md", "sha256", "-pass", "env:STATE_KEY"]
HEAD = {"Authorization": f"Bearer {TOKEN}", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "smart-money-monitor"}


def call(method, url, data=None, headers=None):
    req = urllib.request.Request(url, data=data, method=method, headers={**HEAD, **(headers or {})})
    with urllib.request.urlopen(req, timeout=600) as resp:
        body = resp.read()
    return json.loads(body) if body else None


def release(create=False, tag=TAG):
    try:
        return call("GET", f"{API}/repos/{REPO}/releases/tags/{tag}")
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        if not create:
            return None
    return call("POST", f"{API}/repos/{REPO}/releases", json.dumps({
        "tag_name": TAG, "target_commitish": "main", "name": "Scan history (used by the scan workflow - do not delete)",
        "body": "Saved scan history for the scheduled scans. Each run replaces it.",
        "prerelease": True}).encode(), {"Content-Type": "application/json"})


def assets(rel):
    items = call("GET", f"{API}/repos/{REPO}/releases/{rel['id']}/assets?per_page=100") or []
    return sorted((a for a in items if a["name"].startswith("state-")), key=lambda a: a["name"])


def download(out="state.tar.gz"):
    rel = release()
    found = assets(rel) if rel else []
    if not found:
        print("No saved scan history found.")
        return 3
    newest = found[-1]
    print(f"Downloading {newest['name']} ({newest['size'] / 1e6:.0f} MB)")
    # curl drops the Authorization header when GitHub redirects to its file storage.
    subprocess.run(["curl", "-fsSL", "--retry", "5", "--retry-all-errors", "--retry-delay", "5", "--http1.1", "-o", out,
                    "-H", f"Authorization: Bearer {TOKEN}",
                    "-H", "Accept: application/octet-stream",
                    newest["url"]], check=True)
    if newest["name"].endswith(".enc"):
        if not KEY:
            print("::error::The saved history is locked but the STATE_KEY secret is missing.")
            return 1
        os.replace(out, out + ".enc")
        subprocess.run(OPENSSL + ["-d", "-in", out + ".enc", "-out", out], check=True)
        os.remove(out + ".enc")
        print("Unlocked the saved history.")
    return 0


def repo_is_public():
    try:
        return not call("GET", f"{API}/repos/{REPO}").get("private", True)
    except Exception:
        return True   # unsure -> treat as public (safe side)


def upload(path):
    name = time.strftime("state-%Y%m%dT%H%M%SZ.tar.gz", time.gmtime())
    if KEY:
        subprocess.run(OPENSSL + ["-salt", "-in", path, "-out", path + ".enc"], check=True)
        path, name = path + ".enc", name + ".enc"
        print("Locked the history before saving.")
    elif repo_is_public():
        print("::error::Repo is public and STATE_KEY is not set: history NOT saved, to keep it private.")
        return 1
    rel = release(create=True)
    size = os.path.getsize(path)
    url = rel["upload_url"].split("{")[0] + f"?name={name}"
    for attempt in range(3):
        try:
            with open(path, "rb") as fh:
                call("POST", url, fh, {"Content-Type": "application/octet-stream",
                                       "Content-Length": str(size)})
            break
        except Exception as exc:  # retry, then give up without deleting anything
            print(f"Upload try {attempt + 1} failed: {exc}")
            if attempt == 2:
                return 1
            time.sleep(10)
    print(f"Saved {name} ({size / 1e6:.0f} MB)")
    for old in assets(rel)[:-KEEP]:
        call("DELETE", f"{API}/repos/{REPO}/releases/assets/{old['id']}")
        print(f"Removed old copy {old['name']}")
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["download"]:
        sys.exit(download())
    if sys.argv[1:2] == ["upload"] and len(sys.argv) == 3:
        sys.exit(upload(sys.argv[2]))
    print(__doc__)
    sys.exit(2)
