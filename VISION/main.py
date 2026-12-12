import argparse
import json
import hashlib
import math
import re
from uuid import uuid4
import os
import sys
import time
from pathlib import Path

import cv2
import requests

from homebox import HomeboxClient, HomeboxError
from labels import canonical_asset_code
from rfid_e710 import E710Error, E710Reader, normalize_epc_hex
from scale import ElectronicScaleReader
from vision import IntelligentScanner

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

ROOT = Path(__file__).resolve().parent
LOG_DIR = ROOT / "logs"
DEFAULT_HOMEBOX_URL = os.getenv("HOMEBOX_URL", "http://127.0.0.1:3100")
DEFAULT_OLLAMA_URL = os.getenv("OLLAMA_API_URL", "http://127.0.0.1:11434/api/chat")
DEFAULT_OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "gemma3:4b")
DEFAULT_OLLAMA_NUM_CTX = int(os.getenv("OLLAMA_NUM_CTX", "2048"))
DEFAULT_OLLAMA_NUM_PREDICT = int(os.getenv("OLLAMA_NUM_PREDICT", "192"))
DEFAULT_AI_PROVIDER = os.getenv("ORBIT_AI_PROVIDER", "ollama")
DEFAULT_AI_API_BASE = os.getenv("ORBIT_AI_API_BASE", "")
DEFAULT_AI_API_KEY = os.getenv("ORBIT_AI_API_KEY", "") or os.getenv("OPENAI_API_KEY", "") or os.getenv("GEMINI_API_KEY", "")
SCAN_MODES = ["scale", "auto", "full", "macro", "furniture"]
DEFAULT_SCAN_MODE = os.getenv("ORBIT_SCAN_MODE", os.getenv("SCAN_MODE", "auto"))
if DEFAULT_SCAN_MODE not in SCAN_MODES:
    DEFAULT_SCAN_MODE = "auto"


