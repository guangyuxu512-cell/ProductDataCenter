from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .title import title_units


class ProductRead(BaseModel):
    product_id: str
    source_platform: str
    source_product_id: str | None = None
    group_id: UUID | None = None
    group_name: str | None = None
    title: str
    title_status: str = ""
    shop_name: str = ""
    from_operations: bool = False
    category_level_4: str = ""
    category_path: str = ""
    target_category_path: str = ""
    current_price_min: Decimal | None = None
    current_price_max: Decimal | None = None
    sku_count: int = 0
    main_image_count: int = 0
    detail_image_count: int = 0
    sku_image_count: int = 0
    main_image_url: str | None = None
    asset_rel_path: str = ""
    workbook_rel_path: str = ""
    raw_rel_path: str = ""
    captured_at: datetime | None = None
    updated_at: datetime | None = None


class ProductPage(BaseModel):
    items: list[ProductRead]
    total: int | None
    totalIncluded: bool
    limit: int
    offset: int


class SkuRead(BaseModel):
    sku_id: str
    sku_name: str
    current_price: Decimal | None = None
    image_rel_path: str = ""
    sort_order: int


class ImageRead(BaseModel):
    image_type: Literal["main", "detail", "sku"]
    sort_order: int
    rel_path: str
    source_url: str


class AttributeValueRead(BaseModel):
    valueId: str = "0"
    name: str


class SourceAttribute(BaseModel):
    id: str | None = None
    name: str
    values: list[str]
    valueItems: list[AttributeValueRead] = Field(default_factory=list)


class TargetCategoryPart(BaseModel):
    id: str
    name: str


class AttributePictureRead(BaseModel):
    id: str
    url: str
    label: str = ""


class ProductDetail(BaseModel):
    product: ProductRead
    skus: list[SkuRead]
    images: list[ImageRead]
    sourceCategoryId: str | None = None
    sourceAttributes: list[SourceAttribute] = Field(default_factory=list)
    targetCategory: list[TargetCategoryPart] = Field(default_factory=list)
    targetAttributes: list[SourceAttribute] = Field(default_factory=list)
    attributePictures: list[AttributePictureRead] = Field(default_factory=list)
    sourcing: dict | None = None
    transferRef: dict | None = None


class GroupRead(BaseModel):
    groupId: UUID
    name: str
    productCount: int
    createdAt: datetime | None = None
    updatedAt: datetime | None = None


class GroupsRead(BaseModel):
    groups: list[GroupRead]


class GroupResponse(BaseModel):
    group: GroupRead


class GroupDeleted(BaseModel):
    groupId: UUID
    name: str
    productCount: int


class DeleteGroupResponse(BaseModel):
    deleted: GroupDeleted


class GroupName(BaseModel):
    name: str = Field(max_length=80)

    @field_validator("name")
    @classmethod
    def normalized_name(cls, value: str) -> str:
        value = " ".join(value.split())
        if not value:
            raise ValueError("请输入分组名称")
        return value


class ProductIds(BaseModel):
    productIds: list[str] = Field(min_length=1, max_length=200)

    @field_validator("productIds")
    @classmethod
    def valid_ids(cls, values: list[str]) -> list[str]:
        from .queries import EXACT_PRODUCT_ID_PATTERN
        if any(len(v) > 128 or not EXACT_PRODUCT_ID_PATTERN.fullmatch(v) for v in values):
            raise ValueError("商品 ID 无效")
        return list(dict.fromkeys(values))


class AssignGroup(ProductIds):
    groupId: UUID | None = None


class AssignGroupResponse(BaseModel):
    updated: list[str]
    groupId: UUID | None


class Capabilities(BaseModel):
    groupWrites: bool
    autoGroupRules: bool = False
    export: bool = True
    productEdit: bool = False
    importProducts: bool = False
    categoryLookup: bool = False
    autoPrecheck: bool = False
    skuRulePrecheck: bool = False
    sourceProductIdentity: bool = False
    jushuitanSupplierName: bool = False
    aiWorkflow: bool = False
    workflowReview: bool = False
    reviewWrite: bool = False
    aiWorkflowManage: bool = False
    listingClosureManage: bool = False
    listingClosureRead: bool = False
    permissions: list[str] = Field(default_factory=list)
    groupIds: list[str] | None = None


