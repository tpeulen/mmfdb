"""Two connections writing one database file wait for each other instead of losing a write."""

from __future__ import annotations

import sqlite3
import threading
import time

import pytest

from mmfdb.repository import MFDatabase


def _save(db: MFDatabase, name: str) -> None:
    db.save_setup(setup_id=name, name=name, description="", configuration={"name": name})


def test_a_transaction_that_reads_first_waits_for_the_other_writer(tmp_path):
    """Refused at once with "database is locked": the busy timeout does not cover a read
    transaction that becomes a writer after another process wrote."""
    path = str(tmp_path / "shared.db")
    MFDatabase(path).close()
    reading, wrote = threading.Event(), threading.Event()
    errors: list[Exception] = []

    def other_process() -> None:
        with MFDatabase(path) as db:
            reading.wait(10)
            try:
                _save(db, "other")
            except Exception as exc:  # reported in the main thread
                errors.append(exc)
            wrote.set()

    thread = threading.Thread(target=other_process)
    thread.start()
    with MFDatabase(path) as db:
        with db.transaction():
            db.list_setups()  # the read comes first
            reading.set()
            wrote.wait(1.0)  # the other one now waits for this transaction
            _save(db, "mine")
        thread.join(20)
        assert not errors, errors
        assert {row["name"] for row in db.list_setups()} >= {"mine", "other"}


def test_many_writers_lose_nothing(tmp_path):
    path = str(tmp_path / "shared.db")
    MFDatabase(path).close()
    errors: list[Exception] = []

    def writer(k: int) -> None:
        try:
            with MFDatabase(path) as db:
                for i in range(5):
                    with db.transaction():
                        db.list_setups()
                        _save(db, f"{k}-{i}")
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(k,)) for k in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert not errors, errors
    with MFDatabase(path) as db:
        assert len(db.list_setups()) == 20


def test_a_read_only_connection_still_groups_its_reads(tmp_path):
    path = str(tmp_path / "read.db")
    with MFDatabase(path) as db:
        _save(db, "one")
    with MFDatabase(path, readonly=True) as db:
        with db.transaction():
            assert [row["name"] for row in db.list_setups()] == ["one"]
        with pytest.raises(sqlite3.OperationalError):
            _save(db, "two")


def _open_and_save(path: str, start: float, k: int, results) -> None:
    time.sleep(max(0.0, start - time.time()) + 0.03 * k)
    try:
        with MFDatabase(path) as db:
            _save(db, str(k))
        results.put("ok")
    except Exception as exc:
        results.put(f"{type(exc).__name__}: {exc}")


def test_programs_started_together_share_one_fresh_database(tmp_path):
    """One met the half-made schema of the other and refused it as "populated unversioned"."""
    import multiprocessing

    context = multiprocessing.get_context("spawn")
    path = str(tmp_path / "fresh.db")
    results = context.Queue()
    start = time.time() + 2.0
    processes = [
        context.Process(target=_open_and_save, args=(path, start, k, results)) for k in range(3)
    ]
    for process in processes:
        process.start()
    assert [results.get(timeout=60) for _ in processes] == ["ok"] * 3
    for process in processes:
        process.join(20)
    with MFDatabase(path) as db:
        assert {row["name"] for row in db.list_setups()} == {"0", "1", "2"}
    assert not list(tmp_path.glob("*.new*")), "the draft is removed"
