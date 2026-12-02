"""Create and reconcile Huawei Cloud GeoDNS record sets using the v2.1 SDK."""

import json
import os
import re
import time
from pathlib import Path
from tempfile import NamedTemporaryFile

from huaweicloudsdkcore.auth.credentials import BasicCredentials
from huaweicloudsdkcore.exceptions.exceptions import SdkException
from huaweicloudsdkdns.v2 import (
    CreateRecordSetWithLineRequest, CreateRecordSetWithLineRequestBody, DeleteRecordSetsRequest, DnsClient,
    ListSystemLinesRequest, ShowPublicZoneRequest, ShowRecordSetByZoneRequest,
    UpdateRecordSetsReq, UpdateRecordSetsRequest,
)
from huaweicloudsdkdns.v2.region.dns_region import DnsRegion

SDK_ERRORS = (SdkException,)
OVERSEAS_REGION_IDS = {"ANTARCTICA", "AF", "OA", "EU", "LA", "NA", "AP"}
RATE_LIMIT_WAIT = 300


class HuaweiRateLimitRetry:
    def __init__(self):
        self.used = False

    def __call__(self, operation, request):
        try:
            return operation(request)
        except SdkException as exc:
            if self.used or not (
                getattr(exc, "status_code", None) == 429 or str(getattr(exc, "error_code", "")) == "429"
            ):
                raise
            self.used = True
        print("⏳ 华为云 API 限流（429），暂停 5 分钟后继续未完成的操作", flush=True)
        time.sleep(RATE_LIMIT_WAIT)
        return operation(request)


def sdk_client(ak, sk, region):
    return (DnsClient.new_builder().with_credentials(BasicCredentials(ak, sk))
            .with_region(DnsRegion.value_of(region)).build())


def normalized_name(value):
    name = value.removesuffix(".").encode("idna").decode("ascii").lower()
    if len(name) > 253 or not all(
        re.fullmatch(r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?", label)
        for label in name.split(".")
    ):
        raise ValueError("域名配置必须是有效的主机名")
    return name + "."


def list_system_lines(client, retry=None):
    retry = HuaweiRateLimitRetry() if retry is None else retry
    lines = []
    while True:
        response = retry(
            client.list_system_lines, ListSystemLinesRequest(locale="zh-cn", limit=500, offset=len(lines)),
        )
        page = response.lines or []
        lines.extend(page)
        if len(page) < 500:
            return lines


def legacy_overseas_lines(system_lines):
    retired = OVERSEAS_REGION_IDS | {
        line.id for line in system_lines if line.name.startswith("南极洲")
    }
    parents = {line.id: line.father_id for line in system_lines}
    for line in system_lines:
        parent = line.father_id
        visited = set()
        while parent and parent not in visited:
            if parent in retired or parent == "Abroad":
                retired.add(line.id)
                break
            visited.add(parent)
            parent = parents.get(parent)
    return retired - {"Abroad", "default_view"}


def list_records(client, zone_id, domain, retry=None):
    retry = HuaweiRateLimitRetry() if retry is None else retry
    records = {}
    marker = None
    while True:
        response = retry(
            client.show_record_set_by_zone, ShowRecordSetByZoneRequest(zone_id=zone_id, limit=100, marker=marker),
        )
        page = response.recordsets or []
        for record in page:
            if record.type in {"A", "AAAA"} and normalized_name(record.name) == domain:
                key = record.line or "default_view", record.type
                if key in records:
                    raise ValueError(f"云端出现重复记录集 {key}，需要核对后再运行")
                records[key] = record
        if len(page) < 100:
            return records
        if page[-1].id == marker:
            raise ValueError("华为云记录集分页游标未前进")
        marker = page[-1].id


def read_manifest(path, zone_id, domain):
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if (
        not isinstance(data, dict) or data.get("version") != 1 or data.get("zone_id") != zone_id
        or data.get("domain") != domain or not isinstance(data.get("records"), list)
    ):
        raise ValueError("dns_records.json 与当前 zone_id 或根域名不匹配")
    records = {}
    for row in data["records"]:
        key = row["line"], row["type"]
        if key in records or key[1] not in {"A", "AAAA"} or not row["recordset_id"]:
            raise ValueError(f"dns_records.json 记录不合法或重复：{key}")
        records[key] = row["recordset_id"]
    return records


def write_manifest(path, zone_id, domain, ids):
    payload = {
        "version": 1, "zone_id": zone_id, "domain": domain,
        "records": [
            {"line": line, "type": kind, "recordset_id": record_id}
            for (line, kind), record_id in ids.items()
        ],
    }
    with NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False) as temp:
        temporary = Path(temp.name)
        try:
            json.dump(payload, temp, ensure_ascii=False, indent=2)
            temp.write("\n")
            temp.close()
            os.replace(temporary, path)
        finally:
            temp.close()
            temporary.unlink(missing_ok=True)


