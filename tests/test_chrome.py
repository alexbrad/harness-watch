"""Claude in Chrome per profile: from a Chrome data dir laid out as Chrome writes it, through the API."""

import json
import os
import subprocess
import time

import plyvel
import pytest
from fastapi.testclient import TestClient

from harness_watch import chrome, registry, server

ID = chrome.EXTENSION_ID
PORT = 8787
ORIGIN = {"origin": f"http://127.0.0.1:{PORT}"}


def make_profile(base, d, name, email=None, ext=None, storage=None):
    """A profile: its Local State entry, the extension's settings entry, its storage."""
    state_file = base / "Local State"
    state = json.loads(state_file.read_text()) if state_file.exists() else {"profile": {"info_cache": {}}}
    state["profile"]["info_cache"][d] = {"name": name, "user_name": email or ""}
    state_file.write_text(json.dumps(state))
    (base / d).mkdir()
    settings = {ID: {"manifest": {"version": "1.0.112"}, **ext}} if ext is not None else {}
    (base / d / "Secure Preferences").write_text(json.dumps({"extensions": {"settings": settings}}))
    if storage:
        (base / d / "Local Extension Settings").mkdir()
        db = plyvel.DB(str(base / d / "Local Extension Settings" / ID), create_if_missing=True)
        for k, v in storage.items():
            db.put(k.encode(), json.dumps(v).encode())
        db.put(b"accessToken", b'"secret"')  # there, but never read
        db.compact_range()
        db.close()


@pytest.fixture
def chrome_dir(tmp_path):
    base = tmp_path / "Chrome"
    base.mkdir()
    make_profile(base, "Default", "Personal", "me@example.com", {"disable_reasons": [1]},
                 {"bridgeDeviceId": "dev-personal", "accountUuid": "uuid-me"})
    make_profile(base, "Profile 1", "Work", "me@work.example", {},
                 {"bridgeDeviceId": "dev-work", "bridgeDisplayName": "Work laptop", "accountUuid": "UUID-WORK"})
    make_profile(base, "Profile 2", "Side", None, {"disable_reasons": []}, {"bridgeDeviceId": "dev-side", "accountUuid": "uuid-me"})
    make_profile(base, "Profile 3", "No Claude")
    make_profile(base, "Profile 4", "Old", None, {"disable_reasons": 8192 | 2})  # an older Chrome's bitmask
    make_profile(base, "Profile 5", "Friend", None, {}, {"bridgeDeviceId": "dev-friend", "accountUuid": "uuid-friend"})
    make_profile(base, "Profile 6", "Signed out", None, {}, {"bridgeDeviceId": "dev-out"})
    return base


ACCOUNTS = [{"account": "claude", "uuid": "uuid-me", "email": "me@example.com", "paired": "dev-side"},
            {"account": "claude-work", "uuid": "uuid-work", "email": "me@work.example", "paired": "dev-work"}]


def read(base, open_dirs=(), accounts=ACCOUNTS):
    return chrome.profiles(base, pid_fn=lambda: 42 if open_dirs else None, open_fn=lambda b, pid: set(open_dirs),
                           accounts_fn=lambda: accounts)


def test_lists_profiles_with_the_extension_and_their_state(chrome_dir):
    r = read(chrome_dir, open_dirs={"Profile 1", "Default", "Profile 5", "Profile 6"})

    got = {p["dir"]: (p["status"], p["profile"], p["name"], p["device_id"], p["paired_by"], p["disabled_because"],
                      p["signed_in"]) for p in r["profiles"]}
    me, work = {"account": "claude", "email": "me@example.com"}, {"account": "claude-work", "email": "me@work.example"}
    assert got == {
        "Profile 1": ("connected", "Work", "Work laptop", "dev-work", ["claude-work"], [], work),  # ids match in any case
        "Profile 5": ("connected", "Friend", None, "dev-friend", [], [], {"account": None, "email": None}),  # another account
        "Profile 6": ("signed out", "Signed out", None, "dev-out", [], [], None),  # open and on, but no account
        "Profile 2": ("disconnected", "Side", None, "dev-side", ["claude"], [], me),
        "Default": ("disabled", "Personal", None, "dev-personal", [], ["turned off"], me),
        "Profile 4": ("disabled", "Old", None, None, [], ["needs new permissions", "waiting for you to allow it"], None),
    }
    assert [p["dir"] for p in r["profiles"]] == ["Profile 5", "Profile 1", "Profile 6", "Profile 2", "Profile 4", "Default"]
    assert r["without_extension"] == 1 and r["chrome_running"] is True
    assert "secret" not in json.dumps(r) and "uuid" not in json.dumps(r).lower()  # no token, no account id


