#!/usr/bin/env python3
"""Watch one or more files in GitHub repos and notify Discord when contents change.

Designed to run from a PUBLIC GitHub Actions repo without leaking what it watches:
  - The list of files comes from the TARGETS secret (not a committed file), so the repo
    contains no URLs.
  - state.json stores ONLY a content hash + the last-seen commit SHA per file — never the
    file contents. The diff shown in Discord is reconstructed by fetching the previous
    commit's version of the file from GitHub at notify-time, so nothing is persisted.

How it works:
  - For each target, fetch the file via the GitHub Contents API; record its content hash
    and the commit SHA that last touched it.
  - Compare the hash to the last-seen hash in state.json (keyed per file).
  - If it changed, fetch the previous version (from the previously-seen commit), build a
    short diff, and post it + a link to a Discord channel webhook.

The first time a file is seen there is no prior state, so it records a baseline WITHOUT
notifying (no false "changed" alert).

Configuration (all via env vars so nothing secret is in the repo):
  TARGETS          - newline-separated GitHub blob URLs to watch (preferred; a secret).
  DISCORD_WEBHOOK  - Discord channel webhook URL (required).
  GITHUB_TOKEN     - optional; raises GitHub API rate limit from 60/hr to 5000/hr.
  STATE_FILE       - optional; path to the state file (default: state.json).

For local use, a targets.txt file or a single TARGET_URL env var also work as fallbacks.
"""

import difflib
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request

STATE_FILE = os.environ.get("STATE_FILE", "state.json")
TARGETS_FILE = os.environ.get("TARGETS_FILE", "targets.txt")


def _parse_url_lines(text):
    """Pull GitHub blob URLs out of a blob of text (ignore blanks and #comments)."""
    out = []
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            out.append(line)
    return out


def load_targets():
    """Return the list of GitHub blob URLs to watch.

    Order of preference:
      1. TARGETS env var (newline-separated) — used in CI so the public repo has no URLs.
      2. targets.txt file — convenient for local use.
      3. TARGET_URL env var — single-file fallback.
    """
    urls = []
    env_targets = os.environ.get("TARGETS")
    if env_targets:
        urls.extend(_parse_url_lines(env_targets))
    if not urls and os.path.exists(TARGETS_FILE):
        with open(TARGETS_FILE, "r", encoding="utf-8") as f:
            urls.extend(_parse_url_lines(f.read()))
    single = os.environ.get("TARGET_URL")
    if single and single.strip() not in urls:
        urls.append(single.strip())
    return urls


def parse_blob_url(url):
    """Turn a GitHub blob URL into (owner, repo, branch, path).

    Accepts forms like:
      https://github.com/OWNER/REPO/blob/BRANCH/dir/file.ext
    """
    m = re.match(
        r"https?://github\.com/([^/]+)/([^/]+)/blob/([^/]+)/(.+)$",
        url.strip(),
    )
    if not m:
        raise ValueError(
            "TARGET_URL must look like "
            "https://github.com/OWNER/REPO/blob/BRANCH/path/to/file\n"
            f"Got: {url!r}"
        )
    owner, repo, branch, path = m.groups()
    return owner, repo, branch, path


def _api_get(url, token=None, accept="application/vnd.github+json"):
    """GET a GitHub API URL, returning the raw response bytes."""
    req = urllib.request.Request(url)
    req.add_header("Accept", accept)
    req.add_header("User-Agent", "file-watcher-script")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read()


def fetch_file_at_ref(owner, repo, path, ref, token=None):
    """Return the file's text contents at a specific ref (branch name or commit SHA)."""
    url = f"https://api.github.com/repos/{owner}/{repo}/contents/{path}?ref={ref}"
    try:
        raw = _api_get(url, token, accept="application/vnd.github.raw+json")
        return raw.decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise SystemExit(
            f"GitHub API error {e.code} fetching {path}@{ref}: {body[:300]}"
        ) from e


def latest_commit_sha(owner, repo, branch, path, token=None):
    """SHA of the most recent commit that touched `path` on `branch` (or None)."""
    url = (
        f"https://api.github.com/repos/{owner}/{repo}/commits"
        f"?sha={branch}&path={path}&per_page=1"
    )
    try:
        data = json.loads(_api_get(url, token))
    except urllib.error.HTTPError as e:
        # Non-fatal: if we can't get the commit, we just lose the precise diff base.
        print(f"WARN: couldn't fetch latest commit for {path}: {e.code}", file=sys.stderr)
        return None
    return data[0]["sha"] if data else None


