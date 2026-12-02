"""Plan GeoDNS records and query CDN addresses with EDNS Client Subnet."""

import json
import socket
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from ipaddress import ip_address, ip_network
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from dnslib import DNSError, DNSRecord, EDNS0, QTYPE, RCODE

from dns_ecs import ecs_option, read_ecs
from province_networks import NEARBY_PROVINCES

PROVINCES = {
    "华北": dict(北京="Beijing", 天津="Tianjin", 河北="Hebei", 山西="Shanxi", 内蒙古="Neimenggu"),
    "东北": dict(辽宁="Liaoning", 吉林="Jilin", 黑龙江="Heilongjiang"),
    "西北": dict(陕西="Shaanxi", 甘肃="Gansu", 青海="Qinghai", 宁夏="Ningxia", 新疆="Xinjiang"),
    "华中": dict(河南="Henan", 湖北="Hubei", 湖南="Hunan"),
    "华东": dict(上海="Shanghai", 江苏="Jiangsu", 浙江="Zhejiang", 安徽="Anhui", 福建="Fujian", 江西="Jiangxi", 山东="Shandong"),
    "华南": dict(广东="Guangdong", 广西="Guangxi", 海南="Hainan"),
    "西南": dict(重庆="Chongqing", 四川="Sichuan", 贵州="Guizhou", 云南="Yunnan", 西藏="Xizang"),
}
PROVINCE_IDS = {province: code for group in PROVINCES.values() for province, code in group.items()}
CARRIERS = dict(电信="Dianxin", 联通="Liantong", 移动="Yidong")
PROVINCE_ORDER = (
    "新疆", "宁夏", "青海", "甘肃", "陕西", "西藏", "云南", "贵州", "四川", "重庆",
    "海南", "广西", "广东", "湖南", "湖北", "河南", "山东", "江西", "福建", "安徽",
    "浙江", "江苏", "上海", "黑龙江", "吉林", "辽宁", "内蒙古", "山西", "河北", "天津", "北京",
)
RECORD_TYPES = ("AAAA", "A")
PROVIDERS = {
    "腾讯": "https://doh.pub/dns-query",
    "阿里": "https://dns.alidns.com/dns-query",
    "Google": "https://dns.google/dns-query",
}
DOMESTIC_CHAIN = ("腾讯", "阿里", "Google")
FIELDS = {"ip", "country_code", "country", "province", "carrier", "subnet"}
MAX_RECORDS = 50
MAX_PROVINCE_RECORDS = 10
MIN_LOCAL_ADDRESSES = 3
DEFAULT_PROVINCES = ("北京", "上海", "广东")
MAX_DEFAULT_GROUP_RECORDS = 2
MAX_DEFAULT_RECORDS = 18


def load_samples(path, supplement_path=None):
    rows = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(rows, list) or not rows:
        raise ValueError("query_subnet.json 必须是非空 JSON 数组")
    domestic, labels = defaultdict(dict), {}
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict) or set(row) != FIELDS:
            raise ValueError(f"第 {index} 条样本需要字段 {', '.join(sorted(FIELDS))}")
        address, network = ip_address(row["ip"]), ip_network(row["subnet"])
        code, country, province, carrier = (row[key] for key in ("country_code", "country", "province", "carrier"))
        if (
            address not in network or not address.is_global or address.is_multicast or not network.is_global
            or network.network_address.is_multicast or not network.prefixlen
            or code != "CN" or not country
        ):
            raise ValueError(f"第 {index} 条样本必须使用有效的中国大陆地址和前缀")
        if province not in PROVINCE_IDS or carrier not in CARRIERS:
            raise ValueError(f"第 {index} 条样本的省份或运营商无效")
        domestic[province, carrier][network] = None
        label = province, carrier
        for previous, previous_label in labels.items():
            if previous.version == network.version and previous.overlaps(network) and previous_label != label:
                raise ValueError(f"采样网段 {network} 与 {previous} 的归属冲突")
        labels[network] = label
    if supplement_path is not None:
        supplement = json.loads(supplement_path.read_text(encoding="utf-8-sig"))
        for row in supplement["records"]:
            province, carrier = row["province"], row["carrier"]
            network = ip_network(row["subnet"])
            province_network = ip_network(row["province_cidr"])
            carrier_network = ip_network(row["isp_cidr"])
            if (
                province not in PROVINCE_IDS or carrier not in CARRIERS or not network.is_global
                or not network.prefixlen or network.network_address.is_multicast
                or network.version != province_network.version or network.version != carrier_network.version
                or not network.subnet_of(province_network) or not network.subnet_of(carrier_network)
            ):
                raise ValueError(f"省份和运营商网段的交集无效：{province}{carrier} {network}")
            key = province, carrier
            if key in domestic:
                continue
            if any(
                previous.version == network.version and previous.overlaps(network)
                and label != key
                for previous, label in labels.items()
            ):
                raise ValueError(f"补充网段归属冲突：{province}{carrier} {network}")
            labels[network] = key
            domestic[key][network] = None
    if not domestic:
        raise ValueError("缺少国内样本，无法生成全网默认线路")
    return domestic


