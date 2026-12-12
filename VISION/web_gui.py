from contextlib import contextmanager
from copy import deepcopy
from functools import wraps
import hashlib
import math
import json
import locale
import os
import queue
import re
import subprocess
import socket
import sys
import threading
import time
import uuid
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import requests
import cv2

from intake import apply_edits
from lan_access import AccessConflict, LanAccess
from inventory import inventory_rows
from homebox import HomeboxClient, HomeboxError
from labels import canonical_asset_code, display_code, item_url, print_item_label_set, rfid_epc_code, rfid_epc_hex, rfid_payload
from rfid_e710 import E710Error, E710Reader, normalize_epc_hex
from scale import ElectronicScaleReader

try:
    import pyrealsense2 as rs
except Exception:
    rs = None


ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = ROOT.parent
WEB_ROOT = ROOT / "web"
LOG_DIR = ROOT / "logs"
INTAKE_RECORD_DIR = ROOT / "intake_records"
INTAKE_RECORD_SCHEMA = "orbit.intake_record"
INTAKE_RECORD_VERSION = 1

DEFAULT_HOST = os.getenv("ORBIT_WEB_HOST", "0.0.0.0")
DEFAULT_PORT = int(os.getenv("ORBIT_WEB_PORT", "8765"))
DEFAULT_HOMEBOX_URL = os.getenv("HOMEBOX_URL", "http://127.0.0.1:3100")
DEFAULT_OLLAMA_URL = os.getenv("OLLAMA_API_URL", "http://127.0.0.1:11434/api/chat")
DEFAULT_MODEL = os.getenv("OLLAMA_MODEL", "gemma3:4b")
DEFAULT_AI_TARGET = os.getenv("ORBIT_AI_TARGET", "local")
DEFAULT_CLOUD_PROVIDER = os.getenv("ORBIT_CLOUD_PROVIDER", "openai")
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_GEMINI_OPENAI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
LOCAL_CONFIG_PATH = Path(os.getenv("ORBIT_CONFIG_FILE", str(ROOT / "orbit_runtime.local.json")))


def load_local_runtime_config() -> dict:
    try:
        if not LOCAL_CONFIG_PATH.exists():
            return {}
        data = json.loads(LOCAL_CONFIG_PATH.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict) and isinstance(data.get("config"), dict):
            return dict(data["config"])
        if isinstance(data, dict):
            return dict(data)
    except Exception as exc:
        print(f"⚠️ 本地配置读取失败: {exc}")
    return {}


LOCAL_RUNTIME_CONFIG = load_local_runtime_config()


def config_default(key: str, env_names, fallback=""):
    if isinstance(env_names, str):
        env_names = [env_names]
    for name in env_names:
        value = os.getenv(name)
        if value not in {None, ""}:
            return value
    value = LOCAL_RUNTIME_CONFIG.get(key)
    if value not in {None, ""}:
        return str(value)
    return fallback


def now_ms() -> int:
    return int(time.time() * 1000)


def json_dumps(data) -> bytes:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def decode_subprocess_output(raw) -> str:
    if isinstance(raw, str):
        return raw
    if not raw:
        return ""
    encodings = [
        "utf-8-sig",
        "utf-16",
        locale.getpreferredencoding(False),
        "gbk",
        "cp936",
    ]
    seen = set()
    for encoding in encodings:
        key = str(encoding or "").lower()
        if not key or key in seen:
            continue
        seen.add(key)
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def run_powershell_text(command: str, timeout: int = 8) -> str:
    prefix = (
        "[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false);"
        "$OutputEncoding=[System.Text.UTF8Encoding]::new($false);"
    )
    completed = subprocess.run(
        ["powershell", "-NoProfile", "-Command", prefix + command],
        capture_output=True,
        text=False,
        timeout=timeout,
    )
    return decode_subprocess_output(completed.stdout).strip()


def normalize_ollama_base_url(value: str | None) -> str:
    text = str(value or "").strip()
    if not text:
        text = DEFAULT_OLLAMA_URL
    if not re.match(r"^https?://", text, re.I):
        text = f"http://{text}"
    text = text.rstrip("/")
    text = re.sub(r"/api/chat$", "", text, flags=re.I)
    return text.rstrip("/")


def normalize_ollama_chat_url(value: str | None) -> str:
    return f"{normalize_ollama_base_url(value)}/api/chat"


def infer_ai_target_from_ollama_url(value: str | None) -> str:
    base = normalize_ollama_base_url(value)
    return "local" if base in {"http://127.0.0.1:11434", "http://localhost:11434"} else "lan"


def default_cloud_base(provider: str | None) -> str:
    return DEFAULT_GEMINI_OPENAI_BASE_URL if str(provider or "").strip().lower() == "gemini" else DEFAULT_OPENAI_BASE_URL


def normalize_openai_base_url(value: str | None, provider: str | None = None) -> str:
    text = str(value or "").strip() or default_cloud_base(provider)
    if not re.match(r"^https?://", text, re.I):
        text = f"https://{text}"
    text = text.rstrip("/")
    text = re.sub(r"/chat/completions$", "", text, flags=re.I)
    return text.rstrip("/")


def config_bool(value, default: str = "0") -> str:
    if value is None:
        return default
    if isinstance(value, bool):
        return "1" if value else "0"
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on", "启用", "是"}:
        return "1"
    if text in {"0", "false", "no", "off", "禁用", "否"}:
        return "0"
    return default


def startup_credentials(homebox_url, api_base, provider):
    # Environment overrides must not repurpose credentials from the previous
    # workstation configuration. Provider-specific keys stay on their default API.
    legacy = LOCAL_RUNTIME_CONFIG
    same_homebox = str(legacy.get("homebox_url") or "").rstrip("/") == homebox_url
    same_api = (legacy.get("cloud_provider", "openai") == provider and
                normalize_openai_base_url(legacy.get("ai_api_base"), provider) == api_base)
    keys = ("homebox_token", "homebox_username", "homebox_password")
    result = {k: os.getenv(k.upper()) or (legacy.get(k) if same_homebox else "") or "" for k in keys}
    api_key = os.getenv("ORBIT_AI_API_KEY")
    if not api_key and api_base == default_cloud_base(provider):
        api_key = os.getenv("GEMINI_API_KEY" if provider == "gemini" else "OPENAI_API_KEY")
    result["ai_api_key"] = api_key or (legacy.get("ai_api_key") if same_api else "") or ""
    return result


CONFIG_LOCK = threading.Lock()
RUNTIME_CONFIG = {
    "homebox_url": config_default("homebox_url", "HOMEBOX_URL", DEFAULT_HOMEBOX_URL).rstrip("/"),
    "ollama_url": normalize_ollama_chat_url(config_default("ollama_url", "OLLAMA_API_URL", DEFAULT_OLLAMA_URL)),
    "ollama_model": config_default("ollama_model", "OLLAMA_MODEL", DEFAULT_MODEL),
    "ai_target": config_default("ai_target", "ORBIT_AI_TARGET", infer_ai_target_from_ollama_url(config_default("ollama_url", "OLLAMA_API_URL", DEFAULT_OLLAMA_URL))),
    "cloud_provider": config_default("cloud_provider", "ORBIT_CLOUD_PROVIDER", DEFAULT_CLOUD_PROVIDER),
    "ai_api_base": normalize_openai_base_url(
        config_default("ai_api_base", "ORBIT_AI_API_BASE", ""),
        config_default("cloud_provider", "ORBIT_CLOUD_PROVIDER", DEFAULT_CLOUD_PROVIDER),
    ),
    "mode": config_default("mode", "ORBIT_SCAN_MODE", "auto"),
    "num_predict": config_default("num_predict", "OLLAMA_NUM_PREDICT", "192"),
    "image_max_size": config_default("image_max_size", "ORBIT_AI_IMAGE_MAX_SIZE", "0"),
    "scale_port": config_default("scale_port", "SCALE_PORT", "COM9"),
    "scale_baud": config_default("scale_baud", "SCALE_BAUD", "9600"),
    "rfid_port": config_default("rfid_port", "RFID_PORT", ""),
    "aux_camera_enabled": config_default("aux_camera_enabled", "ORBIT_AUX_CAMERA_ENABLED", "1"),
    "aux_camera_index": config_default("aux_camera_index", "ORBIT_AUX_CAMERA_INDEX", "0"),
    "aux_camera_backend": config_default("aux_camera_backend", "ORBIT_AUX_CAMERA_BACKEND", "dshow"),
    "aux_camera_width": config_default("aux_camera_width", "ORBIT_AUX_CAMERA_WIDTH", "1280"),
    "aux_camera_height": config_default("aux_camera_height", "ORBIT_AUX_CAMERA_HEIGHT", "720"),
    "aux_camera_center_crop": config_default("aux_camera_center_crop", "ORBIT_AUX_CAMERA_CENTER_CROP", "1"),
    "aux_camera_auto_exposure": config_default("aux_camera_auto_exposure", "ORBIT_AUX_CAMERA_AUTO_EXPOSURE", "1"),
    "aux_camera_warmup_seconds": config_default("aux_camera_warmup_seconds", "ORBIT_AUX_CAMERA_WARMUP_SECONDS", "1.2"),
    "print_pet_labels": config_default("print_pet_labels", "ORBIT_PRINT_LABELS", "1"),
    "write_rfid_tags": config_default("write_rfid_tags", "ORBIT_WRITE_RFID", "1"),
}
RUNTIME_CONFIG.update(startup_credentials(
    RUNTIME_CONFIG["homebox_url"], RUNTIME_CONFIG["ai_api_base"], RUNTIME_CONFIG["cloud_provider"]
))


def config_snapshot() -> dict:
    with CONFIG_LOCK:
        return dict(RUNTIME_CONFIG)


def public_config(config: dict | None = None) -> dict:
    config = dict(config or config_snapshot())
    return {
        "homebox_url": config.get("homebox_url", DEFAULT_HOMEBOX_URL),
        "homebox_username": config.get("homebox_username", ""),
        "homebox_has_token": bool(config.get("homebox_token")),
        "homebox_has_password": bool(config.get("homebox_password")),
        "ollama_url": config.get("ollama_url", DEFAULT_OLLAMA_URL),
        "ollama_model": config.get("ollama_model", DEFAULT_MODEL),
        "ai_target": config.get("ai_target", infer_ai_target_from_ollama_url(config.get("ollama_url", DEFAULT_OLLAMA_URL))),
        "cloud_provider": config.get("cloud_provider", DEFAULT_CLOUD_PROVIDER),
        "ai_api_base": config.get("ai_api_base", default_cloud_base(config.get("cloud_provider"))),
        "ai_has_api_key": bool(config.get("ai_api_key")),
        "mode": config.get("mode", "auto"),
        "num_predict": config.get("num_predict", "192"),
        "image_max_size": config.get("image_max_size", "0"),
        "scale_port": config.get("scale_port", "COM9"),
        "scale_baud": config.get("scale_baud", "9600"),
        "rfid_port": config.get("rfid_port", ""),
        "aux_camera_enabled": config.get("aux_camera_enabled", "1"),
        "aux_camera_index": config.get("aux_camera_index", "0"),
        "aux_camera_backend": config.get("aux_camera_backend", "dshow"),
        "aux_camera_width": config.get("aux_camera_width", "1280"),
        "aux_camera_height": config.get("aux_camera_height", "720"),
        "aux_camera_center_crop": config.get("aux_camera_center_crop", "1"),
        "aux_camera_auto_exposure": config.get("aux_camera_auto_exposure", "1"),
        "aux_camera_warmup_seconds": config.get("aux_camera_warmup_seconds", "1.2"),
        "print_pet_labels": config.get("print_pet_labels", "1"),
        "write_rfid_tags": config.get("write_rfid_tags", "1"),
    }


