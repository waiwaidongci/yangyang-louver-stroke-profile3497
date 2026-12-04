"""Collaborative dispatch orchestration.

Timeline enforced here:

1. Dual-channel capture -> calibrate backup on shared frames -> fill main gaps
   -> score the whole repaired batch with the unchanged 0.40 gate.  The repair is
   appended to the ordered ledger as ``frame_fill`` and opens generation 1.
2. Rigs may claim segments from that estimated score (``claim`` ledger entry).
   Concurrent fill/claim is serialized by a per-batch advisory lock and the
   identity ``seq`` decides which entry came first.
3. Restored main actuals append ``main_actual`` and produce the latest
   recomputation; dispatch boards only hand off the latest ready result.
4. A claimed segment that shifts or disappears still accepts exactly one
   completion/cancellation receipt; until that receipt lands the claim's stroke
   is paused for re-dispatch while every other stroke hands off on new results.
"""
import hashlib
import json
import logging
from uuid import uuid4

from src.database import pool
from src.domain import algorithm, channel_repair, handoff
from src.domain.contract import RULE, Parameters, Observation, handoff as contract_handoff
from src.errors import Problem
from src.models import audit, datasets as datasets_model, dispatch as store

logger = logging.getLogger(__name__)

OUTCOME_ALIASES = {
    "completed": "completed", "complete": "completed", "done": "completed",
    "finish": "completed", "finished": "completed", "完工": "completed", "已完工": "completed",
    "finish_work": "completed",
    "cancelled": "cancelled", "canceled": "cancelled", "cancel": "cancelled",
    "withdraw": "cancelled", "withdrawn": "cancelled", "abort": "cancelled",
    "撤单": "cancelled", "已撤单": "cancelled", "取消": "cancelled",
}


def normalize_outcome(value: str) -> str:
    outcome = OUTCOME_ALIASES.get(str(value).strip().lower())
    if outcome is None:
        raise Problem(422, "invalid_receipt_outcome", "回执 outcome 必须是 completed(完工) 或 cancelled(撤单)。")
    return outcome


def _checksum(rows: list[dict]) -> str:
    return hashlib.sha256(
        json.dumps(rows, sort_keys=True, separators=(",", ":"), allow_nan=False).encode(),
    ).hexdigest()


def _sanitize_rows(rows) -> list[dict]:
    return [
        {key: value for key, value in row.model_dump().items() if value is not None}
        if hasattr(row, "model_dump") else dict(row)
        for row in rows
    ]


def _score(rows: list[dict], parameters: Parameters) -> dict:
    result = algorithm.evaluate(rows, parameters)
    records = result["records"]
    if not records or any(set(record) != set(records[0]) for record in records):
        raise ValueError("Calculation returned inconsistent output rows.")
    return {
        "dataset_sha256": _checksum(rows),
        "observations": len(rows),
        "metrics": result["metrics"],
        "diagnostics": result["diagnostics"],
        "handoff": contract_handoff(result),
        "artifact": {"columns": list(records[0]), "records": records},
    }


def _anomaly_segments(report: dict) -> list[dict]:
    return [
        {
            "id": row["id"], "cycle_code": row["cycle_code"], "rig": row["rig"],
            "start_sample": row["start_sample"], "end_sample": row["end_sample"],
            "reference_cycle": row["reference_cycle"],
            "reference_start_sample": row["reference_start_sample"],
            "profile_distance": row["profile_distance"],
        }
        for row in report["artifact"]["records"] if row["review"]
    ]


def _derived_name(source_name: str, tag: str, generation: int) -> str:
    base = source_name[:78].rstrip()
    return f"{base}# {tag}-g{generation}-{uuid4().hex[:8]}".replace("# ", "#")


def _root_dataset_id(conn, dataset_id):
    """Map a derived repaired batch back to its original capture batch."""
    row = conn.execute(
        "SELECT dataset_id FROM frame_repairs WHERE repaired_dataset_id=%s "
        "ORDER BY generation DESC LIMIT 1",
        (dataset_id,),
    ).fetchone()
    return row["dataset_id"] if row else dataset_id