def build_parser():
    parser = argparse.ArgumentParser(description="O.R.B.I.T. 入库主程序")
    subparsers = parser.add_subparsers(dest="command")

    def add_auth(p):
        p.add_argument("--homebox-url", default=DEFAULT_HOMEBOX_URL)
        p.add_argument("--homebox-token", default=os.getenv("HOMEBOX_TOKEN"))
        p.add_argument("--homebox-username", default=os.getenv("HOMEBOX_USERNAME"))
        p.add_argument("--homebox-password", default=os.getenv("HOMEBOX_PASSWORD"))

    def add_common(p):
        add_auth(p)
        p.add_argument("--ai-send-context", action=argparse.BooleanOptionalAction, default=None,
                       help="允许发送全帧及辅助图，云端默认仅发送选框")
        p.add_argument("--ai-send-locations", action=argparse.BooleanOptionalAction, default=None,
                       help="允许发送位置候选，云端默认关闭")
        p.add_argument("--ollama-url", default=DEFAULT_OLLAMA_URL)
        p.add_argument("--ollama-model", default=DEFAULT_OLLAMA_MODEL)
        p.add_argument("--ai-provider", default=DEFAULT_AI_PROVIDER)
        p.add_argument("--ai-api-base", default=DEFAULT_AI_API_BASE)
        p.add_argument("--ai-api-key", default=DEFAULT_AI_API_KEY)
        p.add_argument("--ollama-timeout", type=int, default=int(os.getenv("OLLAMA_TIMEOUT", "150")))
        p.add_argument("--ollama-num-gpu", type=int, default=int(os.getenv("OLLAMA_NUM_GPU")) if os.getenv("OLLAMA_NUM_GPU") else None)
        p.add_argument("--ollama-num-ctx", type=int, default=DEFAULT_OLLAMA_NUM_CTX)
        p.add_argument("--ollama-num-predict", type=int, default=DEFAULT_OLLAMA_NUM_PREDICT)
        p.add_argument("--ai-image-max-size", type=int, default=int(os.getenv("ORBIT_AI_IMAGE_MAX_SIZE", "0")))
        p.add_argument("--ai-image-jpeg-quality", type=int, default=int(os.getenv("ORBIT_AI_IMAGE_JPEG_QUALITY", "80")))
        p.add_argument("--mode", choices=SCAN_MODES, default=DEFAULT_SCAN_MODE)
        p.add_argument("--dry-run", action="store_true", help="只识别和打印，不写入 Homebox")

    def add_capture(p):
        add_common(p)
        p.add_argument("--capture-id")
        p.add_argument("--weight-g", type=float)
        p.add_argument("--weight-at", type=int, help="稳定称重时间戳（毫秒）")

    run = subparsers.add_parser("run", help="电子秤稳定后自动扫描，逐件确认后入库")
    add_common(run)
    run.add_argument("--scale-port", default=os.getenv("SCALE_PORT", "auto"))
    run.add_argument("--scale-baud", type=int, default=int(os.getenv("SCALE_BAUD", "9600")))
    run.add_argument("--min-weight-g", type=float, default=float(os.getenv("MIN_WEIGHT_G", "5")))
    run.add_argument("--stable-count", type=int, default=3)
    run.add_argument("--tolerance-g", type=float, default=0.3)
    run.add_argument("--max-scans", type=int, default=0, help="0 表示一直运行")
    run.add_argument("--manual", action="store_true", help="使用 OpenCV 取景器和空格键手动触发")
    run.set_defaults(func=cmd_run)

    scan = subparsers.add_parser("scan-once", help="立即扫描一次")
    add_capture(scan)
    scan.set_defaults(func=cmd_scan_once)

    capture = subparsers.add_parser("capture", help="只拍摄并保存主相机图像，不调用 Ollama")
    add_capture(capture)
    capture.set_defaults(func=cmd_capture)

    identify = subparsers.add_parser("identify-image", help="识别已有图片，可配合 GUI 框选区域使用")
    add_capture(identify)
    identify.add_argument("--image", required=True)
    identify.add_argument("--aux-image")
    identify.add_argument("--measurement-json")
    identify.add_argument("--source-capture-id")
    identify.add_argument("--bbox", help="归一化框选区域 x,y,w,h")
    identify.set_defaults(func=cmd_identify_image)

    live_identify = subparsers.add_parser("identify-selection-live", help="按 GUI 框选区域重拍曝光后识别")
    add_capture(live_identify)
    live_identify.add_argument("--image", required=True, help="仅用作选框坐标参考，重拍失败会报错")
    live_identify.add_argument("--aux-image")
    live_identify.add_argument("--measurement-json")
    live_identify.add_argument("--source-capture-id")
    live_identify.add_argument("--bbox", required=True, help="归一化框选区域 x,y,w,h")
    live_identify.set_defaults(func=cmd_identify_selection_live)

    resume = subparsers.add_parser("resume-intake", help="按本机采集回执续作已确认的入库操作")
    add_auth(resume)
    resume.add_argument("--result-name", required=True, help="logs 目录内的采集结果文件名，含 .json")
    resume.set_defaults(func=cmd_resume_intake, dry_run=False)

    scale = subparsers.add_parser("scale", help="打印电子秤串口读数")
    scale.add_argument("--scale-port", default=os.getenv("SCALE_PORT", "auto"))
    scale.add_argument("--scale-baud", type=int, default=int(os.getenv("SCALE_BAUD", "9600")))
    scale.add_argument("--seconds", type=float, default=30)
    scale.set_defaults(func=cmd_scale)

    rfid = subparsers.add_parser("rfid-read", help="读取 E710/IE701 RFID 标签 EPC")
    rfid.add_argument("--rfid-port", default=os.getenv("RFID_PORT", "COM3"))
    rfid.add_argument("--rfid-baud", type=int, default=int(os.getenv("RFID_BAUD", "115200")))
    rfid.add_argument("--seconds", type=float, default=3.0)
    rfid.add_argument("--repeat", type=int, default=1)
    rfid.set_defaults(func=cmd_rfid_read)

    rfid_write = subparsers.add_parser("rfid-write", help="写入 E710/IE701 RFID 标签 EPC")
    rfid_write.add_argument("--rfid-port", default=os.getenv("RFID_PORT", "COM3"))
    rfid_write.add_argument("--rfid-baud", type=int, default=int(os.getenv("RFID_BAUD", "115200")))
    rfid_write.add_argument("--epc-hex", required=True, help="要写入的 EPC HEX，长度必须按 word 对齐")
    rfid_write.add_argument("--password-hex", default=os.getenv("RFID_ACCESS_PASSWORD", "00000000"))
    add_auth(rfid_write)
    rfid_write.add_argument("--target-epc", required=True, help="已隔离单签的当前 EPC HEX")
    rfid_write.add_argument("--item-id", required=True, help="与新 EPC 绑定的 Homebox 物品 ID")
    rfid_write.set_defaults(func=cmd_rfid_write, dry_run=False)

    diagnose = subparsers.add_parser("diagnose", help="检查 Python/硬件/Ollama/Homebox")
    add_common(diagnose)
    diagnose.add_argument("--scale-port", default=os.getenv("SCALE_PORT", "auto"))
    diagnose.set_defaults(func=cmd_diagnose)

    parser.set_defaults(func=cmd_run, command="run")
    return parser


