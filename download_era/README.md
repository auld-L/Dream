用于批量下载era5大气数据
获取影像数据
info.py inputs/timeseries.h5 --date > sar_dates.txt

get_mintpy_era5_area.py获取要下载区域的范围
python get_mintpy_era5_area.py -g ../inputs/geometryRadar.h5

python download_EAR5.py -h
对于hr这个时间，可以先让mintpy下载看一下
example ：python download_EAR5.py -d ../WEATHER/ERA5/ -f sar_dates.txt -hr 10 -a 50 100 30 120

记住要进入mintpy环境

---

## gacos_dl.py —— 自动申请并下载 GACOS 对流层延迟

GACOS 没有 API，只有网页表单 + 邮件发结果。这个脚本把整条链路串起来：给 Sentinel-1 影像名（或直接给日期），脚本自己解析日期与 UTC 时刻、从 ASF 查景的足迹得到区域、向 gacos.net 提交表单、等结果邮件、下载 `tar.gz` 并解压出 `*.ztd`（或 Geotiff）。

与 [jinhucoco/insar-genie](https://github.com/jinhucoco/insar-genie) 的 `gacos_download.py` 的区别：那边用 Playwright 开无头浏览器填表；这里直接 POST 表单（字段按 www.gacos.net 的真实 HTML 核对），不需要 chromium / playwright，只依赖 `requests`。

### 环境要求

- Python 3.8+（实测只用标准库 + `requests`）
- `pip install requests`
- 一个能收 GACOS 结果的邮箱；自动收信需要该邮箱的 **IMAP 授权码**（不是登录密码）

### 准备配置

邮箱和区域都可以写在配置文件 `gacos_dl.json` 里（放当前目录或 `~/.gacos_dl.json`）：

```json
{
  "email": "you@163.com",
  "authcode": "IMAP授权码",
  "imap_host": "imap.163.com",
  "bbox": [76.7, 37.5, 80.7, 42.3],
  "out": "./gacos",
  "pad": 0.0
}
```

`authcode` 是敏感信息，配置文件只放本地，不要提交到仓库；也可以改用环境变量 `GACOS_MAIL_AUTHCODE`。

### 用法

```bash
# 1) 单个影像名（区域自动从 ASF 足迹取）
python gacos_dl.py S1A_IW_SLC__1SDV_20200104T231104_20200104T231131_030657_038379_E8DE

# 2) 整条轨道：影像名逐行写进 scenes.txt
python gacos_dl.py --list scenes.txt

# 3) 只提交，GACOS 算完后另跑一次收件（常用，因为结果要等几十分钟到几小时）
python gacos_dl.py --list scenes.txt --submit-only
python gacos_dl.py --fetch-only --out ./gacos

# 4) 没配 IMAP：把邮件里的结果链接贴进 links.txt，再让脚本下载
python gacos_dl.py --links links.txt --out ./gacos

# 5) 离线自检：只打印要 POST 的表单内容，不联网
python gacos_dl.py --list scenes.txt --bbox 101 36 105 39 --dry-run
```

### 参数

| 参数 | 默认 | 说明 |
|---|---|---|
| `scenes`（位置参数） | — | 影像名或路径（`.SAFE` / `.zip` / 裸 granule 名），可给多个 |
| `--list FILE` | — | 影像名清单，每行一个（`#` 开头跳过） |
| `--dates 20200104,20200209` | — | 不给影像名时直接给日期 |
| `--bbox W S E N` | — | 研究区：最小经度 最小纬度 最大经度 最大纬度 |
| `--point LON LAT` | — | 用中心点代替 bbox，配合 `--pad`（此时 `--pad` 默认 0.5°） |
| `--pad DEG` | 0 | 对最终 bbox 四条边各外扩 DEG 度 |
| `--time HH:MM` | 从影像名解析 | 强制统一 UTC 时刻 |
| `--time-round MIN` | 10 | 解析出的时刻按 N 分钟取整，合并逐年秒级漂移（0=不取整） |
| `--format ztd\|geotiff` | `ztd` | `ztd`=4 字节 float 二进制（MintPy 的 `gacos.py` 读这个）；`geotiff` 体积更小 |
| `--out DIR` | `./gacos` | 输出目录 |
| `--email` / `--authcode` / `--imap-host` | 配置文件 | 覆盖配置里的邮箱设置 |
| `--mail-config FILE` | — | 额外的邮箱配置 JSON |
| `--links FILE` | — | 跳过 IMAP，从文件里读结果链接 |
| `--submit-only` | — | 只提交，立即退出 |
| `--fetch-only` | — | 只收邮件/下载，不提交 |
| `--no-wait` | — | 提交后不等邮件（同 `--submit-only`） |
| `--dry-run` | — | 打印表单内容，不联网 |
| `--force` | — | 忽略 `submitted.jsonl` 里的已提交记录，强制重提 |
| `--interval SEC` | 60 | 两个作业之间等待的秒数（避免被站点限流） |
| `--timeout SEC` | 7200 | 等邮件的最长时间 |
| `--expect N` | 本次作业数 | 期望收到的压缩包个数 |
| `--config FILE` | 自动查找 | 指定配置文件 |
| `-v/--verbose` | — | 打印站点回执等细节 |

### 内部流程

1. **影像名 → 日期 + UTC 时刻**：优先匹配 Sentinel-1 的 `YYYYMMDDTHHMMSS`（取第一个，即起始时刻），再退化到任意 8 位日期（可选 6 位时刻）；时刻按 `--time-round` 取整。
2. **区域 bbox**：优先级 `--bbox` > `--point`+`--pad` > 配置文件 `bbox` > 本地 `.SAFE`/`.zip` 的 `manifest.safe` 足迹 > ASF 公开检索接口（结果缓存在 `<out>/.cache/asf_*.json`，重跑不重复查）。最后按 `pad` 外扩。
3. **拆分作业**：GACOS 一次提交只能有一个 UTC 时刻，所以先按时刻分组，每组再按 **20 个日期**切批 —— 一个作业 = 一封邮件 = 一个 `tar.gz`。
4. **提交**：`POST http://www.gacos.net/M/action_page.php`，字段为 `N/W/E/S`（bbox）、`H/M`（UTC 时刻）、`date`（换行分隔的日期）、`email`、`type`（1=ztd，2=Geotiff）。成功回执含 “We have received your request”；重复任务回 “Please do not submit the same task”，脚本视为已提交。
5. **去重**：每次成功提交往 `<out>/submitted.jsonl` 记一条，签名 = `sha1(bbox + 时刻 + 日期 + 邮箱 + 格式)` 的前 16 位；重跑自动跳过，`--force` 强制重提。
6. **收邮件**：IMAP 登录 → 取最近 80 封 → 用正则抓 `https://www.gacos.net/pub/gacosresult/*.tar.gz` 链接（163/126 需要先发 IMAP `ID` 命令，脚本已处理）。轮询间隔 20 → 40 → 60 → 120 → 300 → 600 秒，最长 `--timeout`。
7. **下载解压**：`<out>/links.jsonl` 记录已处理的链接；压缩包已存在且大于 1 KB 就不重复下载。解压前检查成员路径（拒绝绝对路径和 `..`），解压后把 `*.ztd` / `*.rsc` / `*.tif` 摊平到输出根目录，并删除空目录。
8. **校验**：按文件名开头的 8 位日期统计本地产品，列出缺哪些日期；若请求 ztd 却只拿到 tif，会提示改流程。

### 产物

```
gacos/
├── 20200104.ztd            # 每天一个（或 geotiff: .tif + .rsc）
├── 20200104.rsc
├── ...
├── submitted.jsonl         # 已提交作业台账（去重用）
├── links.jsonl             # 已下载链接记录
└── .cache/asf_*.json       # ASF 足迹缓存
```

### 限制与注意事项

- **硬限制**：单次提交 ≤20 个日期，区域 ≤10°×10°。超了脚本直接报错让你缩小范围，**不自动切块** —— 不同块解出来的 `ztd` 同名，会互相覆盖。
- 一个作业只对应一封邮件/一个压缩包，所以日期多时要等多次、收多封。
- `--format` 默认 `ztd`：MintPy 的 `gacos.py` 读的是 4 字节 float 的二进制 `.ztd`，Geotiff 需要另走流程。
- 邮箱必须开 IMAP 并用授权码；QQ 邮箱没配授权码时，用 `--submit-only` 提交 + 事后 `--links` 贴邮件链接下载。
- 只把配置文件放本地：`authcode` 泄露等于邮箱被人读。


