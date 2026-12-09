#!/usr/bin/env python3
"""每周信源复盘：读事件日志（data/inbox/events-log.json）、抓取状态和本周已发布的期数，写成 Markdown。

用法：
  python3 scripts/weekly_review.py                 # 打印到屏幕
  python3 scripts/weekly_review.py --write         # 同时写到 data/reviews/<年>-W<周>.md（每周六由 Actions 跑）
  python3 scripts/weekly_review.py --days 7

质量记分卡汇总出刊、采集漏斗、链接质量与关注对象覆盖。
其余各节检查信源状态、梳理未收录的高共识事件，并列出建议关注的对象。
信源体检里另有「抓取节奏」：一周里收件箱实际抓了几次、最长隔了多久（data/inbox/state.json 的 runs）。
关注 ≠ 喜欢：加不加由用户决定，系统不根据点击行为自动调整。
"""
import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, time, timedelta, timezone
from statistics import mean
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import inbox_config as C  # noqa: E402
import metrics as M  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
UTC = timezone.utc
BJ = M.BJ

NAME_STOP = set("""The This That These Those There Their They Its And For With From Into Over Under After Before About
Why How What When Where Who Which Will Would Could Should May Might Can Does Did Has Have Had Are Was Were Not Now New Just More Most
One Two Three Four Five First Last Next Top Best Here Report Reports Says Said Say Sources Source Watch Video Opinion Analysis Update
Monday Tuesday Wednesday Thursday Friday Saturday Sunday January February March April June July August September October November December
Jan Feb Mar Apr Jun Jul Aug Sep Sept Oct Nov Dec Inc Corp Ltd Group Company Companies Market Markets Stock Stocks Shares Share Deal Deals
Big Why Is Are Of In On At By As To Up Out Off Our Your His Her You We He She It If Or But So No Yes Q1 Q2 Q3 Q4 Update Updates
US UK EU AI CEO IPO USD GPU GPUs Today Tonight Week Year Years Day Days Time Plans Plan Launches Launch Unveils Adds Gets Takes Makes
Says Sues Wins Hits Beats Faces Could Tests Test Ahead Amid Over Than Then Also Still Even Only Many Some Every Each Other Another
Open Billion Million Trillion Duo Trump Biden White House Court Judge Senate Congress Federal State States American America China Chinese
Europe European Japan India Korea London York California Texas Washington Partnerships Elon Reuters Bloomberg Report Exclusive Breaking
Announces Announced Reportedly Reveals Introduces Brings Gets Turns Pulls Adds Sets Plans Wants Needs Says Seeks Eyes Nears Raises
""".split())


def pdt(s):
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except (TypeError, ValueError):
        return None