def build_homebox(args) -> HomeboxClient:
    client = HomeboxClient(
        args.homebox_url,
        token=args.homebox_token,
        username=args.homebox_username,
        password=args.homebox_password,
    )
    try:
        health = client.health()
        build = health.get("build") or {}
        print(f"Homebox OK: {health.get('title')} {build.get('version')} @ {args.homebox_url}")
    except Exception as exc:
        print(f"Homebox health check failed: {exc}")

    if client.authenticated:
        print("Homebox auth: ready")
    elif not args.dry_run:
        print("Homebox auth: missing token/login; this run will switch to dry-run output")
        args.dry_run = True
    return client


def homebox_context(client: HomeboxClient) -> tuple[list[str], list[str]]:
    if not client.authenticated:
        return [], []
    try:
        source_tags = {"General", "AI识别", "O.R.B.I.T."}
        tags = [tag.get("name", "") for tag in client.get_tags()]
        tags = [tag for tag in tags if tag and tag not in source_tags]
    except Exception as exc:
        print(f"Homebox tags unavailable: {exc}")
        tags = []
    try:
        locations = [loc.get("path") or loc.get("name", "") for loc in client.get_locations()]
    except Exception as exc:
        print(f"Homebox locations unavailable: {exc}")
        locations = []
    return [t for t in tags if t], [l for l in locations if l]


def confirmed_history(homebox_url, directory=None):
    """Use only locally archived, committed edits for this Homebox instance."""
    root = directory or ROOT / "intake_records"
    rows = []
    seen = set()
    for path in sorted(root.glob("*.orbit-intake.json"), reverse=True)[:100]:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            summary = record["summary"]
            item_id = summary["item_id"]
            if not item_id or item_id in seen or summary["homebox_url"].rstrip("/") != homebox_url.rstrip("/"):
                continue
            pending = record["gui"]["pending_item"]
            if not pending.get("committed_at") or pending["committed_item"]["id"] != item_id:
                continue
            edits = pending["editable"]
            ai = pending.get("suggestion") or pending.get("ai") or {}
            tags = edits.get("tags") or []
            if isinstance(tags, str):
                tags = re.split(r"[,，、/;；\n]+", tags)
            rows.append({
                "model": edits.get("model"),
                "aliases": [edits.get("name"), edits.get("manufacturer"), ai.get("name"), ai.get("model")],
                "tags": [x.strip() for x in tags if isinstance(x, str) and x.strip()],
                "locations": [str(edits.get("suggested_location") or "")],
            })
            seen.add(item_id)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return rows


def save_scan_image(image) -> Path:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    path = LOG_DIR / f"orbit_scan_{uuid4().hex}.jpg"
    if image is None or not cv2.imwrite(str(path), image) or not path.is_file() or not path.stat().st_size:
        raise OSError("图像保存失败")
    return path.resolve()


def read_image(path):
    image = cv2.imread(str(path)) if Path(path).is_file() else None
    if image is None:
        raise ValueError(f"无效的采集图像 {Path(path).name}")
    return image


def image_digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest() if path else None


