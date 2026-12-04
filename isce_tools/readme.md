# ISCE2 topsStack 批处理小工具

针对 Sentinel-1 topsStack 的三个脚本：前两个解决批处理中的具体问题，只依赖 Python 标准库；第三个用于批量输出干涉图快视图，需要 numpy 和 matplotlib。

- **run_steps.py** —— 按顺序跑 `run_files/` 里的 `run_*` 脚本，并且等**整个进程组**退出才进入下一步。
- **pair_merge_pipeline.py** —— 把 generate（默认 step 13）和 merge（默认 step 14）按「对」交错执行：生成 → 合并 → 删中间图，把磁盘峰值从「对数 × 单对」压到「并发数 × 单对」。
- **view_isce_interferograms.py** —— 把 `interferograms/日期对/` 下的干涉图批量画成左右两栏 PNG（幅度 + 相位），用来快速抽查合并产物。

脚本放在哪里都行，不要求放进 stack 目录；下面的例子用 `TOOLS` 指代本目录。

## 两个问题

### 1. `run_*` 脚本会「假结束」

topsStack 生成的 `run_13_*` / `run_14_*` 里大量是这种行：

```bash
SentinelWrapper.py -c configs/xxx.txt &
```

bash 把命令丢到后台就退出了，此时 `SentinelWrapper.py` 还在读 SLC、写盘。直接 `bash run_13_* && bash run_14_*` 会让 merge 读到半成品。

run_steps.py 的做法：用 `start_new_session=True` 让 bash 成为进程组组长，bash 退出后继续用 `os.killpg(pgid, 0)` 轮询，直到组内所有后台任务消失才跑下一步。

### 2. 13 → 14 的磁盘峰值

默认流程先把所有对的 burst 中间图（每对几十 GB）全部生成，再逐对 merge。中间图占 99% 的磁盘和 I/O，而 60×20 looks 的成品只有几十 MB；对数一多，盘就满了。

pair_merge_pipeline.py 改成逐对流水线：

```text
for 每一对 (d1, d2):
    generate  →  merge  →  删除该对的 merge 输入（大文件），只留 outfile
```

于是峰值 ≈ 并发数 × 单对中间图，而不是 对数 × 单对。

## 环境要求

- Linux（在 Ubuntu 上使用）
- Python 3.8+；`run_steps.py` 与 `pair_merge_pipeline.py` 只用标准库
- `view_isce_interferograms.py` 需要 numpy 和 matplotlib（不依赖 GDAL）
- ISCE2 topsStack 已安装，`SentinelWrapper.py` 在 PATH 里（先 source 你的环境脚本）
- 一个正常的 topsStack 工作目录，含 `configs/` 和 `run_files/`
- 可选：tmux（run_steps.py --tmux）

```bash
source /path/to/isce_env.sh
export MKL_NUM_THREADS=1     # 可选；pair_merge_pipeline.py 会给子进程默认设 1
```

目录大致是：

```text
stack/
├── configs/                 # stack 生成的 generate / merge 配置
├── run_files/
│   ├── run_13_generate_interferograms
│   └── run_14_merge_interferograms
├── SLC/  DEM/  geom_reference/  ...
└── interferograms/          # 合并产物
```

## run_steps.py

### 用法

```bash
cd /path/to/stack/run_files
TOOLS=/path/to/isce_tools

# 依次跑 13 到 16 步，放进 tmux 会话 s1（不在 tmux 里时自动 exec 进去）
python3 $TOOLS/run_steps.py -s 13-16 --tmux s1

# 只跑指定的几步
python3 $TOOLS/run_steps.py -s 13,14

# 先看会跑哪些脚本，不执行
python3 $TOOLS/run_steps.py -s 13-16 --dry-run

# 从别处指定 run_files 和日志目录
python3 $TOOLS/run_steps.py -s 1-12 --run-dir /path/to/stack/run_files --log-dir /data1/logs/prep
```

### 参数

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `-s, --steps` | 必填 | `13-16` 或 `13,14` |
| `--run-dir` | `.` | run_files 目录 |
| `--log-dir` | `<run-dir>/isce_logs/session_<时间>` | 每步一个 log |
| `--tmux NAME` | 空 | 不在 tmux 中时自动放进该会话；会话已存在则报错退出 |
| `--dry-run` | 关 | 只打印脚本名 |

### 行为

- 按 `run_(\d+)` 解析步骤号；同一步有多个脚本、或缺少某一步，直接报错退出，不做猜测。
- 每步执行 `bash <script>`，日志写到 `<log-dir>/<script>.log`（每次运行覆盖）。
- bash 退出后继续等后台进程组：每 2 秒检查一次，每 60 秒打印一次等待心跳。
- 某步返回码非 0 就停下，并把该返回码作为自己的退出码；全部成功返回 0。

## pair_merge_pipeline.py

### 用法

