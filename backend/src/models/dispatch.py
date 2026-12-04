"""Persistence for the collaborative frame-repair / claim / receipt workflow.

Every ordering-sensitive action appends one row to ``dispatch_ledger`` inside the
per-batch advisory lock held by the service transaction.  The identity ``seq``
is the authoritative 入账顺序 used to adjudicate concurrent fill vs claim.
"""
from uuid import uuid4

from psycopg.types.json import Jsonb


def lock_batch(conn, dataset_id) -> None:
    # Stable 64-bit key per batch; xact lock released at commit/rollback.
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (str(dataset_id),))


def append_ledger(conn, *, dataset_id, actor_id, kind, payload=None,
                  order_id=None, repair_id=None, run_id=None, receipt_id=None,
                  idempotency_key=None):
    return conn.execute(
        """INSERT INTO dispatch_ledger
           (dataset_id, actor_id, kind, order_id, repair_id, run_id, receipt_id,
            idempotency_key, payload)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
        (dataset_id, actor_id, kind, order_id, repair_id, run_id, receipt_id,
         idempotency_key, Jsonb(payload or {})),
    ).fetchone()


def ledger_entries(conn, dataset_id, limit=500):
    return conn.execute(
        """SELECT * FROM dispatch_ledger WHERE dataset_id=%s
           ORDER BY seq ASC LIMIT %s""",
        (dataset_id, limit),
    ).fetchall()


def latest_frame_seq(conn, dataset_id) -> int:
    row = conn.execute(
        """SELECT COALESCE(MAX(seq), 0) AS seq FROM dispatch_ledger
           WHERE dataset_id=%s AND kind IN ('frame_fill','main_actual')""",
        (dataset_id,),
    ).fetchone()
    return int(row["seq"])


def next_generation(conn, dataset_id) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(generation), 0) + 1 AS generation FROM frame_repairs WHERE dataset_id=%s",
        (dataset_id,),
    ).fetchone()
    return int(row["generation"])


def insert_completed_run(conn, *, dataset_id, actor_id, parameters, report):
    run_id = uuid4()
    row = conn.execute(
        """INSERT INTO runs
           (id, dataset_id, created_by, state, parameters, attempts, report, finished_at)
           VALUES (%s,%s,%s,'succeeded',%s,1,%s,now())
           RETURNING id, dataset_id, parameters, state, attempts, created_at, finished_at,
                     failure, report""",
        (run_id, dataset_id, actor_id, Jsonb(parameters), Jsonb(report)),
    ).fetchone()
    return row


def get_run(conn, run_id):
    return conn.execute("SELECT * FROM runs WHERE id=%s", (run_id,)).fetchone()


def latest_succeeded_run(conn, dataset_id):
    return conn.execute(
        """SELECT * FROM runs WHERE dataset_id=%s AND state='succeeded'
           ORDER BY finished_at DESC, created_at DESC, id DESC LIMIT 1""",
        (dataset_id,),
    ).fetchone()


def insert_repair(conn, *, repair_id, dataset_id, generation, kind, ledger_seq,
                  source_repair_id, repaired_dataset_id, run_id, calibration,
                  filled_frames, result_summary, idempotency_key, actor_id):
    return conn.execute(
        """INSERT INTO frame_repairs
           (id, dataset_id, generation, kind, ledger_seq, source_repair_id,
            repaired_dataset_id, run_id, calibration, filled_frames, result_summary,
            idempotency_key, actor_id)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
        (repair_id, dataset_id, generation, kind, ledger_seq, source_repair_id,
         repaired_dataset_id, run_id, Jsonb(calibration), Jsonb(filled_frames),
         Jsonb(result_summary), idempotency_key, actor_id),
    ).fetchone()


def get_repair(conn, repair_id):
    return conn.execute("SELECT * FROM frame_repairs WHERE id=%s", (repair_id,)).fetchone()


def get_repair_by_idem(conn, dataset_id, idempotency_key):
    if not idempotency_key:
        return None
    return conn.execute(
        "SELECT * FROM frame_repairs WHERE dataset_id=%s AND idempotency_key=%s",
        (dataset_id, idempotency_key),
    ).fetchone()


def latest_repair(conn, dataset_id):
    return conn.execute(
        "SELECT * FROM frame_repairs WHERE dataset_id=%s ORDER BY generation DESC LIMIT 1",
        (dataset_id,),
    ).fetchone()


def list_repairs(conn, dataset_id):
    return conn.execute(
        "SELECT * FROM frame_repairs WHERE dataset_id=%s ORDER BY generation DESC",
        (dataset_id,),
    ).fetchall()


def insert_order(conn, *, order_id, order_no, dataset_id, repair_id, source_run_id,
                 claim_ledger_seq, preceding_frame_seq, adjudication, actor_id,
                 rig, cycle_code, start_sample, end_sample, claimed_distance,
                 claim_key, note):
    return conn.execute(
        """INSERT INTO dispatch_orders
           (id, order_no, dataset_id, repair_id, source_run_id, claim_ledger_seq,
            preceding_frame_seq, adjudication, actor_id, rig, cycle_code, start_sample,
            end_sample, claimed_distance, claim_key, note)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
        (order_id, order_no, dataset_id, repair_id, source_run_id, claim_ledger_seq,
         preceding_frame_seq, adjudication, actor_id, rig, cycle_code, start_sample,
         end_sample, claimed_distance, claim_key, note),
    ).fetchone()


def get_order(conn, order_id):
    return conn.execute("SELECT * FROM dispatch_orders WHERE id=%s", (order_id,)).fetchone()


def get_order_by_claim_key(conn, actor_id, claim_key):
    if not claim_key:
        return None
    return conn.execute(
        "SELECT * FROM dispatch_orders WHERE actor_id=%s AND claim_key=%s",
        (actor_id, claim_key),
    ).fetchone()


def list_orders(conn, dataset_id=None, status=None):
    where, args = [], []
    if dataset_id is not None:
        where.append("dataset_id=%s")
        args.append(dataset_id)
    if status is not None:
        where.append("status=%s")
        args.append(status)
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    return conn.execute(
        f"SELECT * FROM dispatch_orders{clause} ORDER BY created_at DESC, id DESC",
        tuple(args),
    ).fetchall()


def insert_receipt(conn, *, receipt_id, order_id, outcome, receipt_key, note,
                    actor_id, ledger_seq, payload):
    row = conn.execute(
        """INSERT INTO frame_receipts
           (id, order_id, outcome, receipt_key, note, actor_id, ledger_seq, payload)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (order_id, receipt_key) DO NOTHING RETURNING *""",
        (receipt_id, order_id, outcome, receipt_key, note, actor_id, ledger_seq,
         Jsonb(payload or {})),
    ).fetchone()
    if row is not None:
        return row, True
    return conn.execute(
        "SELECT * FROM frame_receipts WHERE order_id=%s AND receipt_key=%s",
        (order_id, receipt_key),
    ).fetchone(), False


def list_receipts(conn, order_id):
    return conn.execute(
        "SELECT * FROM frame_receipts WHERE order_id=%s ORDER BY created_at, id",
        (order_id,),
    ).fetchall()


def settle_order(conn, order_id, outcome, receipt_id):
    return conn.execute(
        """UPDATE dispatch_orders
           SET status=%s, settlement_receipt_id=%s, settled_at=now(), updated_at=now()
           WHERE id=%s AND status='claimed' RETURNING *""",
        (outcome, receipt_id, order_id),
    ).fetchone()