def write_result(args, ai_data, image_path, measurement):
    capture_id = getattr(args, "capture_id", None) or uuid4().hex
    original = Path(measurement["source_image"])
    aux = measurement.get("aux_image")
    result_path = LOG_DIR / f"orbit_scan_{capture_id}.json"
    payload = {
        "capture_id": capture_id, "source_capture_id": getattr(args, "source_capture_id", None),
        "ai": ai_data, "image": str(image_path), "measurement": measurement, "saved_at": time.time(),
        "instance_id": HomeboxClient.instance_id_for(args.homebox_url),
        "source_sha256": image_digest(original), "aux_sha256": image_digest(aux),
        "image_sha256": image_digest(image_path),
    }
    encoded = json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False)
    with result_path.open("x", encoding="utf-8") as file:
        file.write(encoded)
    if json.loads(result_path.read_text(encoding="utf-8")).get("capture_id") != capture_id:
        raise OSError("采集清单保存失败")
    print(f"采集清单 {result_path}")
    return {
        "ok": True, "capture_id": capture_id, "image_name": original.name,
        "aux_image_name": Path(aux).name if aux else None, "result_name": result_path.name,
    }


def confirm(prompt):
    return bool(sys.stdin and sys.stdin.isatty() and input(prompt + " 输入 YES 确认，其他输入取消 ").strip() == "YES")


def store_result(client, args, ai_data, image, measurement, *, original=None):
    if image is None or not measurement or (args.command != "capture" and not ai_data):
        raise ValueError("拍摄或识别失败，未获得有效图像和识别结果")
    original = original or save_scan_image(image)
    measurement = dict(measurement, source_image=str(original))
    measurement.setdefault("aux_image", None)
    measurement.setdefault("weight_at", getattr(args, "weight_at", None) if measurement.get("weight_g") is not None else None)
    if measurement["aux_image"]:
        read_image(measurement["aux_image"])
    image_path = original
    if ai_data:
        bbox = IntelligentScanner.normalized_selection(measurement)
        crop, _ = crop_by_bbox(image, bbox)
        if crop.shape != image.shape or args.command == "identify-image":
            image_path = save_scan_image(crop)
    persisted_image = read_image(image_path)
    result = write_result(args, ai_data, image_path, measurement)
    if not ai_data:
        return result
    print(json.dumps({"ai": ai_data, "measurement": measurement}, indent=2, ensure_ascii=False))
    if args.dry_run or not confirm("仅使用已有分类，确认本件照片、重量、尺寸和建议库位并写入 Homebox？"):
        print("已保留本地识别结果，未写入 Homebox")
        return result
    try:
        item = client.create_item(
            ai_data, image_cv2=persisted_image, weight_g=measurement.get("weight_g"),
            dimensions=measurement, dry_run=False, operation_id="intake:" + result["capture_id"],
        )
        if not isinstance(item, dict) or not item.get("id"):
            raise HomeboxError("没有收到有效物品 ID")
    except HomeboxError:
        print("入库未完成，请核对原操作号", "intake:" + result["capture_id"])
        if client.operation_status("intake:" + result["capture_id"]):
            print("继续原操作请运行 python main.py resume-intake --result-name", result["result_name"])
        else:
            print("尚未预留编号。请在同一工作站的网页导入记录，选择 logs 下的", result["result_name"], "核对后提交")
        raise
    print("入库完成", item["id"])
    return result


def cmd_resume_intake(args):
    name = args.result_name
    if not re.fullmatch(r"orbit_scan_[a-zA-Z0-9_-]{1,100}\.json", name):
        raise ValueError("请提供本机 logs 内的原始采集结果文件名")
    path = (LOG_DIR / name).resolve()
    if path.parent != LOG_DIR.resolve() or not path.is_file():
        raise ValueError("找不到本机采集结果")
    record = json.loads(path.read_text(encoding="utf-8"))
    if name != f"orbit_scan_{record['capture_id']}.json":
        raise ValueError("采集回执 ID 不一致")
    if record.get("instance_id") != HomeboxClient.instance_id_for(args.homebox_url):
        raise ValueError("请使用建档时的 Homebox 实例")
    photo = Path(record["image"]).resolve()
    if photo.parent != LOG_DIR.resolve() or image_digest(photo) != record.get("image_sha256"):
        raise ValueError("本机裁图缺失或已变更，请保留原始照片")
    image = read_image(photo)
    client = build_homebox(args)
    operation = "intake:" + record["capture_id"]
    status = client.operation_status(operation)
    if not status:
        raise HomeboxError("未找到原操作，已停止续作")
    print(json.dumps(status, ensure_ascii=False))
    if status.get("stage") == "complete":
        print("该操作已经完成")
        return
    if not confirm(f"请核对原图 {photo.name}，按原操作补做未完成步骤？"):
        raise ValueError("已取消续作")
    item = client.resume_item(operation, image_cv2=image)
    if not isinstance(item, dict) or not item.get("id"):
        raise HomeboxError("没有收到有效物品 ID，请核对原操作")
    print("入库完成", item["id"])


