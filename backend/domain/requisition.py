"""Tray planning reads and concurrency-safe requisition (领料单) issuance.

Every requisition is one atomic document: the slip and its lines are inserted
and the per-band remaining stock is deducted in a single transaction.  Stock
rows are locked in band order and each deduction is a conditional UPDATE that
can only succeed when enough same-seal pieces remain, so two tables submitting
at once can never over-issue a gram band.

Retries carry the same ``idempotency_key``: the original slip (with its frozen
allocation and metrics) is returned and no stock is deducted a second time.
"""

from __future__ import annotations

import secrets
from typing import Any

from psycopg.types.json import Jsonb

from core.errors import DomainError
from domain import allocation, round_book, study_registry, workshop_catalog as cat


# ---------------------------------------------------------------------------
# Same-seal remaining stock (同封余料)
# ---------------------------------------------------------------------------

def upsert_stock(conn, data, actor: str) -> list[dict]:
    cat.dough(conn, data.dough)
    study_registry.study(conn, data.study)
    bands = {b["code"]: b for b in study_registry.bands(conn, data.study)}
    unknown = [item.band for item in data.items if item.band not in bands]
    if unknown:
        raise DomainError(409, f"Gram bands do not belong to study {data.study}: {unknown}")

    rows: list[dict] = []
    for item in data.items:
        row = conn.execute(
            "INSERT INTO dough_band_stock(dough, study, band, pieces_total) "
            "VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (dough, study, band) DO UPDATE "
            "SET pieces_total = EXCLUDED.pieces_total "
            "WHERE dough_band_stock.pieces_issued <= EXCLUDED.pieces_total "
            "RETURNING dough, study, band, pieces_total, pieces_issued",
            (data.dough, data.study, item.band, item.pieces_total),
        ).fetchone()
        if row is None:
            raise DomainError(
                409,
                f"Cannot set {item.band} stock to {item.pieces_total}: "
                "already issued pieces exceed the new total",
            )
        rows.append(_stock_view(row))
    return rows


def stock_rows(conn, dough: str, study: str) -> list[dict]:
    rows = conn.execute(
        "SELECT dough, study, band, pieces_total, pieces_issued, "
        "(pieces_total - pieces_issued) AS pieces_remaining "
        "FROM dough_band_stock WHERE dough=%s AND study=%s ORDER BY band",
        (dough, study),
    ).fetchall()
    return [_stock_view(r) for r in rows]


def _stock_view(row: dict) -> dict:
    return {
        "dough": row["dough"],
        "study": row["study"],
        "band": row["band"],
        "pieces_total": row["pieces_total"],
        "pieces_issued": row["pieces_issued"],
        "pieces_remaining": row.get(
            "pieces_remaining", row["pieces_total"] - row["pieces_issued"]
        ),
    }


# ---------------------------------------------------------------------------
# Tray task specification (盘位 / 干净糕数量 / 把握门槛)
# ---------------------------------------------------------------------------

def upsert_task(conn, data, actor: str) -> dict:
    round_book.fetch(conn, data.round_code)
    if data.required_clean > data.tray_positions:
        raise DomainError(422, "required_clean cannot exceed tray_positions")
    row = conn.execute(
        "INSERT INTO allocation_tasks(code, round_code, tray_positions, "
        "required_clean, confidence_threshold, note, created_by) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s) "
        "ON CONFLICT (code) DO UPDATE SET "
        "round_code=EXCLUDED.round_code, tray_positions=EXCLUDED.tray_positions, "
        "required_clean=EXCLUDED.required_clean, "
        "confidence_threshold=EXCLUDED.confidence_threshold, note=EXCLUDED.note "
        "RETURNING *",
        (
            data.code, data.round_code, data.tray_positions,
            data.required_clean, data.confidence_threshold, data.note, actor,
        ),
    ).fetchone()
    return dict(row)


def fetch_task(conn, code: str) -> dict:
    row = conn.execute("SELECT * FROM allocation_tasks WHERE code=%s", (code,)).fetchone()
    if row is None:
        raise DomainError(404, f"Allocation task {code} not registered")
    return dict(row)


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------

