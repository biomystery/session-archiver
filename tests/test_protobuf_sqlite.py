import os
import sqlite3
import unittest

from helpers import *  # noqa: F401,F403
from session_archiver.util import ProtoError, pb_decode, pb_strings, sqlite_readonly, sqlite_snapshot


def varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def field(no: int, wt: int, payload) -> bytes:
    key = varint((no << 3) | wt)
    if wt == 0:
        return key + varint(payload)
    if wt == 2:
        return key + varint(len(payload)) + payload
    if wt == 1:
        return key + payload  # 8 bytes
    if wt == 5:
        return key + payload  # 4 bytes
    raise ValueError


class ProtobufTests(unittest.TestCase):
    def test_decode_all_wire_types(self):
        msg = field(1, 0, 150) + field(2, 2, b"hello") + field(3, 1, b"\x01" * 8) + field(4, 5, b"\x02" * 4) \
            + field(300, 0, 1794425546170)
        self.assertEqual(pb_decode(msg), [(1, 0, 150), (2, 2, b"hello"), (3, 1, b"\x01" * 8),
                                          (4, 5, b"\x02" * 4), (300, 0, 1794425546170)])

    def test_nested_strings_and_utf8(self):
        inner = field(1, 2, "用户请求：修复配额".encode()) + field(2, 0, 7)
        outer = field(1, 2, b"\xff" * 32) + field(5, 2, inner) + field(9, 2, b"file:///Users/x")
        strs = pb_strings(outer)
        self.assertIn("用户请求：修复配额", strs)
        self.assertIn("file:///Users/x", strs)
        self.assertFalse(any("\xff" in s for s in strs))

    def test_cursor_root_blob_order(self):
        ids = [bytes([i]) * 32 for i in range(3)]
        root = b"".join(field(1, 2, i) for i in ids) + field(22, 2, b"cli") + field(26, 0, 1794425546170)
        order = [v for f, wt, v in pb_decode(root) if f == 1 and wt == 2]
        self.assertEqual(order, ids)

    def test_malformed(self):
        for bad in (b"\x0a\x05ab", b"\x08", b"\x07", b"\x00\x01", b"\x08" + b"\xff" * 11):
            with self.subTest(bad=bad):
                with self.assertRaises(ProtoError):
                    pb_decode(bad)
        self.assertEqual(pb_strings(b"\x0a\x05ab"), [])


class SqliteSafeReadTests(unittest.TestCase):
    def test_live_wal_db_readonly_and_snapshot(self):
        d = tmpdir()
        p = d / "store.db"
        w = sqlite3.connect(str(p))
        w.execute("PRAGMA journal_mode=WAL")
        w.execute("create table blobs (id text primary key, data blob)")
        w.execute("insert into blobs values ('a', x'00')")
        w.commit()  # data lives in -wal while writer connection stays open
        self.assertTrue(os.path.exists(str(p) + "-wal"))
        with sqlite_readonly(p) as c:
            self.assertEqual(c.execute("select count(*) from blobs").fetchone()[0], 1)
        snap = d / "out" / "store.db"
        sqlite_snapshot(p, snap)
        c2 = sqlite3.connect(str(snap))
        self.assertEqual(c2.execute("select id from blobs").fetchall(), [("a",)])
        w.close()

    def test_fallback_when_ro_open_fails(self):
        d = tmpdir()
        p = d / "x.db"
        w = sqlite3.connect(str(p))
        w.execute("PRAGMA journal_mode=WAL")
        w.execute("create table t (x)")
        w.execute("insert into t values (42)")
        w.commit()
        w.close()
        # make the directory read-only and remove -shm: mode=ro cannot create it -> copy fallback
        for suf in ("-shm", "-wal"):
            if os.path.exists(str(p) + suf):
                os.remove(str(p) + suf)
        os.chmod(d, 0o555)
        try:
            with sqlite_readonly(p) as c:
                self.assertEqual(c.execute("select x from t").fetchone()[0], 42)
        finally:
            os.chmod(d, 0o755)

    def test_caller_sql_error_propagates(self):
        p = tmpdir() / "a.db"
        c = sqlite3.connect(p)
        c.execute("create table t (x)")
        c.commit()
        c.close()
        with self.assertRaisesRegex(sqlite3.OperationalError, "no such table"):
            with sqlite_readonly(p) as c:
                c.execute("select * from missing")


if __name__ == "__main__":
    unittest.main()
