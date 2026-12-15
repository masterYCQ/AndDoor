import sqlite3
import unittest
from pathlib import Path


class SchemaTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.execute("PRAGMA foreign_keys=ON")
        sql = Path(__file__).resolve().parents[1] / "migrations/versions/0001.sql"
        self.db.executescript(sql.read_text(encoding="utf8"))
        self.category = self.db.execute("SELECT id FROM categories WHERE builtin=1").fetchone()[0]

    def add(self, site: str, category: str) -> None:
        self.db.execute(
            """INSERT INTO websites(id,url,url_key,name,description,owner,contact,category_id)
                           VALUES (?, 'https://example.com/', 'key', '示例', '', '', '', ?)""",
            (site, category),
        )

    def test_foreign_keys(self) -> None:
        with self.assertRaises(sqlite3.IntegrityError):
            self.add("a", "missing")
        self.add("a", self.category)
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("DELETE FROM categories")

    def test_recycled_address_stays_unique(self) -> None:
        self.add("a", self.category)
        self.db.execute("UPDATE websites SET deleted_at='2026-12-15'")
        with self.assertRaises(sqlite3.IntegrityError):
            self.add("b", self.category)
