"""The gate's limits, read from ``config/eval_thresholds.yaml``.

A limit that is not exactly what it looks like could let a bad run pass, so the file is read
strictly: YAML itself turns ``yes`` into 1 and ``030`` into 24, and lets a second entry replace
the first.
"""

import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError


class ThresholdsError(Exception):
    """The thresholds file is not usable. The message says why."""


class _Strict(BaseModel):
    # A misspelt or missing limit must never read as "no limit", nor ``yes`` as 1.
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False, strict=True)


class MaxDrop(_Strict):
    """How much worse than the last accepted run each measure may be."""

    avg_faithfulness: float = Field(ge=0, le=4)
    min_faithfulness: float = Field(ge=0, le=4)
    avg_coverage: float = Field(ge=0, le=1)
    format_pass_rate: float = Field(ge=0, le=1)
    numbers_pass_rate: float = Field(ge=0, le=1)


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


_MERGE = "tag:yaml.org,2002:merge"


class _StrictLoader(yaml.SafeLoader):
    """Safe YAML without repeated keys, merges and numbers that read as something else."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        seen = set()
        for key, _ in node.value:
            problem = None
            if not isinstance(key, yaml.ScalarNode):
                problem = "a limit's name must be a word"
            elif key.value == "<<" or key.tag == _MERGE:  # it could bring in a limit a second time
                problem = f"{key.value!r} is a YAML merge, which is not allowed here"
            elif key.value in seen:
                problem = f"{key.value!r} is there more than once"
            if problem is not None:
                raise yaml.constructor.ConstructorError(None, None, problem, key.start_mark)
            seen.add(key.value)
        return super().construct_mapping(node, deep=deep)

    def plain_number(self, node: yaml.ScalarNode) -> int | float:
        if not _PLAIN_NUMBER.fullmatch(node.value):
            raise yaml.constructor.ConstructorError(
                None,
                None,
                f"{node.value[:40]!r} is not a plain number like 30 or 0.85",
                node.start_mark,
            )
        return float(node.value) if "." in node.value else int(node.value)


_PLAIN_NUMBER = re.compile(r"-?(0|[1-9][0-9]{0,8})(\.[0-9]{1,15})?")
for _kind in ("int", "float"):
    _StrictLoader.add_constructor(f"tag:yaml.org,2002:{_kind}", _StrictLoader.plain_number)


def load_thresholds(path: Path) -> Thresholds:
    try:
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=_StrictLoader)
        return Thresholds.model_validate(data)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in e['loc']) or 'the file'}: {e['msg']}"
            for e in exc.errors()
        )
        raise ThresholdsError(f"{path}: {problems}") from exc
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ThresholdsError(f"{path} cannot be read: {exc}") from exc
    except Exception as exc:  # PyYAML lets several of its own errors out on odd input
        raise ThresholdsError(f"{path} is not usable YAML ({type(exc).__name__}).") from exc