def load(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def published_week(first_day, last_day):
    """本周发布的新闻，保留标题、正文和来源链接用于匹配。"""
    published = []
    for path in sorted((ROOT / "data" / "issues").glob("*.json")):
        if not first_day <= path.name[:10] <= last_day:
            continue
        issue = load(path, {})
        for item in issue.get("items", []):
            body = " ".join(filter(None, (item.get("body"), item.get("summary"))))
            published.append((item.get("title", ""), body, M.item_urls(item)))
    return published


def daily_records(days, today):
    records = []
    for offset in range(days - 1, -1, -1):
        day = (today - timedelta(days=offset)).isoformat()
        record = load(ROOT / "data" / "metrics" / f"{day}.json", {})
        if not record:
            issue = load(ROOT / "data" / "issues" / f"{day}-1morning.json", {})
            if issue:
                record = M.issue_basics(issue)
        if record:
            records.append(record)
    return records


def high_consensus_events(events, records, since, now):
    high = []
    for event in events:
        if event.get("maxScore", 0) >= 9 and since <= (pdt(event.get("first")) or since) <= now:
            high.append({
                "title": event["title"], "first": event.get("first"),
                "score": event["maxScore"], "outlets": event.get("maxOutlets", 0),
                "official": event.get("official"), "tags": event.get("watch", []) + event.get("topics", []),
                "flags": event.get("flags", []), "ids": event.get("ids", []),
                "urls": event.get("urls", []) + [url for _, url in event.get("primaryLinks", [])],
            })
    for record in records:
        inbox = record.get("inbox", {})
        for snapshot in inbox.get("highConsensusEvents", inbox.get("highConsensusUnexplained", [])):
            stamp = M.parse_datetime(snapshot.get("first"))
            if stamp and not since <= stamp <= now:
                continue
            # 先按条目 ID 合并，链接用于连接 ID 被淘汰的滚动日志记录。
            ids = set(snapshot.get("ids", []))
            urls = M.clean_urls(snapshot.get("urls", []))
            duplicate = next((event for event in high if ids.intersection(event.get("ids", []))), None)
            if duplicate is None:
                duplicate = next((event for event in high if
                                  urls & M.clean_urls(event.get("urls", []))
                                  or (not ids and snapshot["title"] == event["title"])), None)
            if duplicate is None:
                high.append({**snapshot, "day": record["date"]})
            else:
                duplicate["ids"] = sorted(ids.union(duplicate.get("ids", [])))
                duplicate["urls"] = sorted(urls.union(duplicate.get("urls", [])))
                duplicate["flags"] = sorted(set(duplicate.get("flags", [])) | set(snapshot.get("flags", [])))
                duplicate["score"] = max(duplicate["score"], snapshot["score"])
    return sorted(high, key=lambda event: -event["score"])


def classify_events(events, published, records):
    skipped = [(record["date"], entry) for record in records for entry in record.get("skipped", [])]
    covered, missed, explained, by_rule = 0, [], [], []
    for event in events:
        title, urls = event["title"], event.get("urls", [])
        if any(M.match_event_to_text(title, urls, *item) for item in published):
            covered += 1
            continue
        decision = next(((day, entry) for day, entry in skipped
                         if M.match_event_to_text(title, urls, entry["title"], "", [])), None)
        if decision:
            explained.append((event, *decision))
        elif M.RULE_FLAGS.intersection(event.get("flags", [])):
            by_rule.append(event)
        else:
            missed.append(event)
    return covered, missed, explained, by_rule


def scorecard(days, records, events, covered, missed, explained, by_rule):
    count = len(records)
    on_time = sum(record.get("onTime") is True for record in records)
    times = [time.fromisoformat(record["publishedAtBj"]) for record in records if record.get("publishedAtBj")]
    minutes = [stamp.hour * 60 + stamp.minute for stamp in times]
    time_range = "暂无数据"
    if minutes:
        time_range = " / ".join(f"{value // 60:02d}:{value % 60:02d}"
                                for value in (min(minutes), round(mean(minutes)), max(minutes)))
    candidates = [record["scan"]["candidates"] for record in records
                  if isinstance(record["scan"].get("candidates"), int)]
    rates = [record["scan"]["acceptanceRate"] for record in records
             if record["scan"].get("acceptanceRate") is not None]
    qualities = [record["sourceQuality"] for record in records if "sourceQuality" in record]
    total_urls = sum(quality["totalUrls"] for quality in qualities)
    redirects = sum(len(quality["redirectUrls"]) for quality in qualities)
    ages = [quality["avgFreshnessHours"] for quality in qualities if quality.get("avgFreshnessHours") is not None]
    link_quality = "新机制启用后累计"
    if qualities:
        link_quality = f"总来源链接 {total_urls} 条 / 跳转链接 {redirects} 条"
        if redirects == 0:
            link_quality += "（全部直链）"
        else:
            link_quality += f"（直链率 {(total_urls - redirects) / total_urls:.1%}）"
    lines = [
        "## 零、本周质量记分卡", "",
        f"- **出刊与准点** 最近 {days} 天实发 {count} 期。准点（≤ 07:15 北京时间）"
        f"{on_time} / {count} 期" + (f"（{on_time / count:.1%}）" if count else "") +
        f"。最早 / 平均 / 最晚发刊时间（北京时间）{time_range}。",
        "- **采集漏斗与链接质量** 日均候选数 " + (f"{mean(candidates):.1f}" if candidates else "暂无数据") +
        "，日均收录条数 " + (f"{mean(record['counts']['items'] for record in records):.1f}" if records else "暂无数据") +
        "，平均入围率 " + (f"{mean(rates):.1%}" if rates else "暂无数据") +
        f"。直链纯净度 {link_quality}。平均信息时效 " +
        (f"{mean(ages):.2f} 小时（{len(ages)} 期有记录）" if ages else "新机制启用后累计") + "。",
        f"- **高共识覆盖** 高共识事件共 {len(events)} 个 → 已收录 {covered} 个" +
        (f"（覆盖率 {covered / len(events):.1%}）" if events else "") +
        f"、已记录主动放弃 {len(explained)} 个、按规则自动排除 {len(by_rule)} 个、无理由未收待核对 {len(missed)} 个。",
        "", "**第一层关注对象覆盖表**", "",
        "| 对象 | 本周收件箱候选 | 本周收录 | 备注 |",
        "|---|---:|---:|---|",
    ]
    for target in M.LAYER1_ORDER:
        rows = [record.get("layer1Coverage", {}).get(target, {}) for record in records]
        candidate_count = sum(row.get("candidates", 0) for row in rows)
        published_count = sum(row.get("published", 0) for row in rows)
        note = "未收录" if candidate_count and not published_count else ""
        lines.append(f"| {target} | {candidate_count} | {published_count} | {note} |")
    return lines + [""]


def names_in(title):
    """标题里的专有名词（大写开头的词或连续的大写词组）。"""
    out = []
    for m in re.finditer(r"\b([A-Z][A-Za-z0-9&.\-]{2,}(?:\s+[A-Z][A-Za-z0-9&.\-]{2,}){0,2})", title or ""):
        ph = m.group(1)
        words = [w for w in ph.split() if w not in NAME_STOP]
        if words:
            out.append(" ".join(words))
    return out


def known_names():
    pats = [rx for _, rx in C.WATCH_RULES] + [rx for _, rx in C.TOPIC_RULES]
    return pats


def build(days=7):
    now = datetime.now(UTC)
    today = now.astimezone(BJ).date()
    first_day = today - timedelta(days=days - 1)
    since = datetime.combine(first_day, time.min, BJ)
    status = load(ROOT / "data" / "inbox" / "source-status.json", {})
    log = load(ROOT / "data" / "inbox" / "events-log.json", {})
    evs = [e for e in log.get("events", []) if (pdt(e.get("first")) or since) >= since or (pdt(e.get("last")) or since) >= since]
    pubs = published_week(first_day.isoformat(), today.isoformat())
    records = daily_records(days, today)
    high = high_consensus_events(evs, records, since, now)
    covered, missed, explained, by_rule = classify_events(high, pubs, records)
    L = []
    wk = now.astimezone(BJ).isocalendar()
    L.append("# Signal 信源复盘 · %d 年第 %d 周" % (wk[0], wk[1]))
    L.append("")
    L.append("统计范围：最近 %d 天（到北京时间 %s）；本周发布 %d 条新闻，事件日志里有 %d 个共识中档以上的事件。" % (
        days, now.astimezone(BJ).strftime("%m-%d %H:%M"), len(pubs), len(evs)))
    L.append("")

    L.extend(scorecard(days, records, high, covered, missed, explained, by_rule))

    # 1. 信源体检
    L.append("## 一、信源体检")
    L.append("")
    srcs = status.get("sources", [])
    bad = [s for s in srcs if not s.get("ok")]
    stale = [s for s in srcs if s.get("ok") and s.get("stale")]
    silent = []
    for s in srcs:
        ln = pdt(s.get("lastNewAt"))
        if s.get("ok") and not s.get("stale") and (ln is None or ln < since) and not s["id"].startswith("gn-"):
            silent.append(s)
    L.append("共 %d 个源，当前成功 %d 个。" % (len(srcs), len(srcs) - len(bad)))
    runs = sorted(t for t in (pdt(r) for r in load(ROOT / "data" / "inbox" / "state.json", {}).get("runs", [])) if t and t >= since)
    if len(runs) >= 2:
        gaps = [(b - a).total_seconds() / 3600 for a, b in zip(runs, runs[1:])]
        worst = max(gaps)
        L.append("")
        L.append("抓取节奏：这 %d 天收件箱实际抓了 %d 次（按计划约 %d 次），最长隔了 %.1f 小时%s。" % (
            days, len(runs), days * 24, worst,
            "，GitHub 定时触发明显掉队（早间任务开跑时会自己现抓，不影响当期，但白天的事件日志会稀）" if worst >= 3 else ""))
    if bad:
        L.append("")
        L.append("**现在抓取失败的：**")
        for s in bad:
            L.append("- %s：连续失败 %d 次，上次成功 %s；%s" % (s["name"], s.get("failStreak", 0), s.get("lastOkAt") or "从未", s.get("error") or ""))
    if stale:
        L.append("")
        L.append("**抓取成功但最新一条已经很旧的（要么源没更新，要么解析出了问题）：**")
        for s in stale:
            L.append("- %s：%s" % (s["name"], s["stale"]))
    if silent:
        L.append("")
        L.append("**这一周没有出过一条新内容的（官方页面本来更新慢的可以忽略，其余要查）：**")
        L.append("- " + "、".join(s["name"] for s in silent))
    dropped = sum(s.get("dropped", 0) for s in srcs)
    if dropped:
        L.append("")
        L.append("谷歌新闻最近一次抓取里，过滤掉了 %d 条股价、财经转载。" % dropped)
    L.append("")

    # 2. 没收的高共识事件
    L.append("## 二、共识高但 Signal 没收的事件")
    L.append("")
    L.append("**无理由未收，请重点核对（%d 个）：**" % len(missed))
    L.append("")
    for event in missed:
        first = M.parse_datetime(event.get("first"))
        day = first.astimezone(BJ).strftime("%m-%d") if first else event.get("day", "?")
        tags = "、".join(event.get("tags", [])) or "清单外"
        official = "（官方已发）" if event.get("official") else ""
        L.append(f"- [{day}] {tags} · {event['outlets']} 家在报{official} · {event['title']}")
    if not missed:
        L.append("无。")
    L.append("")
    L.append("**已记录主动放弃（%d 个）：**" % len(explained))
    L.append("")
    for event, day, entry in explained:
        note = f" · {entry['note']}" if entry.get("note") else ""
        L.append(f"- [{day}] {event['title']} · `{entry['reason']}`{note}")
    if not explained:
        L.append("无。")
    L.append("")
    L.append("**按规则本来就不收的（融资/人事/股价、国内非突破）：**")
    L.append("")
    L.extend(f"- {event['title']}" for event in by_rule)
    if not by_rule:
        L.append("无。")
    L.append("")

    # 3. 建议关注
    L.append("## 三、建议关注（不在清单里，但在高共识事件里反复出现）")
    L.append("")
    pats = known_names()
    cnt, example, where = Counter(), {}, defaultdict(set)
    for e in evs:
        if e.get("maxScore", 0) < 5:
            continue
        for nm in set(names_in(e["title"])):
            if any(p.search(nm) for p in pats) or len(nm) < 3:
                continue
            cnt[nm] += 1
            example.setdefault(nm, e["title"])
            where[nm].update(e.get("watch", []) + e.get("topics", []))
    sugg = [(nm, n) for nm, n in cnt.most_common(40) if n >= 3][:10]
    if sugg:
        L.append("| 名字 | 出现的事件数 | 常和谁一起出现 | 例子 |")
        L.append("|---|---|---|---|")
        for nm, n in sugg:
            L.append("| %s | %d | %s | %s |" % (nm, n, "、".join(sorted(where[nm])[:3]) or "—", example[nm][:70].replace("|", "/")))
        L.append("")
        L.append("加不加由你决定；不加的以后仍可通过「圈外位」进来。")
    else:
        L.append("这周没有名字反复出现 3 次以上的。")
    L.append("")
    return "\n".join(L), wk


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--write", action="store_true")
    args = ap.parse_args()
    if args.days < 1:
        ap.error("--days 必须大于 0")
    text, wk = build(args.days)
    print(text)
    if args.write:
        d = ROOT / "data" / "reviews"
        d.mkdir(parents=True, exist_ok=True)
        (d / ("%d-W%02d.md" % (wk[0], wk[1]))).write_text(text + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
