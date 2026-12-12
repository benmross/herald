"""The app store's one connection is shared by the server's threads."""
import pathlib
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lib"))
from herald.surfaces.app.store import Store  # noqa: E402


class SharedConnection(unittest.TestCase):
    def test_unlocked_reads_racing_writes_do_not_fail(self):
        # GET /v1/context read topics without the lock while turn events were
        # written; sqlite3 raised InterfaceError and the app lost its panel.
        with tempfile.TemporaryDirectory() as d:
            store = Store(pathlib.Path(d) / "native.db")
            store.db.execute("CREATE TABLE IF NOT EXISTS t (n INTEGER)")
            errors, stop = [], threading.Event()

            def write():
                n = 0
                while not stop.is_set():
                    store.db.execute("INSERT INTO t VALUES (?)", (n,))
                    n += 1

            def read():
                try:
                    for _ in range(3000):
                        store.is_private(1)
                        list(store.db.execute("SELECT n FROM t ORDER BY n DESC LIMIT 50"))
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

            writers = [threading.Thread(target=write) for _ in range(2)]
            readers = [threading.Thread(target=read) for _ in range(4)]
            for t in writers + readers:
                t.start()
            for t in readers:
                t.join()
            stop.set()
            for t in writers:
                t.join()
            self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
