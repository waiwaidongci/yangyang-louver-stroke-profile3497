"""Input contract for 百叶扇行程曲线局部回放."""
from pydantic import BaseModel, ConfigDict, Field


SLUG = 'yangyang-louver-stroke-profile'
TITLE = '百叶扇行程曲线局部回放'
METHOD = '跨行程矩阵剖面异常检测'
TEAM = '白檐采光展厅四人道具维护组，维护展陈模型上手摇百叶扇'
WORKFLOW = '每次开合均录固定节拍的叶片角度。只比总时长容易漏掉中间停顿和角度回摆，整段并排回放难定位起始帧，多条重叠记录又耗尽台位。'
DOWNSTREAM = '向台架组交接可疑窗口、正常参考窗口和需要回放的采样位置，按容量挑选跨行程的互不重叠片段。'
RESOURCE = 'louver-motion-samples'
SAMPLE_FILE = 'baiyan-louver-crank-P15.csv'
MIN_ROWS = 35


class Observation(BaseModel):
    # 双路拍摄时用 channel/route 区分主路(main)与备路(backup)；缺省即主路，
    # 因此既有单路批次的载荷与校验行为保持不变。其余通道别名作为扩展字段保留。
    model_config = ConfigDict(extra="allow", str_strip_whitespace=True, allow_inf_nan=False, strict=True)
    id: str = Field(min_length=1, max_length=48, pattern=r"^[A-Za-z0-9._-]+$")
    cycle_code: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9._-]+$")
    rig: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9._-]+$")
    sample_index: int = Field(ge=0, le=500)
    angle_deg: float = Field(ge=0, le=90)
    channel: str | None = Field(default=None, max_length=32)
    route: str | None = Field(default=None, max_length=32)


class Parameters(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    window_samples: int = Field(6, ge=5, le=8)


def normalize(rows):
    identifiers = {row["id"] for row in rows}
    if len(identifiers) != len(rows):
        raise ValueError("Observation IDs must be unique within a batch.")
    return rows


RULE = {"metric": 'holdout_p90_profile_distance', "operator": '<=', "threshold": 0.40,
        "success_action": 'release_louver_stroke_replays', "fallback_action": 'repeat_louver_motion_capture'}


def handoff(result):
    value = result["metrics"][RULE["metric"]]
    eligible = value <= RULE["threshold"]
    return {
        **RULE, "observed": value, "eligible": eligible,
        "action": RULE["success_action"] if eligible else RULE["fallback_action"],
        "review_ids": [row["id"] for row in result["records"] if row["review"]],
    }