def _latest_scoring(conn, root_id):
    repair = store.latest_repair(conn, root_id)
    if repair is not None:
        run = store.get_run(conn, repair["run_id"])
        return repair, run
    run = store.latest_succeeded_run(conn, root_id)
    return None, run


def _repair_view(conn, repair, *, replayed=False):
    run = store.get_run(conn, repair["run_id"]) if repair is not None else None
    report = run["report"] if run is not None and run["report"] is not None else None
    summary = repair["result_summary"] or {}
    return {
        "id": str(repair["id"]),
        "repair_id": str(repair["id"]),
        "ledger_seq": int(repair["ledger_seq"]),
        "generation": int(repair["generation"]),
        "kind": repair["kind"],
        "dataset_id": str(repair["dataset_id"]),
        "repaired_dataset_id": str(repair["repaired_dataset_id"]),
        "run_id": str(repair["run_id"]),
        "source_repair_id": str(repair["source_repair_id"]) if repair["source_repair_id"] else None,
        "calibration": repair["calibration"],
        "filled_frames": repair["filled_frames"],
        "stats": summary.get("stats"),
        "metrics": report["metrics"] if report else summary.get("metrics"),
        "diagnostics": report["diagnostics"] if report else summary.get("diagnostics"),
        "handoff": report["handoff"] if report else summary.get("handoff"),
        "anomaly_segments": _anomaly_segments(report) if report else summary.get("anomaly_segments", []),
        "created_at": repair["created_at"],
        "idempotent_replay": replayed,
    }


def create_frame_repair(actor, data, header_key=None):
    idem_key = data.idempotency_key or header_key
    parameters = data.parameters
    if data.dataset_id is not None:
        with pool.connection() as conn:
            source = datasets_model.retrieve(conn, data.dataset_id)
            if source is None:
                raise Problem(404, "dataset_missing", "Observation batch was not found.")
            source_id, source_name = source["id"], source["name"]
            source_rows = [dict(row) for row in source["rows"]]
    else:
        # Inline dual-channel capture: persist it as a source batch first so the
        # ledger and derived generations keep the same relational anchors.
        from src.schemas.datasets import DatasetInput
        from src.services.datasets import prepare
        name = data.name or f"inline-dual-channel-{uuid4().hex[:8]}"
        prepared_rows, checksum = prepare(DatasetInput(name=name, rows=data.rows))
        with pool.connection() as conn:
            source_item, _ = datasets_model.insert(
                conn, name, checksum, prepared_rows, actor["id"])
            source_id, source_name = source_item["id"], name
        source_rows = prepared_rows

    extra = _sanitize_rows(data.backup_rows)
    for row in extra:
        row["channel"] = channel_repair.normalize_channel(row.get("channel") or "backup")
    all_rows = source_rows + extra

    try:
        repaired = channel_repair.repair_batch(all_rows)
        canonical = [
            {key: value for key, value in row.items() if key in (
                "id", "cycle_code", "rig", "sample_index", "angle_deg")}
            for row in repaired["rows"]
        ]
        for row in canonical:
            Observation.model_validate(row)
        report = _score(canonical, parameters)
    except ValueError as error:
        raise Problem(422, "frame_repair_invalid", str(error)[:300]) from None

    with pool.connection() as conn:
        store.lock_batch(conn, source_id)
        if idem_key:
            existing = store.get_repair_by_idem(conn, source_id, idem_key)
            if existing is not None:
                return _repair_view(conn, existing, replayed=True)
        generation = store.next_generation(conn, source_id)
        ledger = store.append_ledger(
            conn, dataset_id=source_id, actor_id=actor["id"], kind="frame_fill",
            payload={
                "generation": generation, "stats": repaired["stats"],
                "calibrations": repaired["calibrations"],
                "filled_frame_count": len(repaired["filled_frames"]),
            },
            idempotency_key=f"repair:{idem_key}" if idem_key else None,
        )
        name = _derived_name(source_name, "calibrated-fill", generation)
        derived, _ = datasets_model.insert(
            conn, name, report["dataset_sha256"], canonical, actor["id"])
        run = store.insert_completed_run(
            conn, dataset_id=derived["id"], actor_id=actor["id"],
            parameters=parameters.model_dump(), report=report)
        repair = store.insert_repair(
            conn, repair_id=uuid4(), dataset_id=source_id, generation=generation,
            kind="calibrated_fill", ledger_seq=ledger["seq"], source_repair_id=None,
            repaired_dataset_id=derived["id"], run_id=run["id"],
            calibration=repaired["calibrations"], filled_frames=repaired["filled_frames"],
            result_summary={
                "stats": repaired["stats"], "metrics": report["metrics"],
                "handoff": report["handoff"], "anomaly_segments": _anomaly_segments(report),
            },
            idempotency_key=idem_key, actor_id=actor["id"])
        conn.execute("UPDATE dispatch_ledger SET repair_id=%s, run_id=%s WHERE seq=%s",
                     (repair["id"], run["id"], ledger["seq"]))
        audit.record(conn, actor["id"], "frame_repair.applied", repair["id"], {
            "ledger_seq": ledger["seq"], "generation": generation,
            "filled_frames": len(repaired["filled_frames"]),
            "observed": report["handoff"]["observed"], "eligible": report["handoff"]["eligible"],
        })
        return _repair_view(conn, repair)