```bash
source /path/to/isce_env.sh
cd /path/to/stack
TOOLS=/path/to/isce_tools

# 1) 空跑：只打印命令和将要删除的文件，不动盘
python3 $TOOLS/pair_merge_pipeline.py -g 13 -m 14 --dry-run --limit 3

# 2) 小批验证：保留中间图，先确认合并产物正常
python3 $TOOLS/pair_merge_pipeline.py -g 13 -m 14 -n 4 --limit 4 --keep-burst

# 3) 正式跑：4 对并发，合并完即删中间图
python3 $TOOLS/pair_merge_pipeline.py -g 13 -m 14 -n 4

# 4) 断点续跑 / 只补某几对
python3 $TOOLS/pair_merge_pipeline.py -g 13 -m 14 -n 4 --start 300
python3 $TOOLS/pair_merge_pipeline.py -g 13 -m 14 -n 4 --only 20180102

# 5) 中间图已经生成了一部分：先把齐的合并掉
python3 $TOOLS/pair_merge_pipeline.py -g 13 -m 14 -n 8 --complete-only

# 6) 重做某几对（忽略「已合并」）
python3 $TOOLS/pair_merge_pipeline.py -g 13 -m 14 -n 4 --force --only 20180102
```

工作目录取 `-w`，默认当前目录；如果当前目录正好是 `run_files/`，脚本会发现上级有 `configs/` 并自动切到 stack 根目录。

### 参数

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `-w, --work` | `.` | 工作目录（含 configs/ 与 run_files/） |
| `-g, --generate-step` | 必填 | generate 的步骤号，如 13 |
| `-m, --merge-step` | 必填 | merge 的步骤号，如 14 |
| `-n, --concurrency` | 4 | 同时处理的对数 |
| `--limit N` | 0 | 只处理前 N 对（试验用） |
| `--start N` | 1 | 从第 N 对开始（1 起） |
| `--only SUBSTR` | 空 | 只处理 merge config 名含该子串的对，如 `20180102` |
| `--keep-burst` | 关 | 只生成 + 合并，不删任何中间文件 |
| `--complete-only` | 关 | 只合并 burst 中间图已齐的对；不齐的记为 deferred 跳过 |
| `--dry-run` | 关 | 不执行命令、不删除，只打印 |
| `--force` | 关 | 忽略「已合并」判断，强制重做 |
| `--min-out-mb` | 1.0 | 合并产物 ≥ 该大小才算成功 |
| `--min-del-mb` | 1.0 | 只删大于该大小的中间文件 |
| `--state` | `<work>/pairmerge_state.jsonl` | 状态文件，一行一对 |
| `--logdir` | `<work>/logs_pairmerge` | 每对一个日志 |

### 它怎么知道每一步要做什么

脚本不写死步骤号和文件名，全部从现有的 `run_files/` 与 `configs/` 推出来：

1. **步骤脚本**：在 `run_files/` 里按 `run_0*<N>_*` 查找；同一步多个候选就报错，不猜。
2. **作业列表**：脚本里所有 `SentinelWrapper.py -c <config>` 行。
3. **配对**：按 config 文件名结尾的 `_YYYYMMDD_YYYYMMDD` 把 generate 和 merge 一一配对；配不上（0 个或多个候选、或两边数量不等）直接报错退出。
4. **中间图是否齐**：读 generate config 的 reference / secondary，数各 swath 下两边都有的 `burst_*.slc.vrt`；再数 interferogram 目录里非空的 `fine*.int`，0 字节的 `.int` 算不齐。
5. **合并是否成功**：merge config 的 outfile 存在且 ≥ `--min-out-mb`。
6. **删哪些**：merge config 的 `dirname` 下、匹配 `name_pattern` 前缀（如 `fine*`）的 `*.int` / `*.int.vrt`，且 ≥ `--min-del-mb`；绝不越出 `dirname`，也绝不删 outfile。

### 断点续跑与状态

- **已合并**（outfile 存在且够大）：跳过 generate 和 merge，只清理残留中间图（`--keep-burst` 时不删；`--dry-run` 时只报告）。
- **只生成了一部分**：重新跑该对的 generate，再 merge。
- **--complete-only**：中间图不齐的对不跑，写一行 `deferred`（ok=true），下次运行会再捡起来。
- **--force**：无视「已合并」，generate 和 merge 都重跑。
- 状态写在 `<work>/pairmerge_state.jsonl`，一行一对，字段：`pair`、`start`、`end`、`stage`、`ok`、`deleted_files`、`freed_bytes`、`error`。

`stage` 的取值：`merged-deleted` / `merged-keep` / `skip-merged-deleted` / `skip-merged` / `deferred` / `dry-run`。

`--only` 先过滤，再应用 `--start` / `--limit`。

### 并发

`-n` 是「同时处理的对数」，线程实现，每个线程同一时刻跑一个子进程（先 generate 后 merge）。脚本给子进程默认 `OMP_NUM_THREADS=1`、`MKL_NUM_THREADS=1`，所以总 CPU 约占 `n × ISCE 内部线程数`；按机器核数和单对内存占用取 4–8 比较稳。

### 输出与退出码

