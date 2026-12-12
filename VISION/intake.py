"""Apply a human decision to a copy of one draft. No network or device I/O."""
import math
import re
from copy import deepcopy

from labels import canonical_asset_code

EDIT_FIELDS = {
    "name", "category", "manufacturer", "model", "quantity", "tags", "description",
    "suggested_location", "location_id", "instance_id", "reasoning", "asset_code",
    "width_mm", "height_mm", "weight_g", "confirmed_new_tags",
}


def apply_edits(pending, edits):
    fields = dict(pending.get("editable") or {})
    fields.update({k: edits[k] for k in EDIT_FIELDS if k in edits})
    raw_code = str(fields.get("asset_code") or "").strip()
    code = canonical_asset_code(raw_code)
    if raw_code and not code:
        raise ValueError("资产编号须为十位数字，可带 ORB- 前缀")
    fields["asset_code"] = code
    ai = pending.setdefault("ai", {})
    pending.setdefault("suggestion", deepcopy(ai))
    for k in ("assetId", "asset_id", "code"):
        ai.pop(k, None)
    tags = fields.get("tags") or []
    if isinstance(tags, str):
        tags = re.split(r"[,，、/;；\n]+", tags)
    tags = list(dict.fromkeys(str(t).strip() for t in tags if str(t).strip()))
    if not isinstance(fields.get("confirmed_new_tags", []), list):
        raise ValueError("新增标签必须逐项确认")
    fields["tags"] = ", ".join(tags)
    for k in ("name", "category", "manufacturer", "model", "description", "reasoning", "suggested_location"):
        ai[k] = str(fields.get(k) or "").strip()
    ai.update(name=ai["name"] or "未命名物品", tags=tags, quantity=int(fields.get("quantity", 1)))
    if ai["quantity"] < 1:
        raise ValueError("数量须为正整数")

    measurement = pending.setdefault("measurement", {})
    pending.setdefault("raw_measurement", deepcopy(measurement))
    # Missing means keep. An explicit null clears even a previously stable measurement.
    for key in ("width_mm", "height_mm", "weight_g"):
        value = fields.get(key, measurement.get(key))
        if key != "weight_g" and key not in edits and measurement.get("measurement_reliable") is False and not measurement.get("dimensions_confirmed"):
            value = None
        if value in (None, ""):
            value = None
        else:
            value = float(value)
            if not math.isfinite(value) or value < 0 or (key != "weight_g" and not value):
                raise ValueError("请输入有效的毫米尺寸或克数，留空可清除")
        measurement[key] = fields[key] = value
    if (measurement["width_mm"] is None) != (measurement["height_mm"] is None):
        raise ValueError("长宽需要同时填写或同时清空")
    if "width_mm" in edits or "height_mm" in edits:
        measurement["dimensions_confirmed"] = measurement["width_mm"] is not None
    pending["editable"] = fields
    return fields
