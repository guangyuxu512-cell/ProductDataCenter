from __future__ import annotations

from sqlalchemy.exc import IntegrityError

from app.core.config import Settings
from app.modules.product_images.urls import canonical_image_values, canonical_product_image_url
from .errors import GroupNameConflict, GroupNotFound, ProductNotFound
from .export import export_archive, resolve_data_file
from .queries import parse_product_list_options
from .repository import ProductRepository


class ProductService:
    def __init__(self, repository: ProductRepository, settings: Settings):
        self.repository = repository
        self.settings = settings

    def list(self, params):
        return self.list_options(parse_product_list_options(params))

    def list_options(self, options):
        page = self.repository.list(options)
        for item in page["items"]:
            item["main_image_url"] = self._image_url(item.get("main_image_url"))
        return page

    def detail(self, product_id: str, allowed_groups=None):
        detail = (self.repository.detail(product_id) if allowed_groups is None else
                  self.repository.detail(product_id, allowed_groups=allowed_groups))
        if detail is None:
            raise ProductNotFound()
        detail["product"]["main_image_url"] = self._image_url(detail["product"].get("main_image_url"))
        detail["images"] = [{**dict(item), "source_url": self._image_url(item.get("source_url")) or ""}
                            for item in detail["images"]]
        return detail

    def _image_url(self, value):
        return canonical_product_image_url(value, self.settings.image_public_base_url,
                                           self.settings.image_legacy_base_urls)

    def edit_snapshot(self, product_id: str, allowed_groups=None):
        snapshot = (self.repository.edit_snapshot(product_id) if allowed_groups is None else
                    self.repository.edit_snapshot(product_id, allowed_groups=allowed_groups))
        ids = snapshot.pop("_unresolvedCategoryIds", [])
        if ids and not snapshot.get("category"):
            from app.modules.category_lookup.resolver import CategoryResolutionError, CategoryResolver
            try:
                snapshot["category"] = CategoryResolver(self.settings).cached(ids) or []
            except CategoryResolutionError:
                pass
        return canonical_image_values(snapshot, self.settings.image_public_base_url,
                                      self.settings.image_legacy_base_urls)

    def sku_identities(self, product_id: str, allowed_groups=None):
        """Expose only current SKU identity fields under existing read scope."""
        snapshot = (self.repository.edit_snapshot(product_id) if allowed_groups is None else
                    self.repository.edit_snapshot(product_id, allowed_groups=allowed_groups))
        return {"productId": product_id, "version": snapshot["version"], "skus": [
            {"skuId": item["skuId"], "merchantCode": item["merchantCode"]}
            for item in snapshot["skus"]]}

    def _normalize_edit_images(self, edit):
        if edit is None or not hasattr(edit, "model_dump"):
            return edit
        payload = edit.model_dump(exclude_unset=True)
        normalized = canonical_image_values(payload, self.settings.image_public_base_url,
                                            self.settings.image_legacy_base_urls)
        return type(edit).model_validate(normalized) if normalized != payload else edit

    def create_manual(self, title: str, draft_seed=None, edit=None, group_id=None,
                      source_platform="douyin", source_product_id=None, source_shop_name=None, sourcing=None, transfer_ref=None):
        edit = self._normalize_edit_images(edit)
        if group_id is None and source_platform == "douyin" and source_product_id is None:
            return {"productId": self.repository.create_manual(title, draft_seed, edit)}
        if group_id is not None and not self.repository.group_exists(group_id):
            raise GroupNotFound()
        source_kwargs = {"source_shop_name": source_shop_name} if source_shop_name is not None else {}
        if sourcing is not None:
            source_kwargs['sourcing'] = sourcing
        if transfer_ref is not None:
            source_kwargs['transfer_ref'] = transfer_ref
        if source_platform == "jushuitan" and edit is not None and edit.category:
            from app.modules.category_lookup.resolver import CategoryResolver
            levels = [{"id": part.id, "name": part.name.strip()} for part in edit.category]
            if CategoryResolver(self.settings).cached_confirmed_leaf(levels):
                return {"productId": self.repository.create_manual(title, draft_seed, edit, group_id=group_id,
                            source_platform=source_platform, source_product_id=source_product_id,
                            verified_douyin_target=levels, **source_kwargs)}
        return {"productId": self.repository.create_manual(title, draft_seed, edit, group_id=group_id,
                    source_platform=source_platform, source_product_id=source_product_id, **source_kwargs)}

    def update_source_identity(self, product_id: str, source_product_id, source_platform, allowed_groups=None):
        return self.repository.update_source_identity(product_id, source_product_id, source_platform, allowed_groups)

    def save_edit(self, product_id: str, edit, allowed_groups=None):
        edit = self._normalize_edit_images(edit)
        return (self.repository.save_edit(product_id, edit) if allowed_groups is None else
                self.repository.save_edit(product_id, edit, allowed_groups=allowed_groups))

    def groups(self, allowed_groups=None):
        return {"groups": self.repository.groups() if allowed_groups is None else self.repository.groups(allowed_groups=allowed_groups)}

    def save_group(self, name: str, group_id=None):
        try:
            with self.repository.engine.begin() as conn:
                group = self.repository.rename_group(conn, group_id, name) if group_id else self.repository.create_group(conn, name)
                if group is None:
                    raise GroupNotFound()
                return {"group": group}
        except IntegrityError as error:
            if getattr(error.orig, "sqlstate", None) == "23505":
                raise GroupNameConflict() from None
            raise

    def delete_group(self, group_id):
        with self.repository.engine.begin() as conn:
            group = self.repository.lock_group(conn, group_id)
            if group is None:
                raise GroupNotFound()
            count = self.repository.delete_group(conn, group_id)
            return {"deleted": {"groupId": group_id, "name": group["group_name"], "productCount": count}}

    def assign_group(self, product_ids: list[str], group_id, allowed_groups=None):
        with self.repository.engine.begin() as conn:
            if group_id and self.repository.lock_group(conn, group_id) is None:
                raise GroupNotFound()
            updated = (self.repository.assign_group(conn, product_ids, group_id) if allowed_groups is None else
                       self.repository.assign_group(conn, product_ids, group_id, allowed_groups=allowed_groups))
            return {"updated": updated, "groupId": group_id}

    def delete_products(self, product_ids: list[str], allowed_groups=None):
        deleted = (self.repository.delete_products(product_ids) if allowed_groups is None else
                   self.repository.delete_products(product_ids, allowed_groups=allowed_groups))
        removed = set(deleted)
        return {"deleted": deleted, "missing": [identity for identity in product_ids if identity not in removed]}

    def export(self, product_ids: list[str], allowed_groups=None):
        rows = (self.repository.export_rows(product_ids) if allowed_groups is None else
                self.repository.export_rows(product_ids, allowed_groups=allowed_groups))
        return export_archive(rows, product_ids,
                              self.settings.export_max_bytes, self.settings.image_public_base_url,
                              self.settings.image_legacy_base_urls)

    def image_file(self, product_id: str, kind: str, position: int, allowed_groups=None):
        row = (self.repository.image(product_id, kind, position) if allowed_groups is None else
               self.repository.image(product_id, kind, position, allowed_groups=allowed_groups))
        path = resolve_data_file(self.settings.data_root, row["rel_path"]) if row else None
        if path is None or path.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp", ".gif"}:
            raise ProductNotFound("本地图片不存在")
        return path
