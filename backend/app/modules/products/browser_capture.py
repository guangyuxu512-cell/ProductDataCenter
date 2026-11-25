"""Validate a browser capture and construct the existing partial UU package shape."""

from __future__ import annotations

from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def image_url(value: str | None) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or len(value) > 10000:
        raise ValueError("图片地址无效")
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise ValueError("图片地址必须是无凭据的 HTTPS 地址")
    return value


def browser_source_images(sku_map) -> dict[str, str]:
    """Only expose an explicit browser-captured image for an unambiguous source SKU ID."""
    if not isinstance(sku_map, dict):
        return {}
    result, seen = {}, set()
    for source in sku_map.values():
        if not isinstance(source, dict) or not isinstance(source.get("sku_id"), str):
            continue
        sku_id = source["sku_id"]
        if sku_id in seen:
            result.pop(sku_id, None)
            continue
        seen.add(sku_id)
        try:
            url = image_url(source.get("_browser_sku_image"))
        except ValueError:
            continue
        if url:
            result[sku_id] = url
    return result


class BrowserSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    valueId: str = Field(min_length=1, max_length=200)
    name: str | None = Field(default=None, max_length=200)
    value: str = Field(min_length=1, max_length=200)
    image: str | None = None

    @field_validator("valueId")
    @classmethod
    def valid_id(cls, value: str) -> str:
        if "_" in value or not value.strip() or value != value.strip():
            raise ValueError("规格值 ID 无效")
        return value

    @field_validator("value")
    @classmethod
    def valid_value(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("SKU 规格值未取得")
        return value

    _valid_image = field_validator("image")(image_url)


class BrowserSku(BaseModel):
    model_config = ConfigDict(extra="forbid")

    skuId: str = Field(min_length=1, max_length=200)
    specs: list[BrowserSpec] = Field(min_length=1, max_length=3)
    image: str | None = None

    @field_validator("skuId")
    @classmethod
    def valid_sku_id(cls, value: str) -> str:
        if not value.strip() or value != value.strip():
            raise ValueError("SKU ID 无效")
        return value

    _valid_image = field_validator("image")(image_url)


class BrowserCapture(BaseModel):
    model_config = ConfigDict(extra="forbid")

    productId: str = Field(pattern=r"^[0-9]{5,30}$")
    groupId: UUID
    title: str | None = Field(default=None, max_length=10000)
    mainImages: list[str] = Field(default_factory=list, max_length=200)
    detailImages: list[str] = Field(default_factory=list, max_length=200)
    skus: list[BrowserSku] = Field(min_length=1, max_length=2000)

    @field_validator("title")
    @classmethod
    def clean_title(cls, value: str | None) -> str | None:
        return value.strip() or None if value is not None else None

    @field_validator("mainImages", "detailImages")
    @classmethod
    def valid_images(cls, values: list[str]) -> list[str]:
        urls = [image_url(value) for value in values]
        if any(value is None for value in urls):
            raise ValueError("图片地址不能为空")
        return list(dict.fromkeys(urls))

    @model_validator(mode="after")
    def consistent_skus(self):
        width = len(self.skus[0].specs)
        seen_skus, seen_combinations, value_groups = set(), set(), {}
        names, values, images = {}, {}, {}
        for sku in self.skus:
            if sku.skuId in seen_skus or len(sku.specs) != width:
                raise ValueError("SKU ID 重复或规格维度不一致")
            seen_skus.add(sku.skuId)
            ids = tuple(spec.valueId for spec in sku.specs)
            if ids in seen_combinations or len(set(ids)) != len(ids):
                raise ValueError("SKU 规格组合重复")
            seen_combinations.add(ids)
            for index, spec in enumerate(sku.specs):
                if spec.valueId in value_groups and value_groups[spec.valueId] != index:
                    raise ValueError("规格值 ID 在多个维度重复")
                value_groups[spec.valueId] = index
                for previous, key, current in ((names, index, spec.name),
                                               (values, spec.valueId, spec.value),
                                               (images, spec.valueId, spec.image)):
                    if current:
                        if key in previous and previous[key] != current:
                            raise ValueError("同一规格的名称或图片不一致")
                        previous[key] = current
        return self


def build_browser_uu(capture: BrowserCapture) -> tuple[dict, list[dict], list[dict], list[str]]:
    """Map only observed fields; never make main images into SKU images."""
    groups = [dict(name="", values={}) for _ in capture.skus[0].specs]
    sku_map, rows, sku_records = {}, [], []
    # 当前浏览器采集不提供可用于上架的类目、属性及已核对单位的价格/库存。
    warnings = ["类目与商品属性未采集", "价格和库存未写入"]
    for sku in capture.skus:
        ids = []
        for index, spec in enumerate(sku.specs):
            group = groups[index]
            group["name"] = group["name"] or (spec.name or "")
            item = group["values"].setdefault(spec.valueId, {"name": "", "image": "", "missing": False})
            item["name"] = item["name"] or (spec.value or "")
            item["image"] = item["image"] or (spec.image or "")
            item["missing"] = item["missing"] or not bool(spec.image)
            ids.append(spec.valueId)
        key = "_".join(ids)
        source = {"sku_id": sku.skuId}
        if sku.image:
            source["_browser_sku_image"] = sku.image
        if sku.image and sku.image not in {spec.image for spec in sku.specs}:
            warnings.append("部分 SKU 图片无法可靠对应到规格值")
        sku_map[key] = source
        rows.append({"spec_detail_ids": ids, "price": "", "stock_info": {"stock_num": None}, "sku_status": None})
    for sku in capture.skus:
        labels = []
        for index, spec in enumerate(sku.specs):
            name = groups[index]["name"]
            value = groups[index]["values"][spec.valueId]["name"]
            labels.append(f"{name}: {value}" if name and value else value)
        sku_records.append({"skuId": sku.skuId, "name": " / ".join(filter(None, labels))})
    if not capture.title:
        warnings.append("未取得商品标题")
    if any(not group["name"] or any(not item["name"] for item in group["values"].values()) for group in groups):
        warnings.append("部分规格名称未取得")
    if any(not sku.image for sku in capture.skus):
        warnings.append("部分 SKU 图片未取得")
    if not capture.mainImages:
        warnings.append("未取得商品主图")
    if not capture.detailImages:
        warnings.append("未取得商品详情图")
    value_groups, sku_groups = [], []
    image_rows = [{"type": kind, "url": url} for kind, urls in
                  (("main", capture.mainImages), ("detail", capture.detailImages)) for url in urls]
    seen_images = set()
    for sku in capture.skus:
        if sku.image and sku.image not in seen_images:
            image_rows.append({"type": "sku", "url": sku.image})
            seen_images.add(sku.image)
    for group in groups:
        specs, items = [], []
        for value_id, item in group["values"].items():
            picture = item["image"]
            if picture and item["missing"]:
                picture = ""
                warnings.append("部分规格图片缺失，未替其他 SKU 填补")
            specs.append({"id": value_id, "name": item["name"], "img_url": picture})
            items.append({"spec_item_id": value_id, "name": item["name"], "big_pic": picture})
            if item["image"] and item["image"] not in seen_images:
                image_rows.append({"type": "sku", "url": item["image"]})
                seen_images.add(item["image"])
        value_groups.append({"name": group["name"], "spec_values": specs})
        sku_groups.append({"name": group["name"], "spec_item_list": items})
    details = [{"url_list": [url]} for url in capture.detailImages]
    package = {
        "goodsId": capture.productId, "goodsInfoType": "uu",
        "goodsInfo": {"goodsId": capture.productId, "goodsName": capture.title or "",
                      "goodsImageList": capture.mainImages, "skuInfoMap": sku_map,
                      "catId1": "0", "catId2": "0", "catId3": "0", "catId4": "0"},
        "goodsDetailInfo": {"detail_imgs": details,
                            "detail_imgs_new": [{"image": image, "pic_type": "pic"} for image in details],
                            "product_format": []},
        "goodsSkuInfo": {"sku_detail": sku_groups, "spec_detail": {"value": rows}},
        "spec_detail_value": {"value": value_groups},
        "category_properties_value": {"value": {}},
        "_browser_capture": {"partial": bool(warnings), "warnings": list(dict.fromkeys(warnings))},
    }
    return package, sku_records, image_rows, list(dict.fromkeys(warnings))
