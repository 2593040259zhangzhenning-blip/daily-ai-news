#!/usr/bin/env python3
"""记录每日发刊质量、收件箱覆盖和采集漏斗。"""
import argparse
import json
import sys
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import consensus
from inbox_config import WATCH_RULES

try:
    from inbox_view import LAYER1_ORDER
except ImportError:
    LAYER1_ORDER = (
        "Anthropic/Claude", "OpenAI/ChatGPT", "Google/Gemini", "Meta/Muse", "英伟达",
        "苹果", "SpaceX", "AI与教育", "留学与签证政策", "英语教学与语言培训行业",
    )

ROOT = Path(__file__).resolve().parent.parent
FRESH_INBOX = Path("/tmp/signal-inbox")
BJ = timezone(timedelta(hours=8))
VALID_SKIP_REASONS = {"rule_excluded", "duplicate", "low_relevance", "unverified", "quota_full", "other"}
REDIRECT_HOSTS = {"vertexaisearch.cloud.google.com", "news.google.com", "t.co", "bit.ly", "tinyurl.com", "goo.gl"}
RULE_FLAGS = {"money_people", "domestic"}


def extract_skipped(issue_dict):
    entries = issue_dict.pop("skipped", None)
    if entries is None:
        return []
    if not isinstance(entries, list):
        raise ValueError("skipped 必须是数组")
    skipped = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("title"), str):
            continue
        title = entry["title"].strip()
        if not title:
            continue
        reason = str(entry.get("reason") or "").strip()
        note = str(entry.get("note") or "").strip()
        if reason not in VALID_SKIP_REASONS:
            if reason:
                note = f"{reason}：{note}" if note else reason
            reason = "other"
        skipped.append({"title": title, "reason": reason, "note": note})
    return skipped


def clean_urls(urls):
    return {url.split("#", 1)[0].rstrip("/") for url in urls if url} - {""}


def match_event_to_text(ev_title, ev_urls, target_title, target_text, target_urls):
    if clean_urls(ev_urls) & clean_urls(target_urls):
        return True
    left = (ev_title or "").strip().casefold()
    right = (target_title or "").strip().casefold()
    if min(len(left), len(right)) >= 6 and (left in right or right in left):
        return True
    t1 = consensus._tokens(ev_title)
    t2 = consensus._tokens(" ".join(filter(None, (target_title, target_text))))
    shared = len(t1 & t2)
    return shared >= 3 or (shared >= 2 and shared / min(len(t1), len(t2)) >= 0.5)


def parse_datetime(value):
    try:
        stamp = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=BJ)


def issue_basics(issue):
    created = parse_datetime(issue.get("createdAt"))
    created_bj = created.astimezone(BJ) if created else None
    on_time = delay = None
    if issue.get("edition") == "morning" and created_bj:
        try:
            day = date.fromisoformat(issue.get("date"))
        except (TypeError, ValueError):
            pass
        else:
            target = datetime(day.year, day.month, day.day, 6, 50, tzinfo=BJ)
            on_time = created_bj <= target + timedelta(minutes=25)
            delay = round((created_bj - target).total_seconds() / 60)
    items = issue.get("items") or []
    tiers = Counter(it.get("tier") for it in items)
    categories = Counter(it.get("cat") for it in items)
    scan = issue.get("scan") or {}
    candidates = scan.get("candidates")
    return {
        "date": issue.get("date"),
        "key": issue.get("key"),
        "edition": issue.get("edition"),
        "createdAt": issue.get("createdAt"),
        "publishedAtBj": created_bj.strftime("%H:%M") if created_bj else None,
        "onTime": on_time,
        "delayMinutesFrom0650": delay,
        "counts": {
            "items": len(items),
            **{tier: tiers[tier] for tier in ("lead", "must", "brief")},
            "updates": len(issue.get("updates") or []),
            "watch": len(issue.get("watch") or []),
            "byCat": {cat: categories[cat] for cat in ("model", "policy", "product", "biz", "china", "research")},
        },
        "scan": {
            "checkedCount": len(scan.get("checked") or []),
            "candidates": candidates,
            "acceptanceRate": round(len(items) / candidates, 4) if isinstance(candidates, int) and candidates > 0 else None,
        },
    }


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def select_inbox(root, inbox_dir):
    if inbox_dir is not None:
        return Path(inbox_dir), "custom"
    try:
        if time.time() - (FRESH_INBOX / "items.json").stat().st_mtime < 3600:
            return FRESH_INBOX, "fresh"
    except FileNotFoundError:
        pass
    repo = root / "data" / "inbox"
    return (repo, "repo") if (repo / "items.json").is_file() else (None, "missing")


