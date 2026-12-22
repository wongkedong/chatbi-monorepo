"""Phase 7A 资产本体模型：业务实体、1:N 绑定、实体关系、标准字典、主数据与映射反查。"""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# ---------------------------------------------------------------------------
# 枚举常量
# ---------------------------------------------------------------------------

ENTITY_TYPE_MASTER = "MASTER"
ENTITY_TYPE_EVENT = "EVENT"
ALLOWED_ENTITY_TYPES = {ENTITY_TYPE_MASTER, ENTITY_TYPE_EVENT}

BINDING_ROLE_ANCHOR = "ANCHOR"
BINDING_ROLE_SNAPSHOT = "SNAPSHOT"
BINDING_ROLE_WIDE_COPY = "WIDE_COPY"
ALLOWED_BINDING_ROLES = {
    BINDING_ROLE_ANCHOR,
    BINDING_ROLE_SNAPSHOT,
    BINDING_ROLE_WIDE_COPY,
}

ALLOWED_CARDINALITIES = {"1:1", "1:N", "N:1", "N:M"}
ALLOWED_JOIN_TYPES = {"LEFT", "INNER"}


def _normalize_upper(value: Any, default: str = "") -> str:
    return str(value if value is not None else default).strip().upper()


def _parse_json_list(raw: Any) -> list[Any]:
    if raw is None or raw == "":
        return []
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return [item.strip() for item in raw.split(",") if item.strip()]
        return parsed if isinstance(parsed, list) else []
    return []


def _parse_json_object(raw: Any) -> dict[str, Any]:
    if raw is None or raw == "":
        return {}
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


# ---------------------------------------------------------------------------
# 业务实体
# ---------------------------------------------------------------------------


class EntityCreate(BaseModel):
    entity_id: str = Field(min_length=1)
    entity_name: str = Field(min_length=1)
    entity_type: str = ENTITY_TYPE_MASTER
    business_key_name: str = Field(min_length=1)
    business_key_type: str = "STRING"
    display_field_name: str | None = None
    domain_id: str | None = None
    description: str = ""
    is_active: bool = True

    @field_validator("entity_type")
    @classmethod
    def _validate_entity_type(cls, value: str) -> str:
        return _normalize_upper(value, ENTITY_TYPE_MASTER)

    @model_validator(mode="after")
    def _normalize_fields(self) -> "EntityCreate":
        self.entity_id = str(self.entity_id).strip()
        self.entity_name = str(self.entity_name).strip()
        self.business_key_name = str(self.business_key_name).strip()
        self.business_key_type = _normalize_upper(self.business_key_type, "STRING")
        self.domain_id = (
            str(self.domain_id).strip() if self.domain_id not in (None, "") else None
        )
        self.display_field_name = (
            str(self.display_field_name).strip()
            if self.display_field_name not in (None, "")
            else None
        )
        return self