def candidate_readings(conn, round_code: str, study: str) -> dict[str, allocation.BandReading]:
    rows = conn.execute(
        "SELECT band, count(*) AS total, count(*) FILTER (WHERE stuck) AS stuck "
        "FROM trial_pieces "
        "WHERE round_code=%s AND study=%s AND arm='candidate' "
        "GROUP BY band",
        (round_code, study),
    ).fetchall()
    return {
        row["band"]: allocation.BandReading(
            band=row["band"], total=int(row["total"]), stuck=int(row["stuck"])
        )
        for row in rows
    }


def build_plan_payload(
    conn,
    *,
    task_code: str | None = None,
    round_code: str | None = None,
    tray_positions: int | None = None,
    required_clean: int | None = None,
    confidence_threshold: float | None = None,
    stock_override: dict[str, int] | None = None,
) -> dict[str, Any]:
    if task_code is not None:
        task = fetch_task(conn, task_code)
        round_code = task["round_code"]
        tray_positions = task["tray_positions"] if tray_positions is None else tray_positions
        required_clean = task["required_clean"] if required_clean is None else required_clean
        threshold = (
            task["confidence_threshold"]
            if confidence_threshold is None
            else confidence_threshold
        )
    else:
        task = None
        if not round_code:
            raise DomainError(422, "task_code or round_code is required")
        if tray_positions is None or required_clean is None or confidence_threshold is None:
            raise DomainError(
                422,
                "Inline planning needs tray_positions, required_clean and confidence_threshold",
            )
        threshold = confidence_threshold

    round_row = round_book.fetch(conn, round_code)
    study_code = round_row["study"]
    dough_code = round_row["dough"]
    bands = study_registry.bands(conn, study_code)
    band_order = [b["code"] for b in bands]

    readings = candidate_readings(conn, round_code, study_code)
    missing_readings = [b for b in band_order if b not in readings]
    # Bands without any candidate piece still get the plain Beta(1,1) prior,
    # but the caller should know the trial reading is missing.
    for band in missing_readings:
        readings[band] = allocation.BandReading(band=band, total=0, stuck=0)

    db_stock = stock_rows(conn, dough_code, study_code)
    if stock_override is not None:
        stock = {band: int(n) for band, n in stock_override.items()}
        stock_view = [
            {
                "dough": dough_code, "study": study_code, "band": band,
                "pieces_total": int(n), "pieces_issued": 0, "pieces_remaining": int(n),
            }
            for band, n in stock.items()
        ]
    else:
        stock = {s["band"]: s["pieces_remaining"] for s in db_stock}
        stock_view = db_stock

    plans = allocation.plan_candidates(
        readings=readings,
        stock=stock,
        tray_positions=int(tray_positions),
        required_clean=int(required_clean),
        band_order=band_order,
    )
    allocation.mark_dominated(plans)
    frontier_plans = [p for p in plans if not p["dominated"]]
    recommended = allocation.select_recommended(frontier_plans, float(threshold))
    eligible = [p for p in frontier_plans if allocation.threshold_gate(p, float(threshold))]

    return {
        "task": dict(task) if task is not None else None,
        "round_code": round_code,
        "study": study_code,
        "dough": dough_code,
        "tray_positions": int(tray_positions),
        "required_clean": int(required_clean),
        "confidence_threshold": float(threshold),
        "bands": [
            {
                "band": b["code"],
                "min_g": b["min_g"],
                "max_g": b["max_g"],
                **_reading_summary(readings[b["code"]]),
            }
            for b in bands
        ],
        "stock": stock_view,
        "plan_count": len(plans),
        "pruned_count": len(plans) - len(frontier_plans),
        "plans": plans,
        "frontier": frontier_plans,
        "eligible_frontier": eligible,
        "recommended": recommended,
        "can_requisition": recommended is not None,
        "missing_candidate_readings": missing_readings,
    }


def _reading_summary(r: allocation.BandReading) -> dict:
    lo, hi = r.posterior_stick_ci95
    return {
        "candidate_n": r.total,
        "candidate_stuck": r.stuck,
        "candidate_clean": r.clean,
        "posterior_stick_mean": r.posterior_mean_stick_rate,
        "posterior_stick_ci95": [lo, hi],
    }


