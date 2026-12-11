"""Read a few keys from a LevelDB database another process holds open (Chrome's extension storage).

Standard library only, and read-only: it never takes the database's LOCK, so Chrome keeps
writing while we read. Only the blocks that can hold the wanted keys are decompressed (an
extension's storage runs to megabytes), and a file is read again only once its size or mtime
changes; table files never change after they are written.

Format: github.com/google/leveldb/blob/main/doc/log_format.md and doc/table_format.md.
"""

from __future__ import annotations

import os
import struct
from pathlib import Path

DELETION, VALUE = 0, 1
BLOCK = 32768  # log files come in blocks of this size
TABLE_MAGIC = 0xDB4775248B80FB57
NO_COMPRESSION, SNAPPY = 0, 1

Entry = tuple[int, int, bytes]  # (sequence number, VALUE or DELETION, value)
_cache: dict[tuple[str, frozenset[bytes]], tuple[tuple[int, int], dict[bytes, Entry]]] = {}


class Corrupt(ValueError):
    pass


def varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        if pos >= len(buf) or shift > 63:
            raise Corrupt("bad varint")
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, pos
        shift += 7


def snappy(data: bytes) -> bytes:
    """Decompress a raw snappy block (github.com/google/snappy/blob/main/format_description.txt)."""
    size, pos = varint(data, 0)
    out = bytearray()
    while pos < len(data):
        tag = data[pos]
        pos += 1
        kind = tag & 3
        if kind == 0:  # literal
            n = tag >> 2
            if n >= 60:
                extra = n - 59
                n = int.from_bytes(data[pos:pos + extra], "little")
                pos += extra
            n += 1
            out += data[pos:pos + n]
            pos += n
            continue
        if kind == 1:
            length, offset = ((tag >> 2) & 7) + 4, ((tag >> 5) << 8) | data[pos]
            pos += 1
        elif kind == 2:
            length, offset = (tag >> 2) + 1, int.from_bytes(data[pos:pos + 2], "little")
            pos += 2
        else:
            length, offset = (tag >> 2) + 1, int.from_bytes(data[pos:pos + 4], "little")
            pos += 4
        if not 0 < offset <= len(out):
            raise Corrupt("bad snappy offset")
        start = len(out) - offset
        if offset >= length:
            out += out[start:start + length]
        else:  # the copy overlaps what it writes: a repeating run
            for i in range(length):
                out.append(out[start + i])
    if len(out) != size:
        raise Corrupt("snappy length mismatch")
    return bytes(out)


# --- log files: the newest writes, not yet compacted into a table ---

def log_records(data: bytes):
    """The log's records, each reassembled from its fragments. A torn or unfinished last record
    (Chrome may be writing it right now) is dropped."""
    pending: bytearray | None = None
    pos = 0
    while pos + 7 <= len(data):
        left = BLOCK - pos % BLOCK
        if left < 7:  # a block's trailer, too short for a header: zero padding
            pos += left
            continue
        length, kind = struct.unpack_from("<HB", data, pos + 4)
        body = data[pos + 7:pos + 7 + length]
        pos += 7 + length
        if kind == 0 or len(body) < length:  # preallocated space, or cut off
            break
        if kind == 1:  # full
            pending = None
            yield bytes(body)
        elif kind == 2:  # first
            pending = bytearray(body)
        elif kind == 3 and pending is not None:  # middle
            pending += body
        elif kind == 4 and pending is not None:  # last
            yield bytes(pending + body)
            pending = None


def batch_entries(record: bytes, wanted: frozenset[bytes]):
    """(key, sequence, kind, value) for each wanted key a write batch sets or deletes."""
    if len(record) < 12:
        return
    seq, count = struct.unpack_from("<QI", record, 0)
    pos = 12
    for i in range(count):
        kind = record[pos]
        n, pos = varint(record, pos + 1)
        key = record[pos:pos + n]
        pos += n
        value = b""
        if kind == VALUE:
            n, pos = varint(record, pos)
            value = record[pos:pos + n]
            pos += n
        elif kind != DELETION:
            raise Corrupt("bad batch entry")
        if key in wanted:
            yield key, seq + i, kind, value


