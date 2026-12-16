import json
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.fitness import (
    CookingCondition,
    DietaryRestrictionTag,
    EquipmentTag,
    EvidenceItem,
    ImpactLevel,
    InjuryTag,
    MuscleGroup,
)

# 指向仓库根目录下的 data/，与进程工作目录无关
_DATA_DIR = Path(__file__).resolve().parents[2] / "data"


class ExerciseRecord(BaseModel):
    """data/exercises.json 单条只读记录。"""

    model_config = ConfigDict(frozen=True)

    exercise_id: str
    name: str
    required_equipment: tuple[EquipmentTag, ...]
    impact_level: ImpactLevel
    contraindicated_injuries: tuple[InjuryTag, ...] = ()
    primary_muscles: tuple[MuscleGroup, ...]
    secondary_muscles: tuple[MuscleGroup, ...] = ()
    is_compound: bool = False
    demo_images: tuple[str, ...] = ()
    cues: tuple[str, ...] = ()
    common_mistakes: tuple[str, ...] = ()


class FoodRecord(BaseModel):
    """data/foods.json 单条只读记录。"""

    model_config = ConfigDict(frozen=True)

    food_id: str
    name: str
    category: str
    kcal_per_100g: float = Field(ge=0)
    protein_per_100g: float = Field(ge=0)
    carbs_per_100g: float = Field(ge=0)
    fat_per_100g: float = Field(ge=0)
    excluded_for: tuple[DietaryRestrictionTag, ...] = ()
    suitable_cooking: tuple[CookingCondition, ...] = ()


def _load_json_records[T: BaseModel](
    filename: str, model_cls: type[T], id_attr: str
) -> tuple[T, ...]:
    """加载静态 JSON 并执行 Pydantic 强校验与主键唯一性检查。"""
    path = _DATA_DIR / filename
    raw_items = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw_items, list):
        raise ValueError(f"{filename} 顶层必须为 JSON 数组")

    records: list[T] = []
    seen_ids: set[str] = set()
    for item in raw_items:
        record = model_cls.model_validate(item)
        record_id = getattr(record, id_attr)
        if record_id in seen_ids:
            raise ValueError(f"{filename} 存在重复主键: {record_id}")
        seen_ids.add(record_id)
        records.append(record)
    return tuple(records)


@lru_cache(maxsize=1)
def load_exercises() -> tuple[ExerciseRecord, ...]:
    return _load_json_records("exercises.json", ExerciseRecord, "exercise_id")


@lru_cache(maxsize=1)
def get_exercise_map() -> MappingProxyType[str, ExerciseRecord]:
    return MappingProxyType({r.exercise_id: r for r in load_exercises()})


@lru_cache(maxsize=1)
def load_foods() -> tuple[FoodRecord, ...]:
    return _load_json_records("foods.json", FoodRecord, "food_id")


@lru_cache(maxsize=1)
def get_food_map() -> MappingProxyType[str, FoodRecord]:
    return MappingProxyType({r.food_id: r for r in load_foods()})


@lru_cache(maxsize=1)
def load_evidence() -> tuple[EvidenceItem, ...]:
    return _load_json_records("evidence.json", EvidenceItem, "evidence_id")


@lru_cache(maxsize=1)
def get_evidence_map() -> MappingProxyType[str, EvidenceItem]:
    return MappingProxyType({r.evidence_id: r for r in load_evidence()})
