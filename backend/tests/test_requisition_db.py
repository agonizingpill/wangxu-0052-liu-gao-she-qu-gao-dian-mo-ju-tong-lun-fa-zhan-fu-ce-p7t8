"""Postgres-backed integration checks for allocation planning and requisition
concurrency.  Skipped unless DATABASE_URL is provided (the pure maths tests in
test_allocation.py run everywhere).

Run, e.g.:
    DATABASE_URL=postgresql://wangxu@127.0.0.1:15432/wangxu \
        /opt/solo2611/python/bin/python -m pytest backend/tests -q
"""

import os
import threading
import uuid

import pytest

pytestmark = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"), reason="DATABASE_URL not configured"
)

# core.config requires these at import time; the service layer does not use
# Redis/JWT, so dummy values are enough for this test.
os.environ.setdefault("PROJECT_ID", "solo-pytest")
os.environ.setdefault("JWT_SECRET", "pytest-secret-key-needs-at-least-32-chars")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")


def test_allocation_requisition_db_flow():
    from core.bootstrap import migrate
    from core.db import transaction
    from core.errors import DomainError
    from domain import requisition
    from domain.allocation_routes import RequisitionInput, RequisitionLineIn, TaskInput

    migrate()
    suffix = uuid.uuid4().hex[:10].upper()
    actor = f"pytest-actor-{suffix}"
    mold_a, mold_b = f"TPA-{suffix}", f"TPB-{suffix}"
    family = f"TMF-{suffix}"
    dough = f"TD-{suffix}"
    study = f"TS-{suffix}"
    band1, band2 = f"TB1-{suffix}", f"TB2-{suffix}"
    round_code = f"TR-{suffix}"
    task1 = f"TT1-{suffix}"
    task2 = f"TT2-{suffix}"
    same_key = f"KEY-SAME-{suffix}"
    blocked_key = f"KEY-GATE-{suffix}"

    try:
        with transaction() as conn:
            conn.execute(
                "INSERT INTO users(username,password,role) VALUES (%s,'x','operator')",
                (actor,),
            )
            conn.execute(
                "INSERT INTO press_inserts(code,label,mold_family) VALUES "
                "(%s,'A',%s),(%s,'B',%s)",
                (mold_a, family, mold_b, family),
            )
            conn.execute(
                "INSERT INTO dough_batches(code,knead_slip,rested_minutes) VALUES (%s,%s,30)",
                (dough, f"TK-{suffix}"),
            )
            conn.execute(
                "INSERT INTO release_studies(code,alternative,baseline,release_seconds) "
                "VALUES (%s,%s,%s,18)",
                (study, mold_b, mold_a),
            )
            conn.execute(
                "INSERT INTO mass_bands(study,code,min_g,max_g) VALUES "
                "(%s,%s,36,40),(%s,%s,41,45)",
                (study, band1, study, band2),
            )
            conn.execute(
                "INSERT INTO pressing_rounds(code,study,dough,phase) "
                "VALUES (%s,%s,%s,'collecting')",
                (round_code, study, dough),
            )
            # Candidate readings: band1 n=10 stuck=3; band2 n=12 stuck=1.
            for i in range(10):
                conn.execute(
                    "INSERT INTO trial_pieces(ref,round_code,study,band,arm,mold,mass_g,stuck) "
                    "VALUES (%s,%s,%s,%s,'candidate',%s,%s,%s)",
                    (f"RP1-{suffix}-{i}", round_code, study, band1, mold_b,
                     36 + i % 5, i < 3),
                )
            for i in range(12):
                conn.execute(
                    "INSERT INTO trial_pieces(ref,round_code,study,band,arm,mold,mass_g,stuck) "
                    "VALUES (%s,%s,%s,%s,'candidate',%s,%s,%s)",
                    (f"RP2-{suffix}-{i}", round_code, study, band2, mold_b,
                     41 + i % 5, i < 1),
                )
            conn.execute(
                "INSERT INTO dough_band_stock(dough,study,band,pieces_total) VALUES "
                "(%s,%s,%s,12),(%s,%s,%s,12)",
                (dough, study, band1, dough, study, band2),
            )

        # Planning against the fresh stock reproduces the worked-example math.
        with transaction() as conn:
            payload = requisition.build_plan_payload(
                conn, task_code=None, round_code=round_code,
                tray_positions=12, required_clean=9, confidence_threshold=0.80,
            )
            assert payload["plan_count"] == 13
            assert payload["pruned_count"] == 7
            rec = payload["recommended"]
            assert [(line["band"], line["pieces"]) for line in rec["lines"]] == [
                (band1, 2), (band2, 10)
            ]
            assert abs(rec["confidence"] - 0.8260572379565514) < 1e-9
            assert payload["can_requisition"] is True

            requisition.upsert_task(conn, TaskInput(
                code=task1, round_code=round_code, tray_positions=12,
                required_clean=9, confidence_threshold=0.80), actor)
            # Tight second task: 7 positions with a (5,2) draw and no floor.
            requisition.upsert_task(conn, TaskInput(
                code=task2, round_code=round_code, tray_positions=7,
                required_clean=1, confidence_threshold=0.0), actor)

        # Two concurrent threads retrying the SAME key -> one slip, one deduction.
        barrier = threading.Barrier(2)
        race_results = []

        def same_key_submit():
            barrier.wait()
            data = RequisitionInput(
                idempotency_key=same_key, table_code="TABLE-RACE",
                task_code=task1,
                lines=[RequisitionLineIn(band=band1, pieces=2),
                       RequisitionLineIn(band=band2, pieces=10)],
            )
            with transaction() as conn:
                race_results.append(requisition.submit_requisition(conn, data, actor))

        t1 = threading.Thread(target=same_key_submit)
        t2 = threading.Thread(target=same_key_submit)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        assert len(race_results) == 2
        assert len({r["slip"]["code"] for r in race_results}) == 1
        assert sum(1 for r in race_results if r.get("replayed")) == 1

        with transaction() as conn:
            key_count = conn.execute(
                "SELECT count(*) AS c FROM requisition_slips WHERE idempotency_key=%s",
                (same_key,)).fetchone()["c"]
            rows = conn.execute(
                "SELECT band, pieces_issued FROM dough_band_stock "
                "WHERE dough=%s AND study=%s", (dough, study)).fetchall()
            issued = {r["band"]: r["pieces_issued"] for r in rows}
            assert key_count == 1
            assert issued[band1] == 2 and issued[band2] == 10

        # Six concurrent DISTINCT keys each demanding (5,2) on task2.  After
        # the same-key slip, remaining stock is (10,2); band2 lets exactly one
        # atomic (5,2) slip commit; the other five roll back with 409.
        barrier2 = threading.Barrier(6)
        outcomes = []
        lock = threading.Lock()

        def oversubscribe(i):
            barrier2.wait()
            data = RequisitionInput(
                idempotency_key=f"KEY-OV-{suffix}-{i}", table_code=f"T{i}",
                task_code=task2,
                lines=[RequisitionLineIn(band=band1, pieces=5),
                       RequisitionLineIn(band=band2, pieces=2)],
            )
            try:
                with transaction() as conn:
                    result = requisition.submit_requisition(conn, data, actor)
                with lock:
                    outcomes.append(("ok", result["slip"]["code"]))
            except DomainError as exc:
                with lock:
                    outcomes.append(("err", exc.status))

        threads = [threading.Thread(target=oversubscribe, args=(i,)) for i in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        oks = [o for o in outcomes if o[0] == "ok"]
        errs = [o for o in outcomes if o[0] == "err"]
        assert len(oks) == 1, outcomes
        assert len(errs) == 5 and all(status == 409 for _, status in errs), outcomes

        with transaction() as conn:
            rows = conn.execute(
                "SELECT band, pieces_total, pieces_issued FROM dough_band_stock "
                "WHERE dough=%s AND study=%s", (dough, study)).fetchall()
            stock = {r["band"]: (r["pieces_total"], r["pieces_issued"]) for r in rows}
            assert stock[band1] == (12, 7), stock   # 2 (same-key) + 5 (winner)
            assert stock[band2] == (12, 12), stock   # 10 (same-key) + 2 (winner)
            assert conn.execute(
                "SELECT count(*) AS c FROM requisition_slips WHERE task_code=%s",
                (task2,)
            ).fetchone()["c"] == 1

        # Confidence floor blocks a below-floor plan with no slip or deduction.
        data = RequisitionInput(
            idempotency_key=blocked_key, table_code="TABLE-GATE", task_code=task1,
            lines=[RequisitionLineIn(band=band1, pieces=12),
                   RequisitionLineIn(band=band2, pieces=0)],
        )
        with pytest.raises(DomainError) as excinfo:
            with transaction() as conn:
                requisition.submit_requisition(conn, data, actor)
        assert excinfo.value.status == 409 and "floor" in excinfo.value.detail

        with transaction() as conn:
            assert conn.execute(
                "SELECT count(*) AS c FROM requisition_slips WHERE idempotency_key=%s",
                (blocked_key,)).fetchone()["c"] == 0

    finally:
        with transaction() as conn:
            conn.execute(
                "DELETE FROM requisition_lines WHERE slip_code IN "
                "(SELECT code FROM requisition_slips WHERE round_code=%s)", (round_code,))
            conn.execute("DELETE FROM requisition_slips WHERE round_code=%s", (round_code,))
            conn.execute("DELETE FROM allocation_tasks WHERE round_code=%s", (round_code,))
            conn.execute("DELETE FROM dough_band_stock WHERE dough=%s", (dough,))
            conn.execute("DELETE FROM trial_pieces WHERE round_code=%s", (round_code,))
            conn.execute("DELETE FROM pressing_rounds WHERE code=%s", (round_code,))
            conn.execute("DELETE FROM mass_bands WHERE study=%s", (study,))
            conn.execute("DELETE FROM release_studies WHERE code=%s", (study,))
            conn.execute("DELETE FROM press_inserts WHERE code=ANY(%s)", ([mold_a, mold_b],))
            conn.execute("DELETE FROM dough_batches WHERE code=%s", (dough,))
            conn.execute("DELETE FROM users WHERE username=%s", (actor,))