class CategoryPart(BaseModel):
    id: str = Field(pattern=r"^[0-9]{1,20}$")
    name: str = Field(min_length=1, max_length=200)


class AttributeValueEdit(BaseModel):
    valueId: str = Field(default="0", max_length=200)
    name: str = Field(min_length=1, max_length=2000)

    @model_validator(mode="before")
    @classmethod
    def accept_id_alias(cls, value):
        if isinstance(value, dict) and "id" in value:
            if "valueId" in value and value["valueId"] != value["id"]:
                raise ValueError("属性选项 id 与 valueId 不一致")
            return {**value, "valueId": value["id"]}
        return value


class AttributeEdit(BaseModel):
    id: str = Field(min_length=1, max_length=100)
    name: str = Field(min_length=1, max_length=200)
    values: list[AttributeValueEdit]


class AttributePictureEdit(BaseModel):
    id: str = Field(min_length=1, max_length=100)
    url: str = Field(default="", max_length=10000)
    label: str = Field(default="", max_length=200)

    @field_validator("url")
    @classmethod
    def valid_url(cls, value: str) -> str:
        from urllib.parse import urlsplit
        if value:
            parsed = urlsplit(value)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise ValueError("属性图片地址无效")
        return value

    @model_validator(mode="after")
    def require_label_for_image(self):
        if self.url and not self.label.strip():
            raise ValueError("属性图片名称不能为空")
        return self


class SpecImageEdit(BaseModel):
    specId: str = Field(min_length=1, max_length=200)
    url: str = Field(default="", max_length=10000)

    @field_validator("url")
    @classmethod
    def valid_url(cls, value: str) -> str:
        from urllib.parse import urlsplit
        if value:
            parsed = urlsplit(value)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise ValueError("规格图片地址无效")
        return value


class SkuEdit(BaseModel):
    specIds: list[str] = Field(min_length=1, max_length=3)
    price: Decimal | None = Field(default=None, gt=0, le=9999999999, decimal_places=2)
    stock: int | None = Field(default=None, ge=0, le=2147483647)
    merchantCode: str | None = Field(default=None, max_length=200)
    enabled: bool | None = None
    delete: bool = False

    @field_validator("specIds")
    @classmethod
    def valid_spec_ids(cls, values: list[str]) -> list[str]:
        if any(not value or len(value) > 200 or "_" in value for value in values) or len(values) != len(set(values)):
            raise ValueError("SKU 规格标识无效")
        return values

    @model_validator(mode="after")
    def has_change(self):
        if not self.delete and all(value is None for value in (self.price, self.stock, self.merchantCode, self.enabled)):
            raise ValueError("SKU 没有需要保存的修改")
        return self


class StructureValue(BaseModel):
    id: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=200)
    url: str = Field(default="", max_length=10000)

    @field_validator("id")
    @classmethod
    def valid_id(cls, value: str) -> str:
        if "_" in value:
            raise ValueError("规格标识无效")
        return value

    @field_validator("name")
    @classmethod
    def valid_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("规格名称不能为空")
        return value

    @field_validator("url")
    @classmethod
    def valid_url(cls, value: str) -> str:
        return SpecImageEdit.valid_url(value)


class StructureGroup(BaseModel):
    sourceIndex: int | None = Field(default=None, ge=0, le=2)
    name: str = Field(min_length=1, max_length=200)
    values: list[StructureValue] = Field(min_length=1, max_length=500)

    @field_validator("name")
    @classmethod
    def valid_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("规格类型不能为空")
        return value


SkuCost = Annotated[Decimal, Field(ge=0, max_digits=17, decimal_places=2, allow_inf_nan=False)]


class StructureSku(BaseModel):
    sourceSpecIds: list[str] | None = Field(default=None, min_length=1, max_length=3)
    specIds: list[str] = Field(min_length=1, max_length=3)
    price: str = Field(default="", max_length=40)
    goodsCost: SkuCost | None = Field(default=None, description="逐店定价新增规格的供货价，不含运费")
    shipping: SkuCost | None = Field(default=None, description="新增规格的实际运费，包邮填 0")
    stock: str = Field(default="", max_length=20)
    merchantCode: str = Field(default="", max_length=200)
    enabled: bool | None = None

    @field_validator("sourceSpecIds", "specIds")
    @classmethod
    def valid_ids(cls, values: list[str] | None) -> list[str] | None:
        if values is not None and (any(not value or len(value) > 200 or "_" in value for value in values) or
                                   len(values) != len(set(values))):
            raise ValueError("SKU 规格标识无效")
        return values