def supply_main_measurements(actor, *, repair_id=None, dataset_id=None, rows=None,
                             idempotency_key=None, header_key=None):
    idem_key = idempotency_key or header_key
    measurements = _sanitize_rows(rows)
    with pool.connection() as conn:
        if repair_id is not None:
            base = store.get_repair(conn, repair_id)
            if base is None:
                raise Problem(404, "repair_missing", "Frame repair generation was not found.")
            root_id = base["dataset_id"]
        elif dataset_id is not None:
            direct = datasets_model.retrieve(conn, dataset_id)
            if direct is None:
                raise Problem(404, "dataset_missing", "Observation batch was not found.")
            root_id = _root_dataset_id(conn, dataset_id)
            base = store.latest_repair(conn, root_id)
            if base is None:
                raise Problem(409, "repair_missing",
                               "该批次还没有补帧世代，请先执行双路校准补缺。")
        else:  # pragma: no cover - schema guarantees one
            raise Problem(422, "anchor_required", "repair_id 或 dataset_id 不能为空。")
        source = datasets_model.retrieve(conn, root_id)
        base_batch = datasets_model.retrieve(conn, base["repaired_dataset_id"])
        base_run = store.get_run(conn, base["run_id"])
        base_rows = [dict(row) for row in base_batch["rows"]]
        parameters = Parameters.model_validate(base_run["parameters"])

    try:
        merged = channel_repair.merge_main_measurements(base_rows, measurements)
        for row in merged:
            Observation.model_validate(row)
        report = _score(merged, parameters)
        measured_keys = {(r["cycle_code"], int(r["sample_index"])) for r in measurements}
        replaced = [
            f for f in (base["filled_frames"] or [])
            if (f["cycle_code"], int(f["sample_index"])) in measured_keys
        ]
        remaining = [
            f for f in (base["filled_frames"] or [])
            if (f["cycle_code"], int(f["sample_index"])) not in measured_keys
        ]
    except ValueError as error:
        raise Problem(422, "measurement_invalid", str(error)[:300]) from None

    with pool.connection() as conn:
        store.lock_batch(conn, root_id)
        if idem_key:
            existing = store.get_repair_by_idem(conn, root_id, idem_key)
            if existing is not None:
                return _repair_view(conn, existing, replayed=True)
        generation = store.next_generation(conn, root_id)
        ledger = store.append_ledger(
            conn, dataset_id=root_id, actor_id=actor["id"], kind="main_actual",
            payload={
                "generation": generation, "base_repair_id": str(base["id"]),
                "measured_frames": len(measurements),
                "frames": [{"cycle_code": r["cycle_code"], "sample_index": int(r["sample_index"])}
                           for r in measurements],
                "replaced_fills": len(replaced),
            },
            idempotency_key=f"measurement:{idem_key}" if idem_key else None,
        )
        name = _derived_name(source["name"], "main-actual", generation)
        derived, _ = datasets_model.insert(
            conn, name, report["dataset_sha256"], merged, actor["id"])
        run = store.insert_completed_run(
            conn, dataset_id=derived["id"], actor_id=actor["id"],
            parameters=parameters.model_dump(), report=report)
        repair = store.insert_repair(
            conn, repair_id=uuid4(), dataset_id=root_id, generation=generation,
            kind="main_actual", ledger_seq=ledger["seq"], source_repair_id=base["id"],
            repaired_dataset_id=derived["id"], run_id=run["id"],
            calibration=base["calibration"] or [], filled_frames=remaining,
            result_summary={
                "stats": {"merged_frames": len(merged), "measured_frames": len(measurements),
                          "replaced_fills": len(replaced), "remaining_fills": len(remaining)},
                "replaced_filled_frames": replaced,
                "metrics": report["metrics"], "handoff": report["handoff"],
                "anomaly_segments": _anomaly_segments(report),
            },
            idempotency_key=idem_key, actor_id=actor["id"])
        conn.execute("UPDATE dispatch_ledger SET repair_id=%s, run_id=%s WHERE seq=%s",
                     (repair["id"], run["id"], ledger["seq"]))
        audit.record(conn, actor["id"], "frame_repair.main_measured", repair["id"], {
            "ledger_seq": ledger["seq"], "generation": generation,
            "measured_frames": len(measurements), "replaced_fills": len(replaced),
            "observed": report["handoff"]["observed"], "eligible": report["handoff"]["eligible"],
        })
        return _repair_view(conn, repair)


