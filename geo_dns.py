"""Plan GeoDNS records and query CDN addresses with EDNS Client Subnet."""

import json
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from ipaddress import ip_address, ip_network
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from dnslib import DNSError, DNSRecord, EDNS0, QTYPE, RCODE

from dns_ecs import ecs_option, read_ecs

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
MUNICIPALITIES = ("北京", "天津", "上海", "重庆")
PROVINCE_ORDER = tuple(province for province in PROVINCE_IDS if province not in MUNICIPALITIES) + MUNICIPALITIES
RECORD_TYPES = ("AAAA", "A")
CONTINENTS = {
    "ANTARCTICA": "南极洲", "AF": "非洲", "OA": "大洋洲", "EU": "欧洲",
    "LA": "南美洲", "NA": "北美洲", "AP": "亚太地区",
}
CONTINENT_ORDER = {continent: index for index, continent in enumerate(CONTINENTS)}
COUNTRY_GROUPS = {
    "AP": "HK TW MO JP SG IL IN KR PH", "OA": "AU NZ", "AF": "ZA EG",
    "LA": "BR CL AR", "NA": "US CA", "EU": "DE GB NL TR", "ANTARCTICA": "AQ",
}
COUNTRY_CONTINENT = {country: group for group, countries in COUNTRY_GROUPS.items() for country in countries.split()}
# Public registry prefixes or established home network samples, used when the group has no observations.
CONTINENT_SEEDS = {
    "AP": ("116.14.0.0/24",), "OA": ("120.144.0.0/24",), "AF": ("105.232.0.0/24",),
    "LA": ("177.100.0.0/24",), "NA": ("71.212.0.0/24",), "EU": ("80.146.0.0/24",),
    # AQ-registered reference prefixes for ECS simulation.
    "ANTARCTICA": ("23.154.160.0/24", "2604:17c0:1000::/56"),
}
PROVIDERS = {
    "腾讯": "https://doh.pub/dns-query",
    "阿里": "https://dns.alidns.com/dns-query",
    "Google": "https://dns.google/dns-query",
}
DOMESTIC_CHAIN = ("腾讯", "阿里", "Google")
FOREIGN_CHAIN = ("Google", "腾讯", "阿里")
FIELDS = {"ip", "country_code", "country", "province", "carrier", "subnet"}
MAX_RECORDS = 50


def country_order(code, continent):
    return CONTINENT_ORDER.get(continent, len(CONTINENTS)), code


def load_samples(path, supplement_path=None):
    rows = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(rows, list) or not rows:
        raise ValueError("query_subnet.json 必须是非空 JSON 数组")
    domestic, foreign, names, labels = defaultdict(dict), defaultdict(dict), {}, {}
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict) or set(row) != FIELDS:
            raise ValueError(f"第 {index} 条样本需要字段 {', '.join(sorted(FIELDS))}")
        address, network = ip_address(row["ip"]), ip_network(row["subnet"])
        code, country, province, carrier = (row[key] for key in ("country_code", "country", "province", "carrier"))
        if (
            address not in network or not address.is_global or address.is_multicast or not network.is_global
            or network.network_address.is_multicast or not network.prefixlen
            or len(code) != 2 or not code.isascii() or not code.isalpha() or not code.isupper() or not country
        ):
            raise ValueError(f"第 {index} 条样本的地址、前缀或国家地区无效")
        if code == "CN":
            if province not in PROVINCE_IDS or carrier not in CARRIERS:
                raise ValueError(f"第 {index} 条样本的省份或运营商无效")
            domestic[province, carrier][network] = None
        else:
            if province or carrier:
                raise ValueError(f"第 {index} 条境外样本的省份和运营商需留空")
            foreign[code][network] = None
        names[code] = country
        label = (code, province, carrier)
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
                and label != ("CN", province, carrier)
                for previous, label in labels.items()
            ):
                raise ValueError(f"补充网段归属冲突：{province}{carrier} {network}")
            labels[network] = ("CN", province, carrier)
            domestic[key][network] = None
    if not domestic:
        raise ValueError("缺少国内样本，无法生成全网默认线路")
    return domestic, foreign, names


