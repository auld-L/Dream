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
