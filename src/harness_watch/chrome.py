"""Claude in Chrome: which Chrome profiles have the extension, whether it is on, and whether it runs.

Read from Chrome's own files, never through Chrome or the network:
- `Local State`: the profiles and their names and Google accounts.
- `<profile>/Secure Preferences`: whether the extension is installed, its version, and why it is
  off (Chrome's disable reasons).
- `<profile>/Local Extension Settings/<id>/`: the extension's storage (LevelDB). Only its device id,
  the name you gave it and the id of the Claude account it is signed into are read; its tokens never.
- `lsof` on Chrome's main process: which profiles are open now.
- Each Claude Code account's `.claude.json`: its account id and email (`oauthAccount`), and the
  browser it is paired with (`chromeExtension`).

Connected is inferred: the extension is on, signed in, and its profile is open, so its service
worker runs and holds its link to the Claude account it is signed into; only sessions of that
account can use it. The link itself lives in Chrome's network process, which no file shows. Signed
out: no account id, which the extension removes along with its tokens when you sign out.

Working: a live Claude Code session (or one of its sub-agents) has a Claude in Chrome tool call
running, or made one in the last WORKING_S seconds, while busy. Its browser is the one the session
picked with select_browser, else its account's paired one. Use from the Claude app or claude.ai's
side panel is not seen.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from datetime import datetime
from pathlib import Path

from . import leveldb
from .statusline import account_name

EXTENSION_ID = "fcoeoabgfenejglbffodgkkbkcdhcgfn"  # Claude, on the Chrome Web Store
STORE_URL = f"https://chromewebstore.google.com/detail/{EXTENSION_ID}"  # shows "Enable this item" when off
APP = "Google Chrome"
BRIDGE_KEYS = (b"bridgeDeviceId", b"bridgeDisplayName", b"accountUuid")
PROFILE_DIR = re.compile(r"Default|Profile \d+")  # never an option or a path to Chrome
SETTINGS_URL = f"chrome://extensions/?id={EXTENSION_ID}"  # the extension's details page, with its switch
WORKING_S = 30.0
OSASCRIPT_TIMEOUT_S = 60.0  # the first time, macOS asks whether harness-watch may control Chrome

# Chromium's DisableReason bit flags (extensions/browser/disable_reason.h); others show their code.
DISABLE_REASONS = {
    1 << 0: "turned off",
    1 << 1: "needs new permissions",
    1 << 3: "unsupported",
    1 << 8: "install not verified",
    1 << 10: "corrupted",
    1 << 13: "waiting for you to allow it",
    1 << 14: "update required by policy",
    1 << 16: "blocked by policy",
}


def chrome_dir() -> Path:
    env = os.environ.get("HARNESS_WATCH_CHROME_DIR")
    return Path(env) if env else Path.home() / "Library" / "Application Support" / "Google" / "Chrome"


def _json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def profile_names(base: Path) -> dict[str, dict]:
    """{profile dir: {name, email}} from Local State, in Chrome's own order."""
    cache = ((_json(base / "Local State").get("profile") or {}).get("info_cache")) or {}
    out = {}
    for d, info in cache.items():
        if isinstance(info, dict) and PROFILE_DIR.fullmatch(d):
            out[d] = {"name": str(info.get("name") or d), "email": str(info.get("user_name") or "") or None}
    return out


def reasons(value) -> list[int]:
    """Disable reasons as Chrome stores them: a list of flags now, one bitmask in older versions."""
    if isinstance(value, list):
        flags = [v for v in value if isinstance(v, int) and v > 0]
    elif isinstance(value, int):
        flags = [1 << i for i in range(value.bit_length()) if value >> i & 1]
    else:
        flags = []
    return sorted(set(flags))


def extension_state(profile: Path) -> dict | None:
    """{version, enabled, disabled_because} for the extension in this profile; None if not installed."""
    for name in ("Secure Preferences", "Preferences"):  # Chrome keeps it in the first, older ones the second
        settings = ((_json(profile / name).get("extensions") or {}).get("settings")) or {}
        entry = settings.get(EXTENSION_ID)
        if isinstance(entry, dict):
            flags = reasons(entry.get("disable_reasons"))
            if not flags and entry.get("state") == 0:  # before disable_reasons existed
                flags = [1]
            return {"version": (entry.get("manifest") or {}).get("version"), "enabled": not flags,
                    "disabled_because": [DISABLE_REASONS.get(f, f"code {f}") for f in flags]}
    return None


def bridge(profile: Path) -> dict:
    """The extension's device id, the name you gave it and its Claude account id (JSON strings)."""
    raw = leveldb.read(profile / "Local Extension Settings" / EXTENSION_ID, BRIDGE_KEYS)
    out = {}
    for key, field in zip(BRIDGE_KEYS, ("device_id", "name", "account_uuid")):
        try:
            value = json.loads(raw[key]) if key in raw else None
        except ValueError:
            value = None
        out[field] = value if isinstance(value, str) and value else None
    return out