# ---------------------------------------------------------------------------
# Requisition slips
# ---------------------------------------------------------------------------

def _generate_slip_code() -> str:
    return "REQ-" + secrets.token_hex(6).upper()


def _load_slip(conn, code: str) -> dict:
    slip = conn.execute(
        "SELECT * FROM requisition_slips WHERE code=%s", (code,)
    ).fetchone()
    if slip is None:
        raise DomainError(404, f"Requisition {code} not found")
    lines = conn.execute(
        "SELECT slip_code, study, band, pieces FROM requisition_lines "
        "WHERE slip_code=%s ORDER BY band", (code,)
    ).fetchall()
    return {"slip": dict(slip), "lines": [dict(line) for line in lines], "replayed": False}


def _load_by_idempotency_key(conn, key: str) -> dict | None:
    slip = conn.execute(
        "SELECT * FROM requisition_slips WHERE idempotency_key=%s", (key,)
    ).fetchone()
    if slip is None:
        return None
    lines = conn.execute(
        "SELECT slip_code, study, band, pieces FROM requisition_lines "
        "WHERE slip_code=%s ORDER BY band", (slip["code"],)
    ).fetchall()
    return {"slip": dict(slip), "lines": [dict(line) for line in lines], "replayed": True}


def submit_requisition(conn, data, actor: str) -> dict:
    task = fetch_task(conn, data.task_code)
    round_code = task["round_code"]
    round_row = round_book.fetch(conn, round_code)
    study_code = round_row["study"]
    dough_code = round_row["dough"]
    band_codes = {b["code"] for b in study_registry.bands(conn, study_code)}

    # A retry with the same key (or same slip code) replays the frozen plan.
    existing = _load_by_idempotency_key(conn, data.idempotency_key)
    if existing is not None:
        return existing
    if data.code is not None:
        existing_code = conn.execute(
            "SELECT code FROM requisition_slips WHERE code=%s", (data.code,)
        ).fetchone()
        if existing_code is not None:
            return _load_slip(conn, data.code) | {"replayed": True}

    # Normalise and validate the requested allocation.
    counts: dict[str, int] = {}
    for line in data.lines:
        if line.band not in band_codes:
            raise DomainError(409, f"Band {line.band} is not enrolled in study {study_code}")
        if line.band in counts:
            raise DomainError(409, f"Duplicate band line for {line.band}")
        counts[line.band] = line.pieces
    for band in band_codes:
        counts.setdefault(band, 0)
    total = sum(counts.values())
    if total != task["tray_positions"]:
        raise DomainError(
            409,
            f"Allocation fills {total} positions but task {task['code']} specifies "
            f"{task['tray_positions']}; fill the designated tray exactly",
        )

    readings = candidate_readings(conn, round_code, study_code)
    for band in band_codes:
        readings.setdefault(band, allocation.BandReading(band=band, total=0, stuck=0))
    metrics = allocation.evaluate_plan(
        counts, readings, int(task["required_clean"]), sorted(band_codes)
    )

    if not allocation.threshold_gate(metrics, float(task["confidence_threshold"])):
        raise DomainError(
            409,
            f"Clean-cake confidence {metrics['confidence']:.4f} is below the mentor "
            f"floor {task['confidence_threshold']:.4f}; no requisition is issued",
        )

    slip_code = data.code or _generate_slip_code()
    frozen_plan = {
        "lines": metrics["lines"],
        "metrics": {
            "confidence": metrics["confidence"],
            "shortfall_probability": metrics["shortfall_probability"],
            "expected_sticky_groups": metrics["expected_sticky_groups"],
            "expected_stuck_pieces": metrics["expected_stuck_pieces"],
            "per_band": metrics["per_band"],
        },
        "task": {
            "code": task["code"],
            "tray_positions": task["tray_positions"],
            "required_clean": task["required_clean"],
            "confidence_threshold": task["confidence_threshold"],
        },
    }

    # Claim the idempotency key first.  A concurrent retry with the same key
    # makes this INSERT do nothing; we then return the winner's slip.
    inserted = conn.execute(
        "INSERT INTO requisition_slips(code, idempotency_key, table_code, task_code, "
        "round_code, dough, plan, confidence, expected_sticky_groups, created_by) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
        "ON CONFLICT (idempotency_key) DO NOTHING RETURNING code",
        (
            slip_code, data.idempotency_key, data.table_code, task["code"],
            round_code, dough_code, Jsonb(frozen_plan),
            metrics["confidence"], metrics["expected_sticky_groups"], actor,
        ),
    ).fetchone()
    if inserted is None:
        winner = _load_by_idempotency_key(conn, data.idempotency_key)
        if winner is not None:
            return winner
        # The conflicting transaction rolled back; retry with a fresh code.
        slip_code = _generate_slip_code()
        inserted = conn.execute(
            "INSERT INTO requisition_slips(code, idempotency_key, table_code, task_code, "
            "round_code, dough, plan, confidence, expected_sticky_groups, created_by) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT (idempotency_key) DO NOTHING RETURNING code",
            (
                slip_code, data.idempotency_key, data.table_code, task["code"],
                round_code, dough_code, Jsonb(frozen_plan),
                metrics["confidence"], metrics["expected_sticky_groups"], actor,
            ),
        ).fetchone()
        if inserted is None:  # pragma: no cover - defensive
            raise DomainError(409, "Requisition could not be registered")

    # Lock the affected stock rows in a fixed order to serialise concurrent
    # tables and avoid deadlocks.
    positive_bands = sorted(b for b, n in counts.items() if n > 0)
    if positive_bands:
        locked = conn.execute(
            "SELECT band, pieces_total, pieces_issued FROM dough_band_stock "
            "WHERE dough=%s AND study=%s AND band = ANY(%s) ORDER BY band FOR UPDATE",
            (dough_code, study_code, positive_bands),
        ).fetchall()
        locked_bands = {r["band"] for r in locked}
        missing_stock = [b for b in positive_bands if b not in locked_bands]
        if missing_stock:
            raise DomainError(
                409,
                f"No same-seal remaining stock registered for gram bands {missing_stock}",
            )

        # Atomic conditional deduction: never issue more than pieces_total.
        for band in positive_bands:
            pieces = counts[band]
            deducted = conn.execute(
                "UPDATE dough_band_stock "
                "SET pieces_issued = pieces_issued + %s "
                "WHERE dough=%s AND study=%s AND band=%s "
                "AND pieces_total - pieces_issued >= %s "
                "RETURNING band, pieces_total, pieces_issued",
                (pieces, dough_code, study_code, band, pieces),
            ).fetchone()
            if deducted is None:
                current = conn.execute(
                    "SELECT pieces_total, pieces_issued FROM dough_band_stock "
                    "WHERE dough=%s AND study=%s AND band=%s",
                    (dough_code, study_code, band),
                ).fetchone()
                remaining = (
                    current["pieces_total"] - current["pieces_issued"] if current else 0
                )
                raise DomainError(
                    409,
                    f"Gram band {band} needs {pieces} pieces but only {remaining} "
                    "remain in the same sealed lot; requisition rejected without deduction",
                )
            conn.execute(
                "INSERT INTO requisition_lines(slip_code, study, band, pieces) "
                "VALUES (%s,%s,%s,%s)",
                (slip_code, study_code, band, pieces),
            )

    result = _load_slip(conn, slip_code)
    result["replayed"] = False
    result["metrics"] = metrics
    result["stock"] = stock_rows(conn, dough_code, study_code)
    return result


def list_slips(conn, table_code: str | None = None, task_code: str | None = None) -> list[dict]:
    sql = (
        "SELECT s.*, "
        "(SELECT jsonb_agg(jsonb_build_object('band', l.band, 'pieces', l.pieces) "
        " ORDER BY l.band) FROM requisition_lines l WHERE l.slip_code=s.code) AS lines "
        "FROM requisition_slips s WHERE 1=1"
    )
    params: list[Any] = []
    if table_code:
        sql += " AND s.table_code=%s"
        params.append(table_code)
    if task_code:
        sql += " AND s.task_code=%s"
        params.append(task_code)
    sql += " ORDER BY s.created_at, s.code"
    return [dict(r) for r in conn.execute(sql, params).fetchall()]
