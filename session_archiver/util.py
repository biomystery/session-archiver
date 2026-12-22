"""Shared helpers: WAL-safe SQLite access, protobuf wire decoding, time, atomic IO."""
from __future__ import annotations

import contextlib
import gzip
import hashlib
import io
import os
import shutil
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

# ---------------------------------------------------------------- time


def iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.astimezone()  # naive == local time
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_from_ms(ms: int | float | str | None) -> str | None:
    if ms in (None, "", 0):
        return None
    try:
        return iso(datetime.fromtimestamp(float(ms) / 1000, tz=timezone.utc))
    except (ValueError, OverflowError, OSError):
        return None


def iso_from_s(s: int | float | None) -> str | None:
    return iso_from_ms(float(s) * 1000) if s else None


def norm_ts(ts: str | None) -> str | None:
    """Normalize any ISO-ish timestamp to second-resolution UTC Z form."""
    if not ts:
        return None
    try:
        t = ts.strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(t)
        return iso(dt)
    except ValueError:
        return None


def ts_ms(ts: str | None) -> int | None:
    if not ts:
        return None
    return int(datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp() * 1000)


def ts_ms_precise(ts: str | None) -> int | None:
    """Millisecond epoch from a full-precision ISO string (for latency deltas)."""
    if not ts:
        return None
    try:
        return int(datetime.fromisoformat(ts.strip().replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return None

# ---------------------------------------------------------------- sqlite


@contextlib.contextmanager
def sqlite_readonly(path: Path) -> Iterator[sqlite3.Connection]:
    """Open a possibly-live WAL database for reading without ever writing to it.

    Strategy (first that works wins):
      1. `file:...?mode=ro`     — sees committed WAL frames; needs -shm access.
      2. copy db + -wal (+ -shm) into a private temp dir and open the copy —
         works when (1) fails with "unable to open database file" because the
         live -shm/-wal cannot be locked/created (sandboxing, other process).
      3. `file:...?mode=ro&immutable=1` — last resort; ignores WAL frames.
    """
    path = Path(path)
    with tempfile.TemporaryDirectory(prefix="sa-sqlite-") as td:
        con = _open_readonly(path, Path(td))
        # Outside any try/except: errors raised by the caller's queries must propagate as-is.
        try:
            yield con
        finally:
            con.close()


def _probe(target: str, uri: bool = False) -> sqlite3.Connection:
    con = sqlite3.connect(target, uri=uri)
    try:
        con.execute("select count(*) from sqlite_master").fetchone()
    except sqlite3.Error:
        con.close()
        raise
    return con


def _open_readonly(path: Path, td: Path) -> sqlite3.Connection:
    errors = []
    try:
        return _probe(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error as e:
        errors.append(f"ro: {e}")
    try:
        dst = td / path.name
        shutil.copy2(path, dst)
        for suf in ("-wal", "-shm"):
            side = Path(str(path) + suf)
            if side.exists():
                shutil.copy2(side, Path(str(dst) + suf))
        return _probe(str(dst))
    except (sqlite3.Error, OSError) as e:
        errors.append(f"copy: {e}")
    try:
        return _probe(f"file:{path}?mode=ro&immutable=1", uri=True)
    except sqlite3.Error as e:
        errors.append(f"immutable: {e}")
        raise sqlite3.OperationalError(f"cannot read {path}: {errors}") from e


def sqlite_snapshot(src: Path, dst: Path) -> None:
    """Consistent point-in-time copy of a live DB via the online backup API + atomic rename."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.tmp-{os.getpid()}")
    with sqlite_readonly(src) as s:
        d = sqlite3.connect(str(tmp))
        try:
            s.backup(d)
        finally:
            d.close()
    os.replace(tmp, dst)

# ---------------------------------------------------------------- protobuf


class ProtoError(ValueError):
    pass


def _varint(buf: bytes, i: int) -> tuple[int, int]:
    shift = result = 0
    while True:
        if i >= len(buf):
            raise ProtoError("truncated varint")
        b = buf[i]
        i += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, i
        shift += 7
        if shift > 70:
            raise ProtoError("varint too long")


def pb_decode(buf: bytes) -> list[tuple[int, int, object]]:
    """Schema-less protobuf wire decoder -> [(field_no, wire_type, value)].

    wire 0 -> int, 1 -> 8 bytes, 2 -> bytes, 5 -> 4 bytes. Raises ProtoError on
    malformed input (callers use that to tell messages from opaque bytes).
    """
    out = []
    i = 0
    n = len(buf)
    while i < n:
        key, i = _varint(buf, i)
        fno, wt = key >> 3, key & 7
        if fno == 0:
            raise ProtoError("field 0")
        if wt == 0:
            v, i = _varint(buf, i)
        elif wt == 1:
            if i + 8 > n:
                raise ProtoError("truncated fixed64")
            v, i = buf[i:i + 8], i + 8
        elif wt == 2:
            ln, i = _varint(buf, i)
            if i + ln > n:
                raise ProtoError("truncated bytes")
            v, i = buf[i:i + ln], i + ln
        elif wt == 5:
            if i + 4 > n:
                raise ProtoError("truncated fixed32")
            v, i = buf[i:i + 4], i + 4
        else:
            raise ProtoError(f"wire type {wt}")
        out.append((fno, wt, v))
    return out


def pb_strings(buf: bytes, min_len: int = 1, _depth: int = 0) -> list[str]:
    """Depth-first list of human-readable strings in a protobuf message."""
    res: list[str] = []
    try:
        fields = pb_decode(buf)
    except ProtoError:
        return res
    for _f, wt, v in fields:
        if wt != 2:
            continue
        assert isinstance(v, bytes)
        nested = []
        if _depth < 12 and v:
            try:
                pb_decode(v)
                nested = pb_strings(v, min_len, _depth + 1)
            except ProtoError:
                nested = []
        try:
            s = v.decode("utf-8")
            printable = sum(ch.isprintable() or ch in "\n\t\r" for ch in s) / max(len(s), 1)
        except UnicodeDecodeError:
            s, printable = "", 0
        if s and printable > 0.95 and len(s) >= min_len and not nested:
            res.append(s)
        elif nested:
            res.extend(nested)
        elif s and printable > 0.95 and len(s) >= min_len:
            res.append(s)
    return res

# ---------------------------------------------------------------- files


def sha256_file(p: Path, bufsize: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        while chunk := f.read(bufsize):
            h.update(chunk)
    return h.hexdigest()


def atomic_write_bytes(p: Path, data: bytes) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.tmp-{os.getpid()}")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, p)


def write_if_changed(p: Path, data: bytes) -> bool:
    if p.exists() and p.stat().st_size == len(data) and p.read_bytes() == data:
        return False
    atomic_write_bytes(p, data)
    return True


def gzip_deterministic(data: bytes) -> bytes:
    bio = io.BytesIO()
    with gzip.GzipFile(fileobj=bio, mode="wb", mtime=0, filename="") as g:
        g.write(data)
    return bio.getvalue()


def dir_size(p: Path) -> int:
    total = 0
    if not p or not p.exists():
        return 0
    for root, _dirs, files in os.walk(p):
        if "/.git" in root or root.endswith(".git"):
            continue
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def human(n: int) -> str:
    x = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if x < 1024 or unit == "GB":
            return f"{x:.1f} {unit}" if unit != "B" else f"{int(x)} B"
        x /= 1024
    return f"{x:.1f} GB"