def save_local_runtime_config(config: dict) -> None:
    try:
        secrets = {"homebox_password", "homebox_token", "ai_api_key"}
        # A legacy credential must never be associated with a new endpoint on restart.
        legacy = dict(LOCAL_RUNTIME_CONFIG)
        for k in secrets:
            endpoint = "ai_api_base" if k == "ai_api_key" else "homebox_url"
            provider_changed = k == "ai_api_key" and legacy.get("cloud_provider", "openai") != config["cloud_provider"]
            if provider_changed or legacy.get(endpoint) != config.get(endpoint):
                legacy.pop(k, None)
        LOCAL_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema": "orbit.runtime_config",
            "version": 1,
            "updated_at": now_ms(),
            # Do not copy process credentials to disk. Preserve only existing legacy keys.
            "config": {key: (legacy.get(key) if key in secrets else config.get(key, ""))
                       for key in RUNTIME_CONFIG if key not in secrets or key in legacy},
        }
        tmp_path = LOCAL_CONFIG_PATH.with_name(f"{LOCAL_CONFIG_PATH.name}.tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_path, LOCAL_CONFIG_PATH)
        LOCAL_RUNTIME_CONFIG.clear()
        LOCAL_RUNTIME_CONFIG.update(payload["config"])
    except Exception as exc:
        print(f"⚠️ 本地配置保存失败: {exc}")


def runtime_homebox_client(timeout: int = 20) -> HomeboxClient:
    config = config_snapshot()
    return HomeboxClient(
        config.get("homebox_url", DEFAULT_HOMEBOX_URL),
        token=config.get("homebox_token"),
        username=config.get("homebox_username"),
        password=config.get("homebox_password"),
        timeout=timeout,
    )


def list_openai_compatible_models(provider: str, base_url: str, api_key: str, timeout: int = 5) -> dict:
    provider = (provider or "openai").strip().lower()
    base = normalize_openai_base_url(base_url, provider)
    result = {"ok": False, "provider": provider, "base_url": base, "models": [], "ps": "", "message": ""}
    if not api_key:
        result["message"] = "未配置云端 API Key"
        return result
    try:
        response = requests.get(
            f"{base}/models",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
        )
        response.raise_for_status()
        data = response.json()
        rows = data.get("data") or data.get("models") or []
        models = []
        for row in rows:
            if isinstance(row, dict):
                name = row.get("id") or row.get("name")
            else:
                name = str(row)
            if name:
                models.append(str(name))
        result["models"] = sorted(set(models), key=str.lower)
        result["ok"] = True
        result["ps"] = "云端模型列表已读取"
    except Exception as exc:
        result["message"] = f"读取云端模型列表失败: {exc}"
    return result


def update_runtime_config(payload: dict) -> tuple[dict, bool]:
    previous = config_snapshot()
    updates = {}

    mode = str(payload.get("mode") or "").strip()
    if mode in {"scale", "auto", "macro", "full", "furniture"}:
        updates["mode"] = mode

    homebox_url = str(payload.get("homebox_url") or "").strip().rstrip("/")
    if homebox_url:
        if not re.match(r"^https?://", homebox_url, re.I):
            homebox_url = f"http://{homebox_url}"
        updates["homebox_url"] = homebox_url.rstrip("/")

    homebox_username = str(payload.get("homebox_username") or "").strip()
    if homebox_username:
        updates["homebox_username"] = homebox_username

    homebox_password = str(payload.get("homebox_password") or "")
    if homebox_password:
        updates["homebox_password"] = homebox_password

    homebox_token = str(payload.get("homebox_token") or "").strip()
    if homebox_token:
        updates["homebox_token"] = homebox_token

    ai_target = str(payload.get("ai_target") or "").strip().lower()
    if ai_target in {"local", "lan", "cloud"}:
        updates["ai_target"] = ai_target

    cloud_provider = str(payload.get("cloud_provider") or payload.get("ai_provider") or "").strip().lower()
    if cloud_provider in {"openai", "gemini"}:
        updates["cloud_provider"] = cloud_provider

    active_cloud_provider = updates.get("cloud_provider") or previous.get("cloud_provider") or DEFAULT_CLOUD_PROVIDER
    ai_api_base = str(payload.get("ai_api_base") or "").strip()
    if ai_api_base:
        updates["ai_api_base"] = normalize_openai_base_url(ai_api_base, active_cloud_provider)

    ai_api_key = str(payload.get("ai_api_key") or "").strip()
    if ai_api_key:
        updates["ai_api_key"] = ai_api_key

    ollama_url = str(payload.get("ollama_url") or "").strip()
    if ollama_url:
        updates["ollama_url"] = normalize_ollama_chat_url(ollama_url)

    model = str(payload.get("ollama_model") or payload.get("model") or "").strip()
    if model:
        updates["ollama_model"] = model

    for key in ("num_predict", "image_max_size", "scale_baud", "aux_camera_width", "aux_camera_height"):
        if payload.get(key) is None:
            continue
        try:
            value = max(0, int(float(payload.get(key))))
        except (TypeError, ValueError):
            continue
        if key == "scale_baud" and value <= 0:
            continue
        updates[key] = str(value)

    scale_port = str(payload.get("scale_port") or "").strip()
    if scale_port:
        updates["scale_port"] = scale_port

    rfid_port = str(payload.get("rfid_port") or "").strip()
    if rfid_port:
        updates["rfid_port"] = rfid_port

    aux_index = str(payload.get("aux_camera_index") or "").strip()
    if aux_index:
        updates["aux_camera_index"] = aux_index

    aux_backend = str(payload.get("aux_camera_backend") or "").strip().lower()
    if aux_backend in {"auto", "dshow", "msmf", "any"}:
        updates["aux_camera_backend"] = aux_backend

    if payload.get("aux_camera_center_crop") is not None:
        try:
            updates["aux_camera_center_crop"] = str(min(1.0, max(0.35, float(payload.get("aux_camera_center_crop")))))
        except (TypeError, ValueError):
            pass

    if payload.get("aux_camera_warmup_seconds") is not None:
        try:
            updates["aux_camera_warmup_seconds"] = str(min(5.0, max(0.0, float(payload.get("aux_camera_warmup_seconds")))))
        except (TypeError, ValueError):
            pass

    for key, default in (
        ("aux_camera_enabled", "1"),
        ("aux_camera_auto_exposure", "1"),
        ("print_pet_labels", "1"),
        ("write_rfid_tags", "1"),
    ):
        if key in payload:
            updates[key] = config_bool(payload.get(key), previous.get(key, default))

    if updates.get("homebox_url", previous["homebox_url"]) != previous["homebox_url"]:
        for k in ("homebox_token", "homebox_password", "homebox_username"):
            updates.setdefault(k, "")
    if any(updates.get(k, previous[k]) != previous[k] for k in ("ai_api_base", "cloud_provider")):
        updates.setdefault("ai_api_key", "")
    with CONFIG_LOCK:
        RUNTIME_CONFIG.update(updates)
        current = dict(RUNTIME_CONFIG)

    # Subprocesses use an explicit snapshot. Never mutate credentials in the
    # parent environment or implicitly route an old secret to a new URL.
    save_local_runtime_config(current)

    scale_changed = (
        previous.get("scale_port") != current.get("scale_port")
        or previous.get("scale_baud") != current.get("scale_baud")
    )
    return current, scale_changed


def base_env() -> dict:
    env = os.environ.copy()
    for key in ("HOMEBOX_TOKEN", "HOMEBOX_PASSWORD", "HOMEBOX_USERNAME", "ORBIT_AI_API_KEY",
                "OPENAI_API_KEY", "GEMINI_API_KEY"):
        env.pop(key, None)
    config = config_snapshot()
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUNBUFFERED", "1")
    env["HOMEBOX_URL"] = config["homebox_url"]
    if config.get("homebox_token"):
        env["HOMEBOX_TOKEN"] = config["homebox_token"]
    if config.get("homebox_username"):
        env["HOMEBOX_USERNAME"] = config["homebox_username"]
    if config.get("homebox_password"):
        env["HOMEBOX_PASSWORD"] = config["homebox_password"]
    env["ORBIT_AI_TARGET"] = config["ai_target"]
    env["ORBIT_CLOUD_PROVIDER"] = config["cloud_provider"]
    env["ORBIT_AI_PROVIDER"] = "ollama" if config["ai_target"] in {"local", "lan"} else config["cloud_provider"]
    env["ORBIT_AI_API_BASE"] = config["ai_api_base"]
    if config.get("ai_api_key"):
        env["ORBIT_AI_API_KEY"] = config["ai_api_key"]
    env["OLLAMA_API_URL"] = config["ollama_url"]
    env["OLLAMA_MODEL"] = config["ollama_model"]
    env.setdefault("OLLAMA_NUM_GPU", "36")
    env.setdefault("OLLAMA_NUM_CTX", "2048")
    env["OLLAMA_NUM_PREDICT"] = config["num_predict"]
    env.setdefault("OLLAMA_TIMEOUT", "150")
    env.setdefault("OLLAMA_KEEP_ALIVE", "15m")
    env["ORBIT_SCAN_MODE"] = config["mode"]
    env.setdefault("ORBIT_SCALE_AI_ROTATE", "180")
    env.setdefault("ORBIT_SEGMENT_MAX_SIZE", "960")
    env.setdefault("ORBIT_EXPOSURE_RETRY", "1")
    env.setdefault("ORBIT_AI_ENHANCE", "1")
    env.setdefault("ORBIT_AI_COMPOSITE_VIEW", "0")
    env["ORBIT_AI_IMAGE_MAX_SIZE"] = config["image_max_size"]
    env.setdefault("ORBIT_AI_IMAGE_JPEG_QUALITY", "80")
    env.setdefault("ORBIT_EXPOSURE_ROI", "0")
    env["SCALE_PORT"] = config["scale_port"]
    env["SCALE_BAUD"] = config["scale_baud"]
    env["RFID_PORT"] = config["rfid_port"]
    env["ORBIT_AUX_CAMERA_ENABLED"] = config["aux_camera_enabled"]
    env["ORBIT_AUX_CAMERA_INDEX"] = config["aux_camera_index"]
    env["ORBIT_AUX_CAMERA_BACKEND"] = config["aux_camera_backend"]
    env["ORBIT_AUX_CAMERA_WIDTH"] = config["aux_camera_width"]
    env["ORBIT_AUX_CAMERA_HEIGHT"] = config["aux_camera_height"]
    env["ORBIT_AUX_CAMERA_CENTER_CROP"] = config["aux_camera_center_crop"]
    env["ORBIT_AUX_CAMERA_AUTO_EXPOSURE"] = config["aux_camera_auto_exposure"]
    env["ORBIT_AUX_CAMERA_WARMUP_SECONDS"] = config["aux_camera_warmup_seconds"]
    env.setdefault("ORBIT_AUX_RECAPTURE_ON_SELECTION", "0")
    env["ORBIT_PRINT_LABELS"] = config["print_pet_labels"]
    env["ORBIT_WRITE_RFID"] = config["write_rfid_tags"]
    return env


def stable_weight(status):
    timestamp = status.get("updated_at")
    if not (status.get("connected") and status.get("stable") and timestamp
            and 0 <= now_ms() - timestamp <= 2000):
        return None
    value = status.get("weight_g")
    return value if value is not None and math.isfinite(value) and value > 0 else None


class ScaleMonitor:
    def __init__(self):
        self.lock = threading.Lock()
        self.reader = None
        self.running = False
        self.thread = None
        self.recent = []
        self.state = {
            "connected": False,
            "port": os.getenv("SCALE_PORT", "auto"),
            "weight_g": None,
            "stable": False,
            "raw": "",
            "updated_at": None,
            "error": None,
        }

    def start(self):
        self.running = True
        self.thread = threading.Thread(target=self._loop, name="scale-monitor", daemon=True)
        self.thread.start()

    def stop(self):
        self.running = False
        if self.reader:
            try:
                self.reader.close()
            except Exception:
                pass

    def reconfigure(self):
        with self.lock:
            self.recent = []
            self.state.update(
                {
                    "connected": False,
                    "port": config_snapshot().get("scale_port", "auto"),
                    "weight_g": None,
                    "stable": False,
                    "raw": "",
                    "updated_at": now_ms(),
                    "error": "串口配置已更新，正在重连",
                }
            )
        if self.reader:
            try:
                self.reader.close()
            except Exception:
                pass
            self.reader = None

    def snapshot(self):
        with self.lock:
            status = dict(self.state)
            if not status["connected"] or now_ms() - (status["updated_at"] or 0) > 2000:
                status.update(weight_g=None, stable=False)
            return status

    def _set_state(self, **kwargs):
        with self.lock:
            self.state.update(kwargs)

    def _open_reader(self):
        config = config_snapshot()
        port = config.get("scale_port") or os.getenv("SCALE_PORT", "auto")
        baud = int(config.get("scale_baud") or os.getenv("SCALE_BAUD", "9600"))
        self.reader = ElectronicScaleReader(port=port, baudrate=baud, timeout=0.25)
        self._set_state(connected=True, port=self.reader.port, error=None)

    def _loop(self):
        while self.running:
            try:
                if self.reader is None:
                    self._open_reader()

                reading = self.reader.read_once()
                if reading is None:
                    continue

                t = time.time()
                self.recent.append((t, reading.weight_g))
                self.recent = [(ts, w) for ts, w in self.recent if t - ts <= 1.6]
                stable = False
                if len(self.recent) >= 4:
                    weights = [w for _, w in self.recent[-6:]]
                    stable = max(weights) - min(weights) <= float(os.getenv("SCALE_STABLE_TOLERANCE_G", "0.35"))

                self._set_state(
                    connected=True,
                    port=self.reader.port,
                    weight_g=reading.weight_g,
                    stable=bool(reading.stable or (stable and not re.search(
                        r"\bUS\b|\bU\b|不稳定", reading.raw, re.I))),
                    raw=reading.raw,
                    updated_at=now_ms(),
                    error=None,
                )
            except Exception as exc:
                self.recent = []
                self._set_state(connected=False, stable=False, weight_g=None, error=str(exc), updated_at=now_ms())
                if self.reader:
                    try:
                        self.reader.close()
                    except Exception:
                        pass
                    self.reader = None
                time.sleep(2.0)


class Conflict(ValueError):
    """A request no longer refers to the active capture or pending revision."""


def exclusive(method):
    """Serialize mutations without blocking status polling or queueing stale clicks."""
    @wraps(method)
    def guarded(self, *args, **kwargs):
        if not self.operation_lock.acquire(blocking=False):
            raise Conflict("工作台正忙，请刷新并核对当前物品")
        try:
            with self.lock:
                if self.task and self.task.get("running"):
                    raise Conflict("采集任务尚未结束")
            return method(self, *args, **kwargs)
        finally:
            self.operation_lock.release()
    return guarded


_reader_lock = threading.Lock()
_reader_owner = {}


@contextmanager
def reader_session(port, baud):
    if not _reader_lock.acquire(blocking=False):
        raise E710Error("本服务正在使用读头，请等当前操作结束")
    try:
        _reader_owner.update(pid=os.getpid(), port=port, started_at=now_ms())
        with E710Reader(port=port, baudrate=baud) as reader:
            yield reader
    finally:
        _reader_owner.clear()
        _reader_lock.release()


def local_artifact(name, suffix):
    if not name or Path(name).name != name or not name.lower().endswith(suffix):
        raise ValueError("采集文件名或类型无效")
    path = (LOG_DIR / name).resolve()
    if path.parent != LOG_DIR.resolve() or not path.is_file() or not path.stat().st_size:
        raise ValueError(f"采集文件缺失或为空 {name}")
    return path


class TaskRunner:
    def __init__(self):
        self.lock = threading.RLock()
        self.operation_lock = threading.RLock()
        self.task = None
        self.capture = None
        self._result = None
        self.process = None
        self.pending_item = None

    def _timeout_for_action(self, action: str) -> int:
        defaults = {
            "capture": 75,
            "scan": 190,
            "identify_selection": 190,
            "diagnose": 120,
            "ollama_restart": 25,
        }
        env_key = f"ORBIT_{action.upper()}_TIMEOUT_SECONDS"
        raw = os.getenv(env_key) or os.getenv("ORBIT_TASK_TIMEOUT_SECONDS") or str(defaults.get(action, 210))
        try:
            return max(10, int(float(raw)))
        except ValueError:
            return defaults.get(action, 210)

    def snapshot(self):
        with self.lock:
            if not self.task:
                return {"running": False, "pending_item": deepcopy(self.pending_item)}
            data = dict(self.task)
            data["logs"] = list(self.task.get("logs", []))[-220:]
            data["pending_item"] = self.pending_item
            return deepcopy(data)

    def _checkout(self, request):
        with self.lock:
            p = self.pending_item
            if not p or not request or (
                request.get("pending_id") != p["id"]
                or request.get("operation_id") != p["operation_id"]
                or request.get("revision") != p["revision"]
                or str(request.get("committed_item_id")) != str((p.get("committed_item") or {}).get("id") or "")
            ):
                raise Conflict("待办已变化，请刷新并重新核对物品和编号")
            return deepcopy(p)

    def _activate(self, pending):
        # Re-importing a saved operation must invalidate old tabs, even after a restart.
        pending["revision"] = uuid.uuid4().int >> 80
        pending["operation_id"] = pending.get("operation_id") or "intake:" + str(
            pending.get("capture_id") or pending["id"]
        )
        self.pending_item = pending

    def _archive_previous(self):
        if self.pending_item and not self.pending_item.get("committed_item"):
            self._write_intake_record(self.pending_item, "previous_draft")

    @exclusive
    def start(self, action: str, payload: dict, scale_status: dict):
        with self.lock:
            acquiring = action in {"capture", "scan", "identify_selection"}
            capture_id = uuid.uuid4().hex if acquiring else None
            payload = dict(payload)
            payload["new_capture_id"] = capture_id
            if action == "identify_selection":
                if self.pending_item:
                    current_draft = self._checkout(payload)
                    if current_draft.get("committed_item") or current_draft.get("commit_operation"):
                        raise Conflict("本件已进入建档流程，请续作或重新拍摄下一件")
                c = self.capture
                if not c or c["capture_id"] != payload.get("capture_id") or c["instance_id"] != HomeboxClient.instance_id_for(config_snapshot()["homebox_url"]):
                    raise Conflict("采集已过期，请重新拍摄")
                payload["mode"] = c["mode"]
                if payload.get("reexpose", True) and c["weight_g"] is not None:
                    current = stable_weight(scale_status)
                    if current is None or abs(current - c["weight_g"]) > float(os.getenv("SCALE_STABLE_TOLERANCE_G", "0.35")):
                        raise Conflict("秤值已变化或失效，请核对实物后重新拍照")
            command, label = self._build_command(action, payload, scale_status)
            if not command:
                return False, "未知动作"
            timeout_seconds = self._timeout_for_action(action)

            request_selection = self._selection_from_payload(payload.get("bbox")) if action == "identify_selection" else None
            if acquiring:
                self._archive_previous()
                self.pending_item = None
                self.capture = None
            self._result = None
            self.task = {
                "id": uuid.uuid4().hex,
                "capture_id": capture_id,
                "source_capture_id": payload.get("capture_id") if action == "identify_selection" else None,
                "mode": payload.get("mode") or config_snapshot().get("mode") or "auto",
                "instance_id": HomeboxClient.instance_id_for(config_snapshot()["homebox_url"]),
                "weight_g": payload.get("frozen_weight"),
                "weight_at": payload.get("weight_at"),
                "action": action,
                "label": label,
                "timeout_seconds": timeout_seconds,
                "timed_out": False,
                "running": True,
                "returncode": None,
                "started_at": now_ms(),
                "finished_at": None,
                "logs": [],
                "latest_image": None,
                "latest_aux_image": None,
                "latest_result": None,
                "latest_selection": request_selection,
                "request_selection": request_selection,
                "error": None,
            }

            thread = threading.Thread(
                target=self._run_process,
                args=(command, timeout_seconds, base_env()),
                name=f"task-{action}",
                daemon=True,
            )
            thread.start()
            return True, self.task["id"]

    def cancel(self, request):
        with self.lock:
            if not self.task or self.task["id"] != request.get("task_id"):
                raise Conflict("任务已变化")
            proc = self.process
            if self.task and not self.task.get("running"):
                return True, "已回收卡住任务状态"
        if not proc or proc.poll() is not None:
            return False, "没有正在运行的任务"
        self._terminate_process_tree(proc)
        return True, "已请求取消"

    def _build_command(self, action: str, payload: dict, scale_status: dict):
        python = sys.executable
        main_py = str(ROOT / "main.py")
        config = config_snapshot()
        mode = payload.get("mode") or config.get("mode") or "auto"
        model = payload.get("model") or payload.get("ollama_model") or config.get("ollama_model") or DEFAULT_MODEL
        num_predict = str(payload.get("num_predict") or config.get("num_predict") or "192")
        homebox_url = str(payload.get("homebox_url") or config.get("homebox_url") or DEFAULT_HOMEBOX_URL).rstrip("/")
        ollama_url = normalize_ollama_chat_url(payload.get("ollama_url") or config.get("ollama_url") or DEFAULT_OLLAMA_URL)
        ai_target = str(payload.get("ai_target") or config.get("ai_target") or DEFAULT_AI_TARGET).strip().lower()
        cloud_provider = str(payload.get("cloud_provider") or config.get("cloud_provider") or DEFAULT_CLOUD_PROVIDER).strip().lower()
        ai_provider = "ollama" if ai_target in {"local", "lan"} else cloud_provider
        ai_api_base = normalize_openai_base_url(payload.get("ai_api_base") or config.get("ai_api_base"), cloud_provider)
        image_max_size = str(
            payload.get("image_max_size")
            if payload.get("image_max_size") is not None
            else config.get("image_max_size", "0")
        )
        common = [
            "--homebox-url",
            homebox_url,
            "--mode",
            mode,
            "--ollama-url",
            ollama_url,
            "--ollama-model",
            model,
            "--ai-provider",
            ai_provider,
            "--ai-api-base",
            ai_api_base,
            "--ollama-num-gpu",
            os.getenv("OLLAMA_NUM_GPU", "36"),
            "--ollama-num-ctx",
            os.getenv("OLLAMA_NUM_CTX", "2048"),
            "--ollama-num-predict",
            num_predict,
            "--ollama-timeout",
            os.getenv("OLLAMA_TIMEOUT", "150"),
            "--ai-image-max-size",
            image_max_size,
        ]

        if action in {"capture", "scan", "identify_selection"}:
            weight = stable_weight(scale_status)
            payload["weight_at"] = scale_status.get("updated_at") if weight is not None else None
            if action == "identify_selection":
                source = self.capture
                if not source or source["capture_id"] != payload.get("capture_id"):
                    raise Conflict("采集已过期")
                # Ignore client file names. Only the verified full-frame capture can be selected.
                bbox = self._selection_from_payload(payload.get("bbox"))
                if not bbox:
                    raise ValueError("缺少有效选框")
                weight = source["weight_g"]
                payload["weight_at"] = source["weight_at"]
                subcommand = "identify-selection-live" if payload.get("reexpose", True) else "identify-image"
                common.extend(["--source-capture-id", source["capture_id"],
                               "--image", str(local_artifact(source["latest_image"], ".jpg")),
                               "--measurement-json", str(local_artifact(source["latest_result"], ".json")),
                               "--bbox", ",".join(str(bbox[k]) for k in "xywh")])
                if source.get("latest_aux_image"):
                    common.extend(["--aux-image", str(local_artifact(source["latest_aux_image"], ".jpg"))])
            else:
                subcommand = "capture" if action == "capture" else "scan-once"
            payload["frozen_weight"] = weight
            common.extend(["--capture-id", payload["new_capture_id"], "--dry-run"])
            if weight is not None:
                common.extend(["--weight-g", str(weight), "--weight-at", str(payload["weight_at"])])
            return [python, main_py, subcommand, *common], "主相机拍照" if action == "capture" else "识别物品"

        if action == "diagnose":
            return [python, main_py, "diagnose", "--dry-run", *common], "系统诊断"

        if action == "ollama_restart":
            script = str(ROOT / "start_ollama_vulkan.ps1")
            return [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                script,
                "-Restart",
            ], "重启 Ollama"

        return None, None

    def _append_log(self, line: str):
        with self.lock:
            if not self.task:
                return
            self.task.setdefault("logs", []).append(line.rstrip())
            self.task["logs"] = self.task["logs"][-260:]
            if line.startswith("ORBIT_RESULT "):
                if self._result is not None:
                    self._result = {}
                    return
                try:
                    self._result = json.loads(line[len("ORBIT_RESULT "):])
                except ValueError:
                    self._result = {}

    def _finish_capture(self):
        result = self._result
        task = self.task
        if not isinstance(result, dict) or not result.get("ok") or result.get("capture_id") != task["capture_id"]:
            raise ValueError("缺少有效的采集回执或采集 ID 不一致")
        path = local_artifact(result.get("result_name"), ".json")
        image = local_artifact(result.get("image_name"), ".jpg")
        data = json.loads(path.read_text(encoding="utf-8"))
        measurement = data.get("measurement") or {}
        if any(measurement.get(k) != task.get(k) for k in ("mode", "weight_g", "weight_at")):
            raise ValueError("采集模式或称重快照不一致")
        if data.get("source_capture_id") != task.get("source_capture_id"):
            raise ValueError("采集来源已变化")
        if data.get("instance_id") != task["instance_id"]:
            raise ValueError("采集所属实例不一致")
        if data.get("capture_id") != task["capture_id"] or not data.get("image"):
            raise ValueError("采集结果与任务不匹配")
        original = measurement.get("source_image") or data["image"]
        aux = measurement.get("aux_image")
        if Path(original).name != image.name or (Path(aux).name if aux else None) != result.get("aux_image_name"):
            raise ValueError("采集图像和回执不匹配")
        self._verify_capture_files(path, data)
        if task["action"] != "capture":
            if not isinstance(data.get("ai"), dict) or not data["ai"].get("name"):
                raise ValueError("识别结果为空")
            pending = self._pending_from_result_path(path)
            pending["weight_at"] = task["weight_at"]
            pending["instance_id"] = task["instance_id"]
            self._activate(pending)
        task.update(latest_image=image.name, latest_result=path.name,
                    latest_aux_image=result.get("aux_image_name"),
                    latest_selection=self._selection_from_result(path) or task["request_selection"])
        self.capture = {k: task[k] for k in ("capture_id", "mode", "instance_id", "latest_image", "latest_result",
                                              "latest_aux_image", "weight_g", "weight_at")}

    def _selection_from_payload(self, bbox):
        if not isinstance(bbox, dict):
            return None
        try:
            x = float(bbox.get("x"))
            y = float(bbox.get("y"))
            w = float(bbox.get("w"))
            h = float(bbox.get("h"))
        except (TypeError, ValueError):
            return None
        if not all(math.isfinite(v) for v in (x, y, w, h)) or w <= 0 or h <= 0:
            return None
        x = max(0.0, min(1.0, x))
        y = max(0.0, min(1.0, y))
        w, h = min(1.0 - x, w), min(1.0 - y, h)
        if w <= 0 or h <= 0:
            return None
        return {"x": x, "y": y, "w": w, "h": h, "source": "manual"}

    def _selection_from_result(self, result_path: Path):
        try:
            if not result_path.exists():
                result_path = LOG_DIR / result_path.name
            data = json.loads(result_path.read_text(encoding="utf-8"))
            bbox = (data.get("measurement") or {}).get("selection_bbox")
            if not isinstance(bbox, dict) or not bbox:
                return None
            image_w = float(bbox.get("image_w") or 0)
            image_h = float(bbox.get("image_h") or 0)
            x = float(bbox.get("x") or 0)
            y = float(bbox.get("y") or 0)
            w = float(bbox.get("w") or 1)
            h = float(bbox.get("h") or 1)
            if bbox.get("units") != "pixels" and x <= 1 and y <= 1 and w <= 1 and h <= 1:
                return {
                    "x": max(0.0, min(1.0, x)),
                    "y": max(0.0, min(1.0, y)),
                    "w": max(0.01, min(1.0, w)),
                    "h": max(0.01, min(1.0, h)),
                    "source": bbox.get("source") or "manual",
                }
            if image_w <= 0 or image_h <= 0:
                return None
            return {
                "x": max(0.0, min(1.0, x / image_w)),
                "y": max(0.0, min(1.0, y / image_h)),
                "w": max(1 / image_w, min(1.0, w / image_w)),
                "h": max(1 / image_h, min(1.0, h / image_h)),
                "source": bbox.get("source") or "auto",
            }
        except Exception as exc:
            self.task.setdefault("logs", []).append(f"selection parse failed: {exc}")
            return None

    def _terminate_process_tree(self, proc):
        if not proc or proc.poll() is not None:
            return
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True,
                    text=True,
                    timeout=8,
                )
            else:
                proc.kill()
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def _run_process(self, command, timeout_seconds, env):
        timed_out = False
        try:
            with subprocess.Popen(
                command,
                cwd=str(PROJECT_ROOT),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            ) as proc:
                with self.lock:
                    self.process = proc
                    self.task["pid"] = proc.pid

                lines = queue.Queue()

                def read_output():
                    try:
                        for line in proc.stdout or []:
                            lines.put(line)
                    finally:
                        lines.put(None)

                reader = threading.Thread(target=read_output, name="task-output-reader", daemon=True)
                reader.start()
                start_t = time.monotonic()
                reader_done = False

                while proc.poll() is None:
                    while True:
                        try:
                            item = lines.get_nowait()
                        except queue.Empty:
                            break
                        if item is None:
                            reader_done = True
                        else:
                            self._append_log(item)

                    if timeout_seconds and time.monotonic() - start_t > timeout_seconds:
                        timed_out = True
                        self._append_log(f"⏱️ 任务超过 {timeout_seconds}s 未完成，已自动终止。")
                        self._terminate_process_tree(proc)
                        break

                    time.sleep(0.1)

                try:
                    returncode = proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    self._terminate_process_tree(proc)
                    returncode = -9

                drain_deadline = time.monotonic() + 2.0
                while time.monotonic() < drain_deadline and not reader_done:
                    try:
                        item = lines.get(timeout=0.1)
                    except queue.Empty:
                        continue
                    if item is None:
                        reader_done = True
                    else:
                        self._append_log(item)

            with self.lock:
                self.task["timed_out"] = timed_out
                self.task["returncode"] = -9 if timed_out else returncode
                if timed_out:
                    self.task["error"] = f"任务超过 {timeout_seconds}s 自动终止"
                elif returncode:
                    receipt = self._result if isinstance(self._result, dict) else {}
                    self.task["error"] = receipt.get("error") or f"任务失败，退出码 {returncode}"
                elif self.task.get("capture_id"):
                    self._finish_capture()
        except Exception as exc:
            with self.lock:
                self.task.update(returncode=-1, error=str(exc))
        finally:
            # Only the owner finishes the task, after stdout and the manifest have been checked.
            with self.lock:
                self.task.update(running=False, finished_at=now_ms())
                self.process = None

    @staticmethod
    def _verify_capture_files(path, data):
        if not data.get("capture_id") or path.name != f"orbit_scan_{data['capture_id']}.json":
            raise ValueError("采集文件名与 ID 不一致")
        measurement = data.get("measurement") or {}
        original = measurement.get("source_image") or data.get("image")
        aux = measurement.get("aux_image")
        for file, key in ((original, "source_sha256"), (data["image"], "image_sha256"), (aux, "aux_sha256")):
            if file:
                actual = local_artifact(Path(file).name, ".jpg")
                if (actual != Path(file).resolve() or cv2.imread(str(actual)) is None
                        or hashlib.sha256(actual.read_bytes()).hexdigest() != data.get(key)):
                    raise ValueError("采集图片无效")

    def _pending_from_result_path(self, result_path: Path, verify=False):
        try:
            data = json.loads(result_path.read_text(encoding="utf-8"))
        except Exception as exc:
            if self.task:
                self.task.setdefault("logs", []).append(f"pending result parse failed: {exc}")
            return None

        if not data.get("image"):
            return None
        if verify:
            if data.get("instance_id") != HomeboxClient.instance_id_for(config_snapshot()["homebox_url"]):
                raise ValueError("请在原 Homebox 实例下导入采集清单")
            self._verify_capture_files(result_path, data)
        image_path = local_artifact(Path(data["image"]).name, ".jpg")

        ai = data.get("ai") or {}
        measurement = data.get("measurement") or {}
        source_image_path = Path(measurement.get("source_image") or "")
        if not source_image_path.is_file():
            source_image_path = image_path
        return {
            "id": result_path.stem,
            "capture_id": data.get("capture_id"),
            "instance_id": data.get("instance_id") or HomeboxClient.instance_id_for(config_snapshot()["homebox_url"]),
            "image_sha256": data.get("image_sha256"),
            "raw_measurement": deepcopy(measurement),
            "suggestion": deepcopy(ai),
            "result_name": result_path.name,
            "result_path": str(result_path),
            "image_name": image_path.name if image_path else None,
            "image_path": str(image_path) if image_path else None,
            "source_image_name": source_image_path.name if source_image_path else None,
            "source_image_path": str(source_image_path) if source_image_path else None,
            "aux_image_name": Path(measurement.get("aux_image") or "").name if measurement.get("aux_image") else None,
            "aux_image_path": measurement.get("aux_image"),
            "ai": ai,
            "measurement": measurement,
            "editable": {
                "name": ai.get("name") or "",
                "category": ai.get("category") or "",
                "manufacturer": ai.get("manufacturer") or "",
                "model": ai.get("model") or "",
                "asset_code": "",
                "quantity": ai.get("quantity") or 1,
                "tags": ", ".join([str(t) for t in (ai.get("tags") or [])]),
                "suggested_location": ai.get("suggested_location") or "",
                "description": ai.get("description") or "",
                "reasoning": ai.get("reasoning") or "",
                "size": ai.get("size") or "",
                "width_mm": measurement.get("width_mm") if measurement.get("measurement_reliable") is not False else None,
                "height_mm": measurement.get("height_mm") if measurement.get("measurement_reliable") is not False else None,
                "weight_g": measurement.get("weight_g"),
            },
            "created_at": now_ms(),
        }

    @exclusive
    def load_pending_from_result(self, result_name):
        result_path = local_artifact(result_name, ".json")
        pending = self._pending_from_result_path(result_path, verify=True)
        if not pending or not pending["ai"].get("name"):
            raise ValueError("缺少识别结果")
        self._replace_pending(pending, "载入识别结果")
        return True, f"已载入待确认物品 {pending['id']}"

    @exclusive
    def discard_pending(self, request):
        self._checkout(request)
        with self.lock:
            self.pending_item = self.task = self.capture = None
        return True, "已清除待确认物品"

    def _publish(self, pending, reason):
        """Save this exact snapshot, never whichever item was last polled."""
        pending["revision"] += 1
        try:
            record, path = self._write_intake_record(pending, reason)
            pending["intake_record"] = {"path": str(path), "name": path.name,
                                        "record_id": record["record_id"], "reason": reason}
            message = f"记录已保存 {path.name}"
        except OSError as exc:
            message = f"本地记录保存失败，请手动保存。{exc}"
        with self.lock:
            self.pending_item = deepcopy(pending)
        return message

    @exclusive
    def commit_pending(self, edited):
        pending = self._checkout(edited)
        if pending.get("committed_item"):
            raise Conflict("此物品已入库")
        client = runtime_homebox_client()
        if not client.authenticated:
            raise ValueError("请先登录 Homebox")
        if pending.get("instance_id") and pending["instance_id"] != client.instance_id:
            raise Conflict("Homebox 实例已变更，请核对原工作站配置")
        image = None
        if (pending.get("image_sha256") or pending.get("missing_image")) and not pending.get("image_name"):
            raise Conflict("缺少原始图像，请在原工作站续作")
        if pending.get("image_name"):
            path = local_artifact(pending["image_name"], ".jpg")
            if pending.get("image_sha256") and hashlib.sha256(path.read_bytes()).hexdigest() != pending["image_sha256"]:
                raise Conflict("采集图像已被替换，请核对原始文件")
            image = cv2.imread(str(path))
            if image is None:
                raise ValueError("原始物品图无法读取")
        operation = pending["operation_id"]
        pending["instance_id"] = client.instance_id
        try:
            if pending.get("commit_operation"):
                item = client.resume_item(operation, image_cv2=image)
            else:
                fields = apply_edits(pending, edited)
                ai = pending["ai"]
                measurement = pending["measurement"]
                location = ai["suggested_location"]
                location_id = fields.get("location_id") or None
                instance = fields.get("instance_id")
                if location_id and not instance:
                    raise ValueError("缺少库位所属实例，请重新选择")
                if instance and instance != client.instance_id:
                    raise Conflict("库位属于其他实例，请重新选择")
                location_id = client.resolve_location_id_exact(location, location_id=location_id, instance_id=instance)
                if location and not location_id:
                    if edited.get("create_missing_location") is not True:
                        return False, "未找到该库位，请选择已有位置或确认新建", {"missing_location": location}
                    location_id = client.create_location(location, description="Created by O.R.B.I.T.").get("id")
                    if not location_id:
                        raise ValueError("未能确认新建库位")
                fields.update(location_id=location_id, instance_id=client.instance_id)
                if location_id:
                    row = next((r for r in client.get_locations() if str(r["id"]) == str(location_id)), None)
                    if row:
                        ai["suggested_location"] = fields["suggested_location"] = row.get("path") or row["name"]
                item = client.create_item(
                    ai, image_cv2=image, weight_g=measurement.get("weight_g"),
                    dimensions=measurement, location_id=location_id, dry_run=False,
                    operation_id=operation, asset_code=fields["asset_code"] or None,
                    confirmed_new_tags=fields.get("confirmed_new_tags", []), instance_id=client.instance_id,
                )
        except HomeboxError as exc:
            status = getattr(exc, "operation", None)
            if status:
                pending["commit_operation"] = status
                pending["editable"]["asset_code"] = status.get("asset_code")
                self._publish(pending, "homebox_incomplete")
            return False, f"Homebox 入库未完成，{exc}", status
        if not isinstance(item, dict) or not item.get("id"):
            raise ValueError("没有收到物品 ID，请核对 Homebox 回执")
        pending.pop("commit_operation", None)
        pending["editable"]["asset_code"] = rfid_epc_code(item)
        pending.update(committed_item=item, committed_at=now_ms())
        message = self._publish(pending, "homebox_commit")
        return True, f"入库完成，{message}", item

    @exclusive
    def write_labels_for_pending(self, options):
        pending = self._checkout(options)
        item = pending.get("committed_item") or {}
        code = rfid_epc_code(item)
        if not item.get("id") or not code or code != options.get("asset_code") or code != pending["editable"].get("asset_code"):
            raise Conflict("正式资产码缺失或已变化，先在 Homebox 核对")
        config = config_snapshot()
        pet = config_bool(options.get("print_pet_labels"), "0") == "1"
        rfid = config_bool(options.get("write_rfid_tags"), "0") == "1"
        if not (pet or rfid):
            raise ValueError("请至少选择一项")
        if rfid:
            old = normalize_epc_hex(options.get("rfid_target_epc"))
            if normalize_epc_hex(options.get("rfid_new_epc")) != rfid_epc_hex(item):
                raise Conflict("拟写入 EPC 已变更")
            port = options.get("rfid_port")
            configured = str(config.get("rfid_port") or "").strip()
            if not port or (configured.lower() not in ("", "auto", "--") and configured.upper() != port.upper()):
                raise Conflict("读头串口已变化，请重新盘点")
        client = runtime_homebox_client(timeout=12)
        if pending.get("instance_id") != client.instance_id:
            raise Conflict("请先在原 Homebox 实例核实物品")
        # Labels must never repair an ID implicitly or trust a historical/local-only ID.
        remote = client.verify_asset_binding(item["id"], code)
        if rfid_epc_code(remote) != code or str(remote.get("id")) != str(item["id"]):
            raise Conflict("远端资产绑定不一致")
        if rfid:
            old_code = canonical_asset_code(bytes.fromhex(old).decode("ascii", errors="replace"))
            if old_code and old_code != code:
                state, _ = client.inventory_index().require_complete().lookup(old_code)
                if state != "unregistered":
                    raise Conflict("原标签仍绑定其他资产，已停止覆盖")
        pending.pop("labeled_at", None)
        pending.pop("jobs_completed_at", None)
        if pet:
            pending.pop("label_result", None)
        errors = []
        result = {"label": None, "rfid": None}
        progress = pending.setdefault("label_steps", {})
        if progress.get("asset_code") != code:
            progress.clear()
            progress["asset_code"] = code

        def save_print(receipt):
            pending["label_result"] = receipt
            for step in ("human", "code"):
                if receipt.get(step + "_queued"):
                    progress[step] = {"status": "queued", "at": now_ms()}
            self._write_intake_record(pending, "print_progress")

        if pet:
            try:
                label = print_item_label_set(
                    remote, ai=pending.get("ai"), measurement=pending.get("measurement"),
                    homebox_url=config["homebox_url"],
                    printer_name=os.getenv("ORBIT_LABEL_PRINTER", "TSC TTP-244 Pro"),
                    dry_run=os.getenv("ORBIT_PRINT_LABELS_DRY_RUN", "0") != "0",
                    print_human=options.get("print_human", True),
                    print_code=options.get("print_code", True), on_progress=save_print,
                )
            except Exception as exc:
                label = {**(pending.get("label_result") or {}), "printed": False, "error": str(exc)}
            result["label"] = pending["label_result"] = label
            if not label.get("printed"):
                errors.append(label.get("error") or "仅模拟打印，未提交队列")

        if rfid:
            try:
                with reader_session(port, int(os.getenv("RFID_BAUD", "115200"))) as reader:
                    readback = reader.write_epc_hex(rfid_epc_hex(item), require_single=True, expected_current_epc=old)
            except Exception as exc:
                readback = {"written": False, "verified": False, "error": str(exc)}
            readback.update(selected_epc=old, payload=rfid_payload(remote, config["homebox_url"]))
            result["rfid"] = pending["rfid_result"] = readback
            progress["rfid"] = {"at": now_ms(), "written": readback.get("written"), "verified": readback.get("verified")}
            if not readback.get("verified"):
                errors.append(readback.get("error") or "EPC 待复核")
        if not errors:
            pending["jobs_completed_at"] = now_ms()
        message = self._publish(pending, "label_partial" if errors else "label_write")
        status = "；".join(errors) or "所选操作已完成，打印请核对实物"
        return not errors, f"{status}。{message}", result

    @exclusive
    def label_preview_for_pending(self, request):
        pending = self._checkout(request)
        item = pending.get("committed_item") or {}
        if not item or not rfid_epc_code(item):
            raise ValueError("请先确认正式编号")
        preview = print_item_label_set(
            item, ai=pending.get("ai"), measurement=pending.get("measurement"),
            homebox_url=config_snapshot()["homebox_url"], dry_run=True,
        )
        for key in ("human_preview", "code_preview"):
            preview[key + "_name"] = Path(preview[key]).name
        with self.lock:
            self.pending_item["label_preview"] = preview
        return True, "标签预览已生成", preview

    def rfid_payload_for_pending(self):
        with self.lock:
            item = (self.pending_item or {}).get("committed_item")
            if item and rfid_epc_code(item):
                return rfid_payload(item, config_snapshot()["homebox_url"])

    @exclusive
    def save_intake_record_for_pending(self, request):
        pending = self._checkout(request)
        if request.get("editable") is not None:
            if pending.get("committed_item") or pending.get("commit_operation"):
                raise Conflict("已开始建档，不可直接编辑")
            apply_edits(pending, request["editable"])
            pending["revision"] += 1
        reason = request.get("reason") or "manual"
        record, path = self._write_intake_record(pending, reason)
        meta = {"path": str(path), "name": path.name, "record_id": record["record_id"],
                "schema_version": record["schema_version"], "saved_at": record["created_at"], "reason": reason}
        pending["intake_record"] = meta
        with self.lock:
            self.pending_item = pending
        return True, f"入库记录已保存 {path.name}", meta

    @exclusive
    def import_intake_record(self, record: dict):
        if not isinstance(record, dict):
            return False, "导入失败：文件不是 JSON 对象", None
        schema = record.get("schema") or ""
        version = int(record.get("schema_version") or 0)
        if schema and schema != INTAKE_RECORD_SCHEMA:
            return False, f"导入失败：不支持的记录类型 {schema}", None
        if version and int(record.get("min_reader_schema_version") or 1) > INTAKE_RECORD_VERSION:
            return False, "导入失败：记录需要更新版本的 O.R.B.I.T. 才能读取", None

        pending = (
            (record.get("gui") or {}).get("pending_item")
            or record.get("pending_item")
            or record.get("payload", {}).get("pending_item")
        )
        if not isinstance(pending, dict):
            return False, "导入失败：记录中没有 pending_item", None

        pending = self._normalize_imported_pending(pending, record)
        self._replace_pending(pending, "导入入库记录")
        return True, f"已导入入库记录 {pending['id']}", pending

    def _replace_pending(self, pending, label):
        if not pending.get("committed_item"):
            # A CLI operation or a crash can leave a journal entry but no GUI receipt.
            operation_id = pending.get("operation_id") or "intake:" + str(pending.get("capture_id") or pending["id"])
            local = HomeboxClient(config_snapshot()["homebox_url"])
            image = None
            if pending.get("image_name"):
                path = local_artifact(pending["image_name"], ".jpg")
                image = cv2.imread(str(path))
                if image is None:
                    raise ValueError("入库图像无效")
            frozen = local.operation_draft(operation_id, image_cv2=image)
            if frozen:
                pending.update(ai=frozen["ai"], measurement=frozen["measurement"], commit_operation=frozen["operation"])
                pending["editable"].update(frozen["ai"], **frozen["measurement"], asset_code=frozen["asset_code"],
                                           instance_id=local.instance_id, location_id=frozen["location_id"])
                pending["editable"]["tags"] = ", ".join(frozen["ai"].get("tags") or [])
        with self.lock:
            self._archive_previous()
            self.capture = None
            self._activate(pending)
            self.task = {
                "id": uuid.uuid4().hex,
                "action": "import_record",
                "label": label,
                "timeout_seconds": 0,
                "timed_out": False,
                "running": False,
                "returncode": 0,
                "started_at": now_ms(),
                "finished_at": now_ms(),
                "logs": [label],
                "latest_image": pending.get("source_image_name") or pending.get("image_name"),
                "latest_aux_image": pending.get("aux_image_name"),
                "latest_result": pending.get("result_name"),
                "latest_selection": self._selection_from_pending(pending),
                "request_selection": None,
                "error": None,
            }

    def _write_intake_record(self, pending: dict, reason: str):
        INTAKE_RECORD_DIR.mkdir(parents=True, exist_ok=True)
        record = self._build_intake_record(pending, reason=reason)
        summary = record.get("summary") or {}
        stamp = time.strftime("%Y%m%d_%H%M%S")
        name = self._safe_filename(summary.get("name") or "item")[:40]
        key = self._safe_filename(summary.get("code") or summary.get("item_id") or record["record_id"])[:48]
        path = INTAKE_RECORD_DIR / f"{stamp}_{name}_{key}_{record['record_id'][:12]}.orbit-intake.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
        return record, path

    def _build_intake_record(self, pending: dict, reason: str):
        pending = json.loads(json.dumps(pending, ensure_ascii=False))
        config = config_snapshot()
        item = pending.get("committed_item") or {}
        ai = pending.get("ai") or {}
        editable = pending.get("editable") or {}
        name = editable.get("name") or ai.get("name") or item.get("name") or pending.get("id") or "item"
        item_id = str(item.get("id") or "")
        try:
            code = rfid_epc_code(item) if item else ""
        except Exception:
            code = str(item.get("assetId") or item.get("asset_id") or "")
        display = display_code(item) if item and code else code
        summary = {
            "name": str(name),
            "item_id": item_id,
            "code": code,
            "display_code": display,
            "rfid_epc": code,
            "homebox_url": config.get("homebox_url", DEFAULT_HOMEBOX_URL),
            "item_url": item_url(config.get("homebox_url", DEFAULT_HOMEBOX_URL), item) if item else "",
            "committed_at": pending.get("committed_at"),
            "labeled_at": pending.get("labeled_at"),
        }
        payloads = {}
        if item:
            try:
                payloads["rfid"] = rfid_payload(item, config.get("homebox_url", DEFAULT_HOMEBOX_URL))
            except Exception:
                payloads["rfid"] = None
        return {
            "schema": INTAKE_RECORD_SCHEMA,
            "schema_version": INTAKE_RECORD_VERSION,
            "min_reader_schema_version": 1,
            "record_id": str(uuid.uuid4()),
            "created_at": now_ms(),
            "reason": reason,
            "summary": summary,
            "gui": {
                "config_public": public_config(config),
                "pending_item": pending,
                "task": self._public_task_snapshot_for_record(),
                "scale": scale_monitor.snapshot() if "scale_monitor" in globals() else None,
                "system": status_probe.snapshot() if "status_probe" in globals() else None,
            },
            "payloads": payloads,
            "artifacts": self._artifact_manifest(pending),
        }

    def _public_task_snapshot_for_record(self):
        with self.lock:
            if not self.task:
                return None
            task = json.loads(json.dumps(self.task, ensure_ascii=False))
        task.pop("pending_item", None)
        task["logs"] = list(task.get("logs") or [])[-120:]
        return task

    def _artifact_manifest(self, pending: dict):
        artifacts = {}
        for key in ("result_path", "image_path", "source_image_path", "aux_image_path"):
            meta = self._file_meta(pending.get(key))
            if meta:
                artifacts[key] = meta
        for group_name in ("label_preview", "label_result"):
            group = pending.get(group_name) if isinstance(pending.get(group_name), dict) else {}
            for key in ("human_preview", "code_preview", "human_label", "code_label"):
                meta = self._file_meta(group.get(key))
                if meta:
                    artifacts[f"{group_name}.{key}"] = meta
        return artifacts

    @staticmethod
    def _file_meta(path_value):
        if not path_value:
            return None
        path = Path(str(path_value))
        meta = {"path": str(path), "name": path.name}
        try:
            if path.is_file():
                stat = path.stat()
                meta.update({"exists": True, "size": stat.st_size, "mtime": int(stat.st_mtime * 1000)})
            else:
                meta["exists"] = False
        except Exception:
            meta["exists"] = False
        return meta

    @staticmethod
    def _safe_filename(value):
        text = re.sub(r'[\\/:*?"<>|\s]+', "_", str(value or "").strip()).strip("._")
        return text or "item"

    def _normalize_imported_pending(self, pending: dict, record: dict):
        pending = json.loads(json.dumps(pending, ensure_ascii=False))
        pending.setdefault("id", (record.get("summary") or {}).get("item_id") or record.get("record_id") or str(uuid.uuid4())[:8])
        if pending.get("capture_id") and pending.get("operation_id") not in (None, "intake:" + str(pending["capture_id"])):
            raise ValueError("记录中的采集 ID 与入库操作号不一致")
        ai = pending.setdefault("ai", {})
        measurement = pending.setdefault("measurement", {})
        editable = pending.get("editable")
        if not isinstance(editable, dict):
            editable = {
                "name": ai.get("name") or "",
                "category": ai.get("category") or "",
                "manufacturer": ai.get("manufacturer") or "",
                "model": ai.get("model") or "",
                "asset_code": "",
                "quantity": ai.get("quantity") or 1,
                "tags": ", ".join([str(t) for t in (ai.get("tags") or [])]) if isinstance(ai.get("tags"), list) else str(ai.get("tags") or ""),
                "suggested_location": ai.get("suggested_location") or "",
                "description": ai.get("description") or "",
                "reasoning": ai.get("reasoning") or "",
                "size": ai.get("size") or "",
                "width_mm": measurement.get("width_mm"),
                "height_mm": measurement.get("height_mm"),
                "weight_g": measurement.get("weight_g"),
            }
            pending["editable"] = editable
        item = pending.get("committed_item") if isinstance(pending.get("committed_item"), dict) else {}
        summary = record.get("summary") if isinstance(record.get("summary"), dict) else {}
        if item:
            editable["asset_code"] = rfid_epc_code(item)
        elif not pending.get("capture_id") and not pending.get("operation_id"):
            # Old drafts can contain a model-generated ID or a truncated value.
            editable["asset_code"] = ""
        if not pending.get("instance_id") and summary.get("homebox_url"):
            pending["instance_id"] = HomeboxClient.instance_id_for(summary["homebox_url"])
        if measurement.get("measurement_reliable") is False and not measurement.get("dimensions_confirmed"):
            editable.update(width_mm=None, height_mm=None)
        pending["imported_record"] = {
            "schema": record.get("schema") or INTAKE_RECORD_SCHEMA,
            "schema_version": record.get("schema_version") or 0,
            "record_id": record.get("record_id"),
            "imported_at": now_ms(),
            "summary": record.get("summary") or {},
        }
        self._restore_imported_artifact_names(pending, record)
        return pending

    def _restore_imported_artifact_names(self, pending: dict, record: dict):
        artifacts = record.get("artifacts") if isinstance(record.get("artifacts"), dict) else {}
        for pending_key in ("source_image_path", "image_path", "aux_image_path", "result_path"):
            path_value = pending.get(pending_key)
            if not path_value:
                meta = artifacts.get(pending_key) or {}
                path_value = meta.get("path")
            name_key = pending_key.replace("_path", "_name")
            name = Path(str(path_value or pending.get(name_key) or "")).name
            if name:
                # A record only references a local capture. Never copy arbitrary paths into served logs.
                try:
                    path = local_artifact(name, ".json" if pending_key == "result_path" else ".jpg")
                except ValueError:
                    pending[pending_key] = pending[name_key] = None
                    if pending_key == "image_path":
                        pending["missing_image"] = True
                else:
                    pending[pending_key] = str(path)
                    pending[name_key] = path.name

    def _selection_from_pending(self, pending: dict):
        bbox = (pending.get("measurement") or {}).get("selection_bbox")
        if not isinstance(bbox, dict):
            return None
        try:
            x = float(bbox.get("x") or 0)
            y = float(bbox.get("y") or 0)
            w = float(bbox.get("w") or 1)
            h = float(bbox.get("h") or 1)
            image_w = float(bbox.get("image_w") or 0)
            image_h = float(bbox.get("image_h") or 0)
            if x > 1 or y > 1 or w > 1 or h > 1:
                if image_w <= 0 or image_h <= 0:
                    return None
                x, y, w, h = x / image_w, y / image_h, w / image_w, h / image_h
            return {
                "x": max(0.0, min(0.99, x)),
                "y": max(0.0, min(0.99, y)),
                "w": max(0.01, min(1.0 - max(0.0, min(0.99, x)), w)),
                "h": max(0.01, min(1.0 - max(0.0, min(0.99, y)), h)),
                "source": bbox.get("source") or "imported",
            }
        except Exception:
            return None


