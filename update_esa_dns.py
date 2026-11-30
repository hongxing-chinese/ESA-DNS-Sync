"""Synchronize apex GeoDNS record sets with CDN answers returned via ECS."""

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from urllib.request import Request, urlopen

from dotenv import load_dotenv
from filelock import FileLock, Timeout

from geo_dns import CARRIERS, PROVINCE_IDS, RECORD_TYPES, build_plan, load_samples, resolve_plan
from huawei_dns import SDK_ERRORS, list_system_lines, normalized_name, sdk_client, sync_records
from operator_networks import download_operator_networks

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


def notification_card(domain, plans, values, country_names):
    country_codes = {name: code for code, name in country_names.items() if code not in {"CN", "AQ"}}
    sections = {"默认线路": [], "境外大洲": [], "🌐 境外国家和地区": []}

    def counts(line):
        return tuple(str(len(values[line, kind])) if (line, kind) in values else "—" for kind in ("A", "AAAA"))

    def table(title, headers, rows):
        rules = ["---"] + ["---:"] * (len(headers) - 1)
        lines = [f"**{title}**", ""]
        for row in (headers, rules, *rows):
            cells = [cell.replace("|", r"\|").replace("\n", " ").replace("\r", " ") for cell in row]
            lines.append("| " + " | ".join(cells) + " |")
        return {"tag": "markdown", "content": "\n".join(lines)}

    provinces = {code: name for name, code in PROVINCE_IDS.items()}
    domestic_rows = {}
    for line, (name, _, domestic, _) in plans.items():
        if line in {"default_view", "Abroad"}:
            sections["默认线路"].append((name, *counts(line)))
        elif domestic:
            carrier, _, province = line.partition("_")
            if carrier in CARRIERS.values() and province in provinces:
                domestic_rows.setdefault(province, {})[carrier] = " / ".join(counts(line))
        elif name in country_codes:
            code = country_codes[name]
            flag = "".join(chr(0x1F1E6 + ord(letter) - ord("A")) for letter in code)
            sections["🌐 境外国家和地区"].append((f"{flag} {name} **{code}**", *counts(line)))
        else:
            sections["境外大洲"].append((name, *counts(line)))

    elements = [{"tag": "markdown", "content": f"目标域名　`{domain.rstrip('.')}`\n本轮查询地址数量"}]
    for title, rows in sections.items():
        if rows:
            elements.append(table(title, ("线路", "A", "AAAA"), rows))
    if domestic_rows:
        rows = [
            (provinces[province], *(numbers.get(carrier, "—") for carrier in CARRIERS.values()))
            for province, numbers in domestic_rows.items()
        ]
        elements.append(table("境内省级运营商（A / AAAA）", ("省份", *CARRIERS), rows))
    return {
        "schema": "2.0",
        "header": {"template": "blue", "title": {"tag": "plain_text", "content": "ESA 边缘节点变更"}},
        "body": {"elements": elements},
    }


def notify(webhook, domain, plans, values, country_names):
    if not webhook:
        return False
    body = {"msg_type": "interactive", "card": notification_card(domain, plans, values, country_names)}
    payload = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(payload) > 20_000:
        print("⚠️ 飞书通知超过 20 KB")
        return False
    try:
        request = Request(webhook, data=payload, headers={"Content-Type": "application/json"})
        with urlopen(request, timeout=10) as response:
            result = json.load(response)
        code = result.get("code", result.get("StatusCode"))
        if code != 0:
            print(f"⚠️ 飞书响应状态 {code}")
            return False
    except (OSError, ValueError) as exc:
        print(f"⚠️ 飞书通知失败：{type(exc).__name__}")
        return False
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
            results, failures = resolve_plan(plans, target, kinds, workers, download_operator_networks())
            for (line, kind), addresses in results.items():
                name, _, _, fallback = plans[line]
                suffix = f" · {fallback}" if fallback else ""
                if (line, kind) in failures:
                    suffix += " · 失败：无符合运营商网段的地址"
                print(f"{line} {name} {kind} ({len(addresses)}) {', '.join(addresses) or '-'}{suffix}")
            return int(bool(failures))
        return 0

    domain = normalized_name(required("HUAWEI_DOMAIN_NAME"))
    zone_id = required("HUAWEI_ZONE_ID")
    client = sdk_client(required("HUAWEI_AK"), required("HUAWEI_SK"), required("HUAWEI_REGION"))
    plans = build_plan(samples, list_system_lines(client))
    if not {"default_view", "Abroad"} <= plans.keys():
        raise ValueError("华为云未返回全网默认或境外默认线路")
    values, failures = resolve_plan(plans, target, kinds, workers, download_operator_networks())
    results = sync_records(client, zone_id, domain, ROOT / "dns_records.json", values, failures)
    for detail in notification_text(results, plans):
        print(detail)
    delivered = notify(os.getenv("FEISHU_WEBHOOK_URL_ESA"), domain, plans, values, samples[2])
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
