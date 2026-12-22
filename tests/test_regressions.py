"""Offline invariants. Temporary databases only, no game session or remote calls."""
import json
import os
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from types import SimpleNamespace
from unittest.mock import patch

from spe_gacha import he_sdk
from spe_gacha.server import App, make_server
from spe_gacha.stats import compute_all, compute_pool
from spe_gacha.store import Store, import_payload, parse_csv, parse_record


def ten():
    # Official order, newest first. Two fives and repeated identical three-stars.
    return [dict(pool_id="2001", item_name=name, item_type_name="动机" if not lv else "角色",
                 date="2026-12-01 08:00:00", level=lv)
            for name, lv in [("x", 0), ("y", 0), ("x", 0), ("up", 4), ("x", 0),
                             ("x", 0), ("z", 0), ("y", 0), ("off", 3), ("x", 0)]]


class MergeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.s = Store(os.path.join(tmp.name, "db"))
        self.a = self.s.create_manual_account("A")

    def test_official_conflict_confirms_imported_rows(self):
        batch = [ten()[3], ten()[0]]
        self.s.import_records(self.a, batch)
        before = self.s.get_pulls(self.a)
        self.s.merge_official(self.a, "2001", batch)
        with self.assertRaisesRegex(ValueError, "同秒记录不完整"):
            self.s.merge_official(self.a, "2001", batch[:1])
        after = self.s.get_pulls(self.a)
        self.assertEqual([(r["id"], r["seen_order"]) for r in before],
                         [(r["id"], r["seen_order"]) for r in after])
        self.assertTrue(all(r["source"] == "official" and r["order_unknown"] for r in after))

    def test_reversed_ten_keeps_occurrences_and_flags_order(self):
        batch = [ten()[3]] + [ten()[0]] * 9
        self.s.merge_official(self.a, "2001", batch)
        before = self.s.get_pulls(self.a)
        self.assertEqual(compute_pool("2001", before)["currentPity"], 0)
        result = self.s.merge_official(self.a, "2001", batch[::-1], summary=True)
        self.assertEqual((result["inserted"], result["conflicts"]), (0, 1))
        self.s.merge_official(self.a, "2001", batch)
        after = self.s.snapshot(self.a)[2]
        self.assertEqual([r["id"] for r in after], [r["id"] for r in before])
        self.assertEqual(sum(r["item_name"] == "x" for r in after), 9)
        stats = compute_pool("2001", after)
        self.assertEqual(stats["pityStatus"], "order_unknown")
        self.assertIsNone(stats["currentPity"])
        self.assertIsNone(stats["remaining"])

    def test_restore_conflict_over_existing_group(self):
        batch = [ten()[3]] + [ten()[0]] * 9
        self.s.merge_official(self.a, "2001", batch)
        clean = self.s.export_payload(self.a)["records"]
        self.s.merge_official(self.a, "2001", batch[::-1])
        for backup in (self.s.export_payload(self.a)["records"], parse_csv(self.s.export_csv(self.a))):
            other = self.s.create_manual_account("copy")
            self.s.import_records(other, clean)
            self.s.import_records(other, backup, preview=True)
            self.assertFalse(any(r["order_unknown"] for r in self.s.get_pulls(other)))
            self.s.import_records(other, backup)
            self.s.import_records(other, clean)
            self.assertIsNone(compute_pool("2001", self.s.get_pulls(other))["currentPity"])

    def test_conflict_only_affects_possible_resets(self):
        up = dict(rarity=5, is_up=True, pulled_at="a")
        x = dict(rarity=3, pulled_at="b", order_unknown=True)
        for other, since in ((x, 2), (dict(x, rarity=5), None)):
            st = compute_pool("2001", [up, x, other])
            self.assertEqual((st["currentPity"], st["sinceAny"]), (2, since))

        both = [dict(up, order_unknown=True)] * 2
        self.assertEqual(compute_pool("2001", both)["currentPity"], 0)

    def test_provable_limit_after_conflict(self):
        up = dict(rarity=5, is_up=True, pulled_at="a", order_unknown=True)
        x = dict(rarity=3, pulled_at="a")
        for count in (99, 100, 101):
            rows = [up, x] + [dict(x, pulled_at="b")] * count
            st = compute_pool("2001", rows + [dict(up, pulled_at="c", order_unknown=False)])
            self.assertEqual(st["historyError"], count >= 100)
            self.assertEqual(st["fiveStars"][-1]["overLimit"], count >= 100)
            self.assertEqual(st["currentPity"], 0)

    def check_order(self):
        rows = self.s.get_pulls(self.a)
        self.assertEqual([r["item_name"] for r in rows], [r["item_name"] for r in reversed(ten())])
        st = compute_pool("2001", rows)
        self.assertEqual(st["currentPity"], 3)
        self.assertEqual([(r["pullNo"], r["pity"], r["upPity"]) for r in st["fiveStars"]],
                         [(2, 2, 2), (7, 5, 7)])

    def test_raw_snapshot_and_repeated_merge(self):
        records = import_payload({"pools": {"2001": {"rows": ten()}}})
        self.s.import_records(self.a, records)
        self.check_order()
        for _ in range(2):
            self.s.merge_official(self.a, "2001", ten())
            self.check_order()
        self.assertEqual({r["source"] for r in self.s.get_pulls(self.a)}, {"official"})
        self.assertEqual(self.s.import_records(self.a, records)["skipped"], 10)

    def test_manual_import_official_overlap(self):
        self.s.add_manual(self.a, ten()[3])
        self.s.add_manual(self.a, ten()[0])
        with self.assertRaises(ValueError):
            self.s.add_manual(self.a, ten()[0])
        original = self.s.create_manual_account("B")
        self.s.merge_official(original, "2001", ten())
        for recs in (self.s.export_payload(original)["records"], parse_csv(self.s.export_csv(original))):
            self.s.import_records(self.a, recs)
            self.check_order()
            self.s.merge_official(self.a, "2001", ten())
            self.check_order()
        with self.assertRaises(ValueError):
            self.s.add_manual(self.a, ten()[3])

    def test_partial_and_full_restore(self):
        self.s.merge_official(self.a, "2001", ten())
        json_rows = import_payload(self.s.export_payload(self.a))
        csv_rows = parse_csv("\ufeff" + self.s.export_csv(self.a))
        legacy = [{k: v for k, v in r.items() if k != "seen_order"} for r in json_rows]
        for batch in (json_rows[6:7], csv_rows[6:7], legacy, csv_rows[::-1], json_rows):
            victim = self.s.get_pulls(self.a)[6]
            self.assertTrue(self.s.delete_pull(self.a, victim["id"]))
            self.assertEqual(self.s.import_records(self.a, batch)["inserted"], 1)
            self.check_order()
            self.s.merge_official(self.a, "2001", ten())
        self.s.delete_pull(self.a, self.s.get_pulls(self.a)[0]["id"])
        self.s.import_records(self.a, json_rows)
        self.check_order()

    def test_reject_incomplete_or_invalid_window_without_writes(self):
        latest = dict(ten()[0], date="2026-12-02 08:00:00")
        self.s.merge_official(self.a, "2001", [latest] + ten())
        before = self.s.get_pulls(self.a)
        for batch in (ten(), [latest] + ten()[:5], [dict(latest, date="")],
                      [dict(latest, level=10)], [dict(latest, pool_id="3001")], ten() + [latest]):
            with self.assertRaises(ValueError):
                self.s.merge_official(self.a, "2001", batch)
            self.assertEqual(self.s.get_pulls(self.a), before)
        self.s.merge_official(self.a, "2001", [])
        self.assertEqual(self.s.get_pulls(self.a), before)

    def test_legacy_order_unchanged_on_replay(self):
        batch = [dict(row, seen_order=100+i) for i, row in enumerate(ten())]
        self.s.import_records(self.a, batch)
        # Simulate the pre-v2 absolute API offsets retained in existing official databases.
        with self.s._connect() as con:
            con.execute("UPDATE pulls SET source='official'")
            con.commit()
        backup = self.s.export_payload(self.a)["records"]
        self.s.merge_official(self.a, "2001", ten())
        victim = self.s.get_pulls(self.a)[6]
        self.s.delete_pull(self.a, victim["id"])
        self.s.import_records(self.a, [backup[6]])
        self.check_order()

    def test_import_cannot_reorder_official_history(self):
        self.s.merge_official(self.a, "2001", ten())
        snapshot = self.s.export_payload(self.a)["records"]
        snapshot[0]["seen_order"], snapshot[6]["seen_order"] = 3, 9
        snapshot.append(dict(snapshot[-1], item_name="extra", seen_order=-1))
        with self.assertRaisesRegex(ValueError, "顺序"):
            self.s.import_records(self.a, snapshot)
        self.check_order()

    def test_unmatched_local_and_preview(self):
        local = dict(ten()[0], item_name="local")
        self.s.add_manual(self.a, local)
        self.assertEqual(self.s.import_records(self.a, ten(), preview=True)["inserted"], 10)
        self.assertEqual(len(self.s.get_pulls(self.a)), 1)
        result = self.s.merge_official(self.a, "2001", ten(), summary=True)
        self.assertEqual(result["conflicts"], 1)
        self.assertEqual(self.s.get_pulls(self.a)[-1]["item_name"], "local")

    def test_csv_text_protection_and_invalid_import_atomicity(self):
        self.s.add_manual(self.a, dict(ten()[0], item_name="=sample"))
        rec = parse_csv(self.s.export_csv(self.a))[0]
        self.assertEqual(rec["item_name"], "\t=sample")
        self.assertEqual(parse_record(rec)["item_name"], "=sample")
        with self.assertRaisesRegex(ValueError, "第 2 条"):
            self.s.import_records(self.a, [ten()[1], dict(ten()[0], level=99)])
        self.assertEqual(len(self.s.get_pulls(self.a)), 1)

    def test_values_and_dates(self):
        rec = dict(pool_id="2001", item_name="demo", rarity=5, pulled_at="2026-12-01T00:00:00Z")
        for flag in ("false", "0", 0, False):
            normalized = parse_record(dict(rec, is_up=flag))
            self.assertEqual(normalized["is_up"], 0)
            self.assertEqual(normalized["pulled_at"], "2026-12-01 08:00:00")
        for bad in (dict(pool_id="other"), dict(is_up="nope"), dict(is_up=True, rarity=3),
                    dict(pool_id="4001", is_up=True), dict(pulled_at="2026-02-30 12:00:00"),
                    dict(level=1), dict(level=4, is_up=False), dict(rarity=6)):
            with self.assertRaises(ValueError):
                parse_record(dict(rec, **bad))