def build_plan(samples, system_lines=None):
    domestic, foreign, names = samples
    catalog = {line.id: line for line in system_lines} if system_lines is not None else None
    plans = {}

    def add(line, name, groups, cn, fallback=""):
        if catalog is not None and line not in catalog:
            print(f"⚠️ 华为云未列出线路 {name} ({line})")
            return
        plans[line] = (name, groups, cn, fallback)

    add("default_view", "全网默认", list(domestic.values()), True)
    add("Abroad", "境外默认", list(foreign.values()), False)

    antarctica = "ANTARCTICA"
    if catalog is not None:
        antarctica = next(
            (line.id for line in catalog.values() if line.name.startswith("南极洲")),
            antarctica,
        )
    countries_by_continent = defaultdict(list)
    country_lines = []
    for code, networks in foreign.items():
        line_id = code
        if catalog is not None and (line_id not in catalog or line_id in CONTINENTS):
            line_id = next(
                (line.id for line in catalog.values()
                 if line.id not in CONTINENTS and line.name.split("_")[-1] == names[code]), ""
            )
        region = COUNTRY_CONTINENT.get(code)
        if catalog is not None:
            listed = catalog.get(line_id)
            ancestors = set()
            while listed and listed.id not in ancestors:
                ancestors.add(listed.id)
                if listed.id in CONTINENTS or listed.id == antarctica:
                    region = "ANTARCTICA" if listed.id == antarctica else listed.id
                    break
                listed = catalog.get(listed.father_id)
        if region:
            countries_by_continent[region].append(networks)
        else:
            print(f"⚠️ 无法确定 {names[code]} ({code}) 的华为云大洲线路")
        if code != "AQ":
            country_lines.append((country_order(code, region), line_id or f"未确认-{code}", names[code], networks))
    for continent, name in CONTINENTS.items():
        groups = countries_by_continent[continent]
        fallback = ""
        if not groups:
            groups = [{ip_network(value): None for value in CONTINENT_SEEDS[continent]}]
            fallback = "模拟 " + ", ".join(CONTINENT_SEEDS[continent])
        add(antarctica if continent == "ANTARCTICA" else continent, name, groups, False, fallback)
    for _, line, name, networks in sorted(country_lines):
        add(line, name, [networks], False)
    for province in PROVINCE_ORDER:
        for carrier, carrier_id in CARRIERS.items():
            networks = domestic.get((province, carrier), {})
            add(f"{carrier_id}_{PROVINCE_IDS[province]}", f"{province}{carrier}", [networks], True)
    return plans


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
    def __init__(self, domain, validation):
        self.domain = domain
        self.validation = validation
        self.locks = {provider: threading.Lock() for provider in PROVIDERS}
        self.next_request = dict.fromkeys(PROVIDERS, 0.0)
        self.rate_limited_until = dict.fromkeys(PROVIDERS, 0.0)

    def query(self, job, policies, all_providers=False):
        network, kind, domestic = job
        question = DNSRecord.question(self.domain, kind)
        question.header.id = 0
        question.add_ar(EDNS0(opts=[ecs_option(network)]))
        packet = question.pack()
        chain = DOMESTIC_CHAIN if domestic else FOREIGN_CHAIN
        reasons = []
        accepted = {}
        for provider in chain:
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
                            matches = result if policy is None else [
                                address for address in result if self.validation.matches(address, policy)
                            ]
                            if matches:
                                accepted.setdefault(policy, []).extend(matches)
                        if not all_providers and accepted.keys() == policies:
                            return accepted
                        if accepted.keys() != policies:
                            reasons.append(f"{provider} 运营商 CIDR 无匹配")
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


def resolve_plan(plans, domain, kinds, workers, validation):
    grouped_jobs = {}
    line_policies = {}
    jobs = defaultdict(set)
    for line, (_, groups, cn, _) in plans.items():
        carrier = line.partition("_")[0]
        policy = carrier if cn and carrier in CARRIERS.values() else None
        line_policies[line] = policy
        for kind in RECORD_TYPES:
            if kind not in kinds:
                continue
            version = 4 if kind == "A" else 6
            jobs_for_line = []
            for group in groups:
                preferred = [network for network in group if network.version == version]
                group_jobs = [(network, kind, cn) for network in (preferred or group)]
                for job in group_jobs:
                    jobs[job].add(policy)
                jobs_for_line.append(group_jobs)
            grouped_jobs[line, kind] = jobs_for_line
    print(f"📡 {domain}：{len(jobs)} 个不同的 ECS 查询，{len(plans)} 条线路", flush=True)
    resolver = DoHResolver(domain, validation)
    results = {}
    successful = 0
    last_progress = time.monotonic()

    def collect(key):
        return round_robin(
            round_robin(results[job].get(line_policies[key[0]], []) for job in group)
            for group in grouped_jobs[key]
        )

    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending = {pool.submit(resolver.query, job, policies): job for job, policies in jobs.items()}
        for completed, future in enumerate(as_completed(pending), 1):
            addresses = future.result()
            results[pending[future]] = addresses
            successful += bool(addresses)
            if completed in {1, len(jobs)} or time.monotonic() - last_progress >= 10:
                print(f"📊 ECS 查询 {completed}/{len(jobs)}，有可用地址 {successful}", flush=True)
                last_progress = time.monotonic()
        values = {key: collect(key) for key in grouped_jobs}
        for attempt in (1, 2):
            missing = [key for key, addresses in values.items() if not addresses and line_policies[key[0]]]
            if not missing:
                break
            retries = defaultdict(set)
            for key in missing:
                for group in grouped_jobs[key]:
                    for job in group:
                        retries[job].add(line_policies[key[0]])
            if not retries:
                break
            print(f"🔁 运营商线路补查 {attempt}/2：{len(missing)} 条记录，查询全部 DoH", flush=True)
            pending = {pool.submit(resolver.query, job, policies, True): job for job, policies in retries.items()}
            for future in as_completed(pending):
                results[pending[future]].update(future.result())
            for key in missing:
                values[key] = collect(key)
    failures = {key for key, addresses in values.items() if not addresses and line_policies[key[0]]}
    return values, failures