def configure_scanner(scanner, args):
    scanner.ai_image_max_size = args.ai_image_max_size
    scanner.ai_image_jpeg_quality = args.ai_image_jpeg_quality
    local = scanner.ai_provider == "ollama"
    scanner.ai_send_context = local if args.ai_send_context is None else args.ai_send_context
    scanner.ai_send_locations = local if args.ai_send_locations is None else args.ai_send_locations
    scanner.confirmed_history = confirmed_history(args.homebox_url) if args.command != "capture" else []
    return scanner


def make_scanner(args) -> IntelligentScanner:
    scanner = IntelligentScanner(
        ollama_model=args.ollama_model,
        ollama_api_url=args.ollama_url,
        ollama_timeout=args.ollama_timeout,
        ollama_num_gpu=args.ollama_num_gpu,
        ollama_num_ctx=args.ollama_num_ctx,
        ollama_num_predict=args.ollama_num_predict,
        ai_provider=args.ai_provider,
        ai_api_base=args.ai_api_base,
        ai_api_key=args.ai_api_key,
    )
    try:
        return configure_scanner(scanner, args)
    except Exception:
        scanner.release()
        raise


def make_ai_only_scanner(args) -> IntelligentScanner:
    scanner = object.__new__(IntelligentScanner)
    scanner.ollama_model = args.ollama_model
    scanner.ollama_api_url = args.ollama_url
    scanner.ai_provider = (args.ai_provider or DEFAULT_AI_PROVIDER or "ollama").strip().lower()
    scanner.ai_api_base = (args.ai_api_base or DEFAULT_AI_API_BASE or "").strip()
    scanner.ai_api_key = (args.ai_api_key or DEFAULT_AI_API_KEY or "").strip()
    scanner.ollama_timeout = args.ollama_timeout
    scanner.ollama_num_gpu = args.ollama_num_gpu
    scanner.ollama_num_ctx = args.ollama_num_ctx
    scanner.ollama_num_predict = args.ollama_num_predict
    scanner.ollama_keep_alive = os.getenv("OLLAMA_KEEP_ALIVE", "15m")
    scanner.ai_composite_view = os.getenv("ORBIT_AI_COMPOSITE_VIEW", "0") != "0"
    scanner.ai_enhance = os.getenv("ORBIT_AI_ENHANCE", "1") != "0"
    scanner.exposure_target_mean = float(os.getenv("ORBIT_EXPOSURE_TARGET_MEAN", "54"))
    scanner.exposure_low_mean = float(os.getenv("ORBIT_EXPOSURE_LOW_MEAN", "42"))
    scanner.exposure_highlight_p98 = float(os.getenv("ORBIT_EXPOSURE_HIGHLIGHT_P98", "242"))
    scanner.exposure_clip_ratio = float(os.getenv("ORBIT_EXPOSURE_CLIP_RATIO", "0.012"))
    scanner.aux_camera_center_crop = float(os.getenv("ORBIT_AUX_CAMERA_CENTER_CROP", "1"))
    return configure_scanner(scanner, args)


def parse_normalized_bbox(value: str | None):
    if not value:
        return None
    parts = [float(p) for p in value.replace(";", ",").split(",") if p.strip()]
    if len(parts) != 4:
        raise ValueError("bbox must be x,y,w,h")
    x, y, w, h = parts
    if (not all(math.isfinite(v) for v in parts) or x < 0 or y < 0 or w <= 0 or h <= 0
            or x + w > 1.000001 or y + h > 1.000001):
        raise ValueError("选框必须在预览图内且面积大于零")
    return x, y, w, h


