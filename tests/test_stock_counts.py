"""Integration tests for the two-round stock count (盘点) API.

Each test gets its own throw-away SQLite file, same pattern as test_api.py.
"""

from __future__ import annotations

import importlib
import sys

import pytest
from fastapi.testclient import TestClient

APP_MODULES = ["app.db", "app.models", "app.solver", "app.main"]


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path}")
    for name in APP_MODULES:
        sys.modules.pop(name, None)
    main = importlib.import_module("app.main")
    with TestClient(main.app) as c:
        yield c


def mk_shim(client, label, thickness, pieces):
    r = client.post(
        "/shim-types",
        json={"label": label, "thickness_dmm": thickness, "total_pieces": pieces},
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


def mk_foot(client, label, height):
    r = client.post("/feet", json={"label": label, "unshimmed_height_dmm": height})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def tighten(client, foot_id, stack, tightened=True):
    r = client.post(
        f"/feet/{foot_id}/tightening",
        json={"tightened": tightened, "actual_stack": stack},
    )
    assert r.status_code == 200, r.text
    return r.json()


def open_count(client, shim_id):
    r = client.post("/stock-counts", json={"shim_type_id": shim_id})
    assert r.status_code == 201, r.text
    return r.json()


def submit(client, count_id, round_no, loose):
    return client.post(
        f"/stock-counts/{count_id}/rounds/{round_no}", json={"loose_count": loose}
    )


def test_shortage_found_only_after_both_rounds(client):
    """Book says 10, one piece was lost: only the two-round intersection tells.

    * in-use at open: 3 (A has two, B has one) -> loose should be 7, is 6
    * round 1 counted 6 loose; mid-round one more piece is installed (C),
      so round-1 candidates are {6+3, 6+4} = {9, 10} -- still ambiguous
    * round 2 counted 5 loose with in-use 4 -> candidates {9}
    * the only common actual total is 9: 9 - 10 = -1, one piece short
    """
    s10 = mk_shim(client, "10mm", 10, 10)
    fa = mk_foot(client, "A", 1000)
    fb = mk_foot(client, "B", 1000)
    fc = mk_foot(client, "C", 1000)
    tighten(client, fa, [s10, s10])
    tighten(client, fb, [s10])

    sheet = open_count(client, s10)
    assert sheet["status"] == "round1"
    assert sheet["book_total"] == 10
    assert sheet["rounds"][0]["start_in_use"] == 3
    assert sheet["rounds"][0]["loose_count"] is None

    # Assembly continues while counting: C is tightened with one more piece.
    tighten(client, fc, [s10])

    r = submit(client, sheet["id"], 1, 6)
    assert r.status_code == 200, r.text
    sheet = r.json()
    assert sheet["status"] == "round2"
    assert sheet["rounds"][0]["candidates"] == [9, 10]
    assert sheet["rounds"][0]["submitted_at"] is not None
    # Round 2 started immediately with the in-use count at hand-in time.
    assert sheet["rounds"][1]["round"] == 2
    assert sheet["rounds"][1]["start_in_use"] == 4
    # The mid-round installation is recorded as a round-1 event.
    events = sheet["rounds"][0]["events"]
    assert len(events) == 1
    assert events[0]["kind"] == "tightening"
    assert events[0]["in_use"] == 4

    r = submit(client, sheet["id"], 2, 5)
    assert r.status_code == 200, r.text
    sheet = r.json()
    assert sheet["status"] == "closed"
    assert sheet["result"] == "matched"
    assert sheet["rounds"][1]["candidates"] == [9]
    assert sheet["common"] == [{"actual_pieces": 9, "diff": -1}]
    assert sheet["closed_at"] is not None


def test_no_common_value_prompts_recount(client):
    s10 = mk_shim(client, "10mm", 10, 5)
    fa = mk_foot(client, "A", 1000)
    mk_foot(client, "B", 1000)
    tighten(client, fa, [s10])

    sheet = open_count(client, s10)
    # Round 1: 4 loose + in-use 1 -> {5}.  Round 2 miscounted as 3 -> {4}.
    assert submit(client, sheet["id"], 1, 4).status_code == 200
    sheet = submit(client, sheet["id"], 2, 3).json()
    assert sheet["status"] == "closed"
    assert sheet["result"] == "recount"
    assert sheet["common"] == []
    assert "重新盘点" in sheet["message"]


def test_resubmit_same_round_is_idempotent(client):
    s10 = mk_shim(client, "10mm", 10, 4)
    fa = mk_foot(client, "A", 1000)
    mk_foot(client, "B", 1000)
    tighten(client, fa, [s10])

    sheet = open_count(client, s10)
    first = submit(client, sheet["id"], 1, 3).json()
    # Same round, same count -> the original result comes back.
    replay = submit(client, sheet["id"], 1, 3)
    assert replay.status_code == 200
    assert replay.json() == first
    # Same round, different count -> rejected.
    conflict = submit(client, sheet["id"], 1, 2)
    assert conflict.status_code == 409
    assert "已交数" in conflict.json()["detail"]

    closed = submit(client, sheet["id"], 2, 3).json()
    assert closed["status"] == "closed"
    # Replays still return the stored sheet; changes are rejected.
    assert submit(client, sheet["id"], 2, 3).json() == closed
    assert submit(client, sheet["id"], 1, 3).json() == closed
    assert submit(client, sheet["id"], 2, 2).status_code == 409
    assert submit(client, sheet["id"], 1, 4).status_code == 409


def test_only_one_open_count_and_round_order(client):
    s10 = mk_shim(client, "10mm", 10, 4)
    s20 = mk_shim(client, "20mm", 20, 4)
    mk_foot(client, "A", 1000)
    mk_foot(client, "B", 1000)

    sheet = open_count(client, s10)
    # A second sheet cannot be opened while one is in progress.
    r = client.post("/stock-counts", json={"shim_type_id": s20})
    assert r.status_code == 409
    assert "盘点单" in r.json()["detail"]
    # Round 2 cannot be submitted before round 1.
    r = submit(client, sheet["id"], 2, 4)
    assert r.status_code == 409

    assert submit(client, sheet["id"], 1, 4).status_code == 200
    assert submit(client, sheet["id"], 2, 4).status_code == 200
    # Once closed, a new sheet may be opened.
    again = client.post("/stock-counts", json={"shim_type_id": s20})
    assert again.status_code == 201
    assert again.json()["shim_label"] == "20mm"


def test_counted_type_deletion_waits_for_close(client):
    s10 = mk_shim(client, "10mm", 10, 4)
    mk_foot(client, "A", 1000)
    mk_foot(client, "B", 1000)
    sheet = open_count(client, s10)

    r = client.delete(f"/shim-types/{s10}")
    assert r.status_code == 409
    assert "结盘" in r.json()["detail"]

    submit(client, sheet["id"], 1, 4)
    submit(client, sheet["id"], 2, 4)
    assert client.delete(f"/shim-types/{s10}").json() == {"deleted": True}

    # The closed sheet keeps its snapshot after the type is gone.
    stored = client.get(f"/stock-counts/{sheet['id']}").json()
    assert stored["shim_type_id"] is None
    assert stored["shim_label"] == "10mm"
    assert stored["book_total"] == 4
    assert stored["status"] == "closed"


def test_untighten_and_foot_delete_count_as_returns(client):
    s10 = mk_shim(client, "10mm", 10, 4)
    fa = mk_foot(client, "A", 1000)
    fb = mk_foot(client, "B", 1000)
    mk_foot(client, "C", 1000)
    tighten(client, fa, [s10, s10])
    tighten(client, fb, [s10])

    sheet = open_count(client, s10)
    assert sheet["rounds"][0]["start_in_use"] == 3

    # Undoing a tightening returns its pieces to the box.
    tighten(client, fa, [], tightened=False)
    # Deleting a foot returns its installed pieces too.
    assert client.delete(f"/feet/{fb}").json() == {"deleted": True}

    sheet = submit(client, sheet["id"], 1, 4).json()
    events = sheet["rounds"][0]["events"]
    assert [e["kind"] for e in events] == ["tightening", "foot_deleted"]
    assert [e["in_use"] for e in events] == [1, 0]
    # 4 loose + in-use checkpoints {3, 1, 0} -> {7, 5, 4}.
    assert sheet["rounds"][0]["candidates"] == [4, 5, 7]

    sheet = submit(client, sheet["id"], 2, 4).json()
    assert sheet["common"] == [{"actual_pieces": 4, "diff": 0}]


def test_failed_registrations_leave_no_events(client):
    s10 = mk_shim(client, "10mm", 10, 4)
    fa = mk_foot(client, "A", 1000)
    mk_foot(client, "B", 1000)
    sheet = open_count(client, s10)

    # Unknown shim id and a stack on a loose foot are both rejected.
    r = client.post(f"/feet/{fa}/tightening", json={"actual_stack": [9999]})
    assert r.status_code == 422
    r = client.post(
        f"/feet/{fa}/tightening",
        json={"tightened": False, "actual_stack": [s10]},
    )
    assert r.status_code == 422

    sheet = client.get(f"/stock-counts/{sheet['id']}").json()
    assert sheet["rounds"][0]["events"] == []
    # Candidates only use the round-start in-use figure.
    sheet = submit(client, sheet["id"], 1, 4).json()
    assert sheet["rounds"][0]["candidates"] == [4]


def test_round_two_events_shape_candidates(client):
    """Stock movements during round 2 widen that round's candidates too."""
    s10 = mk_shim(client, "10mm", 10, 6)
    fa = mk_foot(client, "A", 1000)
    fb = mk_foot(client, "B", 1000)
    tighten(client, fa, [s10])

    sheet = open_count(client, s10)
    # Round 1: 5 loose + in-use 1 -> {6}.
    sheet = submit(client, sheet["id"], 1, 5).json()
    assert sheet["rounds"][0]["candidates"] == [6]

    # Mid-round-2 another piece is installed; the count of 4 loose pieces
    # may have happened before or after it.
    tighten(client, fb, [s10])
    sheet = submit(client, sheet["id"], 2, 4).json()
    round2 = sheet["rounds"][1]
    assert [e["in_use"] for e in round2["events"]] == [2]
    # 4 loose + in-use checkpoints {1, 2} -> {5, 6}.
    assert round2["candidates"] == [5, 6]
    assert sheet["common"] == [{"actual_pieces": 6, "diff": 0}]


def test_stock_count_list_and_not_found(client):
    s10 = mk_shim(client, "10mm", 10, 2)
    mk_foot(client, "A", 1000)
    mk_foot(client, "B", 1000)
    sheet = open_count(client, s10)

    listing = client.get("/stock-counts").json()
    assert len(listing) == 1
    assert listing[0]["id"] == sheet["id"]
    assert listing[0]["status"] == "round1"
    assert listing[0]["book_total"] == 2

    assert client.get("/stock-counts/999").status_code == 404
    assert submit(client, 999, 1, 1).status_code == 404
    # Round numbers outside 1..2 are validation errors.
    assert submit(client, sheet["id"], 3, 1).status_code == 422
    # Negative loose counts are validation errors.
    assert submit(client, sheet["id"], 1, -1).status_code == 422
    # Opening a count for a missing shim type is a 404.
    assert client.post("/stock-counts", json={"shim_type_id": 999}).status_code == 404


def test_stock_count_survives_restart(tmp_path, monkeypatch):
    """A count opened before a restart can be continued and queried after."""
    db_path = tmp_path / "restart.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path}")
    for name in APP_MODULES:
        sys.modules.pop(name, None)
    main = importlib.import_module("app.main")

    with TestClient(main.app) as c:
        s10 = mk_shim(c, "10mm", 10, 6)
        fa = mk_foot(c, "A", 1000)
        mk_foot(c, "B", 1000)
        tighten(c, fa, [s10])
        sheet = open_count(c, s10)
        assert sheet["rounds"][0]["start_in_use"] == 1
        handed_in = submit(c, sheet["id"], 1, 5).json()
        assert handed_in["status"] == "round2"
        count_id = sheet["id"]

    # Simulate a service restart: fresh app modules, same database file.
    for name in APP_MODULES:
        sys.modules.pop(name, None)
    main2 = importlib.import_module("app.main")

    with TestClient(main2.app) as c2:
        sheet = c2.get(f"/stock-counts/{count_id}").json()
        assert sheet["status"] == "round2"
        assert sheet["rounds"][0]["loose_count"] == 5
        assert sheet["rounds"][0]["candidates"] == [6]
        # The count continues where it left off.
        closed = submit(c2, count_id, 2, 5).json()
        assert closed["status"] == "closed"
        assert closed["common"] == [{"actual_pieces": 6, "diff": 0}]
        # And it is listed/queryable afterwards.
        listing = c2.get("/stock-counts").json()
        assert [row["id"] for row in listing] == [count_id]
        assert listing[0]["result"] == "matched"