def test_nothing_is_connected_while_chrome_is_closed(chrome_dir):
    r = read(chrome_dir)
    assert r["chrome_running"] is False
    assert {p["status"] for p in r["profiles"]} == {"disconnected", "disabled"}


def test_no_chrome_at_all(tmp_path):
    assert read(tmp_path / "none")["profiles"] == []


def test_open_profiles_are_the_dirs_chrome_holds_files_in(chrome_dir):
    """Against a real process holding files open, as Chrome does."""
    (chrome_dir / "Profile 2" / "History").write_text("")
    holder = subprocess.Popen(["sleep", "30"], stdin=open(chrome_dir / "Profile 2" / "History"))
    try:
        assert chrome.open_profiles(chrome_dir, holder.pid) == {"Profile 2"}
    finally:
        holder.kill()
        holder.wait()
    assert chrome.open_profiles(chrome_dir, None) == set()


def test_each_accounts_login_and_browser(tmp_path, monkeypatch):
    """The default account, ~/.claude-* accounts, and a symlinked dir counted once."""
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    (tmp_path / ".claude.json").write_text(json.dumps({
        "oauthAccount": {"accountUuid": "u-a", "emailAddress": "a@example.com"}, "chromeExtension": {"pairedDeviceId": "dev-a"}}))
    (tmp_path / ".claude-work").mkdir()
    (tmp_path / ".claude-work" / ".claude.json").write_text(json.dumps({"chromeExtension": {"pairedDeviceId": "dev-b"}}))
    (tmp_path / ".claude-alias").symlink_to(tmp_path / ".claude-work")
    (tmp_path / ".claude-new").mkdir()  # never logged in

    accounts = chrome.claude_accounts(tmp_path)
    assert accounts == [{"account": "claude", "uuid": "u-a", "email": "a@example.com", "paired": "dev-a"},
                        {"account": "claude-alias", "uuid": None, "email": None, "paired": "dev-b"}]
    assert chrome.paired_devices(accounts) == {"dev-a": ["claude"], "dev-b": ["claude-alias"]}


@pytest.mark.parametrize("running, expected", [
    (True, ["/Apps/Google Chrome.app/Contents/MacOS/Google Chrome", "--profile-directory=Profile 2", "--new-window", chrome.STORE_URL]),
    (False, ["open", "-a", "Google Chrome", "--args", "--profile-directory=Profile 2", "--new-window", chrome.STORE_URL]),
])
def test_launch_hands_the_profile_to_chrome(monkeypatch, running, expected):
    monkeypatch.setattr(chrome, "_binary", lambda pid: "/Apps/Google Chrome.app/Contents/MacOS/Google Chrome")
    calls = []

    class Proc:
        def __init__(self, cmd, **kw):
            calls.append((cmd, kw["start_new_session"]))

        def wait(self, timeout):
            return 0

    assert chrome.launch("Profile 2", chrome.STORE_URL, pid_fn=lambda: 1 if running else None, popen=Proc)
    assert calls == [(expected, True)]


def test_launch_refuses_anything_but_a_profile_dir():
    for bad in ("--headless", "../x", "Profile 1/..", "Profile"):
        with pytest.raises(ValueError):
            chrome.launch(bad, pid_fn=lambda: None, popen=None)


def chrome_app(base, launched, sessions_fn=lambda: [], paired=None, settings_ok=True, running=False):
    accounts = [{"account": a, "uuid": None, "email": None, "paired": d} for d, accs in (paired or {}).items() for a in accs]

    def browsers(sessions):
        return chrome.profiles(base, pid_fn=lambda: 1 if running else None, open_fn=lambda b, pid: set(),
                               accounts_fn=lambda: accounts, sessions=sessions)

    return server.create_app(
        port=PORT, sessions_fn=sessions_fn, browsers_fn=browsers,
        launch_fn=lambda d, url: launched.append(("launch", d, url)) or True,
        settings_fn=lambda d: launched.append(("settings", d)) or settings_ok)


def test_api_enables_and_disables_through_chromes_own_pages(chrome_dir):
    launched = []
    c = TestClient(chrome_app(chrome_dir, launched, paired={"dev-side": ["claude"]}, running=True),
                   base_url=f"http://127.0.0.1:{PORT}")

    side = next(p for p in c.get("/api/browsers").json()["profiles"] if p["dir"] == "Profile 2")
    assert (side["status"], side["paired_by"]) == ("disconnected", ["claude"])

    assert c.post("/api/browsers/Default/enable", headers=ORIGIN).json() == {"ok": True}
    assert c.post("/api/browsers/Profile 2/disable", headers=ORIGIN).json() == {"ok": True}
    assert launched == [("launch", "Default", chrome.STORE_URL), ("settings", "Profile 2")]

    assert c.post("/api/browsers/Profile 3/enable", headers=ORIGIN).status_code == 404  # no extension there
    assert c.post("/api/browsers/Profile 2/open", headers=ORIGIN).status_code == 404  # no such action any more
    assert c.post("/api/browsers/Profile 2/disable", headers={"origin": "https://evil.example"}).status_code == 403
    assert len(launched) == 2


def test_api_reports_failures(chrome_dir):
    launched = []
    c = TestClient(chrome_app(chrome_dir, launched, settings_ok=False, running=True), base_url=f"http://127.0.0.1:{PORT}")
    assert c.post("/api/browsers/Profile 1/disable", headers=ORIGIN).status_code == 502
    c = TestClient(chrome_app(chrome_dir, launched), base_url=f"http://127.0.0.1:{PORT}")
    assert c.post("/api/browsers/Profile 1/disable", headers=ORIGIN).status_code == 409  # Chrome not running


def test_open_settings_points_the_profiles_new_window_at_the_extension(monkeypatch):
    calls = []

    def script(text, *args):
        calls.append(args)
        return "11, 12" if not args else "ok"

    assert chrome.open_settings("Profile 2", pid_fn=lambda: 1, script=script,
                                launch_fn=lambda d, url, pid_fn: calls.append(("launch", d, url)) or True)
    assert calls == [(), ("launch", "Profile 2", None), (",11,12,", chrome.SETTINGS_URL)]
    assert not chrome.open_settings("Profile 2", pid_fn=lambda: None, script=script)  # Chrome closed
    with pytest.raises(ValueError):
        chrome.open_settings("--x", pid_fn=lambda: 1, script=script)


class S:  # a live session, as the registry gives it
    def __init__(self, name, status="busy", account="claude", browser=None):
        self.name, self.status, self.account = name, status, account
        self.stats = {"browser": browser} if browser else {}


def test_working_follows_busy_sessions_using_the_browser():
    now = 1_800_000_000.0
    recent, old = "2027-01-15T08:00:00+00:00", "2027-01-15T07:00:00+00:00"
    assert chrome._epoch(recent) == now
    paired = {"dev-a": ["claude"], "dev-b": ["claude-work"]}
    sessions = [
        S("calls now", browser={"at": old, "running": True, "device": None}),  # unanswered call: dev-a
        S("just did", account="claude-work", browser={"at": recent, "running": False, "device": None}),
        S("picked one", browser={"at": recent, "running": False, "device": "dev-c"}),  # select_browser
        S("long ago", browser={"at": old, "running": False, "device": None}),
        S("waiting on you", status="waiting", browser={"at": recent, "running": True, "device": None}),
        S("no browser"),
    ]
    assert chrome.working(sessions, paired, now=now) == {"dev-a": ["calls now"], "dev-b": ["just did"],
                                                         "dev-c": ["picked one"]}


