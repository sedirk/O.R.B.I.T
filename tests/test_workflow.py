"""Web workflow contracts exercised with real handlers and isolated fixtures."""
import contextlib
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "VISION"))
import labels
import main
import web_gui as web
from homebox import HomeboxClient, HomeboxError
from rfid_e710 import E710Error, E710Reader

CODE = "2607060001"
HEX = CODE.encode().hex().upper()
ITEM = {"id": "a", "name": "fixture", "assetId": CODE}


def tags(*epcs):
    return {"tags": [{"epc": epc} for epc in epcs]}


def guard(p):
    return dict(pending_id=p["id"], revision=p["revision"], operation_id=p["operation_id"],
                committed_item_id=(p.get("committed_item") or {}).get("id", ""))


def draft(key="a"):
    return {"id": key, "ai": {"name": key}, "editable": {"name": key, "quantity": 1},
            "measurement": {"width_mm": 100, "height_mm": 20, "weight_g": 12,
                            "measurement_reliable": False}}


class IntakeTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory())) / "with spaces"
        root.mkdir()
        for module in (web, main, labels):
            stack.enter_context(patch.object(module, "LOG_DIR", root))
        self.root = root
        self.records = root / "records"
        stack.enter_context(patch.object(web, "INTAKE_RECORD_DIR", self.records))
        stack.enter_context(patch.object(web, "LOCAL_CONFIG_PATH", root / "settings.json"))
        stack.enter_context(patch.object(web, "LOCAL_RUNTIME_CONFIG", {}))
        stack.enter_context(patch.dict(os.environ, {"ORBIT_INTAKE_DB": str(root / "db.sqlite3"),
                                                   "ORBIT_PRINT_LABELS_DRY_RUN": "0"}))
        stack.enter_context(patch.dict(web.RUNTIME_CONFIG, homebox_url="http://example.invalid",
                                      rfid_port="COM7", homebox_token="", homebox_password="",
                                      ai_api_key="", homebox_username=""))
        self.runner = web.TaskRunner()
        self.client = Mock(authenticated=True, base_url=web.RUNTIME_CONFIG["homebox_url"])
        self.client.instance_id = HomeboxClient.instance_id_for(self.client.base_url)
        self.client.resolve_location_id_exact.return_value = None
        self.client.verify_asset_binding.return_value = ITEM
        self.client.create_item.return_value = ITEM
        stack.enter_context(patch.object(web, "runtime_homebox_client", return_value=self.client))
        stack.enter_context(patch.object(web, "task_runner", self.runner))
        self.reader = stack.enter_context(patch.object(web, "E710Reader"))
        self.device = self.reader.return_value.__enter__.return_value
        self.printer = stack.enter_context(patch.object(web, "print_item_label_set"))
        self.runner._activate(draft())

    def latest(self):
        return self.runner.snapshot()["pending_item"]

    def test_stale_page_cannot_commit_discard_print_or_write(self):
        runner = self.runner
        first = guard(self.latest())
        runner.import_intake_record({"pending_item": draft("b")})
        for action in (runner.commit_pending, runner.discard_pending, runner.label_preview_for_pending,
                       runner.write_labels_for_pending, runner.save_intake_record_for_pending):
            with self.assertRaises(web.Conflict):
                action(first)
        self.client.create_item.assert_not_called()
        self.printer.assert_not_called()
        self.reader.assert_not_called()

    def test_busy_import_fails_without_reassigning_receipt(self):
        runner = self.runner
        entered, release = threading.Event(), threading.Event()

        def commit(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(3))
            return ITEM

        self.client.create_item.side_effect = commit
        thread = threading.Thread(target=runner.commit_pending, args=(guard(self.latest()),))
        thread.start()
        try:
            self.assertTrue(entered.wait(2))
            with self.assertRaises(web.Conflict):
                runner.import_intake_record({"pending_item": draft("b")})
            with self.assertRaises(web.Conflict):
                runner.commit_pending(guard(self.latest()))
        finally:
            release.set()
            thread.join(4)
        self.assertEqual(self.latest()["committed_item"]["id"], "a")
        saved = json.loads(next(self.records.glob("*.json")).read_text(encoding="utf8"))
        self.assertEqual(saved["gui"]["pending_item"]["id"], "a")
        self.assertEqual(saved["summary"]["item_id"], "a")
        self.assertEqual(self.client.create_item.call_count, 1)

    def test_edit_clear_archive_reimport_and_retry(self):
        runner = self.runner
        request = guard(self.latest())
        runner.save_intake_record_for_pending(dict(request, editable={
            "width_mm": 80, "height_mm": 15, "weight_g": None}))
        saved = json.loads(next(self.records.glob("*.json")).read_text(encoding="utf8"))
        runner.import_intake_record(saved)
        with self.assertRaises(web.Conflict):
            runner.commit_pending(request)
        self.client.create_item.side_effect = HomeboxError("retry", operation={
            "stage": "details", "item_id": "a", "asset_code": CODE})
        self.assertFalse(runner.commit_pending(guard(self.latest()))[0])
        self.assertEqual(self.latest()["commit_operation"]["stage"], "details")
        self.client.resume_item.return_value = ITEM
        self.assertTrue(runner.commit_pending(guard(self.latest()))[0])
        p = self.latest()
        self.assertIsNone(p["measurement"]["weight_g"])
        self.assertTrue(p["measurement"]["dimensions_confirmed"])
        self.assertEqual(p["raw_measurement"]["width_mm"], 100)
        self.assertEqual(p["measurement"]["width_mm"], 80)
        self.assertEqual(self.client.create_item.call_count, 1)
        self.client.resume_item.assert_called_once_with(p["operation_id"], image_cv2=None)
        with self.assertRaises(web.Conflict):
            runner.commit_pending(guard(p))

    def test_ambiguous_location_does_not_create(self):
        self.client.resolve_location_id_exact.side_effect = HomeboxError("offline")
        request = dict(guard(self.latest()), suggested_location="Second", create_missing_location=True)
        self.assertFalse(self.runner.commit_pending(request)[0])
        self.client.create_location.assert_not_called()
        self.client.create_item.assert_not_called()

    def test_failed_rfid_is_archived_and_retry_does_not_print(self):
        runner = self.runner
        runner.commit_pending(guard(self.latest()))
        options = dict(print_pet_labels=True, write_rfid_tags=True,
                       rfid_target_epc="1122", rfid_new_epc=HEX, rfid_port="COM7", asset_code=CODE)
        self.printer.return_value = {"printed": True, "human_queued": True, "code_queued": True}
        self.device.write_epc_hex.return_value = {"written": True, "verified": False, "error": "ambiguous"}
        request = dict(guard(self.latest()), **options)
        for key in ("asset_code", "rfid_new_epc", "committed_item_id", "rfid_port"):
            with self.assertRaises(web.Conflict):
                runner.write_labels_for_pending({**request, key: "1234"})
        self.printer.assert_not_called()
        self.assertFalse(runner.write_labels_for_pending(request)[0])
        self.assertNotIn("labeled_at", self.latest())
        self.assertEqual(self.latest()["intake_record"]["reason"], "label_partial")
        self.assertEqual(len(list(self.records.glob("*.json"))), 2)
        with self.assertRaises(web.Conflict):
            runner.write_labels_for_pending(request)
        options.update(print_pet_labels=False, rfid_target_epc=HEX)
        self.device.write_epc_hex.return_value = {"written": False, "verified": True, "verify_only": True}
        self.assertTrue(runner.write_labels_for_pending(dict(guard(self.latest()), **options))[0])
        self.assertEqual(self.printer.call_count, 1)
        self.assertTrue(self.latest()["label_result"]["human_queued"])

    def test_old_epc_already_registered_blocks_both_outputs(self):
        self.runner.commit_pending(guard(self.latest()))
        self.client.inventory_index.return_value.require_complete.return_value.lookup.return_value = (
            "matched", {"id": "another-item"})
        with self.assertRaises(web.Conflict):
            self.runner.write_labels_for_pending(dict(
                guard(self.latest()), print_pet_labels=True, write_rfid_tags=True,
                rfid_target_epc=b"2607060002".hex(), rfid_new_epc=HEX, rfid_port="COM7", asset_code=CODE))
        self.printer.assert_not_called()
        self.reader.assert_not_called()

    def test_identification_cannot_supersede_an_intake_in_progress(self):
        for fields in ({"commit_operation": {"stage": "details"}}, {"committed_item": ITEM}):
            self.runner._activate(dict(draft(), **fields))
            with self.assertRaisesRegex(web.Conflict, "进入建档"):
                self.runner.start("identify_selection", guard(self.latest()), {})
        with self.assertRaises(ValueError):
            self.runner.import_intake_record({"pending_item": dict(draft(), capture_id="id", operation_id="other")})

    def test_cli_manifest_recovery_checks_original_images(self):
        args = main.build_parser().parse_args(["scan-once", "--dry-run", "--homebox-url", self.client.base_url])
        photo = main.save_scan_image(np.ones((20, 20, 3), np.uint8))
        result = main.write_result(args, {"name": "fixture"}, photo, {"source_image": str(photo)})
        self.runner.load_pending_from_result(result["result_name"])
        self.assertEqual(self.latest()["operation_id"], "intake:" + result["capture_id"])
        photo.write_bytes(photo.read_bytes() + b"changed")
        with self.assertRaisesRegex(ValueError, "采集图片"):
            self.runner.load_pending_from_result(result["result_name"])

    def test_scale_discards_weight_removed_during_cooldown(self):
        from scale import ElectronicScaleReader, ScaleReading

        reader = Mock()
        reader.read_once.side_effect = [
            ScaleReading(10, True, "ST"), ScaleReading(0, False, "US"),
            ScaleReading(20, True, "ST"), ScaleReading(20, True, "ST"),
        ]
        with patch("scale.time.monotonic", side_effect=[0, 1, 5]):
            settled = ElectronicScaleReader.wait_for_stable(reader, stable_count=1, cooldown_s=0.1)
        self.assertEqual(settled.weight_g, 20)

    def test_duplicate_or_missing_binding_blocks_all_devices(self):
        runner = self.runner
        runner.commit_pending(guard(self.latest()))
        self.client.verify_asset_binding.side_effect = HomeboxError("duplicate")
        with self.assertRaises(HomeboxError):
            runner.write_labels_for_pending(dict(guard(self.latest()), print_pet_labels=True, asset_code=CODE))
        self.printer.assert_not_called()
        self.reader.assert_not_called()

    def test_capture_freezes_weight_and_rejects_mixed_sources(self):
        r = self.runner
        scale = dict(weight_g=12.3, connected=True, stable=True, updated_at=web.now_ms())
        with patch.object(threading.Thread, "start"), patch.object(web.threading, "Thread", wraps=threading.Thread) as thread:
            r.start("capture", {"mode": "auto"}, scale)
            command = thread.call_args.kwargs["args"][0]
        self.assertIsNone(self.latest())
        self.assertEqual(len(list(self.records.glob("*.json"))), 1)
        args = main.build_parser().parse_args(command[2:])
        self.assertEqual(args.weight_g, 12.3)
        with self.assertRaises(ValueError):
            r._finish_capture()
        receipt = main.store_result(None, args, None, np.ones((40, 60, 3), np.uint8),
                                    dict(mode="auto", weight_g=args.weight_g))
        r._append_log("ORBIT_RESULT " + json.dumps(receipt))
        r._finish_capture()
        r.task["running"] = False
        source = r.capture["capture_id"]
        bbox = {"x": .2, "y": .2, "w": .4, "h": .4}
        payload = dict(capture_id=source, bbox=bbox, image_name="other.jpg",
                       aux_image_name="old.jpg", result_name="wrong.json", weight_g=999)
        for bad in (dict(connected=False), dict(stable=False), dict(updated_at=1), dict(weight_g=10)):
            with self.assertRaises(web.Conflict):
                r.start("identify_selection", payload, dict(scale, **bad))
        with self.assertRaises(web.Conflict):
            r.start("identify_selection", dict(payload, capture_id="A"), scale)
        with patch.object(threading.Thread, "start"), patch.object(web.threading, "Thread", wraps=threading.Thread) as thread:
            r.start("identify_selection", payload, scale)
            command = thread.call_args.kwargs["args"][0]
        args = main.build_parser().parse_args(command[2:])
        self.assertEqual(Path(args.image).name, receipt["image_name"])
        self.assertIsNone(args.aux_image)
        self.assertEqual(Path(args.measurement_json).name, receipt["result_name"])
        self.assertEqual(args.weight_g, 12.3)
        self.assertEqual(args.source_capture_id, source)
        self.assertNotEqual(args.capture_id, source)
        r._append_log("ORBIT_RESULT " + json.dumps(receipt))
        with self.assertRaises(ValueError):
            r._finish_capture()

    def test_scale_disconnect_and_forged_weight(self):
        scale = web.ScaleMonitor()
        for broken in (dict(connected=False), dict(stable=False), dict(updated_at=1)):
            scale.state.update(weight_g=123.4, connected=True, stable=True, updated_at=web.now_ms())
            scale.state.update(broken)
            cmd, _ = self.runner._build_command("scan", {"new_capture_id": "id", "weight_g": 456}, scale.snapshot())
            self.assertNotIn("--weight-g", cmd)

    def test_serial_port_probe_never_kills_processes(self):
        handler = object.__new__(web.OrbitHandler)
        self.reader.side_effect = E710Error("occupied")
        with patch.object(web.subprocess, "run") as external:
            self.assertFalse(handler._rfid_release({"rfid_port": "COM7"})["ok"])
            external.assert_not_called()
        self.reader.side_effect = None
        with web.reader_session("COM7", 115200):
            with self.assertRaises(E710Error):
                with web.reader_session("COM7", 115200):
                    self.fail("reader cannot be double opened")

    def test_startup_endpoint_override_does_not_reuse_credentials(self):
        web.LOCAL_RUNTIME_CONFIG.update(homebox_url="http://one.invalid", homebox_password="old",
                                        ai_api_base="https://one.invalid/api", ai_api_key="legacy")
        with patch.dict(os.environ, {"OPENAI_API_KEY": "provider-only"}, clear=True):
            previous = web.startup_credentials("http://one.invalid", "https://one.invalid/api", "openai")
            self.assertEqual(previous["homebox_password"], "old")
            self.assertEqual(previous["ai_api_key"], "legacy")
            new = web.startup_credentials("http://two.invalid", "https://two.invalid/api", "openai")
            self.assertFalse(any(new.values()))
            gemini = web.startup_credentials("http://two.invalid", web.default_cloud_base("gemini"), "gemini")
            self.assertFalse(gemini["ai_api_key"])

    def test_secret_scope(self):
        web.update_runtime_config({"homebox_token": "fixture-secret", "ai_api_key": "fixture-key"})
        saved = web.LOCAL_CONFIG_PATH.read_text(encoding="utf8")
        self.assertNotIn("fixture-secret", saved)
        self.assertNotIn("fixture-key", saved)
        web.update_runtime_config({"homebox_url": "http://other.invalid", "ai_api_base": "https://other.invalid/v1"})
        self.assertFalse(web.public_config()["homebox_has_token"])
        self.assertFalse(web.public_config()["ai_has_api_key"])
        self.assertNotIn("HOMEBOX_TOKEN", web.base_env())
        self.assertNotIn("ORBIT_AI_API_KEY", web.base_env())

    def test_http_stale_submissions_conflict_before_external_calls(self):
        with web.OrbitHTTPServer(("127.0.0.1", 0), web.OrbitHandler) as server:
            worker = threading.Thread(target=server.serve_forever, args=(.02,), daemon=True)
            worker.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}/api/"
                with requests.Session() as browser:
                    browser.trust_env = False
                    first = browser.get(url + "task", timeout=3).json()["pending_item"]
                    response = browser.post(url + "import_intake_record", json={"pending_item": draft("b")}, timeout=3)
                    self.assertTrue(response.json()["ok"])
                    for route in ("commit", "write_labels", "label_preview", "discard_pending"):
                        stale = browser.post(url + route, json=guard(first), timeout=3)
                        self.assertEqual(stale.status_code, 409)
                        self.assertEqual(stale.json()["task"]["pending_item"]["id"], "b")
            finally:
                server.shutdown()
                worker.join(3)
        self.client.create_item.assert_not_called()
        self.printer.assert_not_called()

    def test_reader_error_partial_coverage_and_duplicate_codes(self):
        handler = object.__new__(web.OrbitHandler)
        handler._rfid_inventory = Mock(return_value=dict(ok=True, **tags(HEX)))
        self.client.get_locations.return_value = [{"id": "right", "path": "B / Second"}]
        self.client.list_items.return_value = {"entities": [dict(ITEM, locationId="right")]}
        from inventory import InventoryIndex
        self.client.inventory_index.side_effect = lambda: InventoryIndex(self.client)
        match = handler._find_rfid({})
        self.assertEqual(match["tags"][0]["item"]["location"], "B / Second")
        self.assertEqual(match["tags"][0]["status"], "matched")
        self.client.list_items.return_value = [ITEM, dict(ITEM, id="b")]
        self.assertEqual(handler._find_rfid({})["tags"][0]["status"], "duplicate")
        self.client.list_items.side_effect = TimeoutError()
        incomplete = handler._find_rfid({})
        self.assertFalse(incomplete["ok"])
        self.assertEqual(incomplete["tags"][0]["status"], "unavailable")
        self.client.list_items.side_effect = [{"total": 2, "items": [ITEM]}, TimeoutError()]
        self.assertEqual(handler._find_rfid({})["tags"][0]["status"], "partial")