def build_plan(system_lines=None):
    plans = {"default_view": "全网默认", "Abroad": "境外默认"}
    for province in PROVINCE_ORDER:
        for carrier in CARRIERS:
            plans[province_line(province, carrier)] = f"{province}{carrier}"
    if system_lines is not None:
        missing = plans.keys() - {line.id for line in system_lines}
        if missing:
            raise ValueError(f"华为云未返回所需线路：{', '.join(sorted(missing))}")
    return plans


def province_line(province, carrier):
    return f"{CARRIERS[carrier]}_{PROVINCE_IDS[province]}"


def round_robin(groups, limit=MAX_RECORDS):
    result = {}
    iterators = [iter(group) for group in groups]
    while iterators:
        active = []
        for values in iterators:
            for address in values:
                if address not in result:
                    result[address] = None
                    if len(result) == limit:
                        return list(result)
                    active.append(values)
                    break
        iterators = active
    return list(result)


class DoHResolver:
    def __init__(self, domain, operators, provinces):
        self.domain = domain
        self.operators = operators
        self.provinces = provinces
        self.locks = {provider: threading.Lock() for provider in PROVIDERS}
        self.next_request = dict.fromkeys(PROVIDERS, 0.0)
        self.rate_limited_until = dict.fromkeys(PROVIDERS, 0.0)

    def query(self, job, policies, all_providers=False):
        network, kind = job
        question = DNSRecord.question(self.domain, kind)
        question.header.id = 0
        question.add_ar(EDNS0(opts=[ecs_option(network)]))
        packet = question.pack()
        requires_province = kind == "A"
        validation_label = "运营商或省份网段" if requires_province else "运营商网段"
        reasons = []
        accepted = {}
        for provider in DOMESTIC_CHAIN:
            try:
                with self.locks[provider]:
                    now = time.monotonic()
                    if now < self.rate_limited_until[provider]:
                        reasons.append(f"{provider} 限流")
                        continue
                    time.sleep(max(0, self.next_request[provider] - now))
                    self.next_request[provider] = time.monotonic() + 0.20
                request = Request(PROVIDERS[provider], data=packet, headers={
                    "Accept": "application/dns-message", "Content-Type": "application/dns-message",
                })
                with urlopen(request, timeout=5) as response:
                    reply = DNSRecord.parse(response.read(65536))
                ecs = read_ecs(reply)
                if (
                    reply.header.qr and not reply.header.tc and reply.header.id == question.header.id
                    and reply.questions == question.questions and reply.header.rcode == RCODE.NOERROR
                    and ecs is not None and ecs[0] == network and ecs[1] > 0
                ):
                    result = list(dict.fromkeys(
                        str(address) for rr in reply.rr
                        if rr.rtype == QTYPE.reverse[kind]
                        and (address := ip_address(str(rr.rdata))).is_global and not address.is_multicast
                    ))
                    if result:
                        for policy in policies if all_providers else policies - accepted.keys():
                            province, carrier = policy
                            matches = [
                                address for address in result
                                if self.operators.matches(address, CARRIERS[carrier])
                                and (not requires_province or self.provinces.preference(address, province) is not None)
                            ]
                            if matches:
                                accepted.setdefault(policy, []).extend(matches)
                        if not all_providers and accepted.keys() == policies:
                            return accepted
                        if accepted.keys() != policies:
                            reasons.append(f"{provider} {validation_label}无匹配")
                    else:
                        reasons.append(f"{provider} 无{kind}")
                else:
                    reasons.append(f"{provider} ECS或DNS应答无效")
            except HTTPError as exc:
                if exc.code == 429:
                    with self.locks[provider]:
                        self.rate_limited_until[provider] = time.monotonic() + 60
                reasons.append(f"{provider} HTTP {exc.code}")
            except (OSError, ValueError, DNSError) as exc:
                reasons.append(f"{provider} {type(exc).__name__}")
        if accepted.keys() != policies:
            print(f"⚠️ {network} {kind}：{'，'.join(reasons)}", flush=True)
        return accepted


