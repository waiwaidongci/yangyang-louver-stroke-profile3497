"""Request contracts for dual-channel repair, rig claims and receipts."""
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.domain.contract import Observation, Parameters


class FrameRepairInput(BaseModel):
    model_config = ConfigDict(extra="ignore")
    # dataset_id references an ingested (possibly channel-tagged) batch.  When
    # omitted, inline dual-channel rows must be supplied and are ingested first.
    dataset_id: UUID | None = None
    name: str | None = Field(default=None, min_length=3, max_length=120)
    rows: list[Observation] | None = Field(default=None, max_length=5000)
    parameters: Parameters = Parameters()
    # Inline backup-channel captures when the source batch only holds main rows.
    backup_rows: list[Observation] = Field(default_factory=list, max_length=5000)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=96)
    note: str | None = Field(default=None, max_length=600)

    @model_validator(mode="after")
    def _require_source(self):
        if self.dataset_id is None and not self.rows:
            raise ValueError("dataset_id or inline rows are required for a frame repair")
        return self


class MainMeasurementInput(BaseModel):
    model_config = ConfigDict(extra="ignore")
    rows: list[Observation] = Field(min_length=1, max_length=5000)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=96)
    note: str | None = Field(default=None, max_length=600)


class DatasetMeasurementInput(MainMeasurementInput):
    dataset_id: UUID


class SegmentCoords(BaseModel):
    model_config = ConfigDict(extra="ignore")
    cycle_code: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9._-]+$")
    start_sample: int = Field(ge=0, le=500)
    end_sample: int = Field(ge=0, le=500)


class ClaimInput(BaseModel):
    model_config = ConfigDict(extra="ignore")
    # Any one anchor is enough; repair_id/source_run_id pin the estimate result.
    dataset_id: UUID | None = None
    repair_id: UUID | None = None
    source_run_id: UUID | None = None
    # Identify the estimated anomaly window either by its start-row id or coords.
    record_id: str | None = Field(default=None, min_length=1, max_length=48)
    window_id: str | None = Field(default=None, min_length=1, max_length=48)
    segment: SegmentCoords | None = None
    # Flat coordinate aliases accepted alongside the nested ``segment`` object.
    cycle_code: str | None = Field(default=None, min_length=1, max_length=32)
    start_sample: int | None = Field(default=None, ge=0, le=500)
    end_sample: int | None = Field(default=None, ge=0, le=500)
    rig: str | None = Field(default=None, min_length=1, max_length=32)
    claim_key: str | None = Field(default=None, min_length=1, max_length=96)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=96)
    note: str | None = Field(default=None, max_length=600)

    def segment_coords(self) -> SegmentCoords | None:
        if self.segment is not None:
            return self.segment
        if self.cycle_code is not None and self.start_sample is not None and self.end_sample is not None:
            return SegmentCoords(cycle_code=self.cycle_code,
                                 start_sample=self.start_sample, end_sample=self.end_sample)
        return None

    @model_validator(mode="after")
    def _require_anchor_and_target(self):
        if not (self.dataset_id or self.repair_id or self.source_run_id):
            raise ValueError("one of dataset_id, repair_id or source_run_id is required")
        if not (self.record_id or self.window_id or self.segment or
                (self.cycle_code and self.start_sample is not None and self.end_sample is not None)):
            raise ValueError("record_id/window_id or segment coordinates are required to claim a segment")
        coords = self.segment_coords()
        if coords is not None and coords.end_sample < coords.start_sample:
            raise ValueError("segment end_sample must not precede start_sample")
        return self


class ReceiptInput(BaseModel):
    model_config = ConfigDict(extra="allow")
    # 完工 / 撤单，接受 outcome/verdict/type/status/result 与常见中英文别名。
    outcome: str | None = Field(default=None, min_length=1, max_length=24)
    verdict: str | None = Field(default=None, max_length=24)
    type: str | None = Field(default=None, max_length=24)
    status: str | None = Field(default=None, max_length=24)
    result: str | None = Field(default=None, max_length=24)
    receipt_id: str | None = Field(default=None, min_length=1, max_length=96)
    receipt_key: str | None = Field(default=None, min_length=1, max_length=96)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=96)
    note: str | None = Field(default=None, max_length=600)

    def outcome_value(self) -> str:
        for candidate in (self.outcome, self.verdict, self.type, self.status, self.result):
            if candidate:
                return candidate
        raise ValueError("one of outcome/verdict/type/status/result is required")


class DispatchRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    dataset_id: UUID
    capacity: int = Field(default=5, ge=0, le=500)