class StatusProbe:
    def __init__(self):
        self.lock = threading.Lock()
        config = config_snapshot()
        self.status = {
            "updated_at": None,
            "serial_ports": [],
            "cameras": {"aux_enabled": True, "aux_detected": False, "message": "未检测", "devices": []},
            "realsense": {"connected": False, "devices": [], "error": None},
            "homebox": {"connected": False, "url": config["homebox_url"], "error": None},
            "ollama": {"connected": False, "model": config["ollama_model"], "models": [], "ps": "", "error": None},
            "rfid": {"available": False, "state": "unknown", "message": "未检测", "devices": []},
        }
        self.running = False

    def start(self):
        self.running = True
        threading.Thread(target=self._loop, name="status-probe", daemon=True).start()

    def stop(self):
        self.running = False

    def snapshot(self):
        with self.lock:
            return json.loads(json.dumps(self.status, ensure_ascii=False))

    def _loop(self):
        while self.running:
            status = self._collect()
            with self.lock:
                self.status = status
            time.sleep(5.0)

    def _collect(self):
        serial_ports = self._serial_ports()
        return {
            "updated_at": now_ms(),
            "serial_ports": serial_ports,
            "cameras": self._cameras(),
            "realsense": self._realsense(),
            "homebox": self._homebox(),
            "ollama": self._ollama(),
            "rfid": self._rfid(serial_ports),
        }

    def _serial_ports(self):
        try:
            return ElectronicScaleReader.available_ports()
        except Exception as exc:
            return [{"device": "error", "description": str(exc), "hwid": ""}]

    def _realsense(self):
        if rs is None:
            return {"connected": False, "devices": [], "error": "pyrealsense2 不可用"}
        try:
            devices = []
            for dev in rs.context().query_devices():
                devices.append(
                    {
                        "name": dev.get_info(rs.camera_info.name),
                        "serial": dev.get_info(rs.camera_info.serial_number),
                    }
                )
            return {"connected": bool(devices), "devices": devices, "error": None}
        except Exception as exc:
            return {"connected": False, "devices": [], "error": str(exc)}

    def _cameras(self):
        config = config_snapshot()
        devices = self._camera_pnp_devices()
        aux_candidate = next(
            (
                dev
                for dev in devices
                if re.search(r"Camera|Webcam|Logitech|USB Video|C270", str(dev.get("Name") or ""), re.I)
                and not re.search(r"RealSense|Depth|Audio|Microphone|麦克风", str(dev.get("Name") or ""), re.I)
            ),
            None,
        )
        return {
            "aux_enabled": config_bool(config.get("aux_camera_enabled"), "1") == "1",
            "aux_index": config.get("aux_camera_index", "0"),
            "aux_backend": config.get("aux_camera_backend", "dshow"),
            "aux_width": config.get("aux_camera_width", "1280"),
            "aux_height": config.get("aux_camera_height", "720"),
            "aux_auto_exposure": config_bool(config.get("aux_camera_auto_exposure"), "1") == "1",
            "aux_detected": aux_candidate is not None,
            "message": "检测到辅助相机候选" if aux_candidate else "未在 PnP 里识别到辅助相机候选",
            "devices": devices,
        }

    def _camera_pnp_devices(self):
        command = (
            "Get-CimInstance Win32_PnPEntity | "
            "Where-Object { $_.Name -match 'Camera|Webcam|C270|Logitech|USB Video|RealSense|Imaging' -or $_.Service -match 'usbvideo' } | "
            "Select-Object Name,PNPDeviceID,Status,ConfigManagerErrorCode,Service | "
            "ConvertTo-Json -Compress"
        )
        try:
            raw = run_powershell_text(command, timeout=5)
            if not raw:
                return []
            data = json.loads(raw)
            return data if isinstance(data, list) else [data]
        except Exception:
            return []

    def _homebox(self):
        url = config_snapshot().get("homebox_url", DEFAULT_HOMEBOX_URL).rstrip("/")
        try:
            response = requests.get(f"{url}/api/v1/status", timeout=3)
            response.raise_for_status()
            data = response.json()
            build = data.get("build") or {}
            return {
                "connected": True,
                "url": url,
                "title": data.get("title"),
                "version": build.get("version"),
                "error": None,
            }
        except Exception as exc:
            return {"connected": False, "url": url, "error": str(exc)}

    def _ollama(self):
        config = config_snapshot()
        ai_target = str(config.get("ai_target") or DEFAULT_AI_TARGET).strip().lower()
        cloud_provider = str(config.get("cloud_provider") or DEFAULT_CLOUD_PROVIDER).strip().lower()
        if ai_target == "cloud":
            cloud = list_openai_compatible_models(
                cloud_provider,
                config.get("ai_api_base") or default_cloud_base(cloud_provider),
                config.get("ai_api_key") or "",
                timeout=3,
            )
            return {
                "connected": bool(cloud.get("ok")),
                "provider": cloud_provider,
                "base_url": cloud.get("base_url"),
                "model": config.get("ollama_model") or DEFAULT_MODEL,
                "models": cloud.get("models") or [],
                "ps": cloud.get("ps") or "",
                "error": None if cloud.get("ok") else cloud.get("message"),
            }
        api = normalize_ollama_base_url(config.get("ollama_url") or DEFAULT_OLLAMA_URL)
        result = {"connected": False, "provider": "ollama", "base_url": api, "model": config.get("ollama_model") or DEFAULT_MODEL, "models": [], "ps": "", "error": None}
        try:
            response = requests.get(f"{api}/api/tags", timeout=3)
            response.raise_for_status()
            models = response.json().get("models") or []
            result["models"] = [m.get("name") for m in models if m.get("name")]
            result["connected"] = True
        except Exception as exc:
            result["error"] = str(exc)

        try:
            ps = requests.get(f"{api}/api/ps", timeout=3)
            if ps.ok:
                rows = ps.json().get("models") or []
                result["ps"] = "\n".join(
                    f"{row.get('name','')} {row.get('size_vram') or row.get('size') or ''} {row.get('processor','')}"
                    for row in rows
                ) or "当前未加载模型"
        except Exception as exc:
            result["ps"] = f"ollama ps failed: {exc}"
        return result

    def _rfid(self, serial_ports):
        config = config_snapshot()
        scale_port = str(config.get("scale_port") or os.getenv("SCALE_PORT", "COM9")).upper()
        configured_rfid = str(config.get("rfid_port") or "").upper()
        candidates = []
        for port in serial_ports:
            text = f"{port.get('device','')} {port.get('description','')} {port.get('hwid','')}"
            if port.get("device", "").upper() == scale_port:
                continue
            if configured_rfid and port.get("device", "").upper() == configured_rfid:
                candidates.insert(0, port)
            elif re.search(r"RFID|UHF|CP210|CH340|CH341|Prolific|UART", text, re.I):
                candidates.append(port)

        pnp_devices = self._rfid_pnp_devices()
        if candidates:
            return {
                "available": True,
                "state": "serial_ready",
                "message": f"发现可用串口 {candidates[0]['device']}",
                "ports": candidates,
                "devices": pnp_devices,
            }

        cp210_problem = next(
            (
                dev
                for dev in pnp_devices
                if "CP210" in str(dev.get("Name", dev.get("FriendlyName", ""))).upper()
                and int(dev.get("ConfigManagerErrorCode") or 0) != 0
            ),
            None,
        )
        if cp210_problem:
            return {
                "available": False,
                "state": "driver_error",
                "message": "检测到 CP2102，但驱动未安装或设备未正确启动，未生成 COM 口",
                "ports": [],
                "devices": pnp_devices,
            }

        return {
            "available": False,
            "state": "missing",
            "message": "未检测到可用 RFID 串口",
            "ports": [],
            "devices": pnp_devices,
        }

    def _rfid_pnp_devices(self):
        command = (
            "Get-CimInstance Win32_PnPEntity | "
            "Where-Object { $_.Name -match 'CP210|RFID|UHF|CH340|CH341|UART|USB to UART' } | "
            "Select-Object Name,PNPDeviceID,Status,ConfigManagerErrorCode,Service | "
            "ConvertTo-Json -Compress"
        )
        try:
            raw = run_powershell_text(command, timeout=5)
            if not raw:
                return []
            data = json.loads(raw)
            return data if isinstance(data, list) else [data]
        except Exception:
            return []


