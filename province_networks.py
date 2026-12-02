"""Download iplist province CIDRs and define acceptable nearby provinces."""

from concurrent.futures import ThreadPoolExecutor
from urllib.request import Request, urlopen

from operator_networks import NetworkRanges

BASE_URL = "https://metowolf.github.io/iplist/data/cncity/"
PROVINCE_CODES = dict(
    北京=11, 天津=12, 河北=13, 山西=14, 内蒙古=15, 辽宁=21, 吉林=22, 黑龙江=23,
    上海=31, 江苏=32, 浙江=33, 安徽=34, 福建=35, 江西=36, 山东=37,
    河南=41, 湖北=42, 湖南=43, 广东=44, 广西=45, 海南=46,
    重庆=50, 四川=51, 贵州=52, 云南=53, 西藏=54, 陕西=61, 甘肃=62, 青海=63, 宁夏=64, 新疆=65,
)
NEARBY_PROVINCES = {
    "北京": ("河北", "天津"), "天津": ("河北", "北京"),
    "河北": ("北京", "天津", "山东"), "山西": ("河北", "陕西", "河南"),
    "内蒙古": ("山西", "河北", "辽宁"), "辽宁": ("吉林", "河北", "内蒙古"),
    "吉林": ("辽宁", "黑龙江", "内蒙古"), "黑龙江": ("吉林", "内蒙古", "辽宁"),
    "上海": ("江苏", "浙江", "安徽"), "江苏": ("上海", "安徽", "浙江"),
    "浙江": ("上海", "江苏", "福建"), "安徽": ("江苏", "浙江", "河南"),
    "福建": ("浙江", "江西", "广东"), "江西": ("福建", "湖南", "广东"),
    "山东": ("河北", "河南", "江苏"), "河南": ("山东", "河北", "湖北"),
    "湖北": ("湖南", "河南", "重庆"), "湖南": ("湖北", "广东", "广西"),
    "广东": ("广西", "湖南", "福建"), "广西": ("广东", "贵州", "云南"),
    "海南": ("广东", "广西", "湖南"), "重庆": ("四川", "贵州", "湖北"),
    "四川": ("重庆", "贵州", "云南"), "贵州": ("重庆", "四川", "云南"),
    "云南": ("四川", "贵州", "广西"), "西藏": ("青海", "四川", "云南"),
    "陕西": ("山西", "甘肃", "河南"), "甘肃": ("青海", "宁夏", "陕西"),
    "青海": ("甘肃", "四川", "西藏"), "宁夏": ("甘肃", "内蒙古", "陕西"),
    "新疆": ("甘肃", "青海", "西藏"),
}


class ProvinceNetworks(NetworkRanges):
    def preference(self, address, province):
        for rank, candidate in enumerate((province, *NEARBY_PROVINCES[province])):
            if self.matches(address, candidate):
                return rank
        return None


def download_province_networks():
    def download(code):
        filename = f"{code:02d}0000.txt"
        request = Request(BASE_URL + filename, headers={"User-Agent": "ESA-DNS-Sync/1.0"})
        try:
            with urlopen(request, timeout=15) as response:
                content = response.read().decode("utf-8-sig")
        except (OSError, UnicodeError) as exc:
            raise OSError(f"下载省份网段列表 {filename} 失败") from exc
        return content

    with ThreadPoolExecutor(max_workers=8) as pool:
        lists = dict(zip(PROVINCE_CODES, pool.map(download, PROVINCE_CODES.values())))
    networks = ProvinceNetworks(lists)
    for province in PROVINCE_CODES:
        if not any(networks.ranges[province, family][0] for family in (4, 6)):
            raise ValueError(f"{province}的网段列表为空")
    print("📚 已下载中国大陆 31 个省级网段列表", flush=True)
    return networks