def _resolve_segment(records, *, record_id=None, segment=None, rig_hint=None):
    if record_id is not None:
        match = next((r for r in records if r["id"] == record_id), None)
        if match is None:
            raise Problem(404, "segment_not_found", "估分结果中找不到该观测对应的窗口。")
        return match
    if segment is not None:
        match = next(
            (r for r in records
             if r["cycle_code"] == segment.cycle_code
             and r["start_sample"] == segment.start_sample
             and r["end_sample"] == segment.end_sample),
            None,
        )
        if match is not None:
            return match
        cycle_rows = [r for r in records if r["cycle_code"] == segment.cycle_code
                      and r["start_sample"] is not None]
        if not cycle_rows:
            raise Problem(404, "segment_not_found",
                          f"估分结果中没有行程 {segment.cycle_code} 的窗口。")
        # Coordinates may name a window start even if the width tail differs in
        # the estimate snapshot; build a segment from the requested coordinates.
        first = cycle_rows[0]
        return {
            "id": first["id"], "cycle_code": segment.cycle_code,
            "rig": rig_hint or first["rig"], "start_sample": segment.start_sample,
            "end_sample": segment.end_sample, "profile_distance": first.get("profile_distance"),
            "review": True,
        }
    raise Problem(422, "segment_target_required", "需要 record_id 或 segment 坐标。")


