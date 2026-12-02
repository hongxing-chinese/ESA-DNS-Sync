"""Download the three carriers' IPv4/IPv6 lists and index their address ranges."""

from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor
from ipaddress import collapse_addresses, ip_address, ip_network
from urllib.request import Request, urlopen

BASE_URL = "https://gaoyifan.github.io/china-operator-ip/"
FILES = {"Dianxin": "chinanet46.txt", "Liantong": "unicom46.txt", "Yidong": "cmcc46.txt"}


class NetworkRanges:
    def __init__(self, lists, *, require_dual_stack=False):
        self.ranges = {}
        for carrier, content in lists.items():
            networks = {4: [], 6: []}
            for line in content.splitlines():
                value = line.partition("#")[0].strip()
                if not value:
                    continue
                network = ip_network(value)
                if not network.prefixlen:
                    raise ValueError(f"{carrier} 列表含有过宽网段 {value}")
                networks[network.version].append(network)
            for family, entries in networks.items():
                if require_dual_stack and not entries:
                    raise ValueError(f"{carrier} 列表缺少 IPv{family} 网段")
                merged = list(collapse_addresses(entries))
                self.ranges[carrier, family] = (
                    [int(net.network_address) for net in merged],
                    [int(net.broadcast_address) for net in merged],
                )

    def matches(self, address, group):
        ip = ip_address(address)
        starts, ends = self.ranges[group, ip.version]
        value = int(ip)
        index = bisect_right(starts, value) - 1
        return index >= 0 and value <= ends[index]


class OperatorNetworks(NetworkRanges):
    def __init__(self, lists):
        super().__init__(lists, require_dual_stack=True)


def download_operator_networks():
    def download(filename):
        request = Request(BASE_URL + filename, headers={"User-Agent": "ESA-DNS-Sync/1.0"})
        try:
            with urlopen(request, timeout=15) as response:
                return response.read().decode("utf-8-sig")
        except (OSError, UnicodeError) as error:
            raise OSError(f"下载运营商网段列表 {filename} 失败") from error

    with ThreadPoolExecutor(max_workers=len(FILES)) as pool:
        lists = dict(zip(FILES, pool.map(download, FILES.values())))
    networks = OperatorNetworks(lists)
    print("📚 已下载电信、联通、移动的双栈运营商网段", flush=True)
    return networks