def recent_items(items, end, hours):
    start = end - timedelta(hours=hours)
    for item in items:
        if item.get("kind") == "changelog":
            continue
        stamp = (parse_datetime(item.get("eventAt")) or parse_datetime(item.get("publishedAt"))
                 or parse_datetime(item.get("firstSeen")))
        if stamp and start <= stamp <= end:
            yield item


def item_urls(item):
    return [source["url"] for source in (item.get("sources") or []) if source.get("url")]


def redirect(url):
    try:
        host = (urlsplit(url).hostname or "").lower().removeprefix("www.").rstrip(".")
    except ValueError:
        return False
    return any(host == domain or host.endswith("." + domain) for domain in REDIRECT_HOSTS)


def compute_daily_metrics(issue_dict, skipped=None, inbox_dir=None, root=None):
    root = Path(root) if root is not None else ROOT
    skipped = extract_skipped({"skipped": skipped if skipped is not None else issue_dict.get("skipped")})
    now = datetime.now(BJ)
    created = parse_datetime(issue_dict.get("createdAt"))
    anchor = created or now
    directory, source = select_inbox(root, inbox_dir)
    doc = read_json(directory / "items.json") if directory else {}
    status = read_json(directory / "source-status.json") if directory else {}
    sources = status.get("sources") or []
    status_summary = status.get("summary") or {}
    sources_ok = sum(bool(s.get("ok")) for s in sources)
    inbox = {
        "source": source,
        "sourcesTotal": status_summary.get("sources", len(sources)),
        "sourcesOk": status_summary.get("ok", sources_ok),
        "sourcesFailed": status_summary.get("failed", len(sources) - sources_ok),
        "sourcesStale": status_summary.get("stale", sum(bool(s.get("stale")) for s in sources)),
        "highConsensusCovered": 0,
        "highConsensusSkipped": 0,
        "highConsensusUnexplained": [],
        "highConsensusEvents": [],
    }
    all_items = doc.get("items") or []
    generated = parse_datetime(doc.get("generatedAt"))
    # 回算时，若整个快照早于发刊窗口，以该快照的生成时间计算覆盖。
    coverage_end = generated if generated and generated <= anchor - timedelta(hours=30) else anchor
    candidates = list(recent_items(all_items, coverage_end, 30))
    freshness_candidates = list(recent_items(all_items, anchor, 48))

    items = issue_dict.get("items") or []
    published = [
        (item.get("title", ""), " ".join(filter(None, (item.get("body"), item.get("summary")))), item_urls(item))
        for item in items
    ]
    urls = [url for item in items + (issue_dict.get("updates") or []) for url in item_urls(item)]
    redirects = [url for url in urls if redirect(url)]

    layer1 = {target: {"candidates": 0, "published": 0} for target in LAYER1_ORDER}
    for item in candidates:
        for target in set(item.get("watch") or []) & layer1.keys():
            layer1[target]["candidates"] += 1
    matched_count = 0
    ages = []
    for title, body, links in published:
        fresh_matches = [
            item for item in freshness_candidates
            if match_event_to_text(item["title"], [item.get("url")], title, body, links)
        ]
        matched_count += bool(fresh_matches)
        if created:
            published_times = [parse_datetime(item.get("publishedAt")) for item in fresh_matches]
            eligible_ages = [
                (created - stamp).total_seconds() / 3600 for stamp in published_times
                if stamp and created - timedelta(hours=168) <= stamp <= created
            ]
            if eligible_ages:
                ages.append(min(eligible_ages))

        targets = {target for target, rx in WATCH_RULES if rx.search(f"{title} {body}")}
        for item in candidates:
            watched = set(item.get("watch") or []) - targets
            if watched and match_event_to_text(item["title"], [item.get("url")], title, body, links):
                targets.update(watched)
        for target in targets & layer1.keys():
            layer1[target]["published"] += 1

    by_id = {item["id"]: item for item in candidates}
    for event in consensus.cluster(candidates, threshold=0.5):
        points = consensus.score(event)
        if points < 9:
            continue
        event_urls = [by_id[item_id].get("url") for item_id in event["ids"]]
        summary = {
            "title": event["title"], "score": round(points, 1), "outlets": event["real_outlets"],
            "official": event["official"], "tags": event["watch"] + event["topics"], "flags": event["flags"],
        }
        # 保留事件身份，周复盘可以合并多天快照和事件日志。
        inbox["highConsensusEvents"].append({
            **summary, "ids": event["ids"], "urls": sorted(set(event_urls) - {None, ""}),
            "first": event["first"].isoformat() if event["first"] else None,
        })
        if any(match_event_to_text(event["title"], event_urls, *item) for item in published):
            inbox["highConsensusCovered"] += 1
        elif RULE_FLAGS.intersection(event["flags"]) or any(
            match_event_to_text(event["title"], event_urls, entry["title"], "", []) for entry in skipped
        ):
            inbox["highConsensusSkipped"] += 1
        else:
            inbox["highConsensusUnexplained"].append(summary)

    return {
        **issue_basics(issue_dict),
        "recordedAt": now.isoformat(timespec="seconds"),
        "sourceQuality": {
            "totalUrls": len(urls),
            "redirectUrls": redirects,
            "cleanUrlRate": round((len(urls) - len(redirects)) / len(urls), 4) if urls else 1.0,
            "matchedInboxItems": matched_count,
            "avgFreshnessHours": round(sum(ages) / len(ages), 2) if ages else None,
        },
        "inbox": inbox,
        "layer1Coverage": layer1,
        "skipped": skipped,
    }