def create_order(actor, data, header_key=None):
    claim_key = data.claim_key or data.idempotency_key or header_key
    segment_coords = data.segment_coords()

    # Resolve explicitly pinned sources before taking the ordering lock so 404s
    # are cheap; dataset-default claims are resolved inside the lock to obey the
    # ledger order adjudication.
    explicit_run = None
    explicit_repair = None
    anchor_id = data.dataset_id
    if data.repair_id is not None:
        with pool.connection() as conn:
            explicit_repair = store.get_repair(conn, data.repair_id)
        if explicit_repair is None:
            raise Problem(404, "repair_missing", "Frame repair generation was not found.")
        anchor_id = explicit_repair["dataset_id"]
    if data.source_run_id is not None:
        with pool.connection() as conn:
            explicit_run = store.get_run(conn, data.source_run_id)
        if explicit_run is None:
            raise Problem(404, "run_missing", "Scoring run was not found.")
        if anchor_id is None:
            anchor_id = explicit_run["dataset_id"]
    if anchor_id is None:
        raise Problem(422, "anchor_required", "需要 dataset_id、repair_id 或 source_run_id。")

    with pool.connection() as conn:
        root_id = _root_dataset_id(conn, anchor_id)
        store.lock_batch(conn, root_id)

        if claim_key:
            existing = store.get_order_by_claim_key(conn, actor["id"], claim_key)
            if existing is not None:
                return _order_view(conn, existing, replayed=True)

        if explicit_run is not None:
            source_run = explicit_run
            source_repair = None
        elif explicit_repair is not None:
            source_repair = explicit_repair
            source_run = store.get_run(conn, explicit_repair["run_id"])
        else:
            source_repair, source_run = _latest_scoring(conn, root_id)
        if source_run is None or source_run["state"] != "succeeded" or source_run["report"] is None:
            raise Problem(409, "no_scoring_result",
                           "该批次还没有可用的估分结果，请先补帧打分或提交计算。")

        records = source_run["report"]["artifact"]["records"]
        target = _resolve_segment(
            records, record_id=data.record_id or data.window_id,
            segment=segment_coords, rig_hint=data.rig)

        latest_repair, latest_run = _latest_scoring(conn, root_id)
        current_run_id = latest_run["id"] if latest_run is not None else None
        adjudication = "against_latest" if str(source_run["id"]) == str(current_run_id) else "on_estimate"
        preceding_frame_seq = store.latest_frame_seq(conn, root_id)

        ledger = store.append_ledger(
            conn, dataset_id=root_id, actor_id=actor["id"], kind="claim",
            payload={
                "cycle_code": target["cycle_code"], "rig": target["rig"],
                "start_sample": int(target["start_sample"]),
                "end_sample": int(target["end_sample"]),
                "source_run_id": str(source_run["id"]),
                "repair_id": str(source_repair["id"]) if source_repair else None,
                "adjudication": adjudication,
            },
            idempotency_key=f"claim:{claim_key}" if claim_key else None,
        )
        order_no = f"LO-{int(ledger['seq']):06d}-{uuid4().hex[:6]}"
        order = store.insert_order(
            conn, order_id=uuid4(), order_no=order_no, dataset_id=root_id,
            repair_id=source_repair["id"] if source_repair else None,
            source_run_id=source_run["id"], claim_ledger_seq=ledger["seq"],
            preceding_frame_seq=preceding_frame_seq, adjudication=adjudication,
            actor_id=actor["id"], rig=str(target["rig"] or data.rig),
            cycle_code=target["cycle_code"], start_sample=int(target["start_sample"]),
            end_sample=int(target["end_sample"]),
            claimed_distance=target.get("profile_distance"), claim_key=claim_key,
            note=data.note)
        conn.execute("UPDATE dispatch_ledger SET order_id=%s WHERE seq=%s",
                     (order["id"], ledger["seq"]))
        audit.record(conn, actor["id"], "dispatch.order.claimed", order["id"], {
            "order_no": order_no, "ledger_seq": ledger["seq"],
            "adjudication": adjudication, "cycle_code": order["cycle_code"],
            "segment": [order["start_sample"], order["end_sample"]],
        })
        return _order_view(conn, order)


def _latest_records(conn, root_id):
    _, run = _latest_scoring(conn, root_id)
    if run is None or run["report"] is None:
        return None, None
    return run["report"]["artifact"]["records"], run


