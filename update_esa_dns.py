"""Synchronize apex GeoDNS record sets with CDN answers returned via ECS."""

import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.request import Request, urlopen

from dotenv import load_dotenv
from filelock import FileLock, Timeout

from geo_dns import RECORD_TYPES, build_plan, load_samples, resolve_plan
from huawei_dns import SDK_ERRORS, list_system_lines, normalized_name, sdk_client, sync_records

ROOT = Path(__file__).resolve().parent


def enabled(name):
    value = os.getenv(name, "true").strip().lower()
    if value in {"true", "1", "yes"}:
        return True
    if value in {"false", "0", "no"}:
        return False
    raise ValueError(f"{name} 需要设置为 true 或 false")


def required(name):
    value = os.getenv(name, "").strip()
    if not value:
        raise ValueError(f".env 缺少 {name}")
    return value


def notification_text(results, plans):
    icons = {"成功": "✅", "跳过": "⏭️", "失败": "❌"}
    for (line, kind), status, addresses, detail in results:
        sample = ", ".join(addresses[:2]) + (" …" if len(addresses) > 2 else "")
        if sample:
            detail = f"{detail} · {sample}"
        yield f"{icons[status]} [{plans[line][0]}] {kind} {detail}"


def notify(webhook, domain, target, results, plans):
    if not webhook:
        return False
    counts = {status: sum(row[1] == status for row in results) for status in ("成功", "跳过", "失败")}
    header = f"目标域名：{domain}\nCDN：{target}\n" + "，".join(f"{status} {n} 条" for status, n in counts.items())
    details = list(notification_text(results, plans))
    batches = [details[start:start + 35] for start in range(0, len(details), 35)] or [[]]
    for index, batch in enumerate(batches, 1):
        lines = [header, f"域名更新详情 {index}/{len(batches)}", *batch]
        body = {"msg_type": "post", "content": {"post": {"zh_cn": {
            "title": "ESA 边缘节点变更",
            "content": [[{"tag": "text", "text": text}] for text in lines],
        }}}}
        for attempt in range(3):
            try:
                request = Request(webhook, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                  headers={"Content-Type": "application/json"})
                with urlopen(request, timeout=10) as response:
                    result = json.load(response)
                if result.get("code", result.get("StatusCode")) == 0:
                    break
                print(f"⚠️ 飞书响应状态 {result.get('code', result.get('StatusCode'))}")
            except (OSError, ValueError) as exc:
                print(f"⚠️ 飞书通知失败：{type(exc).__name__}")
            if attempt < 2:
                time.sleep(2 * (attempt + 1))
        else:
            return False
        if index < len(batches):
            time.sleep(0.5)
    print("📨 飞书通知发送成功")
    return True


def run(args):
    load_dotenv(ROOT / ".env")
    target = normalized_name(required("TARGET_DOMAIN")).rstrip(".")
    kinds = [kind for kind in RECORD_TYPES if enabled(f"SYNC_{kind}")]
    if not kinds:
        raise ValueError("请至少启用一种记录类型")
    workers = int(os.getenv("DOH_WORKERS", "12"))
    if not 1 <= workers <= 32:
        raise ValueError("DOH_WORKERS 需要在 1 到 32 之间")
    samples = load_samples(ROOT / "query_subnet.json", ROOT / "province_subnets.json")
    if args.dry_run:
        plans = build_plan(samples)
        if args.plan_only:
            for line, (name, _, _, fallback) in plans.items():
                suffix = f" · {fallback}" if fallback else ""
                print(f"{line} {name}{suffix}")
        else:
            for (line, kind), addresses in resolve_plan(plans, target, kinds, workers).items():
                name, _, _, fallback = plans[line]
                suffix = f" · {fallback}" if fallback else ""
                print(f"{line} {name} {kind} ({len(addresses)}) {', '.join(addresses) or '-'}{suffix}")
        return 0

    domain = normalized_name(required("HUAWEI_DOMAIN_NAME"))
    zone_id = required("HUAWEI_ZONE_ID")
    client = sdk_client(required("HUAWEI_AK"), required("HUAWEI_SK"), required("HUAWEI_REGION"))
    plans = build_plan(samples, list_system_lines(client))
    if not {"default_view", "Abroad"} <= plans.keys():
        raise ValueError("华为云未返回全网默认或境外默认线路")
    values = resolve_plan(plans, target, kinds, workers)
    results = sync_records(client, zone_id, domain, ROOT / "dns_records.json", values)
    for detail in notification_text(results, plans):
        print(detail)
    delivered = notify(os.getenv("FEISHU_WEBHOOK_URL_ESA"), domain, target, results, plans)
    if args.cron and delivered:
        sys.stdout.flush()
        sys.stderr.flush()
        (ROOT / "run.log").write_text("", encoding="utf-8")
    return int(any(row[1] == "失败" for row in results) or not (ROOT / "dns_records.json").exists())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="只查询公共 DNS 并显示计划")
    parser.add_argument("--plan-only", action="store_true", help="仅列出线路，无网络请求")
    parser.add_argument("--cron", action="store_true", help="飞书发送成功后清空项目 run.log")
    args = parser.parse_args()
    if args.plan_only:
        args.dry_run = True
    try:
        if args.dry_run:
            return run(args)
        with FileLock(str(ROOT / ".dns-sync.lock"), timeout=0):
            print(f"🕒 {datetime.now().astimezone().isoformat(timespec='seconds')}")
            return run(args)
    except Timeout:
        print("⏭️ 已有同步任务在运行")
        return 1
    except SDK_ERRORS as exc:
        print(f"❌ 华为云 API 请求失败：{getattr(exc, 'error_code', None) or type(exc).__name__}")
        return 1
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(f"❌ {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
