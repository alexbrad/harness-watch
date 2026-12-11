"""The LevelDB reader against databases written by LevelDB itself (plyvel), with snappy tables."""

import os

import plyvel
import pytest

from harness_watch import leveldb

KEYS = [b"bridgeDeviceId", b"bridgeDisplayName"]


def filler(db, n=3000):
    """Enough other keys, around the wanted ones, to spread a table over many blocks."""
    for i in range(n):
        db.put(b"a%05d" % i, b"before-%d-" % i * 10)
        db.put(b"z%05d" % i, b"after-%d-" % i * 10)
    db.put(b"features", b"x" * 250_000)  # a huge value right after the wanted keys, as in Chrome


def files(path, suffix):
    return [n for n in os.listdir(path) if n.endswith(suffix)]


def test_reads_keys_from_a_compacted_snappy_table(tmp_path):
    db = plyvel.DB(str(tmp_path / "db"), create_if_missing=True)
    filler(db)
    db.put(b"bridgeDeviceId", b'"dev-1"')
    db.put(b"bridgeDisplayName", b'"Work"')
    db.compact_range()
    db.close()
    assert files(tmp_path / "db", ".ldb")

    assert leveldb.read(tmp_path / "db", KEYS) == {b"bridgeDeviceId": b'"dev-1"', b"bridgeDisplayName": b'"Work"'}


def test_the_newest_write_wins_across_table_and_log(tmp_path):
    """The name is renamed after compaction (in the log only), and removed when reset to default."""
    path = str(tmp_path / "db")
    db = plyvel.DB(path, create_if_missing=True)
    filler(db)
    db.put(b"bridgeDeviceId", b'"dev-1"')
    db.put(b"bridgeDisplayName", b'"Old"')
    db.compact_range()
    db.put(b"bridgeDisplayName", b'"New"')
    db.close()
    assert leveldb.read(tmp_path / "db", KEYS)[b"bridgeDisplayName"] == b'"New"'

    db = plyvel.DB(path)
    db.delete(b"bridgeDisplayName")
    db.close()
    assert leveldb.read(tmp_path / "db", KEYS) == {b"bridgeDeviceId": b'"dev-1"'}


def test_reads_while_another_process_holds_the_database(tmp_path):
    """Chrome keeps its LOCK: the reader never takes it, and sees writes as they land in the log."""
    db = plyvel.DB(str(tmp_path / "db"), create_if_missing=True)
    db.put(b"bridgeDeviceId", b'"dev-1"')
    try:
        assert leveldb.read(tmp_path / "db", KEYS) == {b"bridgeDeviceId": b'"dev-1"'}
        db.put(b"bridgeDisplayName", b'"Later"')
        assert leveldb.read(tmp_path / "db", KEYS)[b"bridgeDisplayName"] == b'"Later"'  # the cache saw it grow
    finally:
        db.close()


def test_a_torn_last_log_record_is_skipped(tmp_path):
    db = plyvel.DB(str(tmp_path / "db"), create_if_missing=True)
    db.put(b"bridgeDeviceId", b'"dev-1"')
    db.put(b"bridgeDisplayName", b'"' + b"n" * 5000 + b'"')
    db.close()
    log = tmp_path / "db" / files(tmp_path / "db", ".log")[0]
    log.write_bytes(log.read_bytes()[:-100])  # Chrome mid-write

    assert leveldb.read(tmp_path / "db", KEYS) == {b"bridgeDeviceId": b'"dev-1"'}


def test_a_record_spanning_log_blocks(tmp_path):
    db = plyvel.DB(str(tmp_path / "db"), create_if_missing=True, write_buffer_size=64 << 20)
    big = b'"' + b"n" * 100_000 + b'"'  # over three 32 KB blocks
    db.put(b"a", b"x" * 32_700)  # the next record starts near a block's end
    db.put(b"bridgeDisplayName", big)
    db.close()
    assert leveldb.read(tmp_path / "db", KEYS) == {b"bridgeDisplayName": big}


def test_missing_or_garbage_files_read_as_nothing(tmp_path):
    assert leveldb.read(tmp_path / "nope", KEYS) == {}
    (tmp_path / "db").mkdir()
    (tmp_path / "db" / "000001.ldb").write_bytes(os.urandom(500))
    (tmp_path / "db" / "000002.log").write_bytes(os.urandom(500))
    assert leveldb.read(tmp_path / "db", KEYS) == {}


@pytest.mark.parametrize("raw, expected", [
    (b"\x03\x08abc", b"abc"),  # one literal
    (b"\x0c\x08abc\x15\x03", b"abc" * 4),  # a 9-byte copy at offset 3 overlaps what it writes
    (b"\x0a\x08abc\x1a\x03\x00", b"abc" + b"abcabca"),  # a copy with a 2-byte offset
])
def test_snappy(raw, expected):
    assert leveldb.snappy(raw) == expected