def _order_view(conn, order, *, replayed=False):
    records, latest_run = _latest_records(conn, order["dataset_id"])
    classification = channel_repair.classify_segment(order, records)
    receipts = store.list_receipts(conn, order["id"])
    return {
        "id": str(order["id"]),
        "order_id": str(order["id"]),
        "claim_id": str(order["id"]),
        "order_no": order["order_no"],
        "dataset_id": str(order["dataset_id"]),
        "repair_id": str(order["repair_id"]) if order["repair_id"] else None,
        "source_run_id": str(order["source_run_id"]),
        "claim_ledger_seq": int(order["claim_ledger_seq"]),
        "preceding_frame_seq": int(order["preceding_frame_seq"]),
        "adjudication": order["adjudication"],
        "rig": order["rig"],
        "cycle_code": order["cycle_code"],
        "start_sample": order["start_sample"],
        "end_sample": order["end_sample"],
        "claimed_distance": order["claimed_distance"],
        "status": order["status"],
        "note": order["note"],
        "created_at": order["created_at"],
        "settled_at": order["settled_at"],
        "settlement_receipt_id": str(order["settlement_receipt_id"]) if order["settlement_receipt_id"] else None,
        "segment_state": classification["state"],
        "segment_match": classification["match"],
        "candidate_segment": classification["candidate"],
        "latest_run_id": str(latest_run["id"]) if latest_run else None,
        "trip_paused": order["status"] == "claimed" and classification["state"] in ("shifted", "disappeared"),
        "receipts": [
            {"id": str(r["id"]), "outcome": r["outcome"], "receipt_key": r["receipt_key"],
             "note": r["note"], "ledger_seq": int(r["ledger_seq"]), "created_at": r["created_at"]}
            for r in receipts
        ],
        "idempotent_replay": replayed,
    }


def get_repair(actor, repair_id):
    with pool.connection() as conn:
        repair = store.get_repair(conn, repair_id)
        if repair is None:
            raise Problem(404, "repair_missing", "Frame repair generation was not found.")
        return _repair_view(conn, repair)


def list_orders(actor, dataset_id=None, status=None):
    with pool.connection() as conn:
        root_id = _root_dataset_id(conn, dataset_id) if dataset_id else None
        rows = store.list_orders(conn, root_id, status)
        return [_order_view(conn, row) for row in rows]


def get_order(actor, order_id):
    with pool.connection() as conn:
        order = store.get_order(conn, order_id)
        if order is None:
            raise Problem(404, "order_missing", "派单不存在。")
        return _order_view(conn, order)


def submit_receipt(actor, order_id, data, header_key=None):
    try:
        raw_outcome = data.outcome_value()
    except ValueError:
        raise Problem(422, "invalid_receipt",
                       "回执必须提供 outcome（或 verdict/type/status/result）。") from None
    outcome = normalize_outcome(raw_outcome)
    receipt_key = data.receipt_id or data.receipt_key or data.idempotency_key or header_key
    with pool.connection() as conn:
        order = conn.execute(
            "SELECT * FROM dispatch_orders WHERE id=%s FOR UPDATE", (order_id,),
        ).fetchone()
        if order is None:
            raise Problem(404, "order_missing", "派单不存在。")

        if receipt_key:
            prior = conn.execute(
                "SELECT * FROM frame_receipts WHERE order_id=%s AND receipt_key=%s",
                (order_id, receipt_key),
            ).fetchone()
            if prior is not None:
                return _order_view(conn, order, replayed=True)

        if order["status"] != "claimed":
            receipts = store.list_receipts(conn, order_id)
            same = next((r for r in receipts if r["outcome"] == outcome), None)
            if same is not None:
                # Retry of the same settlement even without the original key.
                return _order_view(conn, order, replayed=True)
            raise Problem(409, "order_settled",
                          f"原单已以 {order['status']} 结单，不能再提交 {outcome} 回执。")

        stable_key = receipt_key or f"auto-{order_id}-{outcome}-{uuid4().hex}"
        ledger = store.append_ledger(
            conn, dataset_id=order["dataset_id"], actor_id=actor["id"], kind="receipt",
            order_id=order_id, payload={"outcome": outcome, "receipt_key": stable_key},
            idempotency_key=f"receipt:{stable_key}")
        receipt_id = uuid4()
        receipt, created = store.insert_receipt(
            conn, receipt_id=receipt_id, order_id=order_id, outcome=outcome,
            receipt_key=stable_key, note=data.note, actor_id=actor["id"],
            ledger_seq=ledger["seq"], payload={"outcome": outcome})
        if not created:
            conn.execute("UPDATE dispatch_ledger SET receipt_id=%s WHERE seq=%s",
                         (receipt["id"], ledger["seq"]))
            return _order_view(conn, order, replayed=True)
        settled = store.settle_order(conn, order_id, outcome, receipt["id"])
        if settled is None:
            fresh = store.get_order(conn, order_id)
            return _order_view(conn, fresh, replayed=True)
        conn.execute("UPDATE dispatch_ledger SET receipt_id=%s WHERE seq=%s",
                     (receipt["id"], ledger["seq"]))
        audit.record(conn, actor["id"], f"dispatch.receipt.{outcome}", order_id, {
            "receipt_id": str(receipt["id"]), "receipt_key": stable_key,
            "ledger_seq": ledger["seq"], "order_no": order["order_no"],
        })
        return _order_view(conn, settled)


