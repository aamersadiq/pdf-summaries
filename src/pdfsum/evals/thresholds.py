"""The gate's limits, read from ``config/eval_thresholds.yaml``."""

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError


class ThresholdsError(Exception):
    """The thresholds file is not usable. The message says why."""


class _Strict(BaseModel):
    # A misspelt or missing limit must never read as "no limit".
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class MaxDrop(_Strict):
    """How much worse than the last accepted run each measure may be."""

    avg_faithfulness: float = Field(ge=0)
    min_faithfulness: float = Field(ge=0)
    avg_coverage: float = Field(ge=0)
    format_pass_rate: float = Field(ge=0)
    numbers_pass_rate: float = Field(ge=0)


class Thresholds(_Strict):
    min_reviewed_cases: int = Field(ge=1)
    avg_faithfulness: float = Field(ge=1, le=5)
    min_faithfulness: int = Field(ge=1, le=5)
    avg_coverage: float = Field(ge=0, le=1)
    format_pass_rate: float = Field(ge=0, le=1)
    numbers_pass_rate: float = Field(ge=0, le=1)
    max_must_not_include_hits: int = Field(ge=0)
    max_drop: MaxDrop
    max_cost_usd: float = Field(gt=0)
    """Not a gate limit: what one run may spend unless ``--max-cost-usd`` says otherwise."""


def load_thresholds(path: Path) -> Thresholds:
    try:
        return Thresholds.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ThresholdsError(f"{path} cannot be read: {exc}") from exc
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in e['loc']) or 'the file'}: {e['msg']}"
            for e in exc.errors()
        )
        raise ThresholdsError(f"{path}: {problems}") from exc