def crop_by_bbox(image, bbox):
    if not bbox:
        return image, None
    ih, iw = image.shape[:2]
    x, y, w, h = IntelligentScanner._normalized_bbox_to_pixels(bbox, iw, ih)
    return image[y:y+h, x:x+w], {
        "x": x, "y": y, "w": w, "h": h, "image_w": iw, "image_h": ih,
        "source": "manual", "units": "pixels",
    }


def source_capture(args):
    """Only accept a measurement or side view bound to this exact full frame."""
    path = Path(args.image).resolve()
    if not args.measurement_json:
        if args.source_capture_id or args.aux_image:
            raise ValueError("关联辅图或采集 ID 时必须提供原始采集清单")
        return path, {}
    record = json.loads(Path(args.measurement_json).read_text(encoding="utf-8"))
    if record.get("instance_id") != HomeboxClient.instance_id_for(args.homebox_url):
        raise ValueError("采集所属 Homebox 实例不一致，请重新采集")
    source_id = record.get("capture_id")
    if not source_id or (args.source_capture_id and source_id != args.source_capture_id):
        raise ValueError("来源采集 ID 不匹配")
    if args.capture_id == source_id:
        raise ValueError("新采集 ID 不可复用来源 ID")
    args.source_capture_id = source_id
    measurement = record["measurement"]
    if measurement.get("mode") != args.mode:
        raise ValueError("取景模式已改变，请重新采集")
    if path != Path(measurement["source_image"]).resolve() or image_digest(path) != record.get("source_sha256"):
        raise ValueError("主图与来源清单不匹配")
    aux = measurement.get("aux_image")
    if args.aux_image and (not aux or Path(args.aux_image).resolve() != Path(aux).resolve()):
        raise ValueError("辅图与来源清单不匹配")
    if args.command == "identify-image" and image_digest(aux) != record.get("aux_sha256"):
        raise ValueError("辅图已改变，请重新采集")
    return path, measurement


def cmd_capture(args):
    scanner = make_scanner(args)
    try:
        image, measurement = scanner.capture_object(mode=args.mode, weight_g=args.weight_g)
    finally:
        scanner.release()
    return store_result(None, args, None, image, measurement)


def identify(args, scanner, preview, measurement, original=None, aux_image=None):
    client = build_homebox(args)
    labels, locations = homebox_context(client)
    ai_data = scanner.identify_frame(preview, measurement, labels, locations, aux_image)
    if original is not None and args.measurement_json:
        # The source files may have been replaced while inference was running.
        source_capture(args)
    return store_result(client, args, ai_data, preview, measurement, original=original)


def cmd_identify_image(args):
    path, base = source_capture(args)
    image = read_image(path)
    bbox = parse_normalized_bbox(args.bbox)
    measurement = dict(base, mode=args.mode)
    if base and args.weight_g is not None and base.get("weight_g") != args.weight_g:
        raise ValueError("离线识别不能改写原始重量，请在确认时修正")
    if not base:
        measurement.update(weight_g=args.weight_g, measurement_reliable=False)
    if bbox:
        _, selected = crop_by_bbox(image, bbox)
        old = base.get("selection_bbox") or {}
        if any(old.get(k) != selected[k] for k in ("x", "y", "w", "h", "image_w", "image_h")):
            # Different pixels have no measured depth. Never scale the old subject's dimensions.
            for key in ("selection_frame_width_mm", "selection_frame_height_mm", "selection_reference_depth_m"):
                measurement.pop(key, None)
            measurement.update(width_mm=None, height_mm=None, measurement_reliable=False,
                               measurement_source="offline_changed_bbox_no_depth")
        measurement.update(selection_bbox=selected, manual_selection_bbox=dict(zip("xywh", bbox)))
    aux = read_image(base["aux_image"]) if base.get("aux_image") else None
    return identify(args, make_ai_only_scanner(args), image, measurement, path, aux)