def read_log(data: bytes, wanted: frozenset[bytes]) -> dict[bytes, Entry]:
    found: dict[bytes, Entry] = {}
    for record in log_records(data):
        try:
            for key, seq, kind, value in batch_entries(record, wanted):
                keep(found, key, (seq, kind, value))
        except (Corrupt, IndexError, struct.error):
            continue
    return found


# --- table files: sorted, compressed blocks with an index ---

def block_entries(block: bytes):
    """(key, value) for each entry of a table block (keys are prefix-compressed)."""
    restarts = struct.unpack_from("<I", block, len(block) - 4)[0]
    end = len(block) - 4 - 4 * restarts
    pos, key = 0, b""
    while pos < end:
        shared, pos = varint(block, pos)
        unshared, pos = varint(block, pos)
        size, pos = varint(block, pos)
        key = key[:shared] + block[pos:pos + unshared]
        pos += unshared
        yield key, block[pos:pos + size]
        pos += size


def read_block(f, handle: bytes) -> bytes:
    offset, pos = varint(handle, 0)
    size, _ = varint(handle, pos)
    f.seek(offset)
    raw = f.read(size + 5)  # the block, its compression type and a checksum
    if len(raw) < size + 1:
        raise Corrupt("short block")
    kind = raw[size]
    if kind == NO_COMPRESSION:
        return raw[:size]
    if kind == SNAPPY:
        return snappy(raw[:size])
    raise Corrupt(f"compression {kind}")


def read_table(f, wanted: frozenset[bytes]) -> dict[bytes, Entry]:
    f.seek(0, os.SEEK_END)
    if f.tell() < 48:
        raise Corrupt("too short for a table")
    f.seek(-48, os.SEEK_END)
    footer = f.read(48)
    if struct.unpack_from("<Q", footer, 40)[0] != TABLE_MAGIC:
        raise Corrupt("not a table")
    _, pos = varint(footer, 0)  # the metaindex handle: filters, not needed
    _, pos = varint(footer, pos)
    index_start = pos
    _, pos = varint(footer, pos)
    _, pos = varint(footer, pos)
    found: dict[bytes, Entry] = {}
    previous = b""  # a block holds the keys above the previous block's separator, up to its own
    for separator, handle in block_entries(read_block(f, footer[index_start:pos])):
        last = separator[:-8]
        if any(previous <= k <= last for k in wanted):
            for ikey, value in block_entries(read_block(f, handle)):
                key = ikey[:-8]
                if key in wanted:
                    trailer = int.from_bytes(ikey[-8:], "little")
                    keep(found, key, (trailer >> 8, trailer & 0xFF, value))
        previous = last
    return found


def keep(found: dict[bytes, Entry], key: bytes, entry: Entry) -> None:
    if key not in found or entry[0] > found[key][0]:
        found[key] = entry


def read_file(path: Path, wanted: frozenset[bytes]) -> dict[bytes, Entry]:
    """The wanted keys' newest entries in one file, from the cache while it hasn't changed."""
    st = path.stat()
    stamp = (st.st_size, st.st_mtime_ns)
    cached = _cache.get((str(path), wanted))
    if cached and cached[0] == stamp:
        return cached[1]
    try:
        if path.suffix == ".log":
            found = read_log(path.read_bytes(), wanted)
        else:
            with path.open("rb") as f:
                found = read_table(f, wanted)
    except (Corrupt, IndexError, struct.error):
        found = {}
    _cache[(str(path), wanted)] = (stamp, found)
    return found


def read(directory: Path, keys) -> dict[bytes, bytes]:
    """The current value of each of `keys` (bytes) in the database at `directory`; deleted or
    never-written keys are missing. The newest write wins, whichever file holds it."""
    wanted = frozenset(keys)
    found: dict[bytes, Entry] = {}
    try:
        names = os.listdir(directory)
    except OSError:
        return {}
    for name in names:
        if not name.endswith((".log", ".ldb", ".sst")):
            continue
        try:
            entries = read_file(directory / name, wanted)
        except OSError:  # compacted away since the listing: its entries live on in a newer file
            continue
        for key, entry in entries.items():
            keep(found, key, entry)
    live = {str(directory / n) for n in names}
    for k in [k for k in _cache if k[0].startswith(f"{directory}{os.sep}") and k[0] not in live]:
        del _cache[k]
    return {k: e[2] for k, e in found.items() if e[1] == VALUE}