class StatsTests(unittest.TestCase):
    def test_precision(self):
        for pid, total, count, expected in (("2001", 400, 7, "欧"), ("2001", 600, 7, "正常"),
                                            ("3001", 1067, 20, "正常"), ("3001", 80, 1, "正常")):
            rows = [{"rarity": 5 if i*count//total > (i-1)*count//total else 3, "is_up": True}
                    for i in range(1, total+1)]
            self.assertEqual(compute_pool(pid, rows)["rating"], expected)

    def test_status_and_anomalies(self):
        for n, status, remaining in [(0, "empty", None), (99, "lower_bound", 1),
                                     (100, "invalid", None), (101, "invalid", None)]:
            st = compute_pool("2001", [{}]*n)
            self.assertEqual((st["pityStatus"], st["remaining"]), (status, remaining))
            for key in ("avg5", "upRate", "rating"):
                self.assertIsNone(st[key])
        for n in (99, 100):
            st = compute_pool("2001", [{}]*n + [dict(rarity=5, is_up=True)])
            self.assertEqual(st["currentPity"], 0)
            self.assertEqual(st["historyError"], n == 100)
            self.assertEqual(st["fiveStars"][0]["overLimit"], n == 100)

    def test_non_up_and_overall(self):
        rows = [dict(pool_id="4001", rarity=3)]*49 + [dict(pool_id="4001", rarity=5, is_up=True)]
        summary = compute_all(rows + [dict(pool_id="3001", rarity=5, is_up=True)])
        debut = summary["pools"][-1]
        self.assertEqual((debut["offCount"], debut["upCount"], debut["upRate"]), (0, 0, None))
        self.assertEqual((debut["pityStatus"], debut["remaining"]), ("debut_limit", None))
        self.assertEqual(summary["overall"]["limitedUpRate"], 100)
        self.assertEqual(summary["overall"]["avg5"], 25.5)


class LocalApiTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with patch.dict(os.environ, SPE_GACHA_DB=os.path.join(tmp.name, "db")):
            self.app = App(tmp.name)
        self.a = self.app.store.ensure_official_account("demo", "private-demo-1234")

    def test_snapshot_privacy_and_record_ownership(self):
        other = self.app.store.create_manual_account("other")
        row = self.app.store.add_manual(self.a, ten()[3])
        self.assertFalse(self.app.store.delete_pull(other, row))
        with patch.object(he_sdk, "load_session", side_effect=AssertionError):
            state = self.app.state(self.a)
        self.assertNotIn("private-demo", json.dumps(state))
        self.assertNotIn("dbPath", state)
        self.assertEqual(len(state["records"]), state["stats"]["overall"]["total"])
        with self.assertRaises(KeyError):
            self.app.state(999)

    def test_loopback_write_headers_and_import_account(self):
        with self.assertRaises(ValueError):
            make_server(self.app, "0.0.0.0")
        server = make_server(self.app)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(server.shutdown)
        host, port = server.server_address
        headers = {"Content-Type": "application/json", "Origin": f"http://{host}:{port}",
                   "X-Write-Token": self.app.write_token}

        def post(path, payload, **changes):
            conn = HTTPConnection(host, port, timeout=3)
            try:
                conn.request("POST", path, json.dumps(payload), {**headers, **changes})
                res = conn.getresponse()
                res.read()
                return res.status
            finally:
                conn.close()

        for override, expected in [({"Origin": "null"}, 403), ({"Host": "invalid"}, 403),
                                   ({"X-Write-Token": ""}, 403), ({"Content-Type": "text/plain"}, 415),
                                   ({}, 200)]:
            self.assertEqual(post("/api/accounts", {"displayName": "test"}, **override), expected)
        self.assertEqual(len(self.app.store.list_accounts()), 2)
        self.assertEqual(post("/api/accounts/delete", {"accountId": True}), 400)
        self.assertEqual(post("/api/accounts/delete", {"accountId": 1.5}), 400)
        with self.app.sync_lock:
            self.assertEqual(post("/api/accounts/delete", {"accountId": self.a}), 409)
        self.assertIsNotNone(self.app.store.get_account(self.a))
        payload = {"account": {"role_id": "other"}, "records": ten()}
        self.assertEqual(post("/api/import", {"accountId": self.a, "text": json.dumps(payload)}), 400)
        self.assertFalse(self.app.store.get_pulls(self.a))

    def test_partial_sync_offline(self):
        session = SimpleNamespace(server_id="demo", role_id="private-demo-1234")
        result = {"pools": {"2001": ten(), "3001": [dict(ten()[0], level=99)]}, "errors": []}
        with patch.object(he_sdk, "load_session", return_value=session), \
                patch.object(he_sdk, "sync_all", return_value=result):
            with self.app.sync_lock:
                self.assertFalse(self.app.sync()["ok"])
            self.assertTrue(self.app.sync()["warning"])
        state = self.app.state(self.a)
        self.assertEqual(list(state["poolSync"]), ["2001"])
        self.assertIsNone(state["accounts"][0]["lastSyncAt"])

    def test_sanitized_network_error_and_cursor_loop(self):
        with patch.object(he_sdk.requests, "get", side_effect=he_sdk.requests.ConnectionError("private-demo")), \
                self.assertRaises(he_sdk.SessionError) as error:
            he_sdk._fetch_page("mock", 1)
        self.assertNotIn("private-demo", str(error.exception))
        page = dict(data={"log_data": ten(), "next_cursor": "again"})
        with patch.object(he_sdk, "_sdk_authorize", return_value="mock"), \
                patch.object(he_sdk, "_get_pool_token", return_value="mock"), \
                patch.object(he_sdk, "_fetch_page", return_value=page), \
                self.assertRaisesRegex(he_sdk.SessionError, "游标重复"):
            he_sdk.fetch_pool(None, "2001")