def chrome_pid() -> int | None:
    """Chrome's main (browser) process; its helpers run from inside the app's Frameworks."""
    try:
        out = subprocess.run(["ps", "-axo", "pid=,comm="], capture_output=True, text=True, timeout=5,
                             env={**os.environ, "LC_ALL": "C"}).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for line in out.splitlines():
        pid, _, comm = line.strip().partition(" ")
        if comm.strip().endswith(f"/{APP}.app/Contents/MacOS/{APP}"):
            return int(pid)
    return None


def open_profiles(base: Path, pid: int | None) -> set[str]:
    """Profile dirs Chrome has files open in: the profiles with a window open (or still running
    in the background). Empty when Chrome isn't running."""
    if pid is None:
        return set()
    try:
        out = subprocess.run(["lsof", "-n", "-P", "-p", str(pid), "-Fn"], capture_output=True, text=True,
                             timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    prefix = f"n{base}/"
    found = set()
    for line in out.splitlines():
        if line.startswith(prefix):
            d = line[len(prefix):].split("/", 1)[0]
            if PROFILE_DIR.fullmatch(d):
                found.add(d)
    return found


def config_dirs(home: Path | None = None) -> list[tuple[str, Path]]:
    """(account, global config file) for each Claude Code account: the default one, every
    ~/.claude-*, and $CLAUDE_CONFIG_DIR. Accounts sharing one file (a symlinked dir) count once."""
    home = home or Path.home()
    candidates = [("claude", home / ".claude.json")]
    candidates += [(account_name(str(d)), d / ".claude.json") for d in sorted(home.glob(".claude-*")) if d.is_dir()]
    if env := os.environ.get("CLAUDE_CONFIG_DIR"):
        candidates.append((account_name(env), Path(env).expanduser() / ".claude.json"))
    out, seen = [], set()
    for account, path in candidates:
        try:
            real = path.resolve(strict=True)
        except OSError:
            continue
        if real not in seen:
            seen.add(real)
            out.append((account, path))
    return out


_accounts: dict[Path, tuple[tuple[int, int], dict]] = {}


def claude_accounts(home: Path | None = None) -> list[dict]:
    """[{account, uuid, email, paired}] per Claude Code account: its login's account id and email,
    and the browser it sends browser actions to. A config file is parsed again only when it
    changes (it can be large)."""
    out = []
    for account, path in config_dirs(home):
        try:
            st = path.stat()
        except OSError:
            continue
        stamp = (st.st_size, st.st_mtime_ns)
        cached = _accounts.get(path)
        if not cached or cached[0] != stamp:
            data = _json(path)
            login = data.get("oauthAccount") if isinstance(data.get("oauthAccount"), dict) else {}
            device = (data.get("chromeExtension") or {}).get("pairedDeviceId")
            info = {"uuid": login.get("accountUuid"), "email": login.get("emailAddress"),
                    "paired": device if isinstance(device, str) else None}
            cached = _accounts[path] = (stamp, {k: v if isinstance(v, str) and v else None for k, v in info.items()})
        out.append({"account": account, **cached[1]})
    return out


def paired_devices(accounts: list[dict]) -> dict[str, list[str]]:
    """{device id: [accounts paired with it]}."""
    out: dict[str, list[str]] = {}
    for a in accounts:
        if a["paired"]:
            out.setdefault(a["paired"], []).append(a["account"])
    return out


def _epoch(iso) -> float | None:
    try:
        return datetime.fromisoformat(iso).timestamp() if isinstance(iso, str) else None
    except ValueError:
        return None


def working(sessions, paired: dict[str, list[str]], now: float | None = None) -> dict[str, list[str]]:
    """{device id: [names of the live sessions using that browser now]}."""
    by_account = {a: device for device, accounts in paired.items() for a in accounts}
    now = time.time() if now is None else now
    out: dict[str, list[str]] = {}
    for s in sessions:
        b = (s.stats or {}).get("browser")
        if not b or s.status != "busy":  # idle or waiting on you: not working, whatever is unanswered
            continue
        at = _epoch(b.get("at"))
        if not (b.get("running") or (at is not None and now - at <= WORKING_S)):
            continue
        device = b.get("device") or by_account.get(s.account or "claude")
        if device:
            out.setdefault(device, []).append(s.name)
    return out


STATUS_ORDER = {"working": 0, "connected": 1, "signed out": 2, "disconnected": 3, "disabled": 4}


def signed_in(account_uuid: str | None, accounts: list[dict]) -> dict | None:
    """The Claude account the extension is signed into: {account, email}, `account` None when no
    Claude Code config on this Mac uses it; None when signed out."""
    if not account_uuid:
        return None
    mine = next((a for a in accounts if a["uuid"] and a["uuid"].lower() == account_uuid.lower()), None)
    return {"account": mine["account"], "email": mine["email"]} if mine else {"account": None, "email": None}


def profiles(base: Path | None = None, pid_fn=chrome_pid, open_fn=open_profiles, accounts_fn=claude_accounts,
             sessions=()) -> dict:
    """Every Chrome profile with the extension installed, working and connected ones first, plus
    how many profiles don't have it. `sessions`: the live Claude Code sessions."""
    base = base or chrome_dir()
    names = profile_names(base)
    pid = pid_fn()
    running = open_fn(base, pid)
    accounts = accounts_fn()
    paired = paired_devices(accounts)
    busy = working(sessions, paired)
    items, without = [], 0
    for d, info in names.items():
        state = extension_state(base / d)
        if state is None:
            without += 1
            continue
        b = bridge(base / d)
        login = signed_in(b.pop("account_uuid"), accounts)  # the id itself stays here
        users = busy.get(b["device_id"] or "", [])
        status = ("working" if users else "disabled" if not state["enabled"]
                  else "disconnected" if d not in running else "connected" if login else "signed out")
        items.append({"dir": d, "profile": info["name"], "email": info["email"], **state, **b,
                      "open": d in running, "status": status, "working_for": users, "signed_in": login,
                      "paired_by": paired.get(b["device_id"] or "", [])})
    items.sort(key=lambda p: (STATUS_ORDER[p["status"]], p["profile"].lower()))
    return {"chrome_running": pid is not None, "profiles": items, "without_extension": without,
            "store_url": STORE_URL}


def launch(profile_dir: str, url: str | None = None, pid_fn=chrome_pid, popen=subprocess.Popen,
           wait_s: float = 5.0) -> bool:
    """Open a window of this profile (and `url` in it). With Chrome running, its own binary hands
    the request to the running browser and exits; otherwise `open` starts Chrome through macOS.
    Started in a session of its own and never killed: should Chrome quit in between, the binary
    becomes the browser itself and must outlive us. chrome://, about: and data: URLs are dropped
    this way (a blank or new-tab page): see open_settings."""
    if not PROFILE_DIR.fullmatch(profile_dir):
        raise ValueError("not a Chrome profile dir")
    args = [f"--profile-directory={profile_dir}", "--new-window", *([url] if url else [])]
    pid = pid_fn()
    binary = _binary(pid) if pid else None
    cmd = [binary, *args] if binary else ["open", "-a", APP, "--args", *args]
    try:
        proc = popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
        return proc.wait(timeout=wait_s) == 0
    except subprocess.TimeoutExpired:
        return True  # still running: it is the browser now
    except OSError:
        return False


def _binary(pid: int) -> str | None:
    try:
        out = subprocess.run(["ps", "-o", "comm=", "-p", str(pid)], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    path = out.strip()
    return path if path.endswith(f"/{APP}.app/Contents/MacOS/{APP}") and os.path.isfile(path) else None


# Points the window that wasn't there before at the page: Chrome's AppleScript may open chrome://
# URLs, but can't pick a profile, so the profile's window is opened first by `launch`.
_SETTINGS_SCRIPT = """
on run argv
  set beforeIds to item 1 of argv
  set pageURL to item 2 of argv
  tell application "Google Chrome"
    repeat 40 times
      repeat with w in windows
        if beforeIds does not contain ("," & (id of w as text) & ",") then
          set URL of active tab of w to pageURL
          return "ok"
        end if
      end repeat
      delay 0.25
    end repeat
  end tell
  return "no new window"
end run
"""


def _osascript(script: str, *args: str) -> str | None:
    try:
        r = subprocess.run(["osascript", "-e", script, *args], capture_output=True, text=True,
                           timeout=OSASCRIPT_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def open_settings(profile_dir: str, pid_fn=chrome_pid, launch_fn=None, script=_osascript) -> bool:
    """The extension's details page (its on/off switch) in a new window of this profile. Needs
    Chrome running: AppleScript would start it with whatever profile it last used."""
    if not PROFILE_DIR.fullmatch(profile_dir):
        raise ValueError("not a Chrome profile dir")
    if pid_fn() is None:
        return False
    before = script('tell application "Google Chrome" to get id of windows')
    if before is None:
        return False
    if not (launch_fn or launch)(profile_dir, None, pid_fn=pid_fn):
        return False
    ids = "," + before.replace(" ", "") + ","
    return script(_SETTINGS_SCRIPT, ids, SETTINGS_URL) == "ok"