def write_daily_metrics(issue_dict, skipped=None, inbox_dir=None, root=None) -> Path:
    root = Path(root) if root is not None else ROOT
    day = date.fromisoformat(issue_dict["date"]).isoformat()
    result = compute_daily_metrics(issue_dict, skipped=skipped, inbox_dir=inbox_dir, root=root)
    directory = root / "data" / "metrics"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{day}.json"
    temp = NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False)
    temp_path = Path(temp.name)
    try:
        with temp:
            json.dump(result, temp, ensure_ascii=False, indent=1)
            temp.write("\n")
        temp_path.replace(path)
    finally:
        temp_path.unlink(missing_ok=True)
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--date", type=date.fromisoformat, help="重算指定日期的早间指标")
    mode.add_argument("--summary", action="store_true", help="查看近期指标")
    parser.add_argument("--days", type=int, default=7)
    args = parser.parse_args()
    directory = ROOT / "data" / "metrics"
    if args.date:
        day = args.date.isoformat()
        issue_path = ROOT / "data" / "issues" / f"{day}-1morning.json"
        try:
            issue = json.loads(issue_path.read_text(encoding="utf-8"))
            saved = read_json(directory / f"{day}.json")
            path = write_daily_metrics(issue, skipped=saved.get("skipped"))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            parser.error(str(exc))
        print(f"已记录指标 {path.relative_to(ROOT)}")
        return

    if args.days < 1:
        parser.error("--days 必须大于 0")
    today = datetime.now(BJ).date()
    print("日期 | 发刊（北京时间） | 准点 | 候选 / 收录 | 入围率 | 直链率 | 高共识（覆盖 / 跳过 / 待核对）")
    for offset in range(args.days):
        day = today - timedelta(days=offset)
        row = read_json(directory / f"{day}.json")
        if not row:
            continue
        scan, quality, inbox = row["scan"], row["sourceQuality"], row["inbox"]
        on_time = {True: "是", False: "否", None: "—"}[row["onTime"]]
        rate = scan["acceptanceRate"]
        acceptance = f"{rate:.1%}" if rate is not None else "—"
        print(f"{day} | {row['publishedAtBj'] or '—'} | {on_time} | "
              f"{scan['candidates'] if scan['candidates'] is not None else '—'} / {row['counts']['items']} | "
              f"{acceptance} | {quality['cleanUrlRate']:.1%} | "
              f"{inbox['highConsensusCovered']} / {inbox['highConsensusSkipped']} / "
              f"{len(inbox['highConsensusUnexplained'])}")


if __name__ == "__main__":
    main()