def load_state():
    if not os.path.exists(STATE_FILE):
        return {}
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
        f.write("\n")


def short_diff(old_text, new_text, max_lines=25):
    """A compact unified diff, truncated so we never blow past Discord's limits."""
    diff = list(
        difflib.unified_diff(
            old_text.splitlines(),
            new_text.splitlines(),
            fromfile="before",
            tofile="after",
            lineterm="",
        )
    )
    if not diff:
        return "(contents changed but no line-level diff — possibly whitespace/encoding)"
    truncated = diff[:max_lines]
    out = "\n".join(truncated)
    if len(diff) > max_lines:
        out += f"\n... ({len(diff) - max_lines} more diff lines)"
    return out


def notify_discord(webhook, target_url, diff_text):
    """Post a change notification to a Discord channel webhook."""
    # Discord hard-limits message content to 2000 chars; keep well under.
    body = (
        f"📣 **File changed:** {target_url}\n"
        f"```diff\n{diff_text}\n```"
    )
    if len(body) > 1900:
        body = body[:1880] + "\n...(truncated)```"

    payload = json.dumps({"content": body}).encode("utf-8")
    req = urllib.request.Request(webhook, data=payload, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "file-watcher-script")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            # Discord returns 204 No Content on success.
            if resp.status not in (200, 204):
                print(f"WARN: Discord returned status {resp.status}", file=sys.stderr)
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise SystemExit(f"Discord webhook error {e.code}: {body[:300]}") from e


def check_one(target_url, state, webhook, token):
    """Check a single file. Mutates `state` in place. Returns True if state changed.

    State holds only {"hash", "sha"} per file — never the contents. On a change, the
    previous version is re-fetched from GitHub at the previously-seen commit SHA so we
    can build a diff without persisting anything sensitive in the public repo.
    """
    owner, repo, branch, path = parse_blob_url(target_url)
    contents = fetch_file_at_ref(owner, repo, path, branch, token)
    new_hash = hashlib.sha256(contents.encode("utf-8")).hexdigest()
    new_sha = latest_commit_sha(owner, repo, branch, path, token)

    key = f"{owner}/{repo}@{branch}:{path}"
    prev = state.get(key)

    if prev is None:
        # First time we've seen this file: record a baseline, do NOT notify.
        print(f"Baseline recorded for {key} (hash {new_hash[:12]}). No notification.")
        state[key] = {"hash": new_hash, "sha": new_sha}
        return True

    if prev["hash"] == new_hash:
        print(f"No change for {key} (hash {new_hash[:12]}).")
        return False

    # Changed! Reconstruct the old contents from the previously-seen commit for the diff.
    print(f"CHANGE detected for {key}: {prev['hash'][:12]} -> {new_hash[:12]}")
    old_contents = ""
    old_sha = prev.get("sha")
    if old_sha:
        try:
            old_contents = fetch_file_at_ref(owner, repo, path, old_sha, token)
        except SystemExit as e:
            # The old commit/file may be gone (force-push, deletion). Diff degrades
            # gracefully to "no previous version available".
            print(f"WARN: couldn't fetch previous version for {key}: {e}", file=sys.stderr)
    diff_text = short_diff(old_contents, contents)
    notify_discord(webhook, target_url, diff_text)
    state[key] = {"hash": new_hash, "sha": new_sha}
    print(f"Notified Discord for {key}.")
    return True


def main():
    webhook = os.environ.get("DISCORD_WEBHOOK")
    token = os.environ.get("GITHUB_TOKEN")

    targets = load_targets()
    if not targets:
        raise SystemExit(
            "No files to watch. Set the TARGETS env var (newline-separated GitHub "
            f"blob URLs), or add them to {TARGETS_FILE}, or set TARGET_URL."
        )
    if not webhook:
        raise SystemExit("Set DISCORD_WEBHOOK (your Discord channel webhook URL).")

    state = load_state()
    dirty = False
    errors = []

    for url in targets:
        try:
            if check_one(url, state, webhook, token):
                dirty = True
        except Exception as e:  # noqa: BLE001 - keep checking the rest
            print(f"ERROR checking {url}: {e}", file=sys.stderr)
            errors.append(url)

    if dirty:
        save_state(state)
        print("State updated.")

    if errors:
        # Non-zero exit so the Actions run is marked failed and you notice,
        # but only AFTER we've processed every file and saved good state.
        raise SystemExit(f"Failed to check {len(errors)} file(s): {', '.join(errors)}")


if __name__ == "__main__":
    main()