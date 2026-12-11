"""A path macOS can't even look up (a name over 255 bytes) must not break the index or the live list.

The command in fixtures/long_path_command.txt is a real one with its words masked: a commit message
built with `'"'"'` quoting inside `"$(...)"`, then a heredoc. The shell parser reads most of it as
one written file, whose name is over 1000 characters; looking that path up raised ENAMETOOLONG,
which aborted every index scan (and every live poll while the session ran).
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from harness_watch import gitinfo, index, server, shellparse, transcript

COMMAND = (Path(__file__).parent / "fixtures" / "long_path_command.txt").read_text()
CWD = "/xxxxx/xxxx"
U = {"input_tokens": 10, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0, "output_tokens": 5}


def bash_entry(ts, command=COMMAND, msg_id="m1"):
    return {"type": "assistant", "cwd": CWD, "timestamp": ts,
            "message": {"id": msg_id, "model": "claude-opus-5-5", "usage": U,
                        "content": [{"type": "tool_use", "id": f"u-{msg_id}", "name": "Bash", "input": {"command": command}}]}}


def write(path, *entries):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(e) + "\n" for e in entries))


def test_the_command_still_yields_an_unlookupable_path():
    """Guards the fixture: if the parser stops producing such a path, these tests test nothing."""
    written = shellparse.parse(COMMAND, CWD).written
    assert any(len(part.encode()) > 255 for p in written for part in p.split("/"))


def test_index_scan_gets_past_the_transcript_and_indexes_the_rest(tmp_path):
    projects = tmp_path / "projects"
    write(projects / "-a" / "before.jsonl", bash_entry("2026-10-01T10:00:00Z", "ls", "m0"))
    write(projects / "-a" / "bad.jsonl", bash_entry("2026-10-02T10:00:00Z"))
    write(projects / "-a" / "after.jsonl", bash_entry("2026-10-03T10:00:00Z", "ls", "m2"))
    idx = index.SessionIndex(tmp_path / "db" / "index.sqlite3", projects)

    assert idx.scan() == 3
    total, items = idx.page(1, 50)
    assert {i["session_id"] for i in items} == {"before", "bad", "after"}
    assert idx.progress["running"] is False
    bad = idx.get("bad")["activity"]
    assert bad["files_edited"]  # still listed as written, as the parser read it
    assert bad["repos"] == {}  # but not taken for a folder that was removed


def test_such_a_path_is_not_retried_or_reported_as_removed(tmp_path):
    path = tmp_path / "s.jsonl"
    write(path, bash_entry("t1"))
    st = transcript.TranscriptStats(path)
    st.refresh()
    assert st._unresolved == [] and st.repos_json() == {}
    assert gitinfo.lookupable(str(tmp_path)) and gitinfo.lookupable(str(tmp_path / "missing"))
    assert not gitinfo.lookupable(str(tmp_path / ("x" * 300)))
    assert not gitinfo.lookupable(f"/missing/{'x' * 300}/file.txt")  # stat would say ENOENT here
    assert not gitinfo.lookupable("/" + "a" * 200 + ("/" + "b" * 200) * 4 + "/" + "c" * 18)  # 1024 bytes with its NUL
    assert gitinfo.lookupable("/" + "a" * 200 + ("/" + "b" * 200) * 4 + "/" + "c" * 17)
    assert gitinfo.lookupable("/" + "é" * 150)  # 300 bytes, but 150 characters: APFS takes it
    assert not gitinfo.lookupable("/x/\ud800")  # a lone surrogate from JSON
    assert gitinfo.lookupable("/x/\udc80")  # an undecodable byte, as os.fsdecode gives it: no error
    assert gitinfo.lookupable("/x" + "/." * 600 + "//" * 100 + "/file")  # long as written, short as read


def test_a_transcript_with_odd_text_in_a_path_still_refreshes(tmp_path):
    path = tmp_path / "s.jsonl"
    edits = [{"type": "tool_use", "id": f"u{i}", "name": "Write", "input": {"file_path": f"/x/{c}"}}
             for i, c in enumerate(("\ud800", "\udc80", "a\u0000b"))]
    path.write_text(json.dumps({"type": "assistant", "cwd": "/x", "timestamp": "t1", "message": {
        "id": "m", "model": "claude-opus-5-5", "usage": U, "content": edits}}) + "\n")
    st = transcript.TranscriptStats(path)
    st.refresh()
    assert st.requests == 1 and len(st.files_edited) == 3


def test_the_limits_match_what_macos_accepts(tmp_path):
    for name, ok in (("é" * 150, True), ("x" * 255, True), ("x" * 256, False)):
        path = tmp_path / name
        try:
            path.touch()
            made = True
        except OSError:
            made = False
        assert made == ok == gitinfo.lookupable(str(path)), name[:3]


def test_such_a_path_inside_a_repo_is_not_an_edit_on_its_branch(tmp_path):
    """The real case: the misparsed path started in a checkout (the session's cwd)."""
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    path = tmp_path / "s.jsonl"
    write(path, {"type": "assistant", "cwd": str(repo), "timestamp": "t1", "message": {
        "id": "m", "model": "claude-opus-5-5", "usage": U,
        "content": [{"type": "tool_use", "id": "u", "name": "Bash", "input": {"command": COMMAND}}]}})
    st = transcript.TranscriptStats(path)
    st.refresh()
    assert any(p.startswith(str(repo)) for p in st.files_edited)  # the parser's reading, as before
    assert st.repos_json() == {}


@pytest.fixture
def live_session(tmp_path, monkeypatch):
    home = tmp_path / "claude"
    (home / "sessions").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    sid = f"sess-{proc.pid}"
    (home / "sessions" / f"{proc.pid}.json").write_text(json.dumps({
        "pid": proc.pid, "sessionId": sid, "cwd": CWD, "name": "committer", "status": "busy",
        "statusUpdatedAt": int(time.time() * 1000), "startedAt": int(time.time() * 1000)}))
    write(home / "projects" / "-xxxxx-xxxx" / f"{sid}.jsonl", bash_entry("2026-10-02T10:00:00Z"))
    yield proc
    proc.kill()
    proc.wait()


def test_the_live_list_keeps_updating_while_such_a_session_runs(live_session):
    """End to end through the HTTP API, as the page polls it."""
    c = TestClient(server.create_app(port=8787), base_url="http://127.0.0.1:8787")
    resp = c.get("/api/sessions")
    assert resp.status_code == 200
    (s,) = resp.json()["sessions"]
    assert s["name"] == "committer" and s["stats"]["requests"] == 1


@pytest.mark.parametrize("fn", [gitinfo.repo_of, gitinfo.repo_root, gitinfo.missing_root])
def test_git_lookups_answer_for_a_path_too_long_to_look_up(fn, tmp_path):
    path = str(tmp_path / ("x" * 300) / "file.txt")
    fn(path)  # no OSError


def test_a_search_in_such_a_path_counts_as_a_listed_directory(tmp_path):
    path = tmp_path / "s.jsonl"
    long_dir = str(tmp_path / ("x" * 300))
    write(path, {"type": "assistant", "cwd": str(tmp_path), "timestamp": "t1", "message": {
        "id": "m", "model": "claude-opus-5-5", "usage": U,
        "content": [{"type": "tool_use", "id": "u", "name": "Grep", "input": {"pattern": "x", "path": long_dir}}]}})
    st = transcript.TranscriptStats(path)
    st.refresh()
    assert st.dirs_listed == {long_dir: 1}
    assert os.path.exists(path)
