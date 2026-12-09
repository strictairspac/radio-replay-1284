"""本周收听统计（app.weekly）的业务、并发与性能测试。

覆盖需求条款：
* 统计按节目身份跨发布代次连续累计，改简介的中性重发布不让数字变化；
* 撤回节目当周退出本周合计，同播单其他节目照常累计；
* 上线前（旧代次）记下的曝光与迟到反馈都计入本周；
* 发布与反馈并发写入时每条反馈只计一次，失败发布不改动本周数字；
* 一周两万曝光、五千反馈时读取不超过 1 秒。
"""
import http.client
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Thread
from time import perf_counter

from app import weekly
from app.access import Actor
from app.domain.contracts import DEMOS, POLICY, RECORDS
from app.errors import BusinessError, Conflict
from app.http_api import create_server
from app.jsoncodec import dump
from tests.support import PUBLISHER, VIEWER, CatalogCase, nonempty_example

PUBLISH_TOKEN = "weekly-fixture-publisher-token-0001"
VIEW_TOKEN = "weekly-fixture-viewer-token-00000000002"
EDIT_TOKEN = "weekly-fixture-editor-token-00000000000003"

EVENTS = ("opened", "selected", "completed", "rejected")


class WeekWindowTests(CatalogCase):
    def test_monday_based_iso_week(self):
        window = weekly.week_window(date="2026-12-09")  # Wednesday
        self.assertEqual(window.week, "2026-W50")
        self.assertEqual(window.start.isoformat(), "2026-12-07")  # Monday
        self.assertEqual(window.end.isoformat(), "2026-12-13")     # Sunday
        self.assertEqual(window.next_start.isoformat(), "2026-12-14")

    def test_week_id_and_in_week_date_normalize_to_monday(self):
        self.assertEqual(weekly.week_window(week="2026-W50").start.isoformat(), "2026-12-07")
        self.assertEqual(weekly.week_window(week="2026w50").week, "2026-W50")
        # 2026-12-01 is Tuesday of ISO week 49 (Monday 2026-11-30).
        window = weekly.week_window(week_start="2026-12-01")
        self.assertEqual(window.week, "2026-W49")
        self.assertEqual(window.start.isoformat(), "2026-11-30")

    def test_invalid_week_is_structured_error(self):
        with self.assertRaises(BusinessError):
            weekly.week_window(week="2026-W99")
        with self.assertRaises(BusinessError):
            weekly.week_window(week="not-a-week")
        with self.assertRaises(BusinessError):
            weekly.week_window(week_start="2026-13-40")