def board(actor, dataset_id, capacity):
    with pool.connection() as conn:
        root_id = _root_dataset_id(conn, dataset_id)
        source = datasets_model.retrieve(conn, root_id)
        if source is None:
            raise Problem(404, "dataset_missing", "Observation batch was not found.")
        repair, run = _latest_scoring(conn, root_id)
        orders = store.list_orders(conn, root_id)
        order_views = [_order_view(conn, o) for o in orders]
        records = None
        report_handoff = None
        if run is not None and run["report"] is not None:
            records = run["report"]["artifact"]["records"]
            report_handoff = run["report"]["handoff"]

        paused_cycles = sorted({
            view["cycle_code"] for view in order_views
            if view["status"] == "claimed" and view["segment_state"] in ("shifted", "disappeared")
        })
        plan = None
        if records is not None:
            handed_records = [r for r in records if r["cycle_code"] not in set(paused_cycles)]
            plan = handoff.plan(handed_records, capacity)
            claim_index = {
                (o["cycle_code"], o["start_sample"], o["end_sample"]): o for o in order_views
            }
            for item in plan["items"]:
                claimed = claim_index.get(
                    (item["cycle_code"], item["start_sample"], item["end_sample"]))
                if claimed is not None:
                    item["claimed_order_id"] = claimed["id"]
                    item["claimed_order_no"] = claimed["order_no"]
                    item["order_status"] = claimed["status"]
                    item["segment_state"] = claimed["segment_state"]
            plan["excluded_paused_cycles"] = paused_cycles
            plan["paused_window_count"] = sum(
                1 for r in records
                if r.get("review") and r["cycle_code"] in set(paused_cycles))

        return {
            "dataset_id": str(dataset_id),
            "root_dataset_id": str(root_id),
            "capacity": capacity,
            "latest_generation": int(repair["generation"]) if repair else None,
            "latest_repair_id": str(repair["id"]) if repair else None,
            "latest_run_id": str(run["id"]) if run else None,
            "latest_run_state": run["state"] if run else None,
            "recompute_ready": bool(run is not None and run["state"] == "succeeded" and run["report"]),
            "release_rule": RULE,
            "gate": report_handoff,
            "paused_cycles": paused_cycles,
            "orders": order_views,
            "handoff_plan": plan,
            "dispatch_blocked": plan is None,
            "message": None if plan is not None else "最新重算尚未完成，等待最新重算结果后再派。",
        }


def dispatch_now(actor, data):
    result = board(actor, data.dataset_id, data.capacity)
    if not result["recompute_ready"]:
        raise Problem(409, "recompute_pending", result["message"])
    return result


def ledger_view(actor, dataset_id):
    with pool.connection() as conn:
        root_id = _root_dataset_id(conn, dataset_id)
        if datasets_model.retrieve(conn, root_id) is None:
            raise Problem(404, "dataset_missing", "Observation batch was not found.")
        entries = store.ledger_entries(conn, root_id)
        return {
            "dataset_id": str(dataset_id),
            "root_dataset_id": str(root_id),
            "entries": [
                {
                    "seq": int(e["seq"]), "kind": e["kind"],
                    "order_id": str(e["order_id"]) if e["order_id"] else None,
                    "repair_id": str(e["repair_id"]) if e["repair_id"] else None,
                    "run_id": str(e["run_id"]) if e["run_id"] else None,
                    "receipt_id": str(e["receipt_id"]) if e["receipt_id"] else None,
                    "idempotency_key": e["idempotency_key"],
                    "payload": e["payload"], "created_at": e["created_at"],
                } for e in entries
            ],
        }