class SpecStructureEdit(BaseModel):
    groups: list[StructureGroup] = Field(min_length=1, max_length=3)
    skus: list[StructureSku] = Field(min_length=1, max_length=2000)


class ProductEdit(BaseModel):
    expectedVersion: str = Field(pattern=r"^[a-f0-9]{64}$")
    title: str | None = Field(default=None, min_length=1, max_length=10000)
    category: list[CategoryPart] | None = Field(default=None, min_length=1, max_length=4)
    attributes: list[AttributeEdit] | None = Field(default=None, max_length=300)
    attributePictures: list[AttributePictureEdit] | None = Field(default=None, max_length=300)
    mainImages: list[str] | None = Field(default=None, max_length=100)
    detailImages: list[str] | None = Field(default=None, max_length=100)
    specImages: list[SpecImageEdit] | None = Field(default=None, max_length=500)
    specImageGroupIndex: int | None = Field(default=None, ge=1, le=2)
    skus: list[SkuEdit] | None = Field(default=None, max_length=2000)
    specStructure: SpecStructureEdit | None = None

    @field_validator("title")
    @classmethod
    def valid_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value or title_units(value) > 60:
            raise ValueError("商品标题不能为空，长度不能超过 60")
        return value

    @field_validator("mainImages", "detailImages")
    @classmethod
    def valid_images(cls, values: list[str] | None) -> list[str] | None:
        from urllib.parse import urlsplit
        if values is None:
            return None
        for value in values:
            parsed = urlsplit(value)
            if len(value) > 10000 or parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise ValueError("图片地址必须是有效的 HTTP 或 HTTPS 地址")
        return values

    @model_validator(mode="after")
    def valid_edit(self):
        if all(value is None for value in (self.title, self.category, self.attributes, self.attributePictures, self.mainImages, self.detailImages, self.specImages, self.specImageGroupIndex, self.skus, self.specStructure)):
            raise ValueError("没有需要保存的修改")
        if self.specStructure is not None and any(value is not None for value in (self.skus, self.specImages, self.specImageGroupIndex)):
            raise ValueError("规格结构和单项规格修改不能同时提交")
        if self.attributes is not None and len({item.id for item in self.attributes}) != len(self.attributes):
            raise ValueError("属性 ID 不能重复")
        if self.attributePictures is not None and len({item.id for item in self.attributePictures}) != len(self.attributePictures):
            raise ValueError("属性图片 ID 不能重复")
        if self.specImages is not None and len({item.specId for item in self.specImages}) != len(self.specImages):
            raise ValueError("规格 ID 不能重复")
        if self.skus is not None and len({tuple(item.specIds) for item in self.skus}) != len(self.skus):
            raise ValueError("SKU 规格组合不能重复")
        return self


