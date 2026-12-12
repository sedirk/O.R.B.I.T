"""Offline Homebox contracts. No serial ports, network, or real stock records."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "VISION"))

from homebox import HomeboxClient, HomeboxError


def reply(body=None, status=200):
    return Mock(status_code=status, ok=status < 400, json=lambda: body)


class HomeboxTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "intakes.sqlite3"
        self.session = Mock(headers={"Authorization": temp.name})
        self.session.get.return_value = reply({"total": 0, "items": []})
        self.session.post.side_effect = lambda url, json, timeout: reply(dict(json, id="A"), 201)
        self.session.put.return_value = reply()
        self.client = self.new_client()

    def new_client(self, base_url="http://example.invalid"):
        client = HomeboxClient(base_url, journal_path=self.db)
        client.session = self.session
        return client

    def test_interrupted_put_resumes_across_clients(self):
        self.session.put.side_effect = [reply(status=500), reply()]
        item = {"name": "fixture", "assetId": "9999999901", "description": "long " * 120}
        with self.assertRaises(HomeboxError) as ctx:
            self.client.create_item(item, operation_id="intake:1")
        self.assertEqual(ctx.exception.operation["item_id"], "A")
        restarted = self.new_client()
        self.assertEqual(restarted.operation_status("intake:1")["stage"], "details")
        self.session.get.return_value = reply(dict(self.session.post.call_args.kwargs["json"], id="A"))
        saved = restarted.resume_item("intake:1")
        self.assertNotEqual(saved["assetId"], item["assetId"])
        self.assertEqual(restarted.create_item(item, operation_id="intake:1"), saved)
        self.assertEqual(self.session.post.call_count, 1)
        self.assertEqual(self.session.put.call_count, 2)
        self.assertNotIn("[ORBIT-", self.session.put.call_args.kwargs["json"]["description"])
        with self.assertRaises(HomeboxError):
            restarted.create_item({"name": "other"}, operation_id="intake:1")
        with self.assertRaises(HomeboxError):
            self.new_client("http://other.invalid").resume_item("intake:1")

    def test_creation_timeout_needs_a_matching_receipt(self):
        self.session.post.side_effect = TimeoutError()
        with self.assertRaises(HomeboxError):
            self.client.create_item({"name": "A"}, operation_id="interrupted")
        self.assertEqual(self.client.operation_status("interrupted")["stage"], "creating")
        with self.assertRaises(HomeboxError):
            self.client.resume_item("interrupted")
        accepted = dict(self.session.post.call_args.kwargs["json"], id="original")
        self.client.list_items = Mock(return_value={"items": [accepted]})
        self.client.get_item = Mock(return_value=dict(accepted, description="other receipt"))
        with self.assertRaises(HomeboxError):
            self.client.resume_item("interrupted")
        self.session.put.assert_not_called()
        self.client.get_item.return_value = accepted
        self.assertEqual(self.client.resume_item("interrupted")["id"], "original")
        self.session.post.assert_called_once()

    def test_rejected_photo_can_be_retried_alone(self):
        self.session.post.side_effect = [reply({"id": "second"}), reply(status=403), reply()]
        photo = np.zeros((10, 10, 3), np.uint8)
        with self.assertRaises(HomeboxError):
            self.client.create_item({"name": "A"}, image_cv2=photo, operation_id="photo")
        self.assertEqual(self.client.operation_status("photo")["stage"], "photo")
        with self.assertRaises(HomeboxError):
            self.client.resume_item("photo", photo + 1)
        self.session.get.return_value = reply({"id": "second", "assetId": "1234567890"})
        with self.assertRaises(HomeboxError):
            self.client.resume_item("photo", photo)
        self.assertEqual(self.session.post.call_count, 2)
        self.session.get.return_value = reply({"id": "second", "assetId": self.client.operation_status("photo")["asset_code"]})
        self.new_client().resume_item("photo", photo)
        self.session.put.assert_called_once()
        urls = [call.args[0].split("/")[-1] for call in self.session.post.call_args_list]
        self.assertEqual(urls, ["items", "attachments", "attachments"])

    def test_retry_details_requires_same_item_and_code_or_unnumbered_receipt(self):
        self.session.post.side_effect = [reply({"id": "A"})]
        self.session.put.side_effect = [reply(status=500), reply()]
        with self.assertRaises(HomeboxError):
            self.client.create_item({"name": "A"}, operation_id="op")
        payload = self.session.post.call_args.kwargs["json"]
        for row in (dict(payload, id="other"), dict(payload, id="A", assetId="0000000000"), {"id": "A"}):
            self.session.get.return_value = reply(row)
            with self.assertRaises(HomeboxError):
                self.client.resume_item("op")
            self.session.put.assert_called_once()
        self.session.get.return_value = reply({"id": "A", "description": payload["description"]})
        self.assertEqual(self.client.resume_item("op")["id"], "A")
        self.session.post.assert_called_once()
        self.assertEqual(self.session.put.call_count, 2)

    def test_unexpected_creation_receipt_preserves_id_and_blocks_write(self):
        self.session.post.side_effect = [reply({"id": "A", "assetId": "1111111111"})]
        with self.assertRaises(HomeboxError) as ctx:
            self.client.create_item({"name": "A"}, operation_id="op", asset_code="1111111112")
        self.assertEqual(ctx.exception.operation["item_id"], "A")
        self.assertEqual(self.client.operation_status("op")["stage"], "creating")
        with self.assertRaises(HomeboxError):
            self.client.resume_item("op")
        self.session.post.assert_called_once()
        self.session.put.assert_not_called()

    def test_ambiguous_attachment_does_not_repost(self):
        self.session.post.side_effect = [reply({"id": "second"}), TimeoutError()]
        photo = np.zeros((10, 10, 3), np.uint8)
        with self.assertRaises(HomeboxError):
            self.client.create_item({"name": "A"}, image_cv2=photo, operation_id="photo")
        filename = self.session.post.call_args.kwargs["data"]["name"]
        self.client.get_item = Mock(return_value={"attachments": []})
        with self.assertRaises(HomeboxError):
            self.client.resume_item("photo", photo)
        self.client.get_item.return_value = {
            "id": "second", "assetId": self.client.operation_status("photo")["asset_code"],
            "attachments": [{"name": filename}],
        }
        self.client.resume_item("photo", photo)
        self.assertEqual(self.session.post.call_count, 2)

    def test_operation_draft_uses_frozen_values_and_rejects_a_different_scan(self):
        photo = np.arange(60, dtype=np.uint8).reshape(4, 5, 3)
        self.session.post.side_effect = [reply({"id": "item", "token": "private", "url": "?token=private"}), reply()]
        self.client.get_locations = Mock(return_value=[{"id": "L", "name": "L2"}])
        self.client.create_item(
            {"name": "original", "suggested_location": "L2", "password": "private", "size": "stale"},
            operation_id="local", location_id="L", image_cv2=photo, weight_g=0,
            dimensions={"measurement_reliable": False, "width_mm": 10, "height_mm": 40},
        )
        restarted = self.new_client()
        self.assertIsNone(restarted.operation_draft("other"))
        frozen = restarted.operation_draft("local", photo.copy())
        self.assertEqual(frozen["operation"], restarted.operation_status("local"))
        self.assertEqual(frozen["location_id"], "L")
        self.assertEqual(frozen["measurement"], {"weight_g": 0, "width_mm": None, "height_mm": None,
                                                  "dimensions_confirmed": False})
        self.assertNotIn("private", str(frozen))
        self.assertNotIn("stale", str(frozen))
        self.assertNotIn("private", str(restarted.resume_item("local")))
        for restore in (restarted.resume_item, restarted.operation_draft):
            with self.assertRaises(HomeboxError):
                restore("local", photo + 1)
            with self.assertRaises(HomeboxError):
                restore("local", photo.reshape(5, 4, 3))

    def test_parallel_reservations_and_replays(self):
        def commit(operation_id):
            return self.new_client().create_item({"name": "identical"}, operation_id=operation_id)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(commit, ["first", "second", "second", "first"]))
        self.assertEqual(self.session.post.call_count, 2)
        self.assertEqual(results[0], results[3])
        self.assertEqual(results[1], results[2])
        self.assertNotEqual(results[0]["assetId"], results[1]["assetId"])

    def test_ids_are_exact_and_reserved(self):
        self.session.get.return_value = reply({"entities": [{"id": "x", "assetId": "260-7060001"}]})
        for code in ("2607060001", "ORB-2607060001", "26070600011", "123"):
            with self.subTest(code=code), self.assertRaises(HomeboxError):
                self.client.create_item({"name": "fixture"}, asset_code=code)
        self.session.post.assert_not_called()
        self.client.create_item({"name": "fixture"}, asset_code="2607060002", operation_id="one")
        with self.assertRaises(HomeboxError):
            self.client.create_item({"name": "fixture"}, asset_code="2607060002", operation_id="two")
        self.assertEqual(self.client.verify_asset_binding("x", "2607060001")["id"], "x")
        with self.assertRaises(HomeboxError):
            self.client.verify_asset_binding("y", "2607060001")

    def test_location_paths_reorder_move_and_same_name(self):
        locations = [
            {"id": "a", "name": "A"}, {"id": "b", "name": "B"},
            {"id": "a2", "parentId": "a", "name": "第二层"},
            {"id": "b2", "parent": {"id": "b"}, "name": "第二层"},
        ]
        self.session.get.return_value = reply(locations)
        for _ in range(2):
            locations.reverse()
            with self.assertRaises(HomeboxError):
                self.client.resolve_location_id_exact("第二层")
            self.assertEqual(self.client.resolve_location_id_exact("B / 第二层"), "b2")
        locations[-1].update(name="改名", parent={"id": "a"})
        self.assertEqual(self.client.resolve_location_id_exact("第二层", "b2"), "b2")
        self.assertEqual(self.client.resolve_location_id_exact("A / 改名"), "b2")
        locations.append({"id": "legacy", "name": "格", "parent": "柜"})
        self.assertEqual(self.client.resolve_location_id_exact("柜 / 格"), "legacy")
        with self.assertRaises(HomeboxError):
            self.client.resolve_location_id_exact("改名", "b2", "other-instance")
        with self.assertRaises(HomeboxError):
            self.client.resolve_location_id_exact("改名", "missing")
        self.session.get.return_value = reply(status=500)
        with self.assertRaises(HomeboxError):
            self.client.resolve_location_id_exact("new")

    def test_entity_endpoints_and_confirmation(self):
        tree = [{"id": "b", "type": "location", "name": "B", "children": [
            {"id": "b2", "entityType": {"isLocation": True}, "name": "层二"},
            {"id": "x", "name": "item"},
        ]}]
        self.session.get.side_effect = [
            reply(status=404), reply(tree), reply(status=404), reply({"entities": []}),
        ]
        self.session.post.side_effect = [reply(status=404), reply({"id": "created"})]
        self.client.create_item({"name": "item", "suggested_location": "B / 层二"}, operation_id="p")
        self.assertEqual(self.session.post.call_args.kwargs["json"]["parentId"], "b2")
        self.assertTrue(self.session.put.call_args.args[0].endswith("/entities/created"))

    def test_unknown_tags_protected_and_manual_measurements_authoritative(self):
        self.client.get_tags = Mock(return_value=[{"id": "old", "name": "optics"}])
        self.client.create_tag = Mock(return_value={"id": "new"})
        data = {"name": "part", "tags": ["optics", "new"], "size": "100 x 20 mm"}
        with self.assertRaises(HomeboxError):
            self.client.create_item(data, operation_id="a")
        self.client.create_tag.assert_not_called()
        self.client.create_item(data, operation_id="a", confirmed_new_tags=["new"],
                                dimensions={"width_mm": 80, "height_mm": 15, "weight_g": 12,
                                            "measurement_reliable": False, "dimensions_confirmed": True},
                                weight_g=None)
        self.client.create_tag.assert_called_once()
        body = self.session.put.call_args.kwargs["json"]
        self.assertEqual(body["tagIds"], ["old", "new"])
        self.assertEqual(body["fields"], [{"name": "Measured Size", "type": "text",
                                           "textValue": "80.0 x 15.0 mm"}])
        self.assertNotIn("重量", body["description"])

    def test_both_page_shapes_duplicate_codes_and_unavailable_after_success(self):
        items = [{"id": str(i), "assetId": str(2607060001 + i)} for i in range(501)]

        def page_response(page, page_size):
            start = (page - 1) * page_size
            field = "items" if page % 2 else "entities"
            return {field: items[start:start + page_size], "total": len(items)}

        self.client.list_items = Mock(side_effect=page_response)
        index = self.client.inventory_index()
        self.assertEqual(index.metadata["pages"], 6)
        self.assertEqual(index.lookup("2607060501"), ("matched", items[-1]))
        self.assertEqual(index.lookup("2607060502"), ("unregistered", None))
        self.assertIs(self.client.inventory_index(max_age_seconds=5), index)
        self.client.list_items.side_effect = TimeoutError()
        failed = self.client.inventory_index()
        self.assertEqual(failed.lookup("2607060501"), ("unavailable", None))
        self.assertEqual(failed.metadata["last_success_ms"], index.metadata["last_success_ms"])
        self.client.list_items.side_effect = [page_response(1, 100), TimeoutError()]
        partial = self.client.inventory_index()
        self.assertEqual(partial.lookup("2607060001"), ("partial", None))
        self.assertEqual(partial.lookup("2607060501"), ("partial", None))
        self.client.list_items.side_effect = page_response
        items[-1]["assetId"] = "260-7060001"
        self.assertEqual(self.client.inventory_index().lookup("2607060001"), ("duplicate", None))
        with self.assertRaises(HomeboxError):
            self.client.verify_asset_binding("0", "2607060001")

    def test_incomplete_inventory_cannot_authorize_item_creation(self):
        for response in ({"wrong": []}, {"items": [], "total": 12},
                         {"items": [{"id": "1", "assetId": "2607060001", "asset_id": "2607060002"}]},
                         {"entities": [{"id": "1"}, {"id": "1"}]}):
            self.session.get.return_value = reply(response)
            with self.subTest(response=response), self.assertRaises(HomeboxError):
                self.client.create_item({"name": "fixture"})
        self.session.post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