scale_monitor = ScaleMonitor()
status_probe = StatusProbe()
task_runner = TaskRunner()


class OrbitHTTPServer(ThreadingHTTPServer):
    def __init__(self, server_address, handler, *, access_path=None):
        super().__init__(server_address, handler)
        path = access_path or LOCAL_CONFIG_PATH.with_name(LOCAL_CONFIG_PATH.name + ".access.json")
        self.access = LanAccess(self.server_address, path)

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionAbortedError, ConnectionResetError)):
            return
        super().handle_error(request, client_address)


class OrbitHandler(SimpleHTTPRequestHandler):
    server_version = "OrbitWeb/0.2"

    def log_message(self, fmt, *args):
        sys.stdout.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _permitted(self):
        return self.server.access.permits(self.client_address[0], self.connection.getsockname()[0])

    def parse_request(self):
        if not super().parse_request():
            return False
        if not self._permitted():
            self._json({"ok": False, "message": "当前设备不在允许的访问范围内"}, 403)
            return False
        # Only accept URLs for this console, even if a browser can resolve
        # unrelated hostnames to a workstation address. Do not use proxy headers.
        destination, port = self.connection.getsockname()[:2]
        names = {destination, socket.gethostname().lower(), socket.gethostname().lower() + ".local"}
        if destination.startswith("127."):
            names.add("localhost")
        valid = {f"{host}:{port}" for host in names}
        if port == 80:
            valid.update(names)
        host = self.headers.get("Host", "").lower()
        origin = self.headers.get("Origin")
        if (len(self.headers.get_all("Host", [])) != 1 or host not in valid or
                (origin and origin.lower() != "http://" + host) or
                self.headers.get("Sec-Fetch-Site") == "cross-site"):
            self._json({"ok": False, "message": "请使用控制台显示的本机或局域网地址"}, 403)
            return False
        return True

    def end_headers(self):
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        super().end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/api/access":
            return self._json(self.server.access.describe(self.client_address[0], self.connection.getsockname()[0]))
        if path == "/api/status":
            return self._json(self._status_payload())
        if path == "/api/task":
            return self._json(task_runner.snapshot())
        if path == "/api/ollama/models":
            return self._json(self._ollama_models(parsed))
        if path == "/api/homebox/options":
            return self._json(self._homebox_options())
        if path == "/api/events":
            return self._events()
        if path.startswith("/logs/"):
            return self._serve_log_file(path)
        return self._serve_static(path)

    def do_POST(self):
        try:
            path = urlparse(self.path).path
            if path in {"/api/action", "/api/config", "/api/commit", "/api/write_labels",
                        "/api/label_preview", "/api/save_intake_record", "/api/import_intake_record",
                        "/api/discard_pending", "/api/load_pending"}:
                if not task_runner.operation_lock.acquire(blocking=False):
                    raise Conflict("工作台正忙，请稍后核对当前物品")
                try:
                    return self._dispatch_post()
                finally:
                    task_runner.operation_lock.release()
            return self._dispatch_post()
        except (ValueError, TypeError, KeyError, HomeboxError, E710Error, OSError) as exc:
            return self._json({"ok": False, "message": str(exc), "task": task_runner.snapshot()}, 409)

    def _dispatch_post(self):
        parsed = urlparse(self.path)
        peer, destination = self.client_address[0], self.connection.getsockname()[0]
        if parsed.path == "/api/access" and not self.server.access.can_edit(peer, destination):
            return self._json({"ok": False, "message": "访问设置只能在服务端本机修改"}, 403)
        if self.headers.get_content_type() != "application/json":
            return self._json({"ok": False, "message": "请求需要使用 application/json"}, 415)
        payload = self._read_json()
        if not self._permitted():
            return self._json({"ok": False, "message": "设备访问权限已更改"}, 403)
        if parsed.path == "/api/access":
            try:
                return self._json(self.server.access.save(payload, peer, destination))
            except AccessConflict as exc:
                return self._json({"ok": False, "message": str(exc)}, 409)
            except ValueError as exc:
                return self._json({"ok": False, "message": str(exc)}, 400)
            except OSError:
                return self._json({"ok": False, "message": "无法写入本地访问配置，原设置未改变"}, 500)
        if parsed.path == "/api/action":
            config = config_snapshot()
            # Carry one configuration snapshot through command construction and process start.
            for key in ("homebox_url", "ai_api_base", "cloud_provider", "ai_target", "ollama_url"):
                if payload.get(key) and payload[key] != config[key]:
                    raise Conflict("服务配置已变化，请保存并刷新后再操作")
            ok, message = task_runner.start(payload.get("action", ""), payload, scale_monitor.snapshot())
            return self._json({"ok": ok, "message": message, "config": public_config(config), "task": task_runner.snapshot()}, 200 if ok else 409)
        if parsed.path == "/api/config":
            config, scale_changed = update_runtime_config(payload)
            if scale_changed:
                scale_monitor.reconfigure()
            return self._json({"ok": True, "config": public_config(config), "scale_reconfigured": scale_changed})
        if parsed.path == "/api/ai/models":
            return self._json(self._ai_models(payload))
        if parsed.path == "/api/cancel":
            ok, message = task_runner.cancel(payload)
            return self._json({"ok": ok, "message": message, "task": task_runner.snapshot()}, 200 if ok else 409)
        if parsed.path == "/api/commit":
            ok, message, item = task_runner.commit_pending(payload)
            return self._json(
                {"ok": ok, "message": message, "item": item, "task": task_runner.snapshot()},
                200 if ok else 409,
            )
        if parsed.path == "/api/write_labels":
            ok, message, result = task_runner.write_labels_for_pending(payload)
            return self._json(
                {"ok": ok, "message": message, "result": result, "task": task_runner.snapshot()},
                200 if ok else 409,
            )
        if parsed.path == "/api/label_preview":
            ok, message, preview = task_runner.label_preview_for_pending(payload)
            return self._json(
                {"ok": ok, "message": message, "preview": preview, "task": task_runner.snapshot()},
                200 if ok else 409,
            )
        if parsed.path == "/api/save_intake_record":
            ok, message, record = task_runner.save_intake_record_for_pending(payload)
            return self._json(
                {"ok": ok, "message": message, "record": record, "task": task_runner.snapshot()},
                200 if ok else 409,
            )
        if parsed.path == "/api/import_intake_record":
            ok, message, pending = task_runner.import_intake_record(payload.get("record") or payload)
            return self._json(
                {"ok": ok, "message": message, "pending_item": pending, "task": task_runner.snapshot()},
                200 if ok else 409,
            )
        if parsed.path == "/api/find/search":
            return self._json(self._find_search(payload))
        if parsed.path == "/api/find/item":
            return self._json(self._find_item(payload))
        if parsed.path == "/api/find/rfid":
            return self._json(self._find_rfid(config_snapshot()))
        if parsed.path == "/api/discard_pending":
            ok, message = task_runner.discard_pending(payload)
            return self._json({"ok": ok, "message": message, "task": task_runner.snapshot()})
        if parsed.path == "/api/load_pending":
            ok, message = task_runner.load_pending_from_result(payload.get("result_name", ""))
            return self._json({"ok": ok, "message": message, "task": task_runner.snapshot()}, 200 if ok else 409)
        if parsed.path == "/api/rfid/probe":
            config = config_snapshot()
            return self._json(self._rfid_probe(config))
        if parsed.path == "/api/rfid/inventory":
            config = config_snapshot()
            return self._json(self._rfid_inventory(config))
        if parsed.path == "/api/rfid/release":
            config = config_snapshot()
            return self._json(self._rfid_release(config))
        if parsed.path == "/api/camera/probe":
            return self._json(self._camera_probe(config_snapshot()))
        return self._json({"ok": False, "message": "not found"}, 404)

    def do_HEAD(self):
        self.send_error(405)

    def _read_json(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length < 0 or length > 16 * 1024 * 1024:
            raise ValueError("请求大小无效")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError
            return payload
        except ValueError as exc:
            raise ValueError("请求内容必须为 JSON 对象") from exc

    def _json(self, data, status=200):
        body = json_dumps(data)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _events(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        while self._permitted():
            try:
                data = json_dumps(self._status_payload()).decode("utf-8")
                self.wfile.write(f"data: {data}\n\n".encode("utf-8"))
                self.wfile.flush()
                time.sleep(1.0)
            except Exception:
                break

    def _status_payload(self):
        config = config_snapshot()
        return {
            "time": now_ms(),
            "config": public_config(config),
            "scale": scale_monitor.snapshot(),
            "system": status_probe.snapshot(),
            "task": task_runner.snapshot(),
        }

    def _homebox_options(self):
        try:
            client = runtime_homebox_client(timeout=8)
            if not client.authenticated:
                return {
                    "ok": False,
                    "message": "缺少 Homebox 登录信息，无法读取已有标签和位置",
                    "tags": [],
                    "locations": [],
                }
            return {
                "ok": True,
                "tags": self._homebox_name_options(client.get_tags()),
                "locations": client.get_locations(),
                "instance_id": client.instance_id,
            }
        except HomeboxError as exc:
            return {"ok": False, "message": f"Homebox 读取失败: {exc}", "tags": [], "locations": []}
        except Exception as exc:
            return {"ok": False, "message": f"Homebox 读取异常: {exc}", "tags": [], "locations": []}

    def _find_search(self, payload: dict):
        query = str(payload.get("q") or "").strip()
        limit = max(5, min(100, int(payload.get("limit") or 40)))
        try:
            client = runtime_homebox_client(timeout=12)
            if not client.authenticated:
                return {"ok": False, "message": "缺少 Homebox 登录信息，无法搜索物品", "items": []}

            primary = inventory_rows(client.list_items(query or None, page_size=limit))
            paths = self._location_paths(client)
            combined = {str(item["id"]): item for item in primary if item.get("id")}
            if query:
                index = client.inventory_index(max_age_seconds=5).require_complete()
                for item in index.items:
                    full_path = paths.get(self._location_id(item), "")
                    if self._item_matches_query(item, query) or query.casefold() in full_path.casefold():
                        combined[str(item["id"])] = item
            items = [self._summarize_homebox_item(item, paths=paths, client=client) for item in combined.values()]
            if query:
                items.sort(key=lambda item: self._find_score(item, query), reverse=True)
            return {
                "ok": True,
                "message": f"找到 {len(items[:limit])} 个物品" if query else f"读取 {len(items[:limit])} 个物品",
                "items": items[:limit],
            }
        except HomeboxError as exc:
            return {"ok": False, "message": f"Homebox 搜索失败: {exc}", "items": []}
        except Exception as exc:
            return {"ok": False, "message": f"找物搜索异常: {exc}", "items": []}

    def _find_item(self, payload: dict):
        item_id = str(payload.get("id") or "").strip()
        if not item_id:
            return {"ok": False, "message": "缺少物品 ID"}
        try:
            client = runtime_homebox_client(timeout=12)
            if not client.authenticated:
                return {"ok": False, "message": "缺少 Homebox 登录信息，无法读取物品"}
            item = client.get_item(item_id)
            if str(item.get("id")) != item_id:
                raise HomeboxError("返回的物品 ID 与请求不符")
            summary = self._summarize_homebox_item(
                item, detail=True, paths=self._location_paths(client), client=client)
            state, owner = client.inventory_index(max_age_seconds=3).lookup(summary["rfid_code"])
            if state == "matched" and str(owner["id"]) != item_id:
                state = "mismatch"
            summary["binding_status"] = state
            return {"ok": True, "item": summary}
        except HomeboxError as exc:
            return {"ok": False, "message": f"Homebox 读取失败: {exc}"}
        except Exception as exc:
            return {"ok": False, "message": f"物品读取异常: {exc}"}

    def _find_rfid(self, config: dict):
        inventory = self._rfid_inventory(config)
        if not inventory.get("ok"):
            return {"ok": False, "message": inventory.get("message") or "RFID 盘点失败", "tags": []}
        try:
            client = runtime_homebox_client(timeout=12)
            if not client.authenticated:
                raise HomeboxError("请先登录 Homebox")
            index = client.inventory_index()
            paths = self._location_paths(client) if index.metadata["state"] == "complete" else {}
            metadata = index.metadata
        except Exception as exc:
            index = None
            metadata = {"state": "unavailable", "count": 0, "total": None, "last_success_ms": None,
                        "error": f"库存或库位不可用，{exc}"}
        rows = []
        for tag in inventory.get("tags") or []:
            try:
                value = bytes.fromhex(tag["epc"]).decode("ascii") if tag.get("epc") else tag.get("epc_ascii")
            except (ValueError, UnicodeError):
                value = None
            state, item = index.lookup(value) if index else ("unavailable", None)
            summary = self._summarize_homebox_item(item, paths=paths, client=client) if item else None
            rows.append(dict(tag, status=state, item=summary, matched=state == "matched"))
        count = sum(row["matched"] for row in rows)
        return {
            "ok": metadata["state"] == "complete",
            "message": metadata["error"] or f"读到 {len(rows)} 个标签，匹配 {count} 个物品",
            "port": inventory.get("port"), "inventory": metadata, "tags": rows,
        }

    @staticmethod
    def _location_id(item):
        for key in ("locationId", "location_id", "parentId"):
            if item.get(key):
                return str(item[key])
        for key in ("location", "parent"):
            value = item.get(key)
            if isinstance(value, dict) and value.get("id"):
                return str(value["id"])
        return ""

    @staticmethod
    def _location_paths(client):
        return {str(row["id"]): row.get("path") or row.get("name") or ""
                for row in client.get_locations() if row.get("id")}

    def _summarize_homebox_item(self, item: dict, *, paths, client, detail=False):
        location_id = self._location_id(item)
        location = item.get("location") if isinstance(item.get("location"), dict) else {}
        parent = item.get("parent") if isinstance(item.get("parent"), dict) else {}
        tags = item.get("tags") or item.get("labels") or []
        tag_names = []
        for tag in tags if isinstance(tags, list) else []:
            if isinstance(tag, dict):
                name = tag.get("name")
            else:
                name = tag
            if name:
                tag_names.append(str(name))
        fields = item.get("fields") if isinstance(item.get("fields"), list) else []
        field_rows = []
        for field in fields:
            if not isinstance(field, dict):
                continue
            value = next((field[k] for k in ("textValue", "numberValue", "value") if field.get(k) not in (None, "")), "")
            field_rows.append({"name": str(field.get("name") or ""), "value": str(value)})
        summary = {
            "id": str(item.get("id") or ""),
            "name": str(item.get("name") or "未命名物品"),
            "code": display_code(item),
            "rfid_code": rfid_epc_code(item),
            "url": item_url(client.base_url, item),
            "location_id": location_id,
            "instance_id": client.instance_id,
            "location": str(
                paths.get(location_id)
                or item.get("locationName")
                or item.get("parentName")
                or location.get("name")
                or parent.get("name")
                or ""
            ),
            "tags": tag_names,
            "manufacturer": str(item.get("manufacturer") or ""),
            "model": str(item.get("modelNumber") or item.get("model") or ""),
            "quantity": item.get("quantity"),
            "description": str(item.get("description") or ""),
        }
        if detail:
            summary["notes"] = str(item.get("notes") or "")
            summary["fields"] = field_rows
            summary["raw_keys"] = sorted(str(key) for key in item.keys())
        return summary

    @staticmethod
    def _item_matches_query(item: dict, query: str) -> bool:
        needle = query.casefold()
        if not needle:
            return True
        location = item.get("location") if isinstance(item.get("location"), dict) else {}
        parent = item.get("parent") if isinstance(item.get("parent"), dict) else {}
        tags = item.get("tags") or item.get("labels") or []
        tag_text = " ".join(
            str(tag.get("name") if isinstance(tag, dict) else tag)
            for tag in tags if tag
        )
        text = " ".join(
            str(value)
            for value in (
                item.get("id"),
                item.get("assetId"),
                item.get("name"),
                item.get("description"),
                item.get("notes"),
                item.get("manufacturer"),
                item.get("modelNumber"),
                item.get("locationName"),
                item.get("parentName"),
                location.get("name"),
                parent.get("name"),
                tag_text,
                rfid_epc_code(item),
                display_code(item),
            )
            if value
        ).casefold()
        return needle in text

    @staticmethod
    def _find_score(item: dict, query: str) -> int:
        needle = query.casefold()
        name = item.get("name", "").casefold()
        code = item.get("code", "").casefold()
        rfid_code = item.get("rfid_code", "").casefold()
        hay = " ".join(str(item.get(key) or "") for key in ("name", "description", "location", "manufacturer", "model", "code", "rfid_code")).casefold()
        score = 0
        if needle == code or needle == rfid_code:
            score += 100
        if needle and needle in name:
            score += 60
        if needle and needle in hay:
            score += 20
        return score

    @staticmethod
    def _homebox_name_options(rows):
        names = []
        seen = set()
        for row in rows or []:
            name = str(row.get("name") or "").strip()
            if not name or name in seen:
                continue
            names.append(
                {
                    "id": str(row.get("id") or ""),
                    "name": name,
                    "description": str(row.get("description") or "").strip(),
                }
            )
            seen.add(name)
        return sorted(names, key=lambda item: item["name"].casefold())

    def _serve_static(self, path):
        if path in ("", "/"):
            path = "/index.html"
        rel = Path(unquote(path).lstrip("/"))
        target = (WEB_ROOT / rel).resolve()
        if not target.is_relative_to(WEB_ROOT.resolve()) or not target.is_file():
            return self.send_error(404, "Not found")
        self._send_file(target)

    def _serve_log_file(self, path):
        name = Path(unquote(path)).name
        target = (LOG_DIR / name).resolve()
        if target.parent != LOG_DIR.resolve() or target.suffix.lower() not in {".png", ".jpg", ".jpeg"} or not target.is_file():
            return self.send_error(404, "Not found")
        self._send_file(target)

    def _send_file(self, target):
        content = target.read_bytes()
        ctype = "application/octet-stream"
        if target.suffix.lower() == ".html":
            ctype = "text/html; charset=utf-8"
        elif target.suffix.lower() == ".css":
            ctype = "text/css; charset=utf-8"
        elif target.suffix.lower() == ".js":
            ctype = "application/javascript; charset=utf-8"
        elif target.suffix.lower() in (".jpg", ".jpeg"):
            ctype = "image/jpeg"
        elif target.suffix.lower() == ".png":
            ctype = "image/png"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)

    def _selected_rfid_port(self, rfid: dict | None = None, config: dict | None = None):
        rfid = rfid or status_probe.snapshot().get("rfid") or {}
        configured = str((config or config_snapshot()).get("rfid_port") or "").strip()
        if configured and configured.lower() not in {"auto", "--"}:
            return configured
        configured = configured.upper()
        ports = rfid.get("ports") or []
        selected = next((item for item in ports if item.get("device", "").upper() == configured), None)
        return (selected or (ports or [{}])[0]).get("device")

    def _rfid_inventory(self, config: dict):
        rfid = status_probe.snapshot().get("rfid") or {}
        if not rfid.get("available") and not str(config.get("rfid_port") or "").strip():
            return {"ok": False, "message": rfid.get("message") or "未检测到可用 RFID 串口", "tags": []}
        port = self._selected_rfid_port(rfid, config)
        if not port:
            return {"ok": False, "message": "没有可打开的 RFID 串口", "tags": []}
        try:
            baud = int(os.getenv("RFID_BAUD", "115200"))
            with reader_session(port, baud) as reader:
                inventory = reader.inventory_once(repeat=3, wait_s=1.8)
            if inventory.get("errors") or (not inventory.get("tags") and not inventory.get("summaries")):
                raise E710Error("读头无有效响应或盘点异常")
            tags = sorted(
                inventory.get("tags", []),
                key=lambda tag: -999 if tag.get("rssi_dbm") is None else int(tag.get("rssi_dbm")),
                reverse=True,
            )
            return {
                "ok": True,
                "message": f"{port} 读到 {len(tags)} 个 RFID 标签",
                "port": port,
                "tags": tags,
                "default_epc": tags[0].get("epc") if len(tags) == 1 else None,
                "target_payload": task_runner.rfid_payload_for_pending(),
                "inventory": inventory,
            }
        except Exception as exc:
            return {"ok": False, "message": f"{port} RFID 盘点失败: {exc}", "tags": []}

    def _rfid_probe(self, config: dict | None = None):
        rfid = status_probe.snapshot().get("rfid") or {}
        if not rfid.get("available") and not str((config or {}).get("rfid_port") or "").strip():
            return {"ok": False, "message": f"不能控制 RFID：{rfid.get('message', '未检测到可用设备')}", "rfid": rfid}
        port = self._selected_rfid_port(rfid, config)
        if not port:
            return {"ok": False, "message": "不能控制 RFID：没有可打开的串口", "rfid": rfid}
        try:
            baud = int(os.getenv("RFID_BAUD", "115200"))
            with reader_session(port, baud) as reader:
                result = reader.probe(wait_s=1.5)
            tags = result.get("inventory", {}).get("tags", [])
            epcs = ", ".join(
                f"{tag.get('epc_ascii')} ({tag.get('epc')})" if tag.get("epc_ascii") else tag.get("epc", "")
                for tag in tags
                if tag.get("epc")
            )
            info = result.get("info", {})
            message = f"{port} E710 OK"
            if info.get("firmware"):
                message += f" · FW {info['firmware']}"
            if info.get("output_power_dbm") is not None:
                message += f" · {info['output_power_dbm']} dBm"
            message += f" · 读到 {len(tags)} 个标签"
            if epcs:
                message += f": {epcs}"
            return {"ok": True, "message": message, "rfid": rfid, "probe": result}
        except E710Error as exc:
            return {"ok": False, "message": f"{port} E710 探测失败：{exc}", "rfid": rfid}
        except Exception as exc:
            return {"ok": False, "message": f"{port} RFID 探测异常：{exc}", "rfid": rfid}

    def _rfid_release(self, config: dict):
        rfid = status_probe.snapshot().get("rfid") or {}
        port = self._selected_rfid_port(rfid, config)
        if not port:
            return {"ok": False, "message": "未选择 RFID 串口"}

        baud = int(os.getenv("RFID_BAUD", "115200"))
        try:
            with reader_session(port, baud):
                pass
            return {"ok": True, "message": f"{port} 可用，检查句柄已释放", "port": port}
        except Exception as exc:
            return {"ok": False, "port": port, "owner": dict(_reader_owner),
                    "message": f"{port} 无法打开，未结束任何进程。{exc}"}

    def _camera_probe(self, config: dict):
        if config_bool(config.get("aux_camera_enabled"), "1") != "1":
            return {"ok": False, "message": "辅助视角已禁用"}

        errors = []
        for index in self._aux_index_candidates(config.get("aux_camera_index")):
            for backend_name, backend in self._aux_backend_candidates(config.get("aux_camera_backend")):
                cap = None
                try:
                    cap = cv2.VideoCapture(index, backend)
                    if not cap.isOpened():
                        errors.append(f"{index}/{backend_name}")
                        continue
                    cap.set(cv2.CAP_PROP_FRAME_WIDTH, int(config.get("aux_camera_width") or 1280))
                    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, int(config.get("aux_camera_height") or 720))
                    if config_bool(config.get("aux_camera_auto_exposure"), "1") == "1":
                        cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 0.75)
                    frame = None
                    deadline = time.time() + max(0.4, min(3.0, float(config.get("aux_camera_warmup_seconds") or 1.2)))
                    while time.time() < deadline:
                        ok, candidate = cap.read()
                        if ok and candidate is not None:
                            frame = candidate
                    if frame is None:
                        errors.append(f"{index}/{backend_name}: no frame")
                        continue
                    LOG_DIR.mkdir(exist_ok=True)
                    path = LOG_DIR / f"aux_probe_{int(time.time())}.jpg"
                    cv2.imwrite(str(path), frame)
                    return {
                        "ok": True,
                        "message": f"辅助相机测试成功: index={index}, backend={backend_name}",
                        "image": path.name,
                    }
                except Exception as exc:
                    errors.append(f"{index}/{backend_name}: {exc}")
                finally:
                    if cap is not None:
                        cap.release()
        return {"ok": False, "message": f"辅助相机测试失败，已尝试 {', '.join(errors[:12])}"}

    @staticmethod
    def _aux_index_candidates(value):
        text = str(value or "0").strip().lower()
        if text in {"", "auto"}:
            return [0, 1, 2, 3, 4, 5]
        try:
            return [int(text)]
        except ValueError:
            return [0, 1, 2, 3, 4, 5]

    @staticmethod
    def _aux_backend_candidates(value):
        backends = {
            "dshow": cv2.CAP_DSHOW,
            "msmf": cv2.CAP_MSMF,
            "any": cv2.CAP_ANY,
        }
        text = str(value or "auto").strip().lower()
        if text in backends:
            return [(text, backends[text])]
        return [("dshow", cv2.CAP_DSHOW), ("any", cv2.CAP_ANY), ("msmf", cv2.CAP_MSMF)]

    @staticmethod
    def _center_crop(image, ratio: float):
        ratio = min(1.0, max(0.35, float(ratio)))
        h, w = image.shape[:2]
        crop_w = int(w * ratio)
        crop_h = int(h * ratio)
        x1 = max(0, (w - crop_w) // 2)
        y1 = max(0, (h - crop_h) // 2)
        return image[y1 : y1 + crop_h, x1 : x1 + crop_w]

    def _ollama_models(self, parsed):
        query = parse_qs(parsed.query or "")
        base = normalize_ollama_base_url((query.get("url") or [DEFAULT_OLLAMA_URL])[0])
        result = {"ok": False, "base_url": base, "models": [], "ps": "", "message": ""}
        try:
            response = requests.get(f"{base}/api/tags", timeout=5)
            response.raise_for_status()
            models = response.json().get("models") or []
            result["models"] = [m.get("name") for m in models if m.get("name")]
            result["ok"] = True
        except Exception as exc:
            result["message"] = f"读取模型列表失败: {exc}"
            return result

        try:
            ps = requests.get(f"{base}/api/ps", timeout=3)
            if ps.ok:
                data = ps.json()
                rows = data.get("models") or []
                if rows:
                    result["ps"] = "\n".join(
                        f"{row.get('name','')} {row.get('size_vram') or row.get('size') or ''} {row.get('processor','')}"
                        for row in rows
                    )
                else:
                    result["ps"] = "当前未加载模型"
        except Exception:
            pass
        return result

    def _ai_models(self, payload):
        provider = str(payload.get("provider") or "ollama").strip().lower()
        if provider == "ollama":
            base = normalize_ollama_base_url(payload.get("base_url") or payload.get("url") or DEFAULT_OLLAMA_URL)
            result = {"ok": False, "provider": "ollama", "base_url": base, "models": [], "ps": "", "message": ""}
            try:
                response = requests.get(f"{base}/api/tags", timeout=5)
                response.raise_for_status()
                models = response.json().get("models") or []
                result["models"] = [m.get("name") for m in models if m.get("name")]
                result["ok"] = True
            except Exception as exc:
                result["message"] = f"读取模型列表失败: {exc}"
                return result

            try:
                ps = requests.get(f"{base}/api/ps", timeout=3)
                if ps.ok:
                    rows = ps.json().get("models") or []
                    result["ps"] = "\n".join(
                        f"{row.get('name','')} {row.get('size_vram') or row.get('size') or ''} {row.get('processor','')}"
                        for row in rows
                    ) or "当前未加载模型"
            except Exception:
                pass
            return result

        if provider not in {"openai", "gemini"}:
            provider = "openai"
        config = config_snapshot()
        base = normalize_openai_base_url(payload.get("base_url") or config.get("ai_api_base"), provider)
        saved = config.get("ai_api_key") if (base == config.get("ai_api_base") and provider == config["cloud_provider"]) else None
        api_key = str(payload.get("api_key") or saved or "").strip()
        return list_openai_compatible_models(provider, base, api_key, timeout=8)


def main():
    import argparse

    parser = argparse.ArgumentParser(description="O.R.B.I.T. Web GUI")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args()

    LOG_DIR.mkdir(exist_ok=True)
    server = OrbitHTTPServer((args.host, args.port), OrbitHandler)
    scale_monitor.start()
    status_probe.start()
    host = "127.0.0.1" if args.host == "0.0.0.0" else args.host
    print(f"O.R.B.I.T. Web GUI http://{host}:{server.server_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        scale_monitor.stop()
        status_probe.stop()
        server.server_close()


if __name__ == "__main__":
    main()
