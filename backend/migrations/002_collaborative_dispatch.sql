-- 百叶扇双路补帧、估分领单与回执结单的协作派发子系统。
-- 所有改变批次观测或领单状态的动作都先写入 append-only 台账，
-- 以全局单调 seq 作为“入账顺序”的唯一裁定依据。

CREATE TABLE dispatch_ledger (
    seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    dataset_id uuid NOT NULL REFERENCES datasets(id),
    actor_id uuid REFERENCES users(id),
    kind text NOT NULL CHECK (kind IN ('frame_fill','main_actual','claim','receipt')),
    order_id uuid,
    repair_id uuid,
    run_id uuid REFERENCES runs(id),
    receipt_id uuid,
    idempotency_key text,
    payload jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(payload) = 'object'),
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX dispatch_ledger_dataset_seq ON dispatch_ledger (dataset_id, seq);
CREATE INDEX dispatch_ledger_order ON dispatch_ledger (order_id) WHERE order_id IS NOT NULL;
CREATE UNIQUE INDEX dispatch_ledger_idem ON dispatch_ledger (dataset_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

-- 一次补帧/实测补回形成一个重算世代；repaired_dataset_id 是校准补缺后的规范单路批次，
-- run_id 是对该全批重新打分的结果（门槛仍取 contract.RULE 的 0.40）。
CREATE TABLE frame_repairs (
    id uuid PRIMARY KEY,
    dataset_id uuid NOT NULL REFERENCES datasets(id),
    generation integer NOT NULL CHECK (generation >= 1),
    kind text NOT NULL CHECK (kind IN ('calibrated_fill','main_actual')),
    ledger_seq bigint NOT NULL UNIQUE,
    source_repair_id uuid REFERENCES frame_repairs(id),
    repaired_dataset_id uuid NOT NULL REFERENCES datasets(id),
    run_id uuid NOT NULL REFERENCES runs(id),
    calibration jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(calibration) = 'array'),
    filled_frames jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(filled_frames) = 'array'),
    result_summary jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(result_summary) = 'object'),
    idempotency_key text,
    actor_id uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (dataset_id, generation),
    UNIQUE (dataset_id, idempotency_key)
);

CREATE INDEX frame_repairs_dataset_gen ON frame_repairs (dataset_id, generation DESC);

-- 台架按估分异常段领取的原单。领单时绑定当时可见的最新重算结果；
-- 后续重算导致段移位/消失时，原单不被系统强结，只等待完工/撤单回执。
CREATE TABLE dispatch_orders (
    id uuid PRIMARY KEY,
    order_no text NOT NULL UNIQUE,
    dataset_id uuid NOT NULL REFERENCES datasets(id),
    repair_id uuid REFERENCES frame_repairs(id),
    source_run_id uuid NOT NULL REFERENCES runs(id),
    claim_ledger_seq bigint NOT NULL UNIQUE,
    preceding_frame_seq bigint NOT NULL DEFAULT 0,
    adjudication text NOT NULL CHECK (adjudication IN ('against_latest','on_estimate')),
    actor_id uuid REFERENCES users(id),
    rig text NOT NULL,
    cycle_code text NOT NULL,
    start_sample integer NOT NULL,
    end_sample integer NOT NULL,
    claimed_distance double precision,
    claim_key text,
    note text,
    status text NOT NULL DEFAULT 'claimed' CHECK (status IN ('claimed','completed','cancelled')),
    settlement_receipt_id uuid,
    settled_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK ((status = 'claimed') = (settled_at IS NULL AND settlement_receipt_id IS NULL)),
    CHECK ((status IN ('completed','cancelled')) = (settled_at IS NOT NULL AND settlement_receipt_id IS NOT NULL))
);

CREATE UNIQUE INDEX dispatch_orders_claim_key ON dispatch_orders (actor_id, claim_key)
    WHERE claim_key IS NOT NULL;
CREATE INDEX dispatch_orders_dataset_cycle ON dispatch_orders (dataset_id, cycle_code, status);
CREATE INDEX dispatch_orders_status ON dispatch_orders (status, created_at);

-- 完工/撤单回执。(order_id, receipt_key) 唯一保证重试不重复结单。
CREATE TABLE frame_receipts (
    id uuid PRIMARY KEY,
    order_id uuid NOT NULL REFERENCES dispatch_orders(id),
    outcome text NOT NULL CHECK (outcome IN ('completed','cancelled')),
    receipt_key text NOT NULL,
    note text,
    actor_id uuid REFERENCES users(id),
    ledger_seq bigint NOT NULL UNIQUE,
    payload jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(payload) = 'object'),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (order_id, receipt_key)
);

CREATE INDEX frame_receipts_order ON frame_receipts (order_id, created_at);
