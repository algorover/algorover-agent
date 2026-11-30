"""The row types of the account journal name exactly the columns of the current schema."""

from __future__ import annotations

from pathlib import Path
import sqlite3
import tempfile
import unittest

from algorover.trading_engine.store.journal import Journal
from algorover.trading_engine.store.rows import TABLES


class StoreRowTests(unittest.TestCase):
    def test_row_types_match_the_schema(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "journal.sqlite3"
            Journal(path).close()
            database = sqlite3.connect(path)
            self.addCleanup(database.close)
            for table, row in TABLES.items():
                with self.subTest(table=table):
                    columns = [column[1] for column in database.execute(f"PRAGMA table_info({table})")]
                    self.assertEqual(list(row.__annotations__), columns)


if __name__ == "__main__":
    unittest.main()