def cmd_identify_selection_live(args):
    path, base = source_capture(args)
    bbox = parse_normalized_bbox(args.bbox)
    reference = read_image(path)
    scanner = make_scanner(args)
    try:
        image, measurement = scanner.capture_object(mode=args.mode, weight_g=args.weight_g, selection_bbox=bbox)
        if image is None or not measurement:
            raise ValueError("重拍失败，已保留原采集")
        if (reference.shape != image.shape
                or base.get("display_rotation", 0) != measurement.get("display_rotation", 0)):
            raise ValueError("重拍分辨率或旋转角度已变化，请重新框选")
    finally:
        scanner.release()
    return identify(args, scanner, image, measurement, aux_image=scanner.last_aux_image)


def cmd_scan_once(args):
    scanner = make_scanner(args)
    try:
        image, measurement = scanner.capture_object(mode=args.mode, weight_g=args.weight_g)
        if image is None or not measurement:
            raise ValueError("扫描失败，未取得相机图像")
    finally:
        scanner.release()
    return identify(args, scanner, image, measurement, aux_image=scanner.last_aux_image)


def cmd_run(args):
    client = build_homebox(args)
    labels, locations = homebox_context(client)
    scanner = make_scanner(args)

    if args.manual:
        def on_scan(ai_data, image, measurement):
            store_result(client, args, ai_data, image, measurement)

        try:
            scanner.run(on_success_callback=on_scan, labels=labels, locations=locations)
        finally:
            scanner.release()
        return

    scale = None
    scans = 0
    try:
        scale = ElectronicScaleReader(port=args.scale_port, baudrate=args.scale_baud)
        print(f"Scale ready on {scale.port} @ {args.scale_baud}. Put an item on the scale.")
        while args.max_scans <= 0 or scans < args.max_scans:
            reading = scale.wait_for_stable(
                min_weight_g=args.min_weight_g,
                stable_count=args.stable_count,
                tolerance_g=args.tolerance_g,
            )
            print(f"Stable trigger: {reading.weight_g:.1f} g")
            ai_data, image, measurement = scanner.capture_and_identify(
                mode=args.mode,
                weight_g=reading.weight_g,
                labels=labels,
                locations=locations,
            )
            if ai_data and image is not None:
                measurement["weight_at"] = int(reading.timestamp * 1000)
                store_result(client, args, ai_data, image, measurement)
                scans += 1
            else:
                print("扫描失败：请调整物体位置后重试")
            wait_until_removed(scale, args.min_weight_g)
            print("Ready for next item")
    except KeyboardInterrupt:
        print("Stopped by user")
    finally:
        scanner.release()
        if scale is not None:
            scale.close()


def wait_until_removed(scale: ElectronicScaleReader, min_weight_g: float) -> None:
    print("Remove the item to arm the next trigger.")
    while True:
        reading = scale.read_once()
        if not reading:
            continue
        if reading.weight_g < max(1.0, min_weight_g * 0.5):
            return


def cmd_scale(args):
    reader = ElectronicScaleReader(port=args.scale_port, baudrate=args.scale_baud)
    print(f"Reading {reader.port} @ {args.scale_baud} for {args.seconds}s")
    end = time.time() + args.seconds
    try:
        while time.time() < end:
            reading = reader.read_once()
            if reading:
                print(
                    f"{reading.weight_g:.1f} g "
                    f"{'stable' if reading.stable else 'moving'} raw={reading.raw}"
                )
    finally:
        reader.close()


def cmd_rfid_read(args):
    seen: dict[str, dict] = {}
    try:
        with E710Reader(port=args.rfid_port, baudrate=args.rfid_baud) as reader:
            info = reader.query_info()
            print(json.dumps({"rfid": info}, indent=2, ensure_ascii=False))
            deadline = time.time() + max(0.5, args.seconds)
            while time.time() < deadline:
                inventory = reader.inventory_once(repeat=args.repeat, wait_s=0.8)
                for tag in inventory.get("tags", []):
                    seen[tag["epc"]] = tag
                    print(json.dumps(tag, ensure_ascii=False))
                if inventory.get("errors"):
                    print(json.dumps({"errors": inventory["errors"]}, ensure_ascii=False))
    except E710Error as exc:
        print(f"RFID read failed: {exc}")
        return
    print(json.dumps({"tag_count": len(seen), "tags": list(seen.values())}, indent=2, ensure_ascii=False))


