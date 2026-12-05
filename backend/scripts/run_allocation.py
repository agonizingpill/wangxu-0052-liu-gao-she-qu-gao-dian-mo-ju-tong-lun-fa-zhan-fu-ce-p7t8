"""Run the tray-allocation and two-table requisition workflow.

This is the operational client for the task described by the workshop brief:

1. Log in (operator/admin).
2. Register the same-seal remaining stock per gram band and the tray task
   spec (designated positions, required clean cakes, mentor confidence floor)
   from a JSON spec file.
3. Call ``POST /allocation/plan``: enumerate every per-band draw from the
   candidate mold's trial readings, score confidence and expected sticky
   groups with Beta-posterior uncertainty, and prune dominated plans.
4. Submit one requisition per table concurrently.  Each table's plan is
   either ``"recommended"`` (best frontier plan clearing the floor),
   ``"max_confidence"``, or an explicit ``{"band": pieces}`` map.
5. Retry every submission with the SAME idempotency key to prove the slip is
   replayed and stock is not deducted twice.
6. Write the full allocation result and a stock/duplication verification
   report to the output JSON.

The script only uses the Python standard library so it runs with the project
venv or a plain interpreter.  Example:

    python -m scripts.run_allocation --spec allocation_spec.json \
        --output artifacts/allocation_result.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


class ApiError(RuntimeError):
    def __init__(self, status: int, body: str):
        super().__init__(f"HTTP {status}: {body}")
        self.status = status
        self.body = body


class Client:
    def __init__(self, base_url: str, token: str | None = None):
        self.base_url = base_url.rstrip("/")
        self.token = token

    def request(self, method: str, path: str, payload: dict | None = None,
                token: str | None = None, expect_status: tuple[int, ...] = (200, 201)):
        url = f"{self.base_url}{path}"
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        auth = token if token is not None else self.token
        if auth:
            headers["Authorization"] = f"Bearer {auth}"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                status = resp.status
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            if exc.code in expect_status:
                return exc.code, json.loads(raw or "{}")
            raise ApiError(exc.code, raw) from None
        body = json.loads(raw or "{}")
        if status not in expect_status:
            raise ApiError(status, json.dumps(body, ensure_ascii=False))
        return status, body

    def login(self, username: str, password: str) -> str:
        _, body = self.request(
            "POST", "/auth/login", {"username": username, "password": password},
            expect_status=(200,),
        )
        self.token = body["access_token"]
        return self.token


def choose_plan(plan_spec, plan_payload: dict) -> dict:
    if isinstance(plan_spec, str):
        if plan_spec == "recommended":
            chosen = plan_payload["recommended"]
            if chosen is None:
                raise RuntimeError("No frontier plan clears the mentor confidence floor")
            return chosen
        if plan_spec == "max_confidence":
            eligible = plan_payload["eligible_frontier"] or plan_payload["frontier"]
            if not eligible:
                raise RuntimeError("No non-dominated plan available")
            return max(eligible, key=lambda p: p["confidence"])
        raise RuntimeError(f"Unknown plan selector {plan_spec!r}")
    counts = dict(plan_spec)
    # Match against the server's canonical line order (band order in response).
    for plan in plan_payload["plans"]:
        actual = {line["band"]: line["pieces"] for line in plan["lines"]}
        if actual == counts:
            return plan
    raise RuntimeError(f"Requested allocation {counts} is not an enumerated feasible plan")


def submit_one(client: Client, table: dict, task_code: str, plan: dict,
               retry_times: int, barrier: threading.Barrier | None,
               results: list, index: int) -> None:
    table_code = table["table_code"]
    key = table.get("idempotency_key") or f"REQKEY-{table_code}-{uuid.uuid4().hex[:12]}"
    lines = [
        {"band": line["band"], "pieces": line["pieces"]}
        for line in plan["lines"] if line["pieces"] > 0
    ]
    payload = {
        "idempotency_key": key,
        "table_code": table_code,
        "task_code": task_code,
        "lines": lines,
    }
    if table.get("slip_code"):
        payload["code"] = table["slip_code"]

    if barrier is not None:
        barrier.wait()
    try:
        status, first = client.request("POST", "/requisitions", payload)
    except ApiError as exc:
        results[index] = {"table": table_code, "ok": False, "error": str(exc),
                         "status": exc.status, "idempotency_key": key}
        return

    retries = []
    for _ in range(retry_times):
        try:
            rstatus, replay = client.request("POST", "/requisitions", payload)
            retries.append({"status": rstatus, "replayed": bool(replay.get("replayed")),
                            "code": replay.get("slip", {}).get("code") or replay.get("code")})
        except ApiError as exc:
            retries.append({"error": str(exc), "status": exc.status})
        time.sleep(0.05)

    results[index] = {
        "table": table_code,
        "idempotency_key": key,
        "first_status": status,
        "first_replayed": bool(first.get("replayed")),
        "slip_code": first.get("slip", {}).get("code") or first.get("code"),
        "plan_lines": plan["lines"],
        "confidence": plan["confidence"],
        "expected_sticky_groups": plan["expected_sticky_groups"],
        "retries": retries,
        "ok": True,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spec", required=True, help="Path to allocation spec JSON")
    parser.add_argument("--output", default="artifacts/allocation_result.json")
    parser.add_argument("--base-url", default=os.environ.get("API_BASE", "http://127.0.0.1:19631"))
    parser.add_argument("--username", default=os.environ.get("OPERATOR_USERNAME", "operator"))
    parser.add_argument("--password", default=os.environ.get(
        "OPERATOR_PASSWORD", "operator-wangxu-demo"))
    parser.add_argument("--retries", type=int, default=2)
    parser.add_argument("--no-concurrent", action="store_true")
    args = parser.parse_args()

    spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
    client = Client(args.base_url)
    client.login(args.username, args.password)

    task = spec["task"]
    if spec.get("stock"):
        client.request("POST", "/allocation/stock", {
            "dough": spec["dough"],
            "study": spec["study"],
            "items": spec["stock"],
        })
    client.request("POST", "/allocation/tasks", {
        "code": task["code"],
        "round_code": spec["round_code"],
        "tray_positions": task["tray_positions"],
        "required_clean": task["required_clean"],
        "confidence_threshold": task["confidence_threshold"],
        "note": task.get("note"),
    })

    _, plan_payload = client.request("POST", "/allocation/plan", {"task_code": task["code"]})

    table_specs = spec.get("tables", [])
    chosen = []
    for table in table_specs:
        plan = choose_plan(table.get("plan", "recommended"), plan_payload)
        if plan_payload["confidence_threshold"] is not None and \
                plan["confidence"] < plan_payload["confidence_threshold"] - 1e-12:
            raise RuntimeError(
                f"Table {table['table_code']} plan confidence "
                f"{plan['confidence']:.4f} below floor "
                f"{plan_payload['confidence_threshold']:.4f}"
            )
        chosen.append((table, plan))

    results: list[dict | None] = [None] * len(chosen)
    if args.no_concurrent or len(chosen) < 2:
        for i, (table, plan) in enumerate(chosen):
            submit_one(client, table, task["code"], plan, args.retries, None, results, i)
    else:
        barrier = threading.Barrier(len(chosen))
        with ThreadPoolExecutor(max_workers=len(chosen)) as pool:
            futures = [
                pool.submit(submit_one, client, table, task["code"], plan,
                            args.retries, barrier, results, i)
                for i, (table, plan) in enumerate(chosen)
            ]
            for fut in futures:
                fut.result()

    _, stock_after = client.request(
        "GET", f"/allocation/stock?dough={spec['dough']}&study={spec['study']}"
    )
    _, slips = client.request(
        "GET", f"/requisitions?task_code={task['code']}"
    )

    issued_by_band: dict[str, int] = {}
    for item in stock_after["stock"]:
        issued_by_band[item["band"]] = item["pieces_issued"]

    report = {
        "spec": spec,
        "planning": {
            "round_code": plan_payload["round_code"],
            "study": plan_payload["study"],
            "dough": plan_payload["dough"],
            "tray_positions": plan_payload["tray_positions"],
            "required_clean": plan_payload["required_clean"],
            "confidence_threshold": plan_payload["confidence_threshold"],
            "bands": plan_payload["bands"],
            "stock_before": plan_payload["stock"],
            "plan_count": plan_payload["plan_count"],
            "pruned_count": plan_payload["pruned_count"],
            "plans": plan_payload["plans"],
            "frontier": [
                {
                    "lines": p["lines"],
                    "confidence": p["confidence"],
                    "expected_sticky_groups": p["expected_sticky_groups"],
                }
                for p in plan_payload["frontier"]
            ],
            "recommended": plan_payload["recommended"],
            "missing_candidate_readings": plan_payload["missing_candidate_readings"],
        },
        "submissions": results,
        "stock_after": stock_after["stock"],
        "issued_by_band": issued_by_band,
        "slips": slips["requisitions"],
    }

    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str),
                    encoding="utf-8")
    print(json.dumps({
        "output": str(out),
        "plan_count": plan_payload["plan_count"],
        "pruned_count": plan_payload["pruned_count"],
        "frontier_size": len(plan_payload["frontier"]),
        "recommended": None if plan_payload["recommended"] is None else {
            "lines": plan_payload["recommended"]["lines"],
            "confidence": plan_payload["recommended"]["confidence"],
            "expected_sticky_groups": plan_payload["recommended"]["expected_sticky_groups"],
        },
        "submissions": [
            None if r is None else {k: r.get(k) for k in
                                    ("table", "ok", "first_status", "first_replayed",
                                     "slip_code", "error", "status")}
            for r in results
        ],
        "issued_by_band": issued_by_band,
    }, ensure_ascii=False, indent=2))
    failed = [r for r in results if r is not None and not r.get("ok")]
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