class EntityUpdate(BaseModel):
    entity_name: str | None = None
    entity_type: str | None = None
    business_key_name: str | None = None
    business_key_type: str | None = None
    display_field_name: str | None = None
    domain_id: str | None = None
    description: str | None = None
    is_active: bool | None = None

    @field_validator("entity_type")
    @classmethod
    def _validate_entity_type(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _normalize_upper(value)

    @model_validator(mode="after")
    def _normalize_fields(self) -> "EntityUpdate":
        if self.business_key_type is not None:
            self.business_key_type = _normalize_upper(self.business_key_type, "STRING")
        return self


class EntityOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    entity_id: str
    entity_name: str
    entity_type: str = ENTITY_TYPE_MASTER
    business_key_name: str
    business_key_type: str = "STRING"
    display_field_name: str | None = None
    domain_id: str | None = None
    description: str = ""
    is_active: bool = True
    created_at: str | None = None
    updated_at: str | None = None
    bindings: list[Any] = Field(default_factory=list)
    datasource_buckets: list[Any] = Field(default_factory=list)


class EntityBindingCreate(BaseModel):
    object_id: str = Field(min_length=1)
    binding_role: str = BINDING_ROLE_SNAPSHOT
    business_key_col: str | None = None
    grain_cols: list[str] = Field(default_factory=list)
    grain_cols_json: list[Any] | str | None = None

    @field_validator("binding_role")
    @classmethod
    def _validate_role(cls, value: str) -> str:
        return _normalize_upper(value, BINDING_ROLE_SNAPSHOT)

    @model_validator(mode="after")
    def _normalize_binding(self) -> "EntityBindingCreate":
        self.object_id = str(self.object_id).strip()
        if not self.grain_cols and self.grain_cols_json is not None:
            parsed = _parse_json_list(self.grain_cols_json)
            self.grain_cols = [str(item) for item in parsed]
        if self.business_key_col is not None:
            self.business_key_col = str(self.business_key_col).strip() or None
        return self


class EntityBindingUpdate(BaseModel):
    binding_role: str | None = None
    business_key_col: str | None = None
    grain_cols: list[str] | None = None
    grain_cols_json: list[Any] | str | None = None

    @field_validator("binding_role")
    @classmethod
    def _validate_role(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _normalize_upper(value)

    @model_validator(mode="after")
    def _normalize_binding_update(self) -> "EntityBindingUpdate":
        if self.grain_cols is None and self.grain_cols_json is not None:
            self.grain_cols = [str(item) for item in _parse_json_list(self.grain_cols_json)]
        return self


class EntityBindingOut(BaseModel):
    binding_id: int
    entity_id: str
    object_id: str
    object_name: str | None = None
    datasource_id: str
    binding_role: str
    business_key_col: str
    grain_cols: list[str] = Field(default_factory=list)
    health_status: str | None = None
    created_at: str | None = None


class EntityBindingBucketOut(BaseModel):
    datasource_id: str
    dialect: str | None = None
    ds_name: str | None = None
    anchor: list[EntityBindingOut] = Field(default_factory=list)
    snapshots: list[EntityBindingOut] = Field(default_factory=list)
    wide_copies: list[EntityBindingOut] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# 业务实体关系
# ---------------------------------------------------------------------------


class EntityRelationCreate(BaseModel):
    relation_id: str | None = None
    source_entity_id: str = Field(min_length=1)
    target_entity_id: str = Field(min_length=1)
    cardinality: str = "1:N"
    join_type: str = "LEFT"
    relation_label: str = Field(min_length=1)
    trigger_keywords: list[str] = Field(default_factory=list)
    join_keys: list[dict[str, str]] = Field(default_factory=list)
    join_keys_json: list[Any] | str | None = None
    physical_override_json: dict[str, Any] = Field(default_factory=dict)
    time_align_mode: str = "NONE"
    is_active: bool = True

    @model_validator(mode="after")
    def _normalize_relation(self) -> "EntityRelationCreate":
        self.source_entity_id = str(self.source_entity_id).strip()
        self.target_entity_id = str(self.target_entity_id).strip()
        self.cardinality = _normalize_upper(self.cardinality, "1:N")
        self.join_type = _normalize_upper(self.join_type, "LEFT")
        self.time_align_mode = _normalize_upper(self.time_align_mode, "NONE")
        self.relation_label = str(self.relation_label).strip()
        self.trigger_keywords = [
            str(item).strip() for item in (self.trigger_keywords or []) if str(item).strip()
        ]
        if not self.join_keys and self.join_keys_json is not None:
            parsed = _parse_json_list(self.join_keys_json)
            self.join_keys = [dict(item) for item in parsed if isinstance(item, dict)]
        self.join_keys = [
            {str(k): str(v) for k, v in item.items()} for item in (self.join_keys or [])
        ]
        self.physical_override_json = _parse_json_object(self.physical_override_json)
        if self.relation_id is not None:
            self.relation_id = str(self.relation_id).strip() or None
        return self


class EntityRelationUpdate(BaseModel):
    cardinality: str | None = None
    join_type: str | None = None
    relation_label: str | None = None
    trigger_keywords: list[str] | None = None
    join_keys: list[dict[str, str]] | None = None
    join_keys_json: list[Any] | str | None = None
    physical_override_json: dict[str, Any] | None = None
    time_align_mode: str | None = None
    is_active: bool | None = None

    @model_validator(mode="after")
    def _normalize_relation_update(self) -> "EntityRelationUpdate":
        if self.cardinality is not None:
            self.cardinality = _normalize_upper(self.cardinality)
        if self.join_type is not None:
            self.join_type = _normalize_upper(self.join_type)
        if self.time_align_mode is not None:
            self.time_align_mode = _normalize_upper(self.time_align_mode)
        if self.relation_label is not None:
            self.relation_label = str(self.relation_label).strip()
        if self.trigger_keywords is not None:
            self.trigger_keywords = [
                str(item).strip()
                for item in self.trigger_keywords
                if str(item).strip()
            ]
        if self.join_keys is None and self.join_keys_json is not None:
            parsed = _parse_json_list(self.join_keys_json)
            self.join_keys = [dict(item) for item in parsed if isinstance(item, dict)]
        if self.join_keys is not None:
            self.join_keys = [
                {str(k): str(v) for k, v in item.items()} for item in self.join_keys
            ]
        if self.physical_override_json is not None:
            self.physical_override_json = _parse_json_object(self.physical_override_json)
        return self


class EntityRelationOut(BaseModel):
    relation_id: str
    source_entity_id: str
    target_entity_id: str
    cardinality: str
    join_type: str = "LEFT"
    relation_label: str
    trigger_keywords: list[str] = Field(default_factory=list)
    join_keys: list[dict[str, str]] = Field(default_factory=list)
    physical_override_json: dict[str, Any] = Field(default_factory=dict)
    time_align_mode: str = "NONE"
    is_active: bool = True
    created_at: str | None = None
    updated_at: str | None = None
    source_entity_name: str | None = None
    target_entity_name: str | None = None


# ---------------------------------------------------------------------------
# 实体下字段分组（业务主题面，不参与 JOIN 拓扑）
# ---------------------------------------------------------------------------


class FieldGroupCreate(BaseModel):
    group_id: str | None = None
    group_name: str = Field(min_length=1, max_length=64)
    trigger_keywords: list[str] = Field(default_factory=list)
    sort_order: int = 0
    description: str = ""

    @model_validator(mode="after")
    def _normalize_group(self) -> "FieldGroupCreate":
        if self.group_id is not None:
            self.group_id = str(self.group_id).strip() or None
        self.group_name = str(self.group_name).strip()
        if not self.group_name:
            raise ValueError("group_name 不能为空")
        keywords: list[str] = []
        for item in self.trigger_keywords or []:
            word = str(item).strip()
            if word and word not in keywords:
                keywords.append(word)
        self.trigger_keywords = keywords
        self.description = str(self.description or "")
        return self


class FieldGroupUpdate(BaseModel):
    group_name: str | None = None
    trigger_keywords: list[str] | None = None
    sort_order: int | None = None
    description: str | None = None

    @model_validator(mode="after")
    def _normalize_group_update(self) -> "FieldGroupUpdate":
        if self.group_name is not None:
            self.group_name = str(self.group_name).strip()
            if not self.group_name:
                raise ValueError("group_name 不能为空")
        if self.trigger_keywords is not None:
            keywords: list[str] = []
            for item in self.trigger_keywords:
                word = str(item).strip()
                if word and word not in keywords:
                    keywords.append(word)
            self.trigger_keywords = keywords
        if self.description is not None:
            self.description = str(self.description)
        return self


class FieldGroupOut(BaseModel):
    group_id: str
    entity_id: str
    group_name: str
    trigger_keywords: list[str] = Field(default_factory=list)
    sort_order: int = 0
    description: str = ""
    created_at: str | None = None
    updated_at: str | None = None


# ---------------------------------------------------------------------------
# 业务口径与规则（第 7 个资产模块）
# ---------------------------------------------------------------------------

ALLOWED_BUSINESS_RULE_TYPES = {
    "NAMED_FILTER",
    "DEFAULT_SCOPE",
    "TERM_CONVENTION",
}


def _normalize_rule_keywords(raw: Any) -> list[str]:
    if isinstance(raw, str):
        raw = _parse_json_list(raw)
    if not isinstance(raw, list):
        return []
    keywords: list[str] = []
    for item in raw:
        word = str(item).strip()
        if word and word not in keywords:
            keywords.append(word)
    return keywords


def _normalize_rule_filter_expr(raw: Any) -> dict[str, Any]:
    if raw is None or raw == "":
        return {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError("filter_expr_json 必须为合法 JSON 对象") from exc
    if not isinstance(raw, dict):
        raise ValueError("filter_expr_json 必须为 JSON 对象")
    return raw


class BusinessRuleCreate(BaseModel):
    rule_id: str | None = None
    rule_name: str = Field(min_length=1, max_length=128)
    rule_type: str = Field(min_length=1)
    domain_id: str | None = None
    entity_id: str | None = None
    trigger_keywords: list[str] = Field(default_factory=list)
    filter_expr_json: Any = Field(default_factory=dict)
    rule_prompt_text: str = ""
    is_active: bool = True

    @model_validator(mode="after")
    def _normalize_create(self) -> "BusinessRuleCreate":
        if self.rule_id is not None:
            self.rule_id = str(self.rule_id).strip() or None
        self.rule_name = str(self.rule_name).strip()
        self.rule_type = _normalize_upper(self.rule_type)
        self.domain_id = (
            str(self.domain_id).strip() if self.domain_id not in (None, "") else None
        )
        self.entity_id = (
            str(self.entity_id).strip() if self.entity_id not in (None, "") else None
        )
        self.trigger_keywords = _normalize_rule_keywords(self.trigger_keywords)
        self.filter_expr_json = _normalize_rule_filter_expr(self.filter_expr_json)
        self.rule_prompt_text = str(self.rule_prompt_text or "").strip()
        return self


class BusinessRuleUpdate(BaseModel):
    rule_name: str | None = None
    rule_type: str | None = None
    domain_id: str | None = None
    entity_id: str | None = None
    trigger_keywords: list[str] | None = None
    filter_expr_json: Any | None = None
    rule_prompt_text: str | None = None
    is_active: bool | None = None

    @model_validator(mode="after")
    def _normalize_update(self) -> "BusinessRuleUpdate":
        if self.rule_name is not None:
            self.rule_name = str(self.rule_name).strip()
        if self.rule_type is not None:
            self.rule_type = _normalize_upper(self.rule_type)
        if self.domain_id is not None:
            self.domain_id = str(self.domain_id).strip() or None
        if self.entity_id is not None:
            self.entity_id = str(self.entity_id).strip() or None
        if self.trigger_keywords is not None:
            self.trigger_keywords = _normalize_rule_keywords(self.trigger_keywords)
        if self.filter_expr_json is not None:
            self.filter_expr_json = _normalize_rule_filter_expr(self.filter_expr_json)
        if self.rule_prompt_text is not None:
            self.rule_prompt_text = str(self.rule_prompt_text).strip()
        return self


class BusinessRuleOut(BaseModel):
    rule_id: str
    rule_name: str
    rule_type: str
    domain_id: str | None = None
    entity_id: str | None = None
    trigger_keywords: list[str] = Field(default_factory=list)
    filter_expr_json: dict[str, Any] = Field(default_factory=dict)
    rule_prompt_text: str = ""
    is_active: bool = True
    created_at: str | None = None
    updated_at: str | None = None


# ---------------------------------------------------------------------------
# 标准字典
# ---------------------------------------------------------------------------


class DictionaryCreate(BaseModel):
    dict_id: str = Field(min_length=1)
    dict_name: str = Field(min_length=1)
    description: str = ""


class DictionaryUpdate(BaseModel):
    dict_name: str | None = None
    description: str | None = None


class DictionaryItemCreate(BaseModel):
    dict_id: str | None = None
    logical_code: str = Field(min_length=1)
    display_label: str = Field(min_length=1)
    synonyms: list[str] = Field(default_factory=list)
    default_physical_value: str = Field(min_length=1)


class DictionaryItemUpdate(BaseModel):
    logical_code: str | None = None
    display_label: str | None = None
    synonyms: list[str] | None = None
    default_physical_value: str | None = None


class DictPhysicalOverrideCreate(BaseModel):
    item_id: int | None = None
    datasource_id: str = Field(min_length=1)
    object_id: str | None = None
    physical_value: str = Field(min_length=1)


class DictPhysicalOverrideOut(BaseModel):
    override_id: int
    item_id: int
    datasource_id: str
    object_id: str | None = None
    physical_value: str
    created_at: str | None = None


class DictionaryItemOut(BaseModel):
    item_id: int
    dict_id: str | None = None
    logical_code: str
    display_label: str
    synonyms: list[str] = Field(default_factory=list)
    default_physical_value: str
    overrides: list[DictPhysicalOverrideOut] = Field(default_factory=list)
    created_at: str | None = None
    updated_at: str | None = None


class DictionaryOut(BaseModel):
    dict_id: str
    dict_name: str
    description: str = ""
    items: list[DictionaryItemOut] = Field(default_factory=list)
    created_at: str | None = None
    updated_at: str | None = None


class DictionaryTranslationPreview(BaseModel):
    dict_id: str
    input_text: str
    direction: str = "AUTO"
    matched: bool = False
    logical_code: str | None = None
    display_label: str | None = None
    physical_value: str | None = None
    candidates: list[str] = Field(default_factory=list)


class DictionaryPreviewRequest(BaseModel):
    text_or_code: str = Field(min_length=1)
    datasource_id: str | None = None
    object_id: str | None = None


# ---------------------------------------------------------------------------
# 主数据值索引与企业别名
# ---------------------------------------------------------------------------


class MasterValueSourceCreate(BaseModel):
    source_id: str = Field(min_length=1)
    entity_id: str = Field(min_length=1)
    object_id: str = Field(min_length=1)
    value_col: str = Field(min_length=1)
    role_pool_ids: list[str] = Field(default_factory=list)


class MasterValueSourceUpdate(BaseModel):
    object_id: str | None = None
    value_col: str | None = None
    role_pool_ids: list[str] | None = None


class MasterValueSourceOut(BaseModel):
    source_id: str
    entity_id: str
    object_id: str
    value_col: str
    role_pool_ids: list[str] = Field(default_factory=list)
    last_synced_at: str | None = None
    created_at: str | None = None
    updated_at: str | None = None


class MasterAliasCreate(BaseModel):
    entity_id: str = Field(min_length=1)
    alias_text: str = Field(min_length=1)
    canonical_value: str = Field(min_length=1)


class MasterAliasOut(BaseModel):
    alias_id: int
    entity_id: str
    alias_text: str
    canonical_value: str
    created_at: str | None = None


class MasterAliasBatchItem(BaseModel):
    alias_text: str = Field(min_length=1)
    canonical_value: str = Field(min_length=1)


class MasterAliasBatchRequest(BaseModel):
    entity_id: str = Field(min_length=1)
    items: list[MasterAliasBatchItem] = Field(min_length=1)


# ---------------------------------------------------------------------------
# 物理映射反查总览
# ---------------------------------------------------------------------------


class MappingEntityBindingRef(BaseModel):
    entity_id: str
    entity_name: str = ""
    binding_role: str
    business_key_col: str = ""


class MappingObjectOverview(BaseModel):
    obj_id: str
    obj_name: str = ""
    table_name: str = ""
    datasource_id: str = ""
    dialect: str = ""
    health_status: str = "UNKNOWN"
    semantic_field_count: int = 0
    dictionary_count: int = 0
    bound_entities: list[MappingEntityBindingRef] = Field(default_factory=list)
    is_orphan: bool = False


class MappingDatasourceGroup(BaseModel):
    datasource_id: str
    ds_name: str = ""
    dialect: str = ""
    objects: list[MappingObjectOverview] = Field(default_factory=list)
    orphan_count: int = 0


class MappingOverviewOut(BaseModel):
    total_objects: int = 0
    orphan_count: int = 0
    datasources: list[MappingDatasourceGroup] = Field(default_factory=list)