def resolve_cloudflare(domain, kind):
    family = socket.AF_INET if kind == "A" else socket.AF_INET6
    try:
        answers = socket.getaddrinfo(domain, None, family, socket.SOCK_STREAM)
    except OSError as exc:
        print(f"⚠️ Cloudflare {domain} {kind} 查询失败：{exc}", flush=True)
        return []
    return list(dict.fromkeys(
        str(address) for *_, endpoint in answers
        if (address := ip_address(endpoint[0])).is_global and not address.is_multicast
    ))[:MAX_RECORDS]


def select_default_addresses(domestic, kind, provinces):
    candidates = {
        carrier: round_robin(
            (domestic[province, carrier, kind] for province in PROVINCE_ORDER), limit=None,
        )
        for carrier in CARRIERS
    }
    if kind == "A":
        groups = {
            f"{province}{carrier}": [
                address for address in addresses if provinces.matches(address, province)
            ]
            for province in DEFAULT_PROVINCES for carrier, addresses in candidates.items()
        }
    else:
        groups = candidates

    assigned = {}

    def reserve(group, visited):
        for address in groups[group]:
            if address in visited:
                continue
            visited.add(address)
            # A shared address can change groups if its current group has another choice.
            if address not in assigned or reserve(assigned[address], visited):
                assigned[address] = group
                return True
        return False

    local_groups = groups
    missing = [group for group in groups if not reserve(group, set())]
    if missing and kind == "A":
        groups = {
            f"{province}{carrier}": local_groups[f"{province}{carrier}"] + [
                address for neighbor in NEARBY_PROVINCES[province] for address in addresses
                if provinces.matches(address, neighbor)
            ]
            for province in DEFAULT_PROVINCES for carrier, addresses in candidates.items()
        }
        missing = [group for group in missing if not reserve(group, set())]
    if missing:
        return [], missing

    first_choices = {group: address for address, group in assigned.items()}
    result = [first_choices[group] for group in groups]
    selected = set(result)
    for _ in range(1, MAX_DEFAULT_GROUP_RECORDS):
        for addresses in local_groups.values():
            if len(result) >= MAX_DEFAULT_RECORDS:
                return result, []
            choice = next((address for address in addresses if address not in selected), None)
            if choice is not None:
                selected.add(choice)
                result.append(choice)
    return result, []


