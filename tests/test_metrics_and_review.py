import io
import json
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import add_issue
import inbox_view
import metrics
import weekly_review


class MetricsAndReviewTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.issues = self.root / "data" / "issues"
        self.inbox = self.root / "data" / "inbox"
        self.enterContext(patch.multiple(
            add_issue, ROOT=self.root, ISSUES=self.issues,
            MODELS=self.root / "data" / "models", SPECIALS=self.root / "data" / "specials",
        ))
        self.enterContext(patch.object(metrics, "FRESH_INBOX", self.root / "fresh"))
        self.enterContext(patch.object(weekly_review, "ROOT", self.root))
        self.created = (datetime.now(metrics.BJ) - timedelta(days=1)).replace(
            hour=7, minute=2, second=0, microsecond=0,
        )
        self.day = self.created.date().isoformat()
        self.key = f"{self.day}-1morning"
        self.redirects = [
            "https://news.google.com/rss/articles/example",
            "https://www.vertexaisearch.cloud.google.com:443/grounding-api-redirect/example",
        ]
        self.published_url = "https://example.org/quantum/0"
        self.skipped_title = "Gemini reveals underwater acoustic mapping"
        self.missed_title = "SpaceX demonstrates orbital refueling prototype"
        self.excluded_title = "Nvidia appoints international finance chief"
        self.issue = {
            "key": self.key,
            "date": self.day,
            "edition": "morning",
            "createdAt": self.created.astimezone(timezone.utc).isoformat(),
            "headline": "量子研究新进展",
            "items": [{
                "cat": "research", "title": "量子研究新进展", "body": "研究团队发布实验结果。",
                "score": 9, "tier": "lead", "summary": "团队完成关键实验",
                "sources": [{"name": "实验室", "url": self.published_url + "/#details"},
                            {"name": "示例报道", "url": self.redirects[0]}],
            }],
            "updates": [{
                "product": "Claude", "text": "新增一项功能",
                "sources": [{"name": "更新说明", "url": self.redirects[1]}],
            }],
            "scan": {"checked": ["实验室", "更新说明"], "candidates": 5},
            "skipped": [
                {"title": f"  {self.skipped_title}  ", "reason": "quota_full", "note": " 已达本期配额 "},
                {"title": "补充记录", "reason": "editorial_choice", "note": "后续跟进"},
                {"title": "缺省理由"},
                {"reason": "unverified"},
                "无效条目",
            ],
        }

    def write_json(self, path, document):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
        return path

    def read_json(self, path):
        return json.loads(path.read_text(encoding="utf-8"))

    def write_inbox(self):
        published = (self.created - timedelta(hours=3)).astimezone(timezone.utc)
        stamp = published.strftime("%Y-%m-%dT%H:%M:%SZ")
        events = [
            ("quantum", "Quantum laboratory stabilizes experimental detector", "Anthropic/Claude", []),
            ("acoustic", self.skipped_title, "Google/Gemini", []),
            ("orbital", self.missed_title, "SpaceX", []),
            ("hire", self.excluded_title, "英伟达", ["money_people"]),
        ]
        items = [
            {
                "id": f"{event}-{i}", "source": f"outlet-{i}", "sourceName": f"示例来源 {i}",
                "title": title, "url": f"https://example.org/{event}/{i}",
                "publishedAt": stamp, "tier": 1 if i == 0 else 3,
                "role": "primary", "layer": 1, "watch": [target], "flags": flags,
            }
            for event, title, target, flags in events for i in range(7)
        ]
        items.append({**items[0], "kind": "changelog", "id": "changelog"})
        doc = {"generatedAt": (self.created - timedelta(minutes=5)).isoformat(), "items": items}
        self.write_json(self.inbox / "items.json", doc)
        self.write_json(self.inbox / "source-status.json", {"sources": [
            {"id": "lab", "name": "实验室", "ok": True},
            {"id": "bad", "name": "示例失败来源", "ok": False},
            {"id": "old", "name": "示例旧来源", "ok": True, "stale": "最新条目较旧"},
        ]})
        return doc

    def publish(self, *args):
        self.issues.mkdir(parents=True, exist_ok=True)
        path = self.write_json(self.root / "issue.json", self.issue)
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            add_issue.main([str(path), *args])
        return stdout.getvalue()

    def test_inbox_grok_is_opt_in_for_view_and_checked(self):
        self.write_inbox()
        scout = {
            "generatedAt": self.created,
            "x": {"ok": True, "checked": ["示例来源"], "posts": [], "buzz": []},
            "chatgptReleaseNotes": {
                "ok": True, "url": "https://example.org/notes",
                "entries": [{"date": self.day, "title": "示例历史更新", "summary": ""}],
            },
        }
        args = ["inbox_view.py", "--dir", str(self.inbox), "--no-events"]
        with patch.object(inbox_view.G, "latest_scout", return_value=(scout, [], None)) as read:
            for options in ([], ["--checked"], ["--checked", "--with-grok"], ["--with-grok"]):
                with self.subTest(options=options):
                    output = io.StringIO()
                    with patch.object(sys, "argv", args + options), redirect_stdout(output):
                        self.assertEqual(inbox_view.main(), 0)
                    result = output.getvalue()
                    if "--with-grok" not in options:
                        read.assert_not_called()
                        self.assertNotIn("⚠ Grok 侦察", result)
                        self.assertNotIn("## Grok 侦察", result)
                        self.assertNotIn("示例历史更新", result)
                        if "--checked" in options:
                            self.assertEqual(json.loads(result), ["实验室", "示例旧来源"])
                    elif "--checked" in options:
                        self.assertIn("ChatGPT 发布说明（经 Grok）", json.loads(result))
                    else:
                        self.assertIn("## Grok 侦察", result)
                        self.assertIn("示例历史更新", result)

    def test_publish_strips_skipped_and_writes_daily_metrics(self):
        self.write_inbox()
        path = self.root / "data" / "metrics" / f"{self.day}.json"
        self.assertIn(f"已记录指标 data/metrics/{self.day}.json", self.publish())
        for relative in (f"issues/{self.key}.json", "latest.json", f"days/{self.day}.json", "index.json"):
            self.assertNotIn('"skipped"', (self.root / "data" / relative).read_text(encoding="utf-8"))
        result = self.read_json(path)
        self.assertIs(result["onTime"], True)
        self.assertEqual(result["publishedAtBj"], "07:02")
        self.assertEqual(result["delayMinutesFrom0650"], 12)
        self.assertEqual(result["skipped"], [
            {"title": self.skipped_title, "reason": "quota_full", "note": "已达本期配额"},
            {"title": "补充记录", "reason": "other", "note": "editorial_choice：后续跟进"},
            {"title": "缺省理由", "reason": "other", "note": ""},
        ])
        self.assertEqual(result["scan"], {"checkedCount": 2, "candidates": 5, "acceptanceRate": 0.2})
        self.assertEqual(result["sourceQuality"], {
            "totalUrls": 3, "redirectUrls": self.redirects, "cleanUrlRate": 0.3333,
            "matchedInboxItems": 1, "avgFreshnessHours": 3.0,
        })
        inbox = result["inbox"]
        self.assertEqual(inbox["source"], "repo")
        self.assertEqual([inbox["sourcesTotal"], inbox["sourcesOk"], inbox["sourcesFailed"], inbox["sourcesStale"]],
                         [3, 2, 1, 1])
        self.assertEqual(inbox["highConsensusCovered"], 1)
        self.assertEqual(inbox["highConsensusSkipped"], 2)
        self.assertEqual([event["title"] for event in inbox["highConsensusUnexplained"]], [self.missed_title])
        self.assertEqual(list(result["layer1Coverage"]), list(metrics.LAYER1_ORDER))
        self.assertEqual(result["layer1Coverage"]["Anthropic/Claude"], {"candidates": 7, "published": 1})
        self.assertEqual(result["layer1Coverage"]["Google/Gemini"], {"candidates": 7, "published": 0})

        self.issue["createdAt"] = f"{self.day}T11:34:00+08:00"
        self.publish("--force")
        late = self.read_json(path)
        self.assertIs(late["onTime"], False)
        self.assertEqual(late["delayMinutesFrom0650"], 284)

    def test_invalid_skipped_stops_before_publication(self):
        self.issue["skipped"] = {"title": "示例"}
        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertRaises(SystemExit) as error:
            self.publish("--no-metrics")
        self.assertEqual(error.exception.code, 2)
        self.assertIn("skipped 必须是数组", stderr.getvalue())
        self.assertFalse((self.issues / f"{self.key}.json").exists())

    def test_no_metrics_and_metrics_failure_leave_published_files_valid(self):
        with patch.object(metrics, "write_daily_metrics", side_effect=OSError("示例写入失败")) as write:
            self.publish("--no-metrics")
            write.assert_not_called()
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                self.publish("--force")
        self.assertIn("警告：未能记录每日指标", stderr.getvalue())
        issue = self.read_json(self.issues / f"{self.key}.json")
        self.assertNotIn("skipped", issue)

    def test_recompute_preserves_skipped_and_summary_displays_metrics(self):
        self.write_inbox()
        self.publish()
        path = self.root / "data" / "metrics" / f"{self.day}.json"
        before = self.read_json(path)["skipped"]
        stdout = io.StringIO()
        with patch.object(metrics, "ROOT", self.root), redirect_stdout(stdout):
            with patch.object(sys, "argv", ["metrics.py", "--date", self.day]):
                metrics.main()
            with patch.object(sys, "argv", ["metrics.py", "--summary", "--days", "2"]):
                metrics.main()
        self.assertEqual(self.read_json(path)["skipped"], before)
        self.assertIn(f"{self.day} | 07:02 | 是 | 5 / 1 | 20.0% | 33.3% | 1 / 2 / 1", stdout.getvalue())

    def test_stale_snapshot_uses_generated_at_for_coverage(self):
        self.write_inbox()
        self.issue["createdAt"] = (self.created + timedelta(days=3)).isoformat()
        result = metrics.compute_daily_metrics(self.issue, inbox_dir=self.inbox, root=self.root)
        self.assertEqual(result["inbox"]["source"], "custom")
        self.assertEqual(result["inbox"]["highConsensusCovered"], 1)
        self.assertEqual(result["sourceQuality"]["matchedInboxItems"], 0)

    def test_weekly_scorecard_and_three_event_categories(self):
        doc = self.write_inbox()
        self.publish()
        old_day = (self.created.date() - timedelta(days=1)).isoformat()
        self.write_json(self.issues / f"{old_day}-1morning.json", {
            **self.issue, "date": old_day, "key": f"{old_day}-1morning",
            "createdAt": f"{old_day}T08:02:00+08:00",
        })
        # 事件日志与本地快照重叠，另外三个事件只存在于每日快照。
        self.write_json(self.inbox / "events-log.json", {"events": [{
            "title": self.skipped_title, "first": doc["items"][7]["publishedAt"],
            "maxScore": 9, "maxOutlets": 7, "ids": ["acoustic-0"], "flags": [],
        }]})
        report, _ = weekly_review.build()
        self.assertIn("## 零、本周质量记分卡", report)
        self.assertIn("实发 2 期", report)
        self.assertIn("1 / 2 期（50.0%）", report)
        self.assertIn("07:02 / 07:32 / 08:02", report)
        self.assertIn("总来源链接 3 条 / 跳转链接 2 条", report)
        self.assertIn("高共识事件共 4 个 → 已收录 1 个（覆盖率 25.0%）", report)
        self.assertIn("| 对象 | 本周收件箱候选 | 本周收录 | 备注 |", report)
        for target in metrics.LAYER1_ORDER:
            self.assertIn(f"| {target} |", report)
        self.assertIn("| Google/Gemini | 7 | 0 | 未收录 |", report)
        self.assertIn("**无理由未收，请重点核对（1 个）：**", report)
        self.assertIn(self.missed_title, report)
        self.assertIn("**已记录主动放弃（1 个）：**", report)
        self.assertIn(f"[{self.day}] {self.skipped_title} · `quota_full` · 已达本期配额", report)
        self.assertIn("**按规则本来就不收的（融资/人事/股价、国内非突破）：**", report)
        self.assertIn(self.excluded_title, report)
        self.assertNotIn("Grok 独立查漏", report)
