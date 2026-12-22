# gmtsar_tools

存放 GMTSAR 相关的通用脚本与命令片段。

与本仓库 `gmtsar_offset_mt/` 的分工：那边是 offset 跟踪那一套流程，这里放其余可复用的小工具。

## py_gmtsar_led_filter_lt.py —— 平滑 GMTSAR LED 轨道

冯万鹏老师（wafeng, @SYSU, 2026/07/01）提供。把 GMTSAR 的 LED 轨道文件用「位置 + 速度」联合约束的 B 样条做鲁棒平滑，输出仍是同格式 LED，可以直接替换 GMTSAR 流程里的原始轨道。

用法（位置参数，保持原作者接口）：

```bash
python py_gmtsar_led_filter_lt.py input.LED output.LED [degree] [seg_seconds] [report.txt]
```

- 位置和实测速度约束同一条样条；输出速度取位置样条的解析导数，所以状态向量内部自洽
- 节点按 `seg_seconds`（默认 120 s）分段，`degree` 默认 5（取值 1–9）
- Huber IRLS 降权孤立坏历元，对极端离群点直接把权重置 0
- 只依赖 NumPy；可选报告文件写出各分量残差 RMS/最大值与矢量残差
- LED 文本格式：`year doy sec x y z vx vy vz`（ECEF，米 / 米每秒）

## recalc_lt1_prm.py —— LT-1 轨道平滑后重算 raw PRM

在 `raw/` 目录里用（平滑后的）最终 LED 重算 GMTSAR 原始 PRM 的轨道几何和多普勒系数：`SC_vel`、`earth_radius`、`SC_height`、`SC_height_start`、`SC_height_end`、`fd1`、`fdd1`、`fddd1`。默认只预览，加 `--apply` 才备份并替换。

```bash
cd raw/                                              # 必须在 .PRM / .LED 所在目录执行
python3 recalc_lt1_prm.py 20261128 20261214           # 预览：只打印新旧对比
python3 recalc_lt1_prm.py 20261128 20261214 --apply   # 备份后替换 PRM
```

- 内部调用 GMTSAR 的 `calc_dop_orb`（`PATH` 里没有时退回 `/usr/local/GMTSAR/bin/calc_dop_orb`），拿 LED + 去掉旧几何字段的 PRM 算出新几何；`fd1` 必须算回 0，`fdd1`/`fddd1` 一律置 0
- 只认原始 LT-1 PRM（`SC_identity=12` 且没有 `baseline_center`），已配准的 PRM 直接拒绝
- LED 必须覆盖成像时段两端各至少 2 s、逐行时间连续并与文件头采样间隔一致；跨年不支持
- 先全部算完再统一写：备份放进 `prm_backup_YYYYmmdd_HHMMSS_xxx/`，写前校验输入未被改动，写入途中失败会回滚已改的 PRM
- 只改 PRM，不滤波、不替换 LED、不跑 `p2p_processing`；LED 平滑交给 `py_gmtsar_led_filter_lt.py`

两个脚本的正常组合：先用 `py_gmtsar_led_filter_lt.py raw/20261128.LED raw/20261128_smooth.LED` 生成平滑轨道 → 替换/改回原地名 → 再 `recalc_lt1_prm.py 20261128 --apply` → 然后才 `p2p_processing` 做配准。