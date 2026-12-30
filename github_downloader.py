#!/usr/bin/env python3
"""
github_downloader.py - copy new files from a GitHub folder to your Steam Deck.

Uses only Python's standard library, so there is nothing to install.

  python3 github_downloader.py                        run once with the settings below
  python3 github_downloader.py --repo owner/project   run once for a different repo
  python3 github_downloader.py --schedule             run every day at 8:00 AM
  python3 github_downloader.py --schedule hourly      run every hour instead
  python3 github_downloader.py --unschedule           stop the automatic runs

If a file changes on GitHub, the copy on the Deck is replaced with the new one.
"""

import argparse
import http.client
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# ----------------------------- SETTINGS -----------------------------
REPO_URL = "https://github.com/cflow-flow/Automate-GitHub-File-Downloads-Save-to-Steam-Deck"
REPO_FOLDER = ""  # folder inside the repo; "" means the whole repo
FILE_TYPES = (".zip", ".tar.gz", ".py", ".json")
SAVE_TO = Path.home() / "github-downloads"  # each repo gets its own subfolder

MAX_ATTEMPTS = 3
RETRY_MINUTES = 10
DAILY_AT_8AM = "*-*-* 08:00:00"

# Only needed for private repos: put a GitHub token in this file
# (or in the GITHUB_TOKEN environment variable). Never paste it in this script.
TOKEN_FILE = Path.home() / ".config" / "github-downloader" / "token"
# --------------------------------------------------------------------

API = "https://api.github.com"
STATE_NAME = ".downloaded.json"
UNIT_DIR = Path.home() / ".config" / "systemd" / "user"
log = logging.getLogger("github_downloader")


class PermanentError(Exception):
    """Waiting will not fix this (wrong repo name, bad token...)."""


class TemporaryError(Exception):
    """Worth another try later (no internet, GitHub is busy...)."""


# ---------- Step 1: work out which repo to use ----------
def parse_repo(text):
    """Turn a GitHub URL or 'owner/name' into 'owner/name'."""
    match = re.fullmatch(
        r"(?:https?://(?:www\.)?github\.com/)?([\w.-]+)/([\w.-]+?)(?:\.git)?/?",
        text.strip(),
    )
    if not match:
        raise PermanentError(f"'{text}' is not a GitHub repo address")
    if match.group(1) == "yourusername":
        raise PermanentError("Edit REPO_URL at the top of the script first (or use --repo)")
    return f"{match.group(1)}/{match.group(2)}"


def read_token():
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token and TOKEN_FILE.is_file():
        token = TOKEN_FILE.read_text().strip()
    return token


# ---------- Step 2: ask GitHub what is in the folder ----------
def explain_http_error(err):
    """Sort an HTTP error into 'give up' or 'try again later'."""
    if err.code == 401:
        return PermanentError("GitHub rejected your token (wrong or expired)")
    if err.code == 404:
        return PermanentError(
            "Repo or folder not found. Check the spelling; a private repo needs a token"
        )
    if err.code == 429 or (
        err.code == 403 and err.headers.get("X-RateLimit-Remaining") == "0"
    ):
        return TemporaryError("GitHub's hourly request limit was reached")
    if err.code >= 500:
        return TemporaryError(f"GitHub had a server problem (HTTP {err.code})")
    return PermanentError(f"GitHub refused the request (HTTP {err.code})")


def list_files(repo, folder, token):
    """Return every file in the folder, including its subfolders."""
    url = f"{API}/repos/{repo}/contents/{urllib.parse.quote(folder)}".rstrip("/")
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "github-downloader",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        request = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(request, timeout=30) as response:
            entries = json.load(response)
    except urllib.error.HTTPError as err:
        raise explain_http_error(err) from err
    except (OSError, http.client.HTTPException, ValueError) as err:
        raise TemporaryError(f"Could not reach GitHub: {err}") from err

    if not isinstance(entries, list):
        raise PermanentError(f"'{folder}' is a file, not a folder")
    if len(entries) >= 1000:
        log.warning("GitHub lists at most 1000 items per folder; some may be missing")

    files = []
    for entry in entries:
        if entry["type"] == "dir":
            files += list_files(repo, entry["path"], token)
        elif entry["type"] == "file" and entry.get("download_url"):
            files.append(entry)
    return files


# ---------- Step 3: download what is new ----------
def download(url, target):
    """Download to a .part file, then rename, so a half-finished file never counts."""
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".part")
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "github-downloader"})
        with urllib.request.urlopen(request, timeout=60) as response:
            expected = response.headers.get("Content-Length")
            with open(partial, "wb") as out:
                shutil.copyfileobj(response, out)
        size = partial.stat().st_size
        if expected is not None and size != int(expected):
            raise TemporaryError(f"connection dropped at {size} of {expected} bytes")
        partial.replace(target)
    except urllib.error.HTTPError as err:
        raise explain_http_error(err) from err
    except (OSError, http.client.HTTPException) as err:
        raise TemporaryError(str(err)) from err
    finally:
        partial.unlink(missing_ok=True)


def load_state(path):
    """Load the record of what was already downloaded."""
    try:
        state = json.loads(path.read_text())
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def sync(repo, folder, types, save_dir, token):
    """Do one full check. Returns the paths of newly saved files."""
    save_dir.mkdir(parents=True, exist_ok=True)
    state_path = save_dir / STATE_NAME
    state = load_state(state_path)

    matching = [
        f for f in list_files(repo, folder, token) if f["name"].lower().endswith(types)
    ]
    log.info("Found %d matching file(s) in %s/%s", len(matching), repo, folder)

    saved, failed = [], []
    for item in matching:
        relative = item["path"][len(folder):].lstrip("/") if folder else item["path"]
        target = save_dir / relative
        if target.is_file() and state.get(relative) == item["sha"]:
            continue  # already have this exact version
        try:
            download(item["download_url"], target)
        except (TemporaryError, PermanentError) as err:
            log.error("Failed to download %s: %s", relative, err)
            failed.append(relative)
            continue
        state[relative] = item["sha"]
        state_path.write_text(json.dumps(state, indent=2))
        saved.append(target)
        log.info("Saved %s", target)

    announce(saved, save_dir)
    if failed:
        raise TemporaryError(f"{len(failed)} file(s) failed: {', '.join(failed)}")
    return saved


