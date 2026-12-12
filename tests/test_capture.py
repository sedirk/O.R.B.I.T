"""Offline checks for capture identity, camera lifecycle and recognition boundaries."""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "VISION"))
import main
import vision
from vision import IntelligentScanner


def preview(value=100):
    return np.full((60, 100, 3), value, dtype=np.uint8)


def measurement(weight=None, aux=None):
    return {
        "mode": "auto", "selection_bbox": {"x": 20, "y": 15, "w": 50, "h": 30,
                                             "image_w": 100, "image_h": 60, "units": "pixels"},
        "display_rotation": 0, "weight_g": weight, "aux_image": str(aux) if aux else None,
        "width_mm": 25, "height_mm": 15, "measurement_reliable": True,
    }


class CameraTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        filter_ = NS(process=lambda depth: depth)
        rs = NS(temporal_filter=lambda: filter_,
                rs2_deproject_pixel_to_point=lambda intr, p, d: [v * d / 1000 for v in p])
        self.stack.enter_context(patch.object(vision, "rs", rs))
        sc = self.sc = IntelligentScanner.__new__(IntelligentScanner)
        sc.depth_scale, sc.scale_ai_rotate, sc.scale_depth_delta_mm = .001, 0, 35
        sc.spatial = sc.temporal = filter_
        sc.color_width, sc.color_height = 1920, 1080
        sc.scale_roi = "0.3,0.1,0.35,0.4"
        sc.get_scale_object_bbox = sc.get_scale_color_bbox = lambda *args: None
        self.rgb = np.zeros((1080, 1920, 3), dtype=np.uint8)
        self.raw = np.full((1080, 1920), 500, dtype=np.uint16)
        self.color = NS(get_data=lambda: self.rgb,
                        profile=NS(as_video_stream_profile=lambda: NS(get_intrinsics=lambda: None)))
        self.depth = NS(get_data=lambda: self.raw, as_depth_frame=lambda: self.depth)

    def test_sensor_to_preview_to_retake_in_all_modes(self):
        sc = self.sc
        for mode in main.SCAN_MODES:
            for angle in ((0, 90, 180, 270) if mode == "scale" else (0,)):
                with self.subTest(mode=mode, angle=angle):
                    sc.scale_ai_rotate = angle
                    box = (240, 120, 200, 100) if mode == "macro" else (1200, 600, 200, 100)
                    expected = (880, 420, 200, 100) if mode == "macro" else box

                    def segment(img, **kwargs):
                        if mode == "scale" and img.shape != self.rgb.shape:
                            return None, None
                        return box, np.ones(img.shape[:2], dtype=np.uint8)

                    sc.get_visual_foreground_bbox = segment
                    # Exercise geometric reprojection without Open3D or a camera.
                    points = np.tile([[.625, 600 / 1080, 1], [1400 / 1920, 700 / 1080, 1]], (300, 1))
                    cloud = NS(points=points, remove_statistical_outlier=lambda **kw: (cloud, []),
                               segment_plane=lambda **kw: (None, []), select_by_index=lambda *a, **kw: cloud,
                               cluster_dbscan=lambda **kw: np.zeros(600, dtype=int),
                               get_axis_aligned_bounding_box=lambda: NS(get_extent=lambda: [.1, .05, .1]))
                    sc.color_fx, sc.color_fy, sc.color_ppx, sc.color_ppy = 1920, 1080, 0, 0
                    intr = NS(intrinsic_matrix=np.diag([480, 270, 1]))
                    fake = NS(camera=NS(PinholeCameraIntrinsic=lambda *a: intr),
                              geometry=NS(Image=lambda x: x, PointCloud=NS(create_from_depth_image=lambda *a, **kw: cloud)))
                    with patch.object(vision, "_open3d", return_value=fake):
                        image, width, height = sc.process_frame(self.color, self.depth, mode)
                    self.assertEqual(image.shape[:2], (1920, 1080) if angle % 180 else (1080, 1920))
                    selection = sc.normalized_selection(sc.last_measurement_meta)
                    sensor_box = sc._display_bbox_to_sensor_bbox(selection, mode)
                    self.assertEqual(sc._normalized_bbox_to_pixels(sensor_box, 1920, 1080), expected)
                    _, w, h = sc.process_selection_frame(self.color, self.depth, mode, selection)
                    self.assertEqual(selection, sc.normalized_selection(sc.last_measurement_meta))
                    self.assertAlmostEqual(w, width)
                    self.assertAlmostEqual(h, height)

    def test_no_depth_still_returns_full_preview_and_no_dimensions(self):
        self.sc.get_visual_foreground_bbox = lambda img, **kw: (
            (0, 0, 200, 100), np.ones(img.shape[:2], dtype=np.uint8))
        for mode in main.SCAN_MODES:
            self.raw.fill(0)
            for frame in (None, self.depth):
                image, w, h = self.sc.process_frame(self.color, frame, mode)
                self.assertEqual(image.shape, self.rgb.shape)
                self.assertEqual((w, h), (None, None))
                self.assertFalse(self.sc.last_measurement_meta["measurement_reliable"])
            self.raw.fill(500)
            self.raw[:100, :200] = 0
            _, w, h = self.sc.process_selection_frame(self.color, self.depth, mode, (0, 0, 200/1920, 100/1080))
            self.assertEqual((w, h), (None, None))  # No fallback to background depth.

    def test_twenty_handoffs_and_recovery(self):
        sc = self.sc
        sc.pipeline = Mock()
        sc.config = object()
        sc.pipeline_running = False
        sc._configure_camera = Mock()
        sc.aux_release_realsense = True
        sc.exposure_settle_frames = 1
        sc._prepare_color_auto_exposure = Mock()
        sc._wait_aligned_frame = lambda: (True, True)
        sc.process_frame = lambda *a, **kw: (preview(), 10, 20)
        sc._should_retry_exposure = lambda stats: False
        sc._enhance_crop_for_ai = lambda image, stats: (image, False)
        sc.pipeline.wait_for_frames.side_effect = lambda: self.assertTrue(sc.pipeline_running)
        for index in range(20):
            sc.aux_camera_enabled = index % 3 != 0
            sc.capture_auxiliary_view = Mock(return_value=(None, None))
            if index % 3 == 1:
                sc.capture_auxiliary_view.return_value = (preview(index), Path("aux.jpg"))
            if index % 3 == 2:
                sc.capture_auxiliary_view.side_effect = OSError("aux missing")
            _, meta = sc.capture_object()
            self.assertEqual(bool(meta["aux_image"]), index % 3 == 1)
            self.assertEqual(sc.last_aux_image is not None, index % 3 == 1)
        sc.pipeline.wait_for_frames.side_effect = RuntimeError("device removed")
        with self.assertRaises(RuntimeError):
            sc.capture_object()
        self.assertFalse(sc.pipeline_running)
        sc.pipeline.wait_for_frames.side_effect = None
        sc.capture_object()
        sc.release()
        self.assertEqual(sc.pipeline.start.call_count, sc.pipeline.stop.call_count)
        self.assertEqual(sc.pipeline.start.call_count, sc._configure_camera.call_count)

    def test_failed_configuration_releases_pipeline(self):
        sc = self.sc
        sc.pipeline, sc.pipeline_running, sc.config = Mock(), False, object()
        sc._configure_camera = Mock(side_effect=RuntimeError("missing stream"))
        with self.assertRaises(RuntimeError):
            sc._start_camera()
        sc.pipeline.stop.assert_called_once()
        self.assertFalse(sc.pipeline_running)

    def test_failed_stop_does_not_leave_reader_marked_running(self):
        sc = self.sc
        sc.pipeline, sc.pipeline_running = Mock(), True
        sc.pipeline.stop.side_effect = RuntimeError("device removed")
        self.assertFalse(sc._release_realsense_for_aux())
        self.assertFalse(sc.pipeline_running)
        sc.release()
        sc.pipeline.stop.assert_called_once()

    def test_rejected_exposure_preserves_first_measurement_and_pixels(self):
        sc = self.sc
        sc.pipeline, sc.pipeline_running = Mock(), True
        sc.aux_camera_enabled = False
        sc.exposure_settle_frames = 0
        sc._prepare_color_auto_exposure = Mock()
        sc._wait_aligned_frame = lambda: (True, True)
        sc.exposure_target_mean, sc.exposure_highlight_p98, sc.exposure_clip_ratio = 60, 242, .01
        sc._should_retry_exposure = sc._try_manual_exposure_adjustment = lambda stats: True
        sc._enhance_crop_for_ai = lambda image, stats: (image, False)
        frames = iter(((60, 20), (255, 40)))

        def process(*args, **kwargs):
            value, x = next(frames)
            sc.last_measurement_meta = measurement()
            sc.last_measurement_meta["selection_bbox"]["x"] = x
            return preview(value), 25, 15

        sc.process_frame = process
        image, meta = sc.capture_object()
        self.assertEqual(image[0, 0, 0], 60)
        self.assertEqual(meta["selection_bbox"]["x"], 20)
        self.assertTrue(meta["exposure_retried"])


class IntakeTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.folder = Path(self.stack.enter_context(tempfile.TemporaryDirectory(prefix="orbit with spaces ")))
        self.stack.enter_context(patch.object(main, "LOG_DIR", self.folder))
        self.stack.enter_context(patch.object(main, "ROOT", self.folder))
        self.client = self.stack.enter_context(patch.object(main, "build_homebox")).return_value
        self.client.create_item.return_value = {"id": "abc"}
        self.client.get_tags.return_value = [{"name": "工具"}]
        self.client.get_locations.return_value = [{"name": "二层", "path": f"{x} / 二层"} for x in "AB"]
        self.ask = self.stack.enter_context(patch.object(IntelligentScanner, "ask_ollama"))
        self.ask.return_value = '{"name":"卡尺","assetId":"abc","tags":["工具","新分类"]}'
        self.sc = IntelligentScanner.__new__(IntelligentScanner)
        self.sc.ai_provider = "ollama"
        self.sc.release = Mock()
        self.sc.capture_object = Mock(return_value=(preview(), measurement()))
        self.sc.last_aux_image = None
        self.stack.enter_context(patch.object(main, "make_scanner", return_value=self.sc))

    def cli(self, *args, success=True):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            status = main.main(list(map(str, args)))
        self.assertEqual(status, int(not success), buf.getvalue())
        receipts = [json.loads(line.split(" ", 1)[1]) for line in buf.getvalue().splitlines()
                    if line.startswith("ORBIT_RESULT ")]
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]["ok"], success)
        return receipts[0]

    def source(self, receipt):
        return ["--image", self.folder / receipt["image_name"], "--source-capture-id", receipt["capture_id"],
                "--measurement-json", self.folder / receipt["result_name"], "--bbox", "0.2,0.25,0.5,0.5"]

    def load(self, receipt):
        return json.loads((self.folder / receipt["result_name"]).read_text(encoding="utf-8"))

    def test_retake_never_borrows_aux_depth_or_weight_and_can_be_reselected(self):
        aux = main.save_scan_image(preview(1))
        self.sc.capture_object.return_value = (preview(), measurement(321.5, aux))
        first = self.cli("capture", "--capture-id", "first", "--weight-g", 321.5, "--weight-at", 123456)
        self.assertEqual(first["aux_image_name"], aux.name)
        second_meta = dict(measurement(), width_mm=None, height_mm=None, measurement_reliable=False)
        self.sc.capture_object.return_value = (preview(2), second_meta)
        second = self.cli("identify-selection-live", "--dry-run", *self.source(first), "--aux-image", aux)
        self.assertNotEqual(first["image_name"], second["image_name"])
        self.assertIsNone(second["aux_image_name"])
        self.assertIsNone(self.ask.call_args.kwargs["aux_image"])
        result = self.load(second)
        self.assertEqual(result["source_capture_id"], "first")
        for key in ("aux_image", "weight_g", "weight_at", "width_mm", "height_mm"):
            self.assertIsNone(result["measurement"][key])
        self.assertEqual(main.read_image(result["image"]).shape[:2], (30, 50))
        self.assertEqual(main.read_image(self.folder / second["image_name"]).shape[:2], (60, 100))
        third = self.cli("identify-image", "--dry-run", *self.source(second))
        self.assertEqual(second["image_name"], third["image_name"])
        self.assertNotEqual(second["result_name"], third["result_name"])
        self.assertEqual(self.load(first)["measurement"]["weight_at"], 123456)

    def test_mismatched_or_replaced_files_fail_before_recognition(self):
        first = self.cli("capture")
        second = self.cli("capture")
        src = self.source(first)
        for opt, value in [("--source-capture-id", second["capture_id"]),
                           ("--homebox-url", "http://other-instance.invalid"),
                           ("--image", self.folder / second["image_name"]),
                           ("--aux-image", self.folder / second["image_name"]),
                           ("--measurement-json", self.folder / second["result_name"]),
                           ("--bbox", "nan,0,0.1,0.1")]:
            self.cli("identify-image", *src, opt, value, success=False)
        cv2.imwrite(str(self.folder / first["image_name"]), preview(55))
        self.cli("identify-image", *src, success=False)
        self.ask.assert_not_called()

    def test_replacement_during_model_call_does_not_bind_new_pixels(self):
        first = self.cli("capture")

        def replace_image(*args, **kwargs):
            cv2.imwrite(str(self.folder / first["image_name"]), preview(3))
            return '{"name":"卡尺"}'

        self.ask.side_effect = replace_image
        self.cli("identify-image", *self.source(first), success=False)
        self.client.create_item.assert_not_called()

    def test_same_second_two_files_offline_changed_crop_and_missing_camera(self):
        with patch.object(main.time, "time", return_value=1000):
            a, b = self.cli("capture"), self.cli("capture")
        self.assertNotEqual(a["result_name"], b["result_name"])
        src = self.source(a)
        changed = self.cli("identify-image", "--dry-run", *src, "--bbox", "0,0,0.2,0.2")
        self.assertIsNone(self.load(changed)["measurement"]["width_mm"])
        self.sc.capture_object.return_value = (None, None)
        self.cli("identify-selection-live", *src, success=False)
        self.sc.capture_object.side_effect = RuntimeError("missing camera")
        self.cli("capture", success=False)
        self.assertEqual(self.ask.call_count, 1)
        self.assertEqual(self.sc.release.call_count, 4)

    def test_write_failure_and_empty_ai_fail(self):
        with patch.object(cv2, "imwrite", return_value=False):
            self.cli("capture", success=False)
        for content in (None, "{}", "[]", '{"assetId":"100"}', '{"name":null}'):
            self.ask.return_value = content
            self.cli("scan-once", success=False)
        self.client.create_item.assert_not_called()

    def test_cli_requires_confirmation_and_uses_operation_id(self):
        with patch.object(main, "confirm", return_value=False):
            self.cli("scan-once")
            self.client.create_item.assert_not_called()
        with patch.object(main, "confirm", return_value=True):
            receipt = self.cli("scan-once")
        args, kwargs = self.client.create_item.call_args
        self.assertEqual(kwargs["operation_id"], "intake:" + receipt["capture_id"])
        self.assertEqual(args[0]["tags"], ["工具"])
        self.assertEqual(args[0]["suggested_new_tags"], ["新分类"])
        self.assertNotIn("assetId", args[0])
        self.assertTrue(np.array_equal(kwargs["image_cv2"], main.read_image(self.load(receipt)["image"])))

    def test_retry_uses_original_operation_only_and_rejects_changed_crop(self):
        with patch.object(main, "confirm", return_value=True), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            self.client.create_item.side_effect = main.HomeboxError("photo failed")
            self.cli("scan-once", "--capture-id", "stable-id", success=False)
            self.cli("scan-once", "--capture-id", "stable-id", success=False)
            result = "orbit_scan_stable-id.json"
            retry = ["resume-intake", "--result-name", result]
            self.client.operation_status.return_value = {"stage": "photo"}
            self.client.resume_item.return_value = {"id": "abc"}
            self.assertEqual(main.main(retry), 0)
            self.assertEqual(self.client.resume_item.call_args.args, ("intake:stable-id",))
            photo = self.load({"result_name": result})["image"]
            cv2.imwrite(photo, preview(3))
            self.assertEqual(main.main(retry), 1)
            self.assertEqual(main.main(["resume-intake", "--result-name", "../" + result]), 1)
            self.client.resume_item.assert_called_once()
            self.client.create_item.assert_called_once()

    def test_cloud_gets_crop_without_aux_or_locations(self):
        source = self.cli("capture")
        self.cli("identify-image", "--dry-run", "--ai-provider", "openai", *self.source(source))
        args, kwargs = self.ask.call_args
        self.assertEqual(args[0].shape, (30, 50, 3))
        self.assertEqual(kwargs["locations"], [])
        self.assertIsNone(kwargs["aux_image"])
        self.assertIsNone(kwargs["context_image"])
        self.cli("identify-image", "--dry-run", "--ai-provider", "openai",
                 *self.source(source), "--bbox", "0,0,1,1", success=False)
        self.ask.assert_called_once()

    def test_rfid_requires_binding_confirmation_and_verified_readback(self):
        args = ["rfid-write", "--epc-hex", b"2607060017".hex(), "--target-epc", "1122", "--item-id", "abc"]
        with patch.object(main, "E710Reader") as reader, patch.object(main, "confirm") as confirm, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.client.verify_asset_binding.side_effect = main.HomeboxError("mismatch")
            self.assertEqual(main.main(args), 1)
            self.client.verify_asset_binding.side_effect = None
            confirm.return_value = False
            self.assertEqual(main.main(args), 1)
            reader.assert_not_called()
            confirm.return_value = True
            write = reader.return_value.__enter__.return_value.write_epc_hex
            write.return_value = {"verified": False}
            self.assertEqual(main.main(args), 1)
            self.assertEqual(write.call_args.kwargs["expected_current_epc"], "1122")
            self.assertTrue(write.call_args.kwargs["require_single"])

    def test_ai_allowlist_and_confirmed_context(self):
        raw = {"name": "卡尺", "category": "量具", "tags": ["外来", "量具", {}], "suggested_location": "二层",
               "code": "x", "assetId": "y", "weight_g": 20, "confirmed_new_tags": ["外来"]}
        data = IntelligentScanner.normalize_ai_data(raw, ["量具"], ["A / 二层", "B / 二层"])
        self.assertEqual(data["tags"], ["量具"])
        self.assertEqual(data["suggested_new_tags"], ["外来"])
        self.assertIsNone(data["suggested_location"])
        for key in ("code", "assetId", "weight_g", "confirmed_new_tags"):
            self.assertNotIn(key, data)
        record = {"summary": {"item_id": "x", "homebox_url": "local"},
                  "gui": {"pending_item": {"committed_at": 123, "committed_item": {"id": "x"},
                          "ai": {"name": "卡尺"}, "editable": {"name": "游标卡尺", "model": "CD-12",
                                "tags": "量具", "suggested_location": "A / 二层"}}}}
        (self.folder / "one.orbit-intake.json").write_text(json.dumps(record), encoding="utf-8")
        self.assertEqual(main.confirmed_history("another", self.folder), [])
        history = main.confirmed_history("local", self.folder)
        history.insert(0, {"model": "B", "aliases": ["相机"], "tags": ["相机"], "locations": ["B / 二层"]})
        labels = [f"tag{i}" for i in range(60)] + ["相机", "量具"]
        for query in ({"model": "CD12"}, {"name": "卡尺"}):
            candidates = IntelligentScanner.context_candidates(labels, ["B / 二层", "A / 二层"], history, query)
            self.assertEqual(candidates["tags"][0], "量具")
            self.assertEqual(candidates["locations"][0], "A / 二层")


if __name__ == "__main__":
    unittest.main()