def sync_records(client, zone_id, domain, manifest_path, values, failures, retired_lines=(), retry=None):
    """Reconcile active records and retire overseas records after their replacement is ready."""
    retry = HuaweiRateLimitRetry() if retry is None else retry
    zone = retry(client.show_public_zone, ShowPublicZoneRequest(zone_id=zone_id))
    if normalized_name(zone.name) != domain:
        raise ValueError("配置的目标域名与 zone_id 对应的公网根域名不同")
    manifest = read_manifest(manifest_path, zone_id, domain)
    existing = list_records(client, zone_id, domain, retry)
    ids = dict(manifest or {})
    results = []
    for key, addresses in values.items():
        line, kind = key
        record = existing.get(key)
        if key in failures:
            if manifest is None and record is not None:
                ids[key] = record.id
            results.append((key, "失败", [], failures[key]))
            continue
        if not addresses:
            results.append((key, "失败", [], "无可用 CDN 地址"))
            continue
        if manifest is not None and (
            (record.id if record is not None else None) != manifest.get(key)
        ):
            results.append((key, "失败", [], "记录集未建档或云端 ID 不匹配"))
            continue
        if record is not None:
            ids[key] = record.id
        try:
            if record is None:
                created = retry(client.create_record_set_with_line, CreateRecordSetWithLineRequest(
                    zone_id=zone_id,
                    body=CreateRecordSetWithLineRequestBody(
                        name=domain, line=line, type=kind, records=addresses, ttl=300,
                    ),
                ))
                if not created.id:
                    raise ValueError("华为云未返回记录集 ID")
                ids[key] = created.id
                results.append((key, "成功", addresses, "创建"))
            elif set(record.records or []) == set(addresses):
                results.append((key, "跳过", addresses, "地址相同"))
            else:
                retry(client.update_record_sets, UpdateRecordSetsRequest(
                    zone_id=zone_id, recordset_id=record.id,
                    body=UpdateRecordSetsReq(name=domain, type=kind, records=addresses),
                ))
                results.append((key, "成功", addresses, "更新"))
        except (SdkException, ValueError) as exc:
            error = getattr(exc, "error_code", None) or type(exc).__name__
            results.append((key, "失败", [], str(error)))
    ready = {kind for (line, kind), status, _, _ in results if line == "Abroad" and status != "失败"}
    for key in sorted(existing.keys() | ids.keys()):
        line, kind = key
        if key in values or line not in retired_lines or kind not in ready:
            continue
        record = existing.get(key)
        if record is not None:
            try:
                retry(client.delete_record_sets, DeleteRecordSetsRequest(zone_id=zone_id, recordset_id=record.id))
            except SdkException as exc:
                error = getattr(exc, "error_code", None) or type(exc).__name__
                results.append((key, "失败", [], f"删除旧境外记录集失败：{error}"))
                continue
            results.append((key, "成功", [], "删除旧境外记录集"))
        ids.pop(key, None)
    if ids and ids != manifest:
        write_manifest(manifest_path, zone_id, domain, ids)
        print(f"✅ 已将 {len(ids)} 条记录集写入 dns_records.json")
    elif manifest is None:
        print("⚠️ 没有取得任何记录集 ID，未写入 dns_records.json")
    return results