def test_a_session_calling_claude_in_chrome_shows_its_browser_working(chrome_dir, tmp_path, monkeypatch):
    """End to end: a live Claude Code process whose transcript has a Claude in Chrome call still
    running, read by the real registry and transcript reader, shows on the browser it is paired with."""
    home = tmp_path / "claude"
    (home / "sessions").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
    proc = subprocess.Popen(["sleep", "60"])
    try:
        sid = f"sess-{proc.pid}"
        (home / "sessions" / f"{proc.pid}.json").write_text(json.dumps({
            "pid": proc.pid, "sessionId": sid, "cwd": "/Users/me/demo", "name": "researcher", "status": "busy",
            "statusUpdatedAt": int(time.time() * 1000), "startedAt": int(time.time() * 1000)}))
        proj = home / "projects" / "-Users-me-demo"
        proj.mkdir(parents=True)
        transcript = proj / f"{sid}.jsonl"
        call = {"type": "assistant", "cwd": "/Users/me/demo", "timestamp": "2026-01-01T00:00:00Z",
                "message": {"id": "m1", "model": "claude-opus-5-5", "content": [
                    {"type": "tool_use", "id": "u1", "name": "mcp__claude-in-chrome__navigate", "input": {"url": "x"}}]}}
        transcript.write_text(json.dumps(call) + "\n")

        account = registry_account()
        c = TestClient(chrome_app(chrome_dir, [], sessions_fn=registry.live_sessions, paired={"dev-work": [account]}),
                       base_url=f"http://127.0.0.1:{PORT}")
        work = next(p for p in c.get("/api/browsers").json()["profiles"] if p["dir"] == "Profile 1")
        assert (work["status"], work["working_for"]) == ("working", ["researcher"])

        # The call returns, long ago: no longer working.
        with transcript.open("a") as f:
            f.write(json.dumps({"type": "user", "timestamp": "2026-01-01T00:00:05Z", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "u1", "content": "done"}]}}) + "\n")
        work = next(p for p in c.get("/api/browsers").json()["profiles"] if p["dir"] == "Profile 1")
        assert work["status"] == "disconnected"
    finally:
        proc.kill()
        proc.wait()


def registry_account():
    """The account the registry gives a process: this test's processes inherit our environment."""
    from harness_watch.statusline import account_name
    return account_name(os.environ.get("CLAUDE_CONFIG_DIR"))



def test_the_transcript_remembers_the_browser_the_session_picked(tmp_path):
    from harness_watch import transcript
    path = tmp_path / "s.jsonl"
    entries = [
        {"type": "assistant", "timestamp": "t1", "message": {"id": "m1", "content": [
            {"type": "tool_use", "id": "u1", "name": "mcp__claude-in-chrome__select_browser", "input": {"deviceId": "dev-x"}}]}},
        {"type": "user", "timestamp": "t2", "message": {"content": [{"type": "tool_result", "tool_use_id": "u1", "content": "ok"}]}},
        {"type": "assistant", "timestamp": "t3", "message": {"id": "m2", "content": [
            {"type": "tool_use", "id": "u2", "name": "Bash", "input": {"command": "ls"}}]}},
    ]
    path.write_text("".join(json.dumps(e) + "\n" for e in entries))
    st = transcript.TranscriptStats(path)
    st.refresh()
    assert st.to_json()["browser"] == {"at": "t2", "running": False, "device": "dev-x"}
    assert transcript.TranscriptStats(tmp_path / "none.jsonl").browser_json() is None