# ---------- Step 4: notifications ----------
def notify(title, message, urgent=False):
    """Show a desktop pop-up. The log keeps the message if a pop-up can't be shown."""
    log.info("%s: %s", title, message)
    if not shutil.which("notify-send"):
        return
    command = ["notify-send", "-u", "critical" if urgent else "normal", title, message]
    try:
        subprocess.run(command, timeout=10, check=False, capture_output=True)
    except (OSError, subprocess.SubprocessError) as err:
        log.warning("Could not show the notification: %s", err)


def announce(saved, save_dir):
    """One pop-up per file, or a single summary when there are many."""
    if len(saved) > 3:
        notify("GitHub download", f"Saved {len(saved)} new files to {save_dir}")
        return
    for path in saved:
        notify("GitHub download", f"Saved '{path.name}' to {path.parent}")


# ---------- Step 5: retry when something goes wrong ----------
def run_with_retries(repo, folder, types, save_dir):
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            if not sync(repo, folder, types, save_dir, read_token()):
                log.info("Nothing new to download")
            return
        except TemporaryError as err:
            if attempt == MAX_ATTEMPTS:
                raise
            log.error("Attempt %d of %d failed: %s", attempt, MAX_ATTEMPTS, err)
            notify("GitHub download problem", f"{err}. Retrying in {RETRY_MINUTES} minutes.")
            time.sleep(RETRY_MINUTES * 60)


# ---------- Step 6: automatic runs (systemd user timer) ----------
def systemctl(*args, check=True):
    try:
        subprocess.run(["systemctl", "--user", *args], check=check)
    except (OSError, subprocess.CalledProcessError) as err:
        raise PermanentError(f"systemctl {' '.join(args)} failed: {err}") from err


def unit_name(repo):
    return "github-downloader-" + re.sub(r"[^\w-]", "-", repo)


def quote_unit(text):
    """Quote one argument for a systemd ExecStart line."""
    text = str(text).replace("\\", "\\\\").replace('"', '\\"')
    return '"' + text.replace("%", "%%").replace("$", "$$") + '"'


def schedule(when, repo, folder, types, save_root):
    name = unit_name(repo)
    command = [
        "/usr/bin/env", "python3", Path(__file__).resolve(),
        "--repo", repo, "--folder", folder, "--save-to", save_root, "--types", *types,
    ]
    UNIT_DIR.mkdir(parents=True, exist_ok=True)
    (UNIT_DIR / f"{name}.service").write_text(
        f"[Unit]\nDescription=Download new files from {repo}\n\n"
        f"[Service]\nType=oneshot\nExecStart={' '.join(map(quote_unit, command))}\n"
    )
    (UNIT_DIR / f"{name}.timer").write_text(
        f"[Unit]\nDescription=Check {repo} for new files\n\n"
        # Persistent=true: catch up later if the Deck was off at that time
        f"[Timer]\nOnCalendar={when}\nPersistent=true\n\n"
        "[Install]\nWantedBy=timers.target\n"
    )
    systemctl("daemon-reload")
    systemctl("enable", f"{name}.timer")
    systemctl("restart", f"{name}.timer")
    print(f"Scheduled ({when}). Check it with: systemctl --user list-timers")


def unschedule(repo):
    name = unit_name(repo)
    systemctl("disable", "--now", f"{name}.timer", check=False)
    for suffix in ("service", "timer"):
        (UNIT_DIR / f"{name}.{suffix}").unlink(missing_ok=True)
    systemctl("daemon-reload")
    print(f"Automatic runs for {repo} are off")


# ---------- Main ----------
def parse_args():
    parser = argparse.ArgumentParser(description="Download new files from a GitHub folder.")
    parser.add_argument("--repo", default=REPO_URL, help="GitHub URL or owner/name")
    parser.add_argument("--folder", default=REPO_FOLDER, help='folder in the repo ("" = all)')
    parser.add_argument("--types", nargs="+", default=FILE_TYPES, help="file endings to keep")
    parser.add_argument("--save-to", type=Path, default=SAVE_TO, help="where to save files")
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--schedule", nargs="?", const=DAILY_AT_8AM, metavar="WHEN",
        help="run automatically: daily at 8 AM, or give a systemd time such as 'hourly'",
    )
    group.add_argument("--unschedule", action="store_true", help="stop automatic runs")
    return parser.parse_args()


def main():
    args = parse_args()
    save_root = args.save_to.expanduser().resolve()
    save_root.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(save_root / "downloader.log", encoding="utf-8"),
        ],
    )
    try:
        repo = parse_repo(args.repo)
        folder = args.folder.strip("/")
        types = tuple(t.lower() for t in args.types)
        if args.unschedule:
            unschedule(repo)
        elif args.schedule:
            schedule(args.schedule, repo, folder, types, save_root)
        else:
            run_with_retries(repo, folder, types, save_root / repo.replace("/", "_"))
    except (PermanentError, TemporaryError, OSError) as err:
        log.error("%s", err)
        notify("GitHub download failed", str(err), urgent=True)
        return 1
    except KeyboardInterrupt:
        print("Stopped")
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