class DeviceTests(unittest.TestCase):
    def setUp(self):
        self.r = E710Reader()
        for method in ("inventory_once", "set_access_epc_match", "write_tag", "cancel_access_epc_match"):
            setattr(self.r, method, Mock(return_value={}))
        wait = patch("rfid_e710.time.sleep")
        wait.start()
        self.addCleanup(wait.stop)

    def write(self, old="1122"):
        return self.r.write_epc_hex(HEX, expected_current_epc=old)

    def test_preflight_does_not_choose_strongest(self):
        for ambiguous in (tags("1122", HEX), tags(), tags("3344"), dict(tags("1122"), errors=["device"])):
            self.r.inventory_once.side_effect = [tags("1122"), ambiguous]
            with self.assertRaises(E710Error):
                self.write()
        self.r.write_tag.assert_not_called()

    def test_verify_existing_code_and_unstable_after_write(self):
        self.r.inventory_once.return_value = tags(HEX)
        self.assertTrue(self.write(HEX)["verify_only"])
        self.r.write_tag.assert_not_called()
        for bad in (tags("1122"), tags("1122", HEX), tags()):
            self.r.inventory_once.side_effect = [tags("1122"), tags("1122"), tags(HEX), bad]
            self.assertFalse(self.write()["verified"])
        self.r.inventory_once.side_effect = [tags("1122"), tags("1122"), tags(HEX), tags(HEX)]
        self.assertTrue(self.write()["verified"])
        self.assertEqual(self.r.cancel_access_epc_match.call_count, 4)

    def test_no_synthetic_id_or_truncation(self):
        for invalid in (CODE + "0", "x" + CODE, "ORB" + CODE, "1.2", None):
            self.assertEqual(labels.canonical_asset_code(invalid), "")
        self.assertEqual(labels.rfid_epc_code({"id": "a"}), "")
        self.assertEqual(labels.canonical_asset_code("260-7060001"), CODE)
        self.assertEqual(labels.canonical_asset_code("ORB-" + CODE), CODE)
        self.assertEqual(labels.marker_id("2607060017"), labels.marker_id("2607060060"))
        self.assertNotEqual(labels.rfid_epc_hex({"assetId": "2607060017"}),
                            labels.rfid_epc_hex({"assetId": "2607060060"}))

    def test_partial_queue_result(self):
        with patch.object(labels, "human_label_image"), patch.object(labels, "code_label_image"), \
             patch.object(labels, "print_raster_image"), patch.object(labels, "save_preview"), \
             patch.object(labels, "print_label_image", side_effect=[None, OSError("queue error")]):
            result = labels.print_item_label_set(ITEM)
        self.assertTrue(result["human_queued"])
        self.assertFalse(result["code_queued"])
        self.assertFalse(result["printed"])
        self.assertIn("queue error", result["error"])