def _source_product_id(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("来源商品 ID 必须是字符串")
    value = value.strip()
    if not value or len(value) > 128 or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("来源商品 ID 无效")
    return value


class SourcingSkuLink(BaseModel):
    sourceSkuId: str = Field(min_length=1, max_length=200)
    supplierSkuId: str = Field(min_length=1, max_length=200)
    supplierSpec: str = Field(min_length=1, max_length=300)
    specIds: list[str] = Field(min_length=1, max_length=3)
    unitPrice: Decimal = Field(ge=0, le=9999999999, decimal_places=2)
    shipping: Decimal | None = Field(default=None, ge=0, le=9999999999, decimal_places=2)


class SourcingInfo(BaseModel):
    candidateId: UUID
    captureVersion: str = Field(pattern=r'^[a-f0-9]{64}$')
    draftHash: str = Field(pattern=r'^[a-f0-9]{64}$')
    offerUrl: str = Field(min_length=1, max_length=512)
    skus: list[SourcingSkuLink] = Field(min_length=1, max_length=2000)

    @field_validator('offerUrl')
    @classmethod
    def valid_offer_url(cls, value):
        import re
        from urllib.parse import urlsplit
        try:
            parsed = urlsplit(value)
            if (parsed.scheme != 'https' or parsed.hostname != 'detail.1688.com' or parsed.port not in (None, 443)
                    or parsed.username or parsed.password or parsed.query or parsed.fragment
                    or re.fullmatch(r'/offer/\d{5,30}\.html', parsed.path) is None):
                raise ValueError('货源链接无效')
        except ValueError:
            raise ValueError('货源链接无效') from None
        return value


class OperationsTransferRef(BaseModel):
    """Stable transfer identity, optionally with goods cost. Freight stays in Operations."""
    model_config = ConfigDict(extra='forbid')
    candidateId: UUID
    captureVersion: str = Field(pattern=r'^[a-f0-9]{64}$')
    draftHash: str = Field(pattern=r'^[a-f0-9]{64}$')
    costVersion: Literal[1] | None = None
    goodsCosts: dict[Annotated[str, Field(min_length=1, max_length=200)],
                     Annotated[str, Field(pattern=r"^[0-9]{1,15}\.[0-9]{2}$")]] | None = None


class ManualProductCreate(BaseModel):
    title: str = Field(min_length=1, max_length=10000)
    draftSeed: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    edit: ProductEdit | None = None
    groupId: UUID | None = None
    sourcePlatform: Literal["douyin", "jushuitan"] = "douyin"
    sourceProductId: str | None = None
    sourceShopName: str | None = None
    sourcing: SourcingInfo | None = None
    transferRef: OperationsTransferRef | None = None

    @field_validator("sourceProductId", mode="before")
    @classmethod
    def valid_source_product_id(cls, value):
        return _source_product_id(value)

    @field_validator("sourceShopName", mode="before")
    @classmethod
    def valid_source_shop_name(cls, value):
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("来源店铺名称必须是字符串")
        value = value.strip()
        if not value:
            return None
        if len(value) > 200 or any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError("来源店铺名称无效")
        return value

    @field_validator("title")
    @classmethod
    def valid_title(cls, value: str) -> str:
        return ProductEdit.valid_title(value)

    @model_validator(mode="after")
    def valid_draft(self):
        if self.transferRef is not None:
            if self.sourcing is not None or self.sourcePlatform != 'douyin' or not self.sourceProductId or not self.edit or not self.edit.specStructure:
                raise ValueError('转入标识需要对应已采集的商品规格')
            costs = self.transferRef.goodsCosts
            if self.transferRef.costVersion is not None or costs is not None:
                rows = self.edit.specStructure.skus
                if (self.transferRef.costVersion != 1 or not costs or len(costs) != len(rows)
                        or any(row.price for row in rows) or {row.merchantCode for row in rows} != set(costs)):
                    raise ValueError('逐店定价的每个商家编码必须有唯一货款，售价请留空')
        if self.sourceShopName is not None and self.sourcePlatform != "jushuitan":
            raise ValueError("来源店铺名称目前只支持聚水潭采集")
        if self.edit is not None and self.draftSeed is None:
            raise ValueError("新建商品缺少草稿标识")
        if self.edit is not None and self.edit.title != self.title:
            raise ValueError("商品标题不一致")
        if self.sourcing is not None:
            if self.sourcePlatform != 'douyin' or not self.sourceProductId or not self.edit or not self.edit.specStructure:
                raise ValueError('货源信息需要对应已采集的商品规格')
            entries = self.sourcing.skus
            if len({item.sourceSkuId for item in entries}) != len(entries):
                raise ValueError('采集规格不能重复')
            expected = {tuple(item.specIds) for item in self.edit.specStructure.skus}
            supplied = {tuple(item.specIds) for item in entries}
            if len(supplied) != len(entries) or supplied != expected:
                raise ValueError('货源规格与商品规格不一致')
        return self


class ProductSourceIdentityUpdate(BaseModel):
    sourcePlatform: Literal["douyin", "jushuitan"] | None = None
    sourceProductId: str | None = None

    @field_validator("sourceProductId", mode="before")
    @classmethod
    def valid_source_product_id(cls, value):
        return _source_product_id(value)

    @model_validator(mode="after")
    def has_identity_change(self):
        if self.sourcePlatform is None and self.sourceProductId is None:
            raise ValueError("没有需要补充的来源信息")
        return self