- 日志：`<logdir>/<merge config 名>.log`，同一对续跑时追加。
- 结束时打印：处理对数、实际合并数、仅清理数、失败数、耗时、释放空间。
- 有失败对时退出码为 1，并打印前 20 个失败清单。

## view_isce_interferograms.py

把每个 `日期1_日期2/` 子目录里的一件 ISCE 产品画成一张 PNG：左栏幅度（dB，灰度），右栏相位。输出文件名是 `<日期1_日期2>_int.png` 或 `<日期1_日期2>_unw.png`。

### 用法

```bash
TOOLS=/path/to/isce_tools

# 默认画滤波后的包裹干涉图
python3 $TOOLS/view_isce_interferograms.py \
    /path/to/stack/interferograms \
    /path/to/stack/interferograms_png

# 看解缠结果，并提高 DPI
python3 $TOOLS/view_isce_interferograms.py \
    /path/to/stack/interferograms \
    /path/to/stack/unwrapped_png \
    --pattern filt_fine.unw --dpi 300
```

`input_dir` 下每个子目录都要有同名 XML（如 `filt_fine.int.xml`）提供 LENGTH/WIDTH，否则该文件会被跳过。

### 参数

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `input_dir` | 必填 | 含日期对子目录的目录 |
| `output_dir` | 必填 | PNG 输出目录，不存在会自动创建 |
| `--pattern` | `filt_fine.int` | 四选一：`filt_fine.int` / `fine.int` / `filt_fine.unw` / `fine.unw` |
| `--dpi` | 180 | 输出分辨率 |
| `--clip-low` | 2.0 | 幅度与解缠相位色标的下限百分位 |
| `--clip-high` | 98.0 | 上限百分位 |

### 四种 pattern 画什么

- **filt_fine.int**：左栏幅度 dB，右栏滤波包裹相位，色标固定 −π…π。
- **fine.int**：同上，但用未滤波复数干涉图，噪声更多、保留的原始相位也更多。
- **filt_fine.unw**：左栏取解缠文件第一波段的幅度，右栏解缠相位（弧度），色标按 2%–98% 分位，可能落在 −20…30 rad 这样的范围。
- **fine.unw**：只有跑过 `--rmfilter` 的 stack 才有；右栏是去滤波影响的解缠相位。

包裹相位栏固定 −π…π，所以 `--clip-low` / `--clip-high` 只影响幅度栏和解缠相位栏。

### 说明

- 幅度转 dB 只是显示增强，不是辐射定标后的 σ⁰ / γ⁰。
- 单个文件失败（缺 XML、尺寸不符）只打印 `skipped: ...` 并继续；若一个文件都没匹配到，脚本直接报错退出。
- 无显示环境（服务器 / ssh）建议 `export MPLBACKEND=Agg`，避免 matplotlib 找后端。
- 更早的图文笔记见 obsidian 2026-07-11。

## 推荐流程

```bash
TOOLS=/path/to/isce_tools
cd /path/to/stack/run_files

# 1. 前置步骤照旧
python3 $TOOLS/run_steps.py -s 1-12 --tmux s1_prep

# 2. 13/14 用流水线，先空跑两三对
cd /path/to/stack
python3 $TOOLS/pair_merge_pipeline.py -g 13 -m 14 --dry-run --limit 3

# 3. 小批验证（保留中间图，人工看产物）
python3 $TOOLS/pair_merge_pipeline.py -g 13 -m 14 -n 4 --limit 4 --keep-burst

# 4. 正式跑
python3 $TOOLS/pair_merge_pipeline.py -g 13 -m 14 -n 4

# 5. 抽查合并产物：批量输出 PNG
cd /path/to/stack
python3 $TOOLS/view_isce_interferograms.py interferograms qc_png

# 6. 后续步骤（步骤号按你的 stack 实际情况改）
cd /path/to/stack/run_files
python3 $TOOLS/run_steps.py -s 15-20 --tmux s1_post
```

**不要**在同一个 stack 上同时用 run_steps.py 跑 13/14、又用 pair_merge_pipeline.py 跑同一批对——两边会写同一批中间图。

## 注意事项

- 删除是真实的：先 `--dry-run`，再 `--limit` 小批 `--keep-burst` 验证，最后全量。删除范围只限 merge 输入目录，不碰 SLC、DEM、成品。
- 只适用于 topsStack 的常规布局（run_* 里出现 `SentinelWrapper.py -c`，config 以日期对结尾）。不符合时脚本会报错退出，而不是猜。
- 不做 baseline、不生成配置、不改 15 步之后的流程：它只重排 13/14 并清理中间图。
- run_steps.py 的每步日志是覆盖写；pair_merge_pipeline.py 的每对日志是追加写。
- `view_isce_interferograms.py` 只读产品、不改数据；批量出图注意 output_dir 的空间。
- 非 `--dry-run` 时若 PATH 里没有 `SentinelWrapper.py`，会直接报错退出。
- 用 Python 3.8+（run_steps.py 用到 `shlex.join` 和 f-string）。

## 许可

个人脚本，按现状提供，不附带任何担保。出问题先看 `pairmerge_state.jsonl` 和对应日志。