def cmd_rfid_write(args):
    epc = normalize_epc_hex(args.epc_hex)
    original = normalize_epc_hex(args.target_epc)
    code = bytes.fromhex(epc).decode("ascii")
    if not re.fullmatch(r"[0-9]{10}", code):
        raise ValueError("正式 EPC 必须编码为十位资产码的 ASCII 字节")
    client = build_homebox(args)
    if not client.authenticated:
        raise HomeboxError("请先登录 Homebox 核对资产绑定")
    item = client.verify_asset_binding(args.item_id, code)
    print(f"{item.get('name')} · ID {args.item_id} · 资产码 {code} · EPC {original} → {epc}")
    if not confirm("请确认天线前只有本件的一张标签，继续写入或复核？"):
        raise ValueError("已取消写卡")
    client.verify_asset_binding(args.item_id, code)
    prior = canonical_asset_code(bytes.fromhex(original).decode("ascii", errors="replace"))
    if prior and prior != code and client.inventory_index().require_complete().lookup(prior)[0] != "unregistered":
        raise HomeboxError("原标签仍绑定其他资产，已停止覆盖")
    with E710Reader(port=args.rfid_port, baudrate=args.rfid_baud) as reader:
        result = reader.write_epc_hex(
            epc, password_hex=args.password_hex, require_single=True,
            expected_current_epc=original, verify=True,
        )
    print(json.dumps(result, indent=2, ensure_ascii=False))
    if not result.get("verified"):
        raise E710Error(result.get("error") or "写入结果待复核")


def cmd_diagnose(args):
    print(f"Python: {sys.executable}")
    print("Serial ports:")
    for port in ElectronicScaleReader.available_ports():
        print(f"  {port['device']} {port['description']} {port['hwid']}")

    rfid_port = os.getenv("RFID_PORT", "COM3")
    try:
        with E710Reader(port=rfid_port, baudrate=int(os.getenv("RFID_BAUD", "115200"))) as reader:
            print(f"RFID E710: {json.dumps(reader.probe(wait_s=0.8), ensure_ascii=False)}")
    except Exception as exc:
        print(f"RFID E710 check failed: {exc}")

    try:
        import pyrealsense2 as rs

        devices = list(rs.context().query_devices())
        print(f"RealSense devices: {len(devices)}")
        for device in devices:
            print(
                "  "
                + device.get_info(rs.camera_info.name)
                + " "
                + device.get_info(rs.camera_info.serial_number)
            )
    except Exception as exc:
        print(f"RealSense check failed: {exc}")

    try:
        response = requests.get(args.ollama_url.replace("/api/chat", "/api/tags"), timeout=10)
        print(f"Ollama tags: {response.status_code} {response.text[:500]}")
    except Exception as exc:
        print(f"Ollama check failed: {exc}")

    client = build_homebox(args)
    if client.authenticated:
        tags, locations = homebox_context(client)
        print(f"Homebox tags: {len(tags)}, locations: {len(locations)}")


def main(argv=None):
    args = build_parser().parse_args((sys.argv[1:] if argv is None else argv) or ["run"])
    machine = hasattr(args, "capture_id")
    try:
        if machine:
            args.capture_id = args.capture_id or uuid4().hex
            if not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", args.capture_id):
                raise ValueError("采集 ID 无效")
            if (LOG_DIR / f"orbit_scan_{args.capture_id}.json").exists():
                raise ValueError("本机已保存该采集 ID，请核对原操作或生成新 ID")
            if args.weight_g is not None and (not math.isfinite(args.weight_g) or args.weight_g < 0):
                raise ValueError("重量必须是非负有限值")
        result = args.func(args)
        if machine:
            print("ORBIT_RESULT " + json.dumps(result, ensure_ascii=False))
        return 0
    except Exception as exc:
        if machine:
            print("ORBIT_RESULT " + json.dumps({
                "ok": False, "capture_id": args.capture_id, "error": str(exc) or type(exc).__name__,
            }, ensure_ascii=False))
        else:
            print(f"操作失败 {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
