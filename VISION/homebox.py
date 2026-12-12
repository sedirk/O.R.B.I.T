import hashlib
import json
import math
import os
import re
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import urlsplit

import cv2
import requests

from inventory import (HomeboxError, IntakeJournal, InventoryIndex, inventory_rows, is_location,
                       item_code, next_asset_code, workstation_writer)
from labels import canonical_asset_code


_index_lock = threading.Lock()
_inventory_cache = {}


class RejectedWrite(HomeboxError):
    """The server explicitly rejected an operation before accepting it."""


class HomeboxClient:
    """Small Homebox API client.

    Homebox exposes its API below /api/v1. v0.24 used item/location endpoints;
    v0.26 moved inventory objects to entity endpoints. This client keeps both
    shapes behind the same methods.
    """

    def __init__(
        self,
        base_url: str,
        token: Optional[str] = None,
        username: Optional[str] = None,
        password: Optional[str] = None,
        timeout: int = 20,
        *,
        journal_path=None,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_url = f"{self.base_url}/api/v1"
        self.instance_id = self.instance_id_for(self.base_url)
        self.journal = IntakeJournal(journal_path or os.getenv("ORBIT_INTAKE_DB")
                                     or Path(__file__).parent / "intake_records" / "homebox.sqlite3")
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json"})

        if token:
            self.set_token(token)
        elif username and password:
            self.login(username, password)

    @staticmethod
    def instance_id_for(base_url):
        url = urlsplit(str(base_url or "").strip())
        port = url.port
        if (url.scheme, port) in (("http", 80), ("https", 443)):
            port = None
        normalized = f"{url.scheme}://{url.hostname or ''}:{port or ''}{url.path.rstrip('/')}"
        return hashlib.sha256(normalized.encode()).hexdigest()[:24]

    def _check_instance(self, instance_id):
        if instance_id and instance_id != self.instance_id:
            raise HomeboxError("Homebox 实例已切换，请重新选择物品和位置")

    def inventory_index(self, max_age_seconds=0):
        auth = str(self.session.headers.get("Authorization", ""))
        key = (self.instance_id, hashlib.sha256(auth.encode()).digest())
        with _index_lock:
            cached_at, previous = _inventory_cache.get(key, (0, None))
            if previous and time.monotonic() - cached_at < max_age_seconds:
                return previous
            index = InventoryIndex(self, previous.metadata["last_success_ms"] if previous else None)
            if len(_inventory_cache) >= 8 and key not in _inventory_cache:
                del _inventory_cache[next(iter(_inventory_cache))]
            _inventory_cache[key] = (time.monotonic(), index)
            return index

    def _invalidate_inventory(self):
        with _index_lock:
            for key in list(_inventory_cache):
                if key[0] == self.instance_id:
                    del _inventory_cache[key]

    def verify_asset_binding(self, item_id, asset_code):
        state, item = self.inventory_index().require_complete().lookup(asset_code)
        if state != "matched" or not item_id or str(item["id"]) != str(item_id):
            raise HomeboxError("资产码缺失、重复或与 Homebox 物品不一致，请核对后再写标签")
        return item

    @classmethod
    def from_env(cls, base_url: Optional[str] = None) -> "HomeboxClient":
        return cls(
            base_url or os.getenv("HOMEBOX_URL", "http://127.0.0.1:3100"),
            token=os.getenv("HOMEBOX_TOKEN"),
            username=os.getenv("HOMEBOX_USERNAME"),
            password=os.getenv("HOMEBOX_PASSWORD"),
        )

    @property
    def authenticated(self) -> bool:
        return "Authorization" in self.session.headers

    def set_token(self, token: str) -> None:
        value = str(token or "").strip()
        if value.lower().startswith("bearer "):
            value = value[7:].strip()
        self.session.headers.update({"Authorization": value})

    def login(self, username: str, password: str) -> str:
        payload = {"username": username, "password": password, "stayLoggedIn": True}
        response = self.session.post(
            f"{self.api_url}/users/login", json=payload, timeout=self.timeout
        )
        self._raise_for_status(response, "Homebox login failed")
        token = response.json().get("token")
        if not token:
            raise HomeboxError("Homebox login did not return a token")
        self.set_token(token)
        return token

    def health(self) -> dict:
        response = requests.get(f"{self.api_url}/status", timeout=self.timeout)
        self._raise_for_status(response, "Homebox health check failed")
        return response.json()

    def get_locations(self) -> list[dict]:
        if not self.authenticated:
            return []
        response = self.session.get(
            f"{self.api_url}/locations",
            params={"filterChildren": "false"},
            timeout=self.timeout,
        )
        if response.status_code != 404:
            self._raise_for_status(response, "Homebox locations query failed")
            rows = self._flatten_location_tree(response.json(), locations_only=True)
        else:
            response = self.session.get(f"{self.api_url}/entities/tree", timeout=self.timeout)
            self._raise_for_status(response, "Homebox location tree query failed")
            rows = self._flatten_location_tree(response.json())
        by_id = {row["id"]: row for row in rows}
        for row in by_id.values():
            path, seen, current = [], set(), row
            while current:
                if current["id"] in seen:
                    raise HomeboxError("Homebox 位置树中有循环，请先校正父位置")
                seen.add(current["id"])
                path.append(current["name"])
                parent = by_id.get(current["parentId"])
                if not parent and current.get("parentName"):
                    path.append(current["parentName"])
                current = parent
            row.update(path=" / ".join(reversed(path)), instance_id=self.instance_id)
        return list(by_id.values())

    def get_tags(self) -> list[dict]:
        if not self.authenticated:
            return []
        response = self.session.get(f"{self.api_url}/tags", timeout=self.timeout)
        self._raise_for_status(response, "Homebox tags query failed")
        return response.json()

    def list_items(self, q: Optional[str] = None, page: int = 1, page_size: int = 20) -> dict:
        if not self.authenticated:
            raise HomeboxError("Homebox token/login is missing; cannot query items")
        params = {"page": page, "pageSize": page_size}
        if q:
            params["q"] = q
        response = self.session.get(f"{self.api_url}/items", params=params, timeout=self.timeout)
        if response.status_code == 404:
            response = self.session.get(f"{self.api_url}/entities", params=params, timeout=self.timeout)
        self._raise_for_status(response, "Homebox items query failed")
        return response.json()

    def get_item(self, item_id: str) -> dict:
        if not self.authenticated:
            raise HomeboxError("Homebox token/login is missing; cannot read item")
        response = self.session.get(f"{self.api_url}/items/{item_id}", timeout=self.timeout)
        if response.status_code == 404:
            response = self.session.get(f"{self.api_url}/entities/{item_id}", timeout=self.timeout)
        self._raise_for_status(response, "Homebox item read failed")
        return response.json()

    def delete_item(self, item_id: str) -> bool:
        if not self.authenticated:
            raise HomeboxError("Homebox token/login is missing; cannot delete item")
        response = self.session.delete(f"{self.api_url}/items/{item_id}", timeout=self.timeout)
        if response.status_code == 404:
            response = self.session.delete(f"{self.api_url}/entities/{item_id}", timeout=self.timeout)
        self._raise_for_status(response, "Homebox item deletion failed")
        self._invalidate_inventory()
        return response.status_code in (200, 202, 204)

    def set_item_asset_id(self, item_id: str, asset_id: str) -> dict:
        if not self.authenticated:
            raise HomeboxError("Homebox token/login is missing; cannot update item")
        with workstation_writer(self.journal.path):
            return self._change_asset_id(item_id, self._normalize_asset_id(asset_id))

    def _change_asset_id(self, item_id, asset_id):
        state, owner = self.inventory_index().require_complete().lookup(asset_id)
        if state == "matched" and str(owner["id"]) == str(item_id):
            return owner
        if state != "unregistered" or asset_id in self.journal.codes(self.instance_id):
            raise HomeboxError("资产码已在使用或已被其他操作预留")
        item = self.get_item(item_id)
        tag_ids = []
        for tag in item.get("tags") or item.get("labels") or []:
            if isinstance(tag, dict) and tag.get("id"):
                tag_ids.append(tag["id"])
        payload = {
            "id": item_id,
            "name": item.get("name") or "未命名物品",
            "assetId": asset_id,
            "description": item.get("description") or "",
            "quantity": item.get("quantity") or 1,
            "tagIds": tag_ids,
            "manufacturer": str(item.get("manufacturer") or "").strip(),
            "modelNumber": str(item.get("modelNumber") or item.get("model") or "").strip(),
            "fields": self._without_orbit_code_field(item.get("fields") or []),
            "notes": item.get("notes") or "",
        }
        entity_type = item.get("entityType") if isinstance(item.get("entityType"), dict) else {}
        if entity_type.get("id"):
            payload["entityTypeId"] = entity_type["id"]
        location_id = (
            item.get("locationId")
            or item.get("parentId")
            or ((item.get("location") or {}).get("id") if isinstance(item.get("location"), dict) else None)
            or ((item.get("parent") or {}).get("id") if isinstance(item.get("parent"), dict) else None)
        )
        item_payload = dict(payload)
        entity_payload = dict(payload)
        if location_id:
            item_payload["locationId"] = location_id
            entity_payload["parentId"] = location_id

        response = self.session.put(f"{self.api_url}/items/{item_id}", json=item_payload, timeout=self.timeout)
        if response.status_code == 404:
            response = self.session.put(f"{self.api_url}/entities/{item_id}", json=entity_payload, timeout=self.timeout)
        self._raise_for_status(response, "Homebox asset ID update failed")
        self._invalidate_inventory()
        return self.verify_asset_binding(item_id, asset_id)

    def create_tag(self, name: str, color: str = "#33D17A", description: str = "") -> dict:
        if not self.authenticated:
            raise HomeboxError("Homebox token/login is missing; cannot create tag")
        payload = {"name": name.strip(), "color": color, "description": description}
        response = self.session.post(f"{self.api_url}/tags", json=payload, timeout=self.timeout)
        self._raise_for_status(response, f"Homebox tag creation failed for {name}")
        return response.json()

    def delete_tag(self, tag_id: str) -> bool:
        if not self.authenticated:
            raise HomeboxError("Homebox token/login is missing; cannot delete tag")
        response = self.session.delete(f"{self.api_url}/tags/{tag_id}", timeout=self.timeout)
        self._raise_for_status(response, "Homebox tag deletion failed")
        return response.status_code in (200, 202, 204)

    def create_location(self, name: str, description: str = "", parent_id: Optional[str] = None) -> dict:
        if not self.authenticated:
            raise HomeboxError("Homebox token/login is missing; cannot create location")
        payload = {"name": name.strip(), "description": description}
        if parent_id:
            payload["parentId"] = parent_id
        response = self.session.post(f"{self.api_url}/locations", json=payload, timeout=self.timeout)
        if response.status_code == 404:
            entity_payload = dict(payload)
            location_type_id = self._location_entity_type_id()
            if location_type_id:
                entity_payload["entityTypeId"] = location_type_id
            response = self.session.post(f"{self.api_url}/entities", json=entity_payload, timeout=self.timeout)
        self._raise_for_status(response, f"Homebox location creation failed for {name}")
        return response.json()

    def delete_location(self, location_id: str) -> bool:
        if not self.authenticated:
            raise HomeboxError("Homebox token/login is missing; cannot delete location")
        response = self.session.delete(f"{self.api_url}/locations/{location_id}", timeout=self.timeout)
        if response.status_code == 404:
            response = self.session.delete(f"{self.api_url}/entities/{location_id}", timeout=self.timeout)
        self._raise_for_status(response, "Homebox location deletion failed")
        return response.status_code in (200, 202, 204)

    def suggest_tags_and_locations(self, ai_data: dict) -> dict:
        """Return lightweight suggestions from existing Homebox tags/locations."""
        if not self.authenticated:
            return {"tags": [], "locations": [], "reason": "not authenticated"}

        wanted = []
        for key in ("name", "category", "model", "suggested_location"):
            value = ai_data.get(key)
            if value:
                wanted.append(str(value))
        wanted.extend(str(tag) for tag in ai_data.get("tags") or [])
        tokens = self._tokens(" ".join(wanted))

        def score_name(row: dict) -> int:
            name = str(row.get("name") or "")
            hay = self._tokens(name + " " + str(row.get("description") or ""))
            return len(tokens & hay)

        tags = sorted(self.get_tags(), key=score_name, reverse=True)
        locations = sorted(self.get_locations(), key=score_name, reverse=True)
        return {
            "tags": [tag for tag in tags if score_name(tag) > 0][:8],
            "locations": [loc for loc in locations if score_name(loc) > 0][:8],
            "reason": "matched existing tag/location names",
        }

    @staticmethod
    def _clean_name(value) -> str:
        return str(value or "").strip()

    @classmethod
    def _unique_names(cls, values: Iterable[str]) -> list[str]:
        names: list[str] = []
        seen: set[str] = set()
        for value in values:
            name = cls._clean_name(value)
            if name and name not in seen:
                names.append(name)
                seen.add(name)
        return names

    @classmethod
    def _exact_id_map(cls, rows: Iterable[dict]) -> dict[str, str]:
        exact: dict[str, str] = {}
        for row in rows:
            name = cls._clean_name(row.get("name"))
            row_id = row.get("id")
            if name and row_id and name not in exact:
                exact[name] = row_id
        return exact

    def resolve_location_id_exact(self, name: Optional[str], location_id=None, instance_id=None) -> Optional[str]:
        self._check_instance(instance_id)
        target = self._clean_name(name)
        if not target and not location_id:
            return None
        if not self.authenticated:
            raise HomeboxError("请先登录 Homebox 再核对位置")
        rows = self.get_locations()
        if location_id:
            if not any(str(row["id"]) == str(location_id) for row in rows):
                raise HomeboxError("已选位置不存在，请重新选择")
            return str(location_id)
        matches = {row["id"] for row in rows if target in (row["name"], row.get("path"))}
        if len(matches) > 1:
            raise HomeboxError("位置同名，请通过完整路径选择具体位置")
        return next(iter(matches), None)

    def ensure_tags(self, tag_names: Iterable[str], confirmed_new_tags=()) -> list[str]:
        wanted = self._unique_names(tag_names)
        if not wanted:
            return []
        rows = self.get_tags()
        existing = self._exact_id_map(rows)
        approved = set(confirmed_new_tags or ())
        for name in wanted:
            if sum(self._clean_name(row.get("name")) == name for row in rows) > 1:
                raise HomeboxError(f"分类同名，请在 Homebox 中核对 {name}")
            if name not in existing and name not in approved:
                raise HomeboxError(f"新增分类需要明确确认 {name}")
        tag_ids: list[str] = []
        for name in wanted:
            if name in existing:
                tag_ids.append(existing[name])
                continue

            tag = self.create_tag(name, description="Created by O.R.B.I.T.")
            tag_ids.append(tag["id"])
            existing[name] = tag["id"]
        return tag_ids

    def operation_status(self, operation_id):
        return self.journal.summary(self.journal.load(operation_id, self.instance_id))

    def operation_draft(self, operation_id, image_cv2=None):
        """Reconstruct the confirmed intake, without copying request or remote metadata."""
        op = self.journal.load(operation_id, self.instance_id)
        if not op:
            return None
        if image_cv2 is not None and self._photo_digest(image_cv2) != op["photo"]:
            raise HomeboxError("入库操作与照片不匹配，请回到原始采集记录")
        measurement = dict(op["size"], weight_g=op["weight"])
        measurement["dimensions_confirmed"] = measurement["width_mm"] is not None
        return {
            "ai": op["ai"], "measurement": measurement,
            "location_id": op["payload"].get("locationId"), "asset_code": op["asset_code"],
            "operation": self.journal.summary(op),
        }

    @staticmethod
    def _photo_digest(image):
        if image is None:
            return None
        digest = hashlib.sha256(str((image.shape, image.dtype)).encode())
        digest.update(image.tobytes())
        return digest.hexdigest()

    @staticmethod
    def _measurement(value, *, allow_zero=False):
        if value is None or value == "":
            return None
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise HomeboxError("无效的重量或尺寸") from exc
        if not math.isfinite(number) or number < 0 or (not allow_zero and not number):
            raise HomeboxError("无效的重量或尺寸")
        return number

    def create_item(
        self,
        ai_data: dict,
        image_cv2=None,
        weight_g: Optional[float] = None,
        dimensions: Optional[dict] = None,
        location_id: Optional[str] = None,
        dry_run: bool = False,
        *,
        operation_id=None,
        asset_code=None,
        confirmed_new_tags=(),
        instance_id=None,
    ) -> dict:
        """Start once per capture. The journal stores no credentials or image bytes."""
        self._check_instance(instance_id)
        ai = {key: str(ai_data.get(key) or "").strip() for key in (
            "name", "manufacturer", "model", "description", "category", "suggested_location", "reasoning"
        )}
        try:
            quantity = int(ai_data.get("quantity", 1))
        except (TypeError, ValueError) as exc:
            raise HomeboxError("数量须为正整数") from exc
        if quantity < 1:
            raise HomeboxError("数量须为正整数")
        ai.update(name=ai["name"][:255] or "未命名物品", quantity=quantity,
                  tags=self._unique_names(ai_data.get("tags") or []))
        weight = self._measurement(weight_g, allow_zero=True)
        dims = dimensions or {}
        if dims.get("measurement_reliable") is False and not dims.get("dimensions_confirmed"):
            dims = {}
        size = {key: self._measurement(dims.get(key)) for key in ("width_mm", "height_mm")}
        if (size["width_mm"] is None) != (size["height_mm"] is None):
            raise HomeboxError("长宽需要同时填写或同时清空")
        explicit = self._normalize_asset_id(asset_code) if asset_code not in (None, "") else ""
        payload = {
            "name": ai["name"], "quantity": quantity, "manufacturer": ai["manufacturer"],
            "modelNumber": ai["model"], "description": self._build_description(ai, weight, size)[:1000],
        }
        if dry_run:
            return dict(payload, id="dry-run", assetId=explicit, locationId=location_id, tagIds=[])
        if not self.authenticated:
            raise HomeboxError("请先登录 Homebox")
        operation_id = str(operation_id or uuid.uuid4())
        photo = self._photo_digest(image_cv2)
        signature = hashlib.sha256(json.dumps(
            [ai, weight, size, location_id, explicit, photo], sort_keys=True
        ).encode()).hexdigest()
        with workstation_writer(self.journal.path):
            op = self.journal.load(operation_id, self.instance_id)
            if op:
                if op["signature"] != signature:
                    raise HomeboxError("此操作已绑定另一份输入，请按原始入库记录续作")
                return self._continue(op, image_cv2)
            location = self.resolve_location_id_exact(ai["suggested_location"], location_id, instance_id)
            if ai["suggested_location"] and not location:
                raise HomeboxError("位置不存在，请先确认新位置")
            if location:
                payload["locationId"] = location
            index = self.inventory_index().require_complete()
            used = set(index.by_code) | self.journal.codes(self.instance_id)
            if explicit in used:
                raise HomeboxError("资产码已在使用或已被其他操作预留")
            code = explicit or next_asset_code(used)
            payload["assetId"] = code
            payload["tagIds"] = self.ensure_tags(ai["tags"], confirmed_new_tags)
            op = {
                "operation_id": operation_id, "instance_id": self.instance_id,
                "signature": signature, "asset_code": code, "item_id": None,
                "marker": uuid.uuid4().hex, "entity_mode": False,
                "payload": payload, "ai": ai, "weight": weight, "size": size, "photo": photo,
            }
            self.journal.save(op, "reserved")
            return self._continue(op, image_cv2, reserved_now=True)

    def resume_item(self, operation_id, image_cv2=None):
        """Replay the original immutable request, never lookup the current GUI draft."""
        if not self.authenticated:
            raise HomeboxError("请先登录 Homebox")
        with workstation_writer(self.journal.path):
            op = self.journal.load(operation_id, self.instance_id)
            if op is None:
                raise HomeboxError("本机没有对应的入库操作，请核对原工作站")
            return self._continue(op, image_cv2)

    def _continue(self, op, image, reserved_now=False):
        if image is not None and self._photo_digest(image) != op["photo"]:
            raise HomeboxError("入库操作与照片不匹配，请使用原始照片续作", operation=self.journal.summary(op))
        if op["stage"] == "complete":
            return dict(op["item"])
        try:
            if op["stage"] in ("details", "photo", "uploading"):
                # Re-check the saved item on retry, before any remote write.
                # Some Homebox versions accept an unnumbered item until the PUT.
                remote = self.get_item(op["item_id"])
                pending_number = (
                    op["stage"] == "details" and not (remote.get("assetId") or remote.get("asset_id"))
                    and op["marker"] in (remote.get("description") or "")
                )
                if (str(remote.get("id")) != str(op["item_id"])
                        or (not pending_number and item_code(remote) != op["asset_code"])):
                    raise HomeboxError("远端物品 ID 或资产码与原回执不符，请先核对")
                if op["stage"] == "uploading":
                    files = remote.get("attachments") or []
                    if not any(isinstance(f, dict) and f.get("name") == self._photo_name(op) for f in files):
                        raise HomeboxError("照片上传结果未知，请核对远端附件")
                    self.journal.save(op, "complete")
            if op["stage"] == "creating":
                # A crash/timeout can happen after Homebox accepted the POST.
                # Code alone cannot prove this operation owns that item.
                state, row = self.inventory_index().require_complete().lookup(op["asset_code"])
                if state != "matched" or (op["item_id"] and str(op["item_id"]) != str(row["id"])):
                    raise HomeboxError("建档结果未知，请先核对 Homebox，已停止重复创建")
                item = self.get_item(row["id"])
                if (str(item.get("id")) != str(row["id"]) or item_code(item) != op["asset_code"]
                        or op["marker"] not in (item.get("description") or "")):
                    raise HomeboxError("未能核实远端建档回执，请人工核对")
                self._save_created(op, item)
            if op["stage"] == "reserved":
                if not reserved_now:
                    state, _ = self.inventory_index().require_complete().lookup(op["asset_code"])
                    if state != "unregistered":
                        raise HomeboxError("预留资产码已被占用，请核对")
                if op["photo"] and image is None:
                    raise HomeboxError("请使用该操作的原始照片续作")
                self._post_item(op)
            if op["stage"] == "details":
                payload = op["payload"]
                self.update_item_details(op["item_id"], payload, op["ai"], op["weight"], op["size"],
                                         payload["tagIds"], payload.get("locationId"),
                                         entity_mode=op["entity_mode"])
                op["item"]["description"] = payload["description"]
                self.journal.save(op, "photo" if op["photo"] else "complete")
            if op["stage"] == "photo":
                if image is None:
                    raise HomeboxError("请使用该操作的原始照片续作")
                self.journal.save(op, "uploading")
                try:
                    self.upload_image(op["item_id"], image, filename=self._photo_name(op))
                except RejectedWrite:
                    self.journal.save(op, "photo")
                    raise
                self.journal.save(op, "complete")
            if op["stage"] != "complete":
                raise HomeboxError("无法识别入库阶段，请核对操作记录")
            return dict(op["item"])
        except Exception as exc:
            message = str(exc) if isinstance(exc, HomeboxError) else "Homebox 请求未完成，请按原操作号续作"
            if op["stage"] in ("creating", "uploading"):
                message = "结果待核对，" + message
            self.journal.save(op, op["stage"], error=message)
            raise HomeboxError(message, operation=self.journal.summary(op)) from exc
        finally:
            self._invalidate_inventory()

    @staticmethod
    def _photo_name(op):
        return f"orbit-{op['marker']}.jpg"

    def _post_item(self, op):
        # This temporary receipt survives a lost POST response. The details PUT
        # restores the user's full description as soon as we have the item ID.
        body = dict(op["payload"])
        body["description"] = f"[ORBIT-{op['marker']}] {body['description']}"[:1000]
        self.journal.save(op, "creating")
        response = self.session.post(f"{self.api_url}/items", json=body, timeout=self.timeout)
        if response.status_code == 404:
            body = {key: body[key] for key in ("name", "assetId", "description", "quantity", "tagIds")}
            if op["payload"].get("locationId"):
                body["parentId"] = op["payload"]["locationId"]
            op["entity_mode"] = True
            self.journal.save(op, "creating")
            response = self.session.post(f"{self.api_url}/entities", json=body, timeout=self.timeout)
        try:
            self._raise_for_status(response, "Homebox item creation failed")
        except RejectedWrite:
            self.journal.save(op, "reserved")
            raise
        self._save_created(op, response.json())

    def _save_created(self, op, item):
        if not isinstance(item, dict) or not item.get("id"):
            raise HomeboxError("未收到 Homebox 物品 ID")
        op["item_id"] = item["id"]
        if (item.get("assetId") or item.get("asset_id")) and item_code(item) != op["asset_code"]:
            raise HomeboxError("远端回执中的资产码不符，请核对")
        receipt = {key: item[key] for key in (
            "id", "name", "manufacturer", "modelNumber", "quantity", "locationId", "parentId",
            "locationName", "parentName",
        ) if key in item}
        receipt.setdefault("name", op["ai"]["name"])
        receipt["assetId"] = op["asset_code"]
        op["item"] = receipt
        self.journal.save(op, "details")

    def update_item_details(
        self,
        item_id: str,
        create_payload: dict,
        ai_data: dict,
        weight_g: Optional[float],
        dimensions: Optional[dict],
        tag_ids: list[str],
        location_id: Optional[str],
        entity_mode: bool = False,
    ) -> None:
        fields = self._build_fields(ai_data, weight_g, dimensions)
        notes = self._build_notes(ai_data)
        payload = {
            "id": item_id,
            "name": create_payload["name"],
            "assetId": create_payload["assetId"],
            "description": create_payload.get("description", ""),
            "quantity": create_payload.get("quantity", 1),
            "tagIds": tag_ids,
            "manufacturer": str(ai_data.get("manufacturer") or create_payload.get("manufacturer") or "").strip(),
            "modelNumber": str(ai_data.get("model") or create_payload.get("modelNumber") or "").strip(),
            "fields": fields,
            "notes": notes,
        }
        if location_id:
            payload["parentId" if entity_mode else "locationId"] = location_id

        endpoint = "entities" if entity_mode else "items"
        response = self.session.put(f"{self.api_url}/{endpoint}/{item_id}", json=payload, timeout=self.timeout)
        if response.status_code == 404 and not entity_mode:
            payload.pop("locationId", None)
            if location_id:
                payload["parentId"] = location_id
            response = self.session.put(f"{self.api_url}/entities/{item_id}", json=payload, timeout=self.timeout)
        self._raise_for_status(response, "Homebox item detail update failed")

    def _next_intake_asset_id(self, date_prefix=None):
        index = self.inventory_index().require_complete()
        return next_asset_code(set(index.by_code) | self.journal.codes(self.instance_id), date_prefix)

    def _iter_inventory_items(self):
        yield from self.inventory_index().require_complete().items

    _items_from_list_response = staticmethod(inventory_rows)

    @staticmethod
    def _normalize_asset_id(value):
        code = canonical_asset_code(value)
        if not code:
            raise HomeboxError("资产码须为十位数字")
        return code

    def upload_image(self, item_id: str, image_cv2, *, filename="orbit-scan.jpg") -> None:
        try:
            ok, img_encoded = cv2.imencode(".jpg", image_cv2, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
        except cv2.error as exc:
            raise RejectedWrite("OpenCV failed to encode item image") from exc
        if not ok:
            raise RejectedWrite("OpenCV failed to encode item image")

        files = {"file": (filename, img_encoded.tobytes(), "image/jpeg")}
        data = {"type": "photo", "primary": "true", "name": filename}
        response = self.session.post(
            f"{self.api_url}/items/{item_id}/attachments",
            files=files,
            data=data,
            timeout=max(self.timeout, 60),
        )
        if response.status_code == 404:
            response = self.session.post(
                f"{self.api_url}/entities/{item_id}/attachments",
                files=files,
                data=data,
                timeout=max(self.timeout, 60),
            )
        self._raise_for_status(response, "Homebox image upload failed")

    def _location_entity_type_id(self) -> Optional[str]:
        response = self.session.get(f"{self.api_url}/entity-types", timeout=self.timeout)
        self._raise_for_status(response, "Homebox entity type query failed")
        for row in response.json() or []:
            if row.get("isLocation"):
                return row.get("id")
        return None

    @classmethod
    def _flatten_location_tree(cls, rows, parent_id=None, *, locations_only=False) -> list[dict]:
        locations = []
        if isinstance(rows, dict):
            rows = rows.get("locations", rows.get("entities", rows.get("data")))
        if not isinstance(rows, list):
            raise HomeboxError("Homebox 位置树格式无法识别")
        for row in rows:
            if not isinstance(row, dict):
                raise HomeboxError("Homebox 位置数据格式无法识别")
            row_id = str(row.get("id") or "")
            raw_parent = row.get("parent")
            parent = raw_parent if isinstance(raw_parent, dict) else {}
            parent_name = raw_parent if isinstance(raw_parent, str) else parent.get("name")
            parent_key = row.get("parentId") or parent.get("id") or parent_id
            if locations_only or is_location(row):
                if not row_id or not cls._clean_name(row.get("name")):
                    raise HomeboxError("Homebox 位置缺少名称或 ID")
                locations.append({
                    "id": row_id,
                    "name": cls._clean_name(row["name"]),
                    "description": row.get("description") or "",
                    "parentId": str(parent_key) if parent_key else None,
                    "parentName": cls._clean_name(row.get("parentName") or parent_name),
                    "type": "location",
                })
            if row.get("children"):
                locations.extend(cls._flatten_location_tree(row["children"], row_id, locations_only=locations_only))
        return locations

    def _build_description(
        self, ai_data: dict, weight_g: Optional[float], dimensions: Optional[dict]
    ) -> str:
        lines = [str(ai_data.get("description") or "").strip()]
        if ai_data.get("manufacturer"):
            lines.append(f"制造商: {ai_data['manufacturer']}")
        if ai_data.get("category"):
            lines.append(f"分类建议: {ai_data['category']}")
        if weight_g is not None:
            lines.append(f"重量: {weight_g:.1f} g")
        if dimensions:
            width = dimensions.get("width_mm")
            height = dimensions.get("height_mm")
            if width and height:
                lines.append(f"尺寸: {width:.1f} x {height:.1f} mm")
        lines.append(f"入库时间: {datetime.now().isoformat(timespec='seconds')}")
        return "\n".join(line for line in lines if line)

    def _build_notes(self, ai_data: dict) -> str:
        lines = []
        if ai_data.get("reasoning"):
            lines.append(f"AI推理: {ai_data['reasoning']}")
        if ai_data.get("suggested_location"):
            lines.append(f"建议位置: {ai_data['suggested_location']}")
        return "\n".join(lines)

    def _build_fields(
        self, ai_data: dict, weight_g: Optional[float], dimensions: Optional[dict]
    ) -> list[dict]:
        fields = []
        if weight_g is not None:
            fields.append({"name": "Weight", "type": "text", "textValue": f"{weight_g:.1f} g"})
        if dimensions:
            width = dimensions.get("width_mm")
            height = dimensions.get("height_mm")
            if width and height:
                fields.append({"name": "Measured Size", "type": "text", "textValue": f"{width:.1f} x {height:.1f} mm"})
        return fields

    @staticmethod
    def _without_orbit_code_field(fields: Iterable[dict]) -> list[dict]:
        return [
            dict(row)
            for row in fields
            if isinstance(row, dict) and str(row.get("name") or "") != "O.R.B.I.T. Code"
        ]

    def _raise_for_status(self, response: requests.Response, prefix: str) -> None:
        if 200 <= response.status_code < 300:
            return
        # Keep service responses (including possible secrets) out of receipts.
        status = response.status_code
        error = RejectedWrite if 400 <= status < 500 and status != 408 else HomeboxError
        raise error(f"{prefix} (HTTP {status})")

    @staticmethod
    def _tokens(text: str) -> set[str]:
        return {
            token.casefold()
            for token in re.split(r"[\s,，;；/\\|()（）\[\]【】:_\-+.]+", text)
            if len(token.strip()) >= 2
        }

    # Backward compatibility with the original main.py naming.
    def create_asset(self, ai_data, image_cv2=None):
        return bool(self.create_item(ai_data, image_cv2=image_cv2))
