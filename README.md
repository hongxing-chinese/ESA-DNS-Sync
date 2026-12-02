# ESA-DNS-Sync

查询中国大陆的阿里云 ESA 节点与 Cloudflare 的境外 Anycast 地址，并同步到华为云公网根域名的 GeoDNS 记录。

## 原理

境内从 `query_subnet.json` 读取中国大陆来源网段，对 `TARGET_DOMAIN` 依次使用腾讯云、阿里云、Google 的 DoH 执行 ECS 查询。境外使用系统 DNS 解析 `CLOUDFLARE_TARGET_DOMAIN` 的 A/AAAA，无需设置 ECS。境外默认每个记录集最多保留 50 个地址，境内省级线路每个 A 或 AAAA 记录集最多保留 10 个地址。

每次正式同步和 `--dry-run` 都下载最新的[运营商双栈 CIDR 列表](https://github.com/gaoyifan/china-operator-ip)。启用 A 同步时还会下载 [iplist 省级 CIDR 列表](https://github.com/metowolf/iplist/blob/master/docs/cncity.md)。境内 A 应答先校验运营商，再校验 IP 是否位于本省或允许的最多三个周边省份。周边范围由 `province_networks.py` 定义，例如海南允许广东、广西、湖南。境内 AAAA 仅校验运营商归属。首轮没有合格地址时，使用全部 DoH 补查本地样本，A 的第二轮补查还会加入允许的周边省份同运营商样本。

每个省级 A 记录集先去重。若本省合格地址达到 3 个，只保留本省地址。否则先选本省地址，再按周边省份的优先顺序补足到最多 10 个。

## 线路层级

| 层级 | 线路 | 节点来源 |
| --- | --- | --- |
| 全网默认 | `default_view` | A 优先选北京、上海、广东的地址，缺组时用邻省地址补齐，最多 18 个；AAAA 按运营商选取，最多 6 个 |
| 境外默认 | `Abroad` | Cloudflare 代理主机名的 Anycast 地址 |
| 境内省级 | 中国大陆 31 个省级行政区 × 电信、移动、联通 | 对应省份及运营商 |

全网默认 A 按 IP 的实际归属筛选，优先在北京、上海、广东各为每家运营商选取 1–2 个地址。如果某组缺少可用的独立地址，就按 `province_networks.py` 配置的邻省顺序，从本轮境内查询结果中补入一个同运营商地址。AAAA 从各省的 ECS 查询结果中为每家运营商选取 1–2 个地址。每个记录集内的地址去重。任一所需分组仍缺少可用的独立地址时，保留对应类型的全网默认记录。

## IPv4 / IPv6 策略

| 记录类型 | 默认状态 | ECS 样本 |
| --- | --- | --- |
| A | 开启 | 优先使用同组 IPv4 网段 |
| AAAA | 开启 | 优先使用同组 IPv6 网段 |

组内缺少对应地址族的样本时，使用同一组另一地址族的 ECS。没有合格结果时，已有记录集保留原值，未创建的记录集等后续查询成功后再建。Cloudflare AAAA 独立查询和同步。

## 安装与配置

使用 Python 3.11 或更新版本：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cp .env.example .env
```

在 `.env` 填写华为云 AK/SK、DNS 服务区域、根域名、`zone_id`、`TARGET_DOMAIN`、`CLOUDFLARE_TARGET_DOMAIN` 和飞书 Webhook。两个查询主机名应互不相同，并与写入的根域名区分。Cloudflare 查询主机名须开启代理，Cloudflare 还须能为实际访问的根域名处理 HTTP Host 与 HTTPS SNI。使用 `SYNC_A` 和 `SYNC_AAAA` 控制同步类型。

将 `query_subnet.json` 放在项目根目录。每条包含来源 `ip`、固定为 `CN` 的 `country_code`、中文 `country`、中文 `province`、中文 `carrier` 和 CIDR `subnet`。该文件由各部署本地维护，升级时需从部署副本中移除所有 `country_code` 非 `CN` 的样本。

## 部署

```bash
.venv/bin/python update_esa_dns.py --plan-only
.venv/bin/python update_esa_dns.py --dry-run
.venv/bin/python update_esa_dns.py
```

首次同步复用匹配的云端记录集并创建有合格地址的缺项。取得的 ID 写入 `dns_records.json`，后续会检查云端记录 ID 是否与登记一致。某个类型的境外默认记录确认使用 Cloudflare 地址后，程序删除同一根域名下、同类型的旧境外大洲与国家或地区记录集，并清理对应登记。

依次处理全网默认、境外默认和境内省级线路。每条线路先处理 AAAA，再处理 A，同一省级地区依次处理电信、联通、移动。

每次正式同步首次遇到华为云 API 429 时暂停 5 分钟，从被限流的请求继续处理。已完成的请求无需重跑，本次同步最多暂停重试一次。

使用 `crontab -e` 添加定时任务，目录按实际部署位置填写：

```cron
45 0 * * * cd /home/ESA-DNS-Sync && .venv/bin/python update_esa_dns.py --cron >> run.log 2>&1
```

## 注意事项

- 华为云根域名与 `zone_id` 须对应同一公网区域，账号须具备域名与记录集的读取、创建、更新和删除权限。
- 线路以华为云系统线路为准。需要补建缺项或增加线路时，可备份并移走现有 `dns_records.json`，再运行一次正式同步。程序会复用已存在的匹配记录集。
- 飞书通知以表格卡片汇总各线路的 A 和 AAAA 地址数量。通知发送成功后，定时任务清空 `run.log`。
