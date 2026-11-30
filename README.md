# ESA-DNS-Sync

通过 EDNS Client Subnet（ECS）查询阿里云 ESA 的 CDN 地址，并同步到华为云公网根域名的 GeoDNS 记录。

## 原理

从 `query_subnet.json` 读取来源网段，向公共 DoH 提交带 ECS 的 DNS 查询。境内依次使用腾讯云、阿里云、Google，境外依次使用 Google、腾讯云、阿里云。解析器不可达、应答无目标地址或 ECS 不匹配时切换到下一家。每条线路轮询合并并去重，单条记录集最多保留 50 个地址。

正式同步和 `--dry-run` 启动时下载 [运营商双栈 CIDR 列表](https://github.com/gaoyifan/china-operator-ip)。境内省级线路仅保留落在对应运营商网段内的地址。首轮没有合格地址时，针对缺项补查最多两轮，每轮使用腾讯、阿里和 Google。仍为空则标记为失败。

## 线路层级

| 层级 | 线路 | 节点来源 |
| --- | --- | --- |
| 全网默认 | `default_view` | 全部中国大陆采样组 |
| 境外默认 | `Abroad` | 全部非 CN 采样组 |
| 境外大洲 | 亚太、大洋洲、非洲、南美洲、北美洲、欧洲、南极洲 | 各大洲所含国家或地区 |
| 境外国家或地区 | 华为云系统线路支持的国家或地区 | 对应国家或地区 |
| 境内省级 | 中国大陆 31 个省级行政区 × 电信、移动、联通 | 对应省份及运营商 |

缺少境内样本时，从 [iplist](https://github.com/metowolf/iplist) 的省份与运营商网段交集中选取该组合的前缀。没有采样国家的大洲使用该洲的补充前缀。

## IPv4 / IPv6 策略

| 记录类型 | 默认状态 | ECS 样本 |
| --- | --- | --- |
| A | 开启 | 优先使用同组 IPv4 网段 |
| AAAA | 开启 | 优先使用同组 IPv6 网段 |

组内缺少对应地址族时，使用同一组另一地址族的 ECS 查询。查询为空时，已有记录集保留原值。

## 安装与配置

使用 Python 3.11 或更新版本：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cp .env.example .env
```

在 `.env` 填写华为云 AK/SK、DNS 服务区域、根域名、`zone_id`、ESA CDN 查询域名及飞书 Webhook。使用 `SYNC_A` 和 `SYNC_AAAA` 控制同步类型。

将 `query_subnet.json` 放在项目根目录。每条包含来源 `ip`、两位大写 `country_code`、中文 `country`、中文 `province`、中文 `carrier` 和 CIDR `subnet`。境外样本的 `province` 和 `carrier` 留空。

## 部署

```bash
.venv/bin/python update_esa_dns.py --plan-only
.venv/bin/python update_esa_dns.py --dry-run
.venv/bin/python update_esa_dns.py
```

首次同步复用匹配的云端记录集并创建缺项。境内运营商校验失败的记录集不写入。其他缺项没有可用地址时，A 使用 `1.1.1.1`，AAAA 使用 `2606:4700:4700::1112` 占位。取得的 ID 会写入 `dns_records.json`。后续只更新已登记的记录集，查到可用地址后会替换占位地址。

依次处理全网默认、境外默认、大洲、国家或地区、境内省级线路。每条线路先处理 AAAA，再处理 A。大洲顺序为南极洲、非洲、大洋洲、欧洲、南美洲、北美洲、亚太。国内先处理各省和自治区，再处理直辖市，同一地区依次处理电信、联通、移动。网段文件依次排列境内省级运营商、境外国家或地区和大洲参考网段。

使用 `crontab -e` 添加定时任务，目录按实际部署位置填写：

```cron
45 0 * * * cd /home/ESA-DNS-Sync && .venv/bin/python update_esa_dns.py --cron >> run.log 2>&1
```

## 注意事项

- 华为云根域名与 `zone_id` 须对应同一公网区域，账号须具备域名和记录集的读取、创建及更新权限。
- 线路以华为云系统线路为准。需要补建缺项或增加线路时，可备份并移走现有 `dns_records.json`，再运行一次正式同步。程序会复用已存在的匹配记录集。
- 飞书通知以表格卡片汇总各线路的 A 和 AAAA 地址数量。通知发送成功后，定时任务清空 `run.log`。