def resolve_plan(samples, domain, overseas_domain, kinds, workers, operators, provinces):
    province_coverage = {
        (province, kind): kind == "AAAA" or any(
            provinces.ranges[neighbor, 4][0]
            for neighbor in (province, *NEARBY_PROVINCES[province])
        )
        for province in PROVINCE_ORDER for kind in kinds
    }

    def jobs_for(province, carrier, kind):
        networks = samples.get((province, carrier), {})
        version = 4 if kind == "A" else 6
        preferred = [network for network in networks if network.version == version]
        return [(network, kind) for network in (preferred or networks)]

    line_jobs = {
        (province, carrier, kind): jobs_for(province, carrier, kind) if province_coverage[province, kind] else []
        for province in PROVINCE_ORDER for carrier in CARRIERS for kind in kinds
    }
    resolver = DoHResolver(domain, operators, provinces)

    def query_lines(pool, requested, all_providers=False):
        jobs = defaultdict(set)
        query_order = sorted(requested, key=lambda key: PROVINCE_ORDER.index(key[0]), reverse=True)
        for key in query_order:
            province, carrier, _ = key
            for job in requested[key]:
                jobs[job].add((province, carrier))
        pending = {
            pool.submit(resolver.query, job, policies, all_providers): job
            for job, policies in jobs.items()
        }
        results = {}
        last_progress = time.monotonic()
        for completed, future in enumerate(as_completed(pending), 1):
            results[pending[future]] = future.result()
            if completed in {1, len(pending)} or time.monotonic() - last_progress >= 10:
                print(f"📊 ECS 查询 {completed}/{len(pending)}", flush=True)
                last_progress = time.monotonic()
        values = {}
        for key, queries in requested.items():
            province, carrier, kind = key
            addresses = round_robin((results[job].get((province, carrier), []) for job in queries), limit=None)
            if kind == "A":
                addresses.sort(key=lambda address: provinces.preference(address, province))
            values[key] = addresses[:MAX_RECORDS]
        return values

    with ThreadPoolExecutor(max_workers=workers) as pool:
        overseas = {kind: pool.submit(resolve_cloudflare, overseas_domain, kind) for kind in kinds}
        domestic = query_lines(pool, line_jobs)
        for attempt in (1, 2):
            missing = {
                key: queries for key, queries in line_jobs.items()
                if not domestic[key] and province_coverage[key[0], key[2]]
            }
            if not missing:
                break
            if attempt == 2:
                for (province, carrier, kind), queries in missing.items():
                    if kind == "AAAA":
                        continue
                    nearby = [
                        job for neighbor in NEARBY_PROVINCES[province]
                        for job in jobs_for(neighbor, carrier, kind)
                    ]
                    missing[province, carrier, kind] = list(dict.fromkeys([*queries, *nearby]))
            print(f"🔁 境内线路补查 {attempt}/2：{len(missing)} 条记录", flush=True)
            domestic.update(query_lines(pool, missing, all_providers=True))
        abroad = {kind: future.result() for kind, future in overseas.items()}

    values, failures = {}, {}
    for kind in kinds:
        key = "default_view", kind
        values[key], missing = select_default_addresses(domestic, kind, provinces)
        if missing:
            failures[key] = f"全网默认线路以下分组缺少可用的独立地址：{'、'.join(missing)}"
    for kind, addresses in abroad.items():
        key = "Abroad", kind
        values[key] = addresses
        if not addresses:
            failures[key] = "Cloudflare 查询无可用地址"
    for (province, carrier, kind), addresses in domestic.items():
        key = province_line(province, carrier), kind
        selected = addresses[:MAX_PROVINCE_RECORDS]
        if (
            kind == "A" and len(selected) >= MIN_LOCAL_ADDRESSES
            and provinces.preference(selected[MIN_LOCAL_ADDRESSES - 1], province) == 0
        ):
            selected = [address for address in selected if provinces.preference(address, province) == 0]
        values[key] = selected
        if not province_coverage[province, kind]:
            failures[key] = f"本省及允许的周边省份缺少 {kind} 对应的 iplist 网段"
        elif not addresses and kind == "AAAA":
            failures[key] = "无通过运营商网段校验的 ESA 地址"
        elif not addresses:
            failures[key] = "无同时通过运营商和省份网段校验的 ESA 地址"
    return values, failures