class WeeklyStatsTests(CatalogCase):
    def insert_facts(self, facts):
        """直接写入本周事实。

        facts: [(impression_id, [item_id...], [(item_id, event, created_or_None)...],
                 impression_created_or_None)]
        """
        generation = self.seed()
        with self.catalog.store.transaction(write=True) as db:
            for imp_id, item_ids, responses, imp_created in facts:
                if imp_created:
                    db.execute(
                        "INSERT INTO impressions(id,actor,generation,ids,created) "
                        "VALUES (?,?,?,?,?)",
                        (imp_id, VIEWER.name, generation, dump(item_ids), imp_created))
                else:
                    db.execute(
                        "INSERT INTO impressions(id,actor,generation,ids) VALUES (?,?,?,?)",
                        (imp_id, VIEWER.name, generation, dump(item_ids)))
                for item_id, event, created in responses:
                    if created:
                        db.execute(
                            "INSERT OR IGNORE INTO responses(impression,item,event,created) "
                            "VALUES (?,?,?,?)",
                            (imp_id, item_id, event, created))
                    else:
                        db.execute(
                            "INSERT OR IGNORE INTO responses(impression,item,event) "
                            "VALUES (?,?,?)",
                            (imp_id, item_id, event))
        return generation

    def weekly(self, **kwargs):
        return self.catalog.weekly(PUBLISHER, **kwargs)

    def test_weekly_accumulates_across_neutral_republish(self):
        generation = self.seed()
        query, expected_tide = nonempty_example()
        self.assertEqual(expected_tide, "RF-TIDE")
        first = self.catalog.search(VIEWER, query, observe=True)
        self.assertIn("RF-TIDE", [item["id"] for item in first["items"]])
        self.catalog.add_feedback(VIEWER, {
            "impression_id": first["impression_id"], "item_id": "RF-TIDE", "event": "selected"})

        canal_query, expected_canal = DEMOS[2]
        self.assertEqual(expected_canal, "RF-CANAL")
        second = self.catalog.search(VIEWER, canal_query, observe=True)
        self.assertIn("RF-CANAL", [item["id"] for item in second["items"]])
        self.catalog.add_feedback(VIEWER, {
            "impression_id": second["impression_id"], "item_id": "RF-CANAL", "event": "completed"})

        before = self.weekly(date="2026-12-09")
        self.assertEqual(before["week"], "2026-W50")
        self.assertEqual(before["totals"]["feedback"], 2)
        self.assertEqual(before["by_item"]["RF-TIDE"]["events"]["selected"], 1)
        self.assertEqual(before["by_item"]["RF-CANAL"]["events"]["completed"], 1)
        tide_exposures_before = before["by_item"]["RF-TIDE"]["exposures"]

        # 昨天的事故复现：只改 RF-TIDE 一条简介（sequence + 新 body）后重新发布。
        corrected = {**RECORDS[0], "summary": "潮位与天气（简介错字已校对）"}
        self.edit("ingest", {"events": [
            {"id": "RF-TIDE", "sequence": 2, "record": corrected}]}, "fix-description")
        republished = self.edit("publish", {
            "revision": 1, "expected_generation": generation}, "republish-typo")
        self.assertGreater(republished["generation"], generation)

        after = self.weekly(date="2026-12-09")
        self.assertEqual(after["generation"], republished["generation"])
        # 中性重发布不改变任何周数字。
        self.assertEqual(after["totals"], before["totals"])
        self.assertEqual(after["by_item"]["RF-TIDE"]["exposures"], tide_exposures_before)
        self.assertEqual(after["by_item"]["RF-TIDE"]["events"]["selected"], 1)
        self.assertEqual(after["by_item"]["RF-CANAL"]["events"]["completed"], 1)
        # 旧代次曝光上后来到达的反馈，仍按节目计入本周。
        late = self.catalog.add_feedback(VIEWER, {
            "impression_id": first["impression_id"], "item_id": "RF-TIDE", "event": "completed"})
        self.assertTrue(late["recorded"])
        late_report = self.weekly(date="2026-12-09")
        self.assertEqual(late_report["by_item"]["RF-TIDE"]["events"]["completed"], 1)
        self.assertEqual(late_report["totals"]["feedback"], 3)
        # 代次级旧报表的语义保持不变（不破坏既有 measurements 契约）：
        # 旧代次上有 TIDE selected、CANAL completed 与迟到的 TIDE completed。
        old_measurements = self.catalog.measurements(PUBLISHER, generation)
        self.assertEqual(old_measurements["events"], {"selected": 1, "completed": 2})

    def test_withdrawn_program_exits_but_playlist_others_continue(self):
        self.insert_facts([
            ("imp-tide", ["RF-TIDE"], [("RF-TIDE", "selected", None)], None),
            ("imp-canal", ["RF-CANAL"],
             [("RF-CANAL", "selected", None), ("RF-CANAL", "completed", None)], None),
            ("imp-mixed", ["RF-TIDE", "RF-NIGHT"], [("RF-NIGHT", "opened", None)], None),
        ])

        before = self.weekly(date="2026-12-09")
        self.assertEqual(before["totals"]["impressions"], 3)
        self.assertEqual(before["totals"]["exposures"], 4)
        self.assertEqual(before["totals"]["feedback"], 4)
        self.assertEqual(before["totals"]["events"],
                         {"opened": 1, "selected": 2, "completed": 1, "rejected": 0})

        # 撤回 RF-CANAL 并发布：它离开当前播单。
        generation = self.catalog.status()["generation"]
        self.edit("ingest", {"events": [
            {"id": "RF-CANAL", "sequence": 2, "withdrawn": True}]}, "withdraw-canal")
        published = self.edit("publish", {
            "revision": 1, "expected_generation": generation}, "publish-withdrawal")
        self.assertEqual(published["generation"], generation + 1)

        after = self.weekly(date="2026-12-09")
        live_ids = [row["item_id"] for row in after["items"]]
        self.assertEqual(live_ids, ["RF-GUEST", "RF-NIGHT", "RF-TIDE", "RF-TRAIN"])
        self.assertNotIn("RF-CANAL", live_ids)
        # 撤回节目从本周在播合计退出：只统计命中在播节目的事实。
        self.assertEqual(after["totals"]["impressions"], 2)
        self.assertEqual(after["totals"]["exposures"], 3)
        self.assertEqual(after["totals"]["feedback"], 2)
        self.assertEqual(after["totals"]["events"],
                         {"opened": 1, "selected": 1, "completed": 0, "rejected": 0})
        canal = next(row for row in after["exited"] if row["item_id"] == "RF-CANAL")
        self.assertTrue(canal["withdrawn"])
        self.assertEqual(canal["reason"], "withdrawn")
        self.assertEqual(canal["events"],
                         {"opened": 0, "selected": 1, "completed": 1, "rejected": 0})
        # 全量口径仍保留退出节目的历史事实（撤回的 CANAL 有 2 条反馈）。
        self.assertEqual(after["totals_including_exited"]["feedback"], 4)

        # 同一份播单里的其他节目在撤回后照常累计。
        recorded = self.catalog.add_feedback(VIEWER, {
            "impression_id": "imp-tide", "item_id": "RF-TIDE", "event": "completed"})
        self.assertTrue(recorded["recorded"])
        continued = self.weekly(date="2026-12-09")
        self.assertEqual(continued["by_item"]["RF-TIDE"]["events"]["completed"], 1)
        self.assertEqual(continued["totals"]["feedback"], 3)
        self.assertNotIn("RF-CANAL", [row["item_id"] for row in continued["items"]])
        self.assertEqual(continued["by_item"]["RF-CANAL"]["feedback"], 2)

    def test_week_window_keeps_pre_launch_exposure_and_late_feedback(self):
        generation = self.seed()
        with self.catalog.store.transaction(write=True) as db:
            # 本周二晚（相对周三的“重新上线”属于上线前记下的曝光）。
            db.execute(
                "INSERT INTO impressions(id,actor,generation,ids,created) VALUES (?,?,?,?,?)",
                ("pre-launch", VIEWER.name, generation, dump(["RF-TIDE"]),
                 "2026-12-08 20:00:00"))
            # 迟到的反馈在周三早上才到。
            db.execute(
                "INSERT INTO responses(impression,item,event,created) VALUES (?,?,?,?)",
                ("pre-launch", "RF-TIDE", "selected", "2026-12-09 08:00:00"))
            # 上周的曝光与反馈不得混入本周。
            db.execute(
                "INSERT INTO impressions(id,actor,generation,ids,created) VALUES (?,?,?,?,?)",
                ("last-week", VIEWER.name, generation, dump(["RF-TIDE"]),
                 "2026-12-01 09:00:00"))
            db.execute(
                "INSERT INTO responses(impression,item,event,created) VALUES (?,?,?,?)",
                ("last-week", "RF-TIDE", "selected", "2026-12-01 10:00:00"))

        current = self.weekly(date="2026-12-09")
        self.assertEqual(current["week"], "2026-W50")
        self.assertEqual(current["by_item"]["RF-TIDE"]["events"]["selected"], 1)
        self.assertEqual(current["totals"]["feedback"], 1)

        previous = self.weekly(week="2026-W49")
        self.assertEqual(previous["week_start"], "2026-11-30")
        self.assertEqual(previous["by_item"]["RF-TIDE"]["events"]["selected"], 1)
        self.assertEqual(previous["totals"]["feedback"], 1)

    def test_duplicate_feedback_concurrent_with_publish_counts_once(self):
        generation = self.seed()
        worker_count = 20
        with self.catalog.store.transaction(write=True) as db:
            db.execute(
                "INSERT INTO impressions(id,actor,generation,ids) VALUES (?,?,?,?)",
                ("imp-dup", VIEWER.name, generation, dump(["RF-TIDE"])))
            for i in range(worker_count):
                db.execute(
                    "INSERT INTO impressions(id,actor,generation,ids) VALUES (?,?,?,?)",
                    (f"imp-w{i:02d}", VIEWER.name, generation, dump(["RF-TIDE"])))

        dup_payload = {"impression_id": "imp-dup", "item_id": "RF-TIDE", "event": "selected"}

        # 8 个线程对同一条反馈做完全相同的并发重试。
        dup_workers = 8
        gate = Barrier(dup_workers)

        def concurrent_duplicate(_):
            gate.wait(timeout=5)
            return self.catalog.add_feedback(VIEWER, dup_payload)

        with ThreadPoolExecutor(max_workers=dup_workers) as pool:
            dup_results = list(pool.map(concurrent_duplicate, range(dup_workers)))
        self.assertEqual(sum(1 for result in dup_results if result["recorded"]), 1)
        with self.catalog.store.transaction() as db:
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM responses WHERE impression='imp-dup'").fetchone()[0], 1)

        # 两条不同策略的发布代次 + 20 条各自独立的反馈同时写入。
        revision_one = self.edit("stage", {"policy": {**POLICY, "marker": 1}}, "stage-one")["revision"]
        revision_two = self.edit("stage", {"policy": {**POLICY, "marker": 2}}, "stage-two")["revision"]
        mixed_gate = Barrier(worker_count + 2)

        def feedback_worker(index):
            mixed_gate.wait(timeout=5)
            return self.catalog.add_feedback(VIEWER, {
                "impression_id": f"imp-w{index:02d}", "item_id": "RF-TIDE", "event": "selected"})

        def publish_worker(revision):
            mixed_gate.wait(timeout=5)
            try:
                updated = self.edit("publish", {
                    "revision": revision, "expected_generation": generation},
                    f"concurrent-pub-{revision}")
                return ("published", updated["generation"])
            except Conflict:
                return ("conflict", None)

        with ThreadPoolExecutor(max_workers=worker_count + 2) as pool:
            feedback_futures = [pool.submit(feedback_worker, i) for i in range(worker_count)]
            publish_futures = [pool.submit(publish_worker, revision_one),
                               pool.submit(publish_worker, revision_two)]
            feedback_results = [future.result(timeout=30) for future in feedback_futures]
            publish_results = [future.result(timeout=30) for future in publish_futures]

        self.assertTrue(all(result["recorded"] for result in feedback_results))
        self.assertEqual(sum(1 for outcome, _ in publish_results if outcome == "published"), 1)
        self.assertEqual(sum(1 for outcome, _ in publish_results if outcome == "conflict"), 1)
        self.assertEqual(self.catalog.status()["generation"], generation + 1)

        # 库里恰好 1（重复组）+ 20（独立反馈）= 21 条反馈，周统计逐条对应。
        with self.catalog.store.transaction() as db:
            stored = db.execute("SELECT COUNT(*) FROM responses").fetchone()[0]
        self.assertEqual(stored, worker_count + 1)
        report = self.weekly()
        self.assertEqual(report["by_item"]["RF-TIDE"]["events"]["selected"], worker_count + 1)
        self.assertEqual(report["totals"]["feedback"], worker_count + 1)
        # 并发获胜的发布只换策略/代次，播单节目 id 不变，RF-TIDE 仍在播。
        self.assertIn("RF-TIDE", [row["item_id"] for row in report["items"]])

    def test_failed_publish_or_ingest_leaves_weekly_numbers_unchanged(self):
        generation = self.insert_facts([
            ("imp-a", ["RF-TIDE"], [("RF-TIDE", "selected", None)], None),
            ("imp-b", ["RF-CANAL"], [("RF-CANAL", "selected", None)], None),
        ])
        before = dump(self.weekly(date="2026-12-09"))

        with self.assertRaises(Conflict):
            self.edit("publish", {"revision": 1, "expected_generation": 999}, "stale-publish")
        with self.assertRaises(Conflict):
            self.edit("publish", {
                "revision": 1, "expected_generation": generation,
                "expected_checksum": "0" * 64}, "bad-checksum-publish")
        with self.assertRaises(BusinessError):
            self.edit("publish", {
                "revision": 999, "expected_generation": generation}, "missing-revision")
        # 同序号不同内容的导入整批回滚，也不能改动本周数字。
        with self.assertRaises(BusinessError):
            self.edit("ingest", {"events": [
                {"id": "RF-TIDE", "sequence": 1,
                 "record": {"id": "RF-TIDE", "record": "conflicting-content"}}]},
                "conflicting-ingest")

        after = dump(self.weekly(date="2026-12-09"))
        self.assertEqual(after, before)

    def test_weekly_read_at_scale_is_within_latency_budget(self):
        generation = self.seed()
        item_ids = [record["id"] for record in RECORDS]
        impression_count = 20_000
        feedback_count = 5_000
        with self.catalog.store.transaction(write=True) as db:
            db.executemany(
                "INSERT INTO impressions(id,actor,generation,ids) VALUES (?,?,?,?)",
                ((f"scale-imp-{i}", VIEWER.name, generation,
                  dump([item_ids[i % len(item_ids)]]))
                 for i in range(impression_count)))
            db.executemany(
                "INSERT OR IGNORE INTO responses(impression,item,event) VALUES (?,?,?)",
                ((f"scale-imp-{j}", item_ids[j % len(item_ids)], EVENTS[j % len(EVENTS)])
                 for j in range(feedback_count)))

        started = perf_counter()
        report = self.weekly()
        elapsed = perf_counter() - started
        self.assertLess(elapsed, 1.0, f"weekly read took {elapsed:.3f}s")
        self.assertEqual(report["totals"]["impressions"], impression_count)
        self.assertEqual(report["totals"]["exposures"], impression_count)
        self.assertEqual(report["totals"]["feedback"], feedback_count)
        self.assertEqual(sum(report["totals"]["events"].values()), feedback_count)
        # 每个节目按轮转分得约 4000 次曝光、1000 条反馈。
        for item_id in item_ids:
            row = report["by_item"][item_id]
            self.assertEqual(row["exposures"], impression_count // len(item_ids))
            self.assertEqual(row["feedback"], feedback_count // len(item_ids))


class WeeklyHttpTests(CatalogCase):
    def setUp(self):
        super().setUp()
        tokens = {PUBLISH_TOKEN: PUBLISHER,
                  VIEW_TOKEN: VIEWER,
                  EDIT_TOKEN: Actor("weekly-http-editor", "editor")}
        self.server = create_server(("127.0.0.1", 0), self.catalog, tokens)
        self.thread = Thread(target=self.server.serve_forever,
                             kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)
        self.seed()

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def request(self, verb, path, token=None, body=None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            connection.request(verb, path, json.dumps(body) if body is not None else None, headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_weekly_endpoint_auth_aliases_and_validation(self):
        query, expected = nonempty_example()
        status, result = self.request(
            "POST", "/v1/search", VIEW_TOKEN, {"query": query, "observe": True})
        self.assertEqual(status, 200, result)
        status, feedback = self.request("POST", "/v1/feedback", VIEW_TOKEN, {
            "impression_id": result["impression_id"], "item_id": expected, "event": "selected"})
        self.assertEqual(status, 200, feedback)

        status, body = self.request("GET", "/v1/weekly", PUBLISH_TOKEN)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["week"], weekly.week_window().week)
        self.assertGreaterEqual(body["totals"]["feedback"], 1)
        self.assertIn(expected, body["by_item"])
        self.assertEqual(body["by_item"][expected]["events"]["selected"], 1)

        self.assertEqual(self.request("GET", "/v1/weekly-stats", PUBLISH_TOKEN)[0], 200)
        self.assertEqual(self.request("GET", "/v1/weekly_stats", PUBLISH_TOKEN)[0], 200)
        status, body = self.request("GET", "/v1/weekly?week=2026-W50", PUBLISH_TOKEN)
        self.assertEqual((status, body["week"]), (200, "2026-W50"))

        self.assertEqual(self.request("GET", "/v1/weekly")[0], 401)
        self.assertEqual(self.request("GET", "/v1/weekly", VIEW_TOKEN)[0], 403)
        self.assertEqual(self.request("GET", "/v1/weekly", EDIT_TOKEN)[0], 403)
        status, error = self.request("GET", "/v1/weekly?week=bogus", PUBLISH_TOKEN)
        self.assertEqual(status, 400)
        self.assertEqual(error["error"], "invalid_request")


class WeeklyCliTests(CatalogCase):
    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "app", "--db", str(self.database), *args],
            capture_output=True, text=True, timeout=15)

    def test_cli_weekly_default_role_is_publisher(self):
        self.seed()
        result = self.run_cli("weekly", "--week", "2026-W50")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["week"], "2026-W50")
        self.assertEqual(report["totals"]["program_count"], len(RECORDS))

    def test_cli_weekly_requires_audit_role(self):
        self.seed()
        result = self.run_cli("--role", "viewer", "weekly")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stderr)["error"], "forbidden")
