import sqlite3
from pathlib import Path

from oms_import_helpers import upsert_order, upsert_position
from warehouse.migrate_oms_to_sqlite import ensure_guard_snapshots_schema


def _live_ddl(live_db: Path, table: str) -> str:
    con = sqlite3.connect(f"file:{live_db}?mode=ro", uri=True)
    try:
        row = con.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        ).fetchone()
        if not row or not row[0]:
            raise RuntimeError(f"Missing DDL for {table} in {live_db}")
        return str(row[0])
    finally:
        con.close()


def test_legacy_guard_snapshots_upgrade_and_idempotency(tmp_path: Path) -> None:
    con = sqlite3.connect(tmp_path / "oms_legacy.sqlite")
    try:
        con.execute(
            """
            CREATE TABLE guard_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                payload TEXT
            )
            """
        )
        con.execute("INSERT INTO guard_snapshots (payload) VALUES (?)", ('{"halt":false}',))
        con.commit()

        cols = ensure_guard_snapshots_schema(con)
        assert {"idempotency_key", "payload_sha256", "source_file"}.issubset(cols)

        ensure_guard_snapshots_schema(con)
        assert con.execute("SELECT COUNT(*) FROM guard_snapshots").fetchone()[0] == 1
    finally:
        con.close()


def test_upsert_order_and_position_preserve_attribution(tmp_path: Path) -> None:
    live_db = Path(__file__).resolve().parent.parent / "warehouse" / "oms.sqlite"
    con = sqlite3.connect(tmp_path / "oms_attr.sqlite")
    try:
        con.execute(_live_ddl(live_db, "orders"))
        con.execute(_live_ddl(live_db, "positions"))

        order = {
            "idempotency_key": "ord-1",
            "run_date": "2026-12-30",
            "ticker": "AAPL",
            "side": "BUY",
            "order_type": "MARKET",
            "status": "FILLED",
            "mode": "SHADOW",
            "shares": 10.0,
            "price_ref": 210.5,
            "fill_price": 210.55,
            "strategy_id": "shadow-sleeve",
            "hypothesis_id": "hyp-1",
            "source_hash": "hash-1",
        }
        upsert_order(con, order)
        upsert_order(con, {**order, "strategy_id": "UNATTRIBUTED"})

        pos = {
            "ticker": "AAPL",
            "qty": 10.0,
            "entry_price": 210.5,
            "strategy_id": "shadow-sleeve",
            "source_hash": "hash-1",
        }
        upsert_position(con, pos)
        upsert_position(con, {**pos, "strategy_id": "UNATTRIBUTED"})
        con.commit()

        assert (
            con.execute(
                "SELECT COUNT(*) FROM orders WHERE strategy_id = 'UNATTRIBUTED'"
            ).fetchone()[0]
            == 0
        )
        assert (
            con.execute(
                "SELECT COUNT(*) FROM positions WHERE strategy_id = 'UNATTRIBUTED'"
            ).fetchone()[0]
            == 0
        )
    finally:
        con.close()
