#!/usr/bin/env python3
"""LT-1: use the final LED to refresh GMTSAR raw PRMs before alignment.

In raw/: python3 recalc_lt1_prm.py 20261128 20261214 [--apply]
Preview by default. Does not filter or replace LEDs, or run p2p_processing.
"""
import argparse
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime

GEOM = ('SC_vel', 'earth_radius', 'SC_height', 'SC_height_start', 'SC_height_end')
FIELDS = GEOM + ('fd1', 'fdd1', 'fddd1')


def params(text):
    return {k.strip(): v.strip() for line in text.splitlines() if '=' in line
            for k, v in [line.split('=', 1)]}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def check_led(data, meta):
    # P7 uses GMTSAR day numbers. Compare to the PRM clock, not calendar DOY.
    rows = [s.split() for s in data.splitlines() if s.strip()]
    n, year, day, sec, dt = rows[0]
    t0 = int(day) * 86400 + float(sec)
    step = float(dt)
    require(len(rows) == int(n) + 1 and int(n) >= 8 and step > 0, 'LED 点数或采样间隔异常')
    for i, row in enumerate(rows[1:]):
        require(len(row) == 9 and row[0] == year and all(math.isfinite(float(x)) for x in row),
                f'LED 第 {i+2} 行无效或跨年（本脚本不支持跨年）')
        t = int(row[1]) * 86400 + float(row[2])
        require(abs(t - (t0 + i * step)) < 1e-4, f'LED 第 {i+2} 行时间不连续或与文件头不符，请先修复')
    require(int(float(meta['SC_clock_start'])) // 1000 == int(year), 'LED 和 PRM 年份不符')
    prf, naz = float(meta['PRF']), int(meta['num_valid_az'])
    start = 86400 * float(meta['clock_start']) + (int(meta['nrows']) - naz) / (2 * prf)
    stop = start + int(meta['num_patches']) * naz / prf
    require(t0 <= start - 2 and start < stop and stop + 2 <= t, 'LED 未覆盖成像时段及两端至少 2 秒')
    print(f'  LED: {int(n)} 点, 间隔 {step:g} s')


def calculate(date, tool, work):
    prm, led = Path(date + '.PRM'), Path(date + '.LED')
    require(prm.is_file() and not prm.is_symlink(), f'{prm} 不存在或为软链接，请在 raw 目录操作')
    original, orbit = prm.read_bytes(), led.read_bytes()
    text = original.decode('utf-8')
    meta = params(text)
    require(meta['led_file'] in (led.name, './' + led.name), f'{prm} 的 led_file 未指向 {led}')
    require(meta.get('SC_identity') == '12' and 'baseline_center' not in meta,
            '仅适用于本机 GMTSAR 的 LT-1 原始 PRM，不处理已配准的 PRM')
    check_led(orbit, meta)
    # Remove ALL old copies, especially earth_radius (otherwise reused by ldr_orbit).
    base = ''.join(line for line in text.splitlines(True) if line.partition('=')[0].strip() not in FIELDS)
    if not base.endswith('\n'):
        base += '\n'
    (work / led.name).write_bytes(orbit)
    (work / 'input.PRM').write_bytes(base.encode())
    result = subprocess.run([tool, 'input.PRM', 'extra.PRM', '0', '0'], cwd=work,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    require(not result.returncode, 'calc_dop_orb 失败: ' + result.stdout)
    extra = (work / 'extra.PRM').read_text().splitlines()
    require([s.partition('=')[0].strip() for s in extra] == list(GEOM) + ['fd1'],
            'calc_dop_orb 输出字段不完整或格式不符')
    new = params('\n'.join(extra))
    require(all(0 < float(new[k]) < math.inf for k in GEOM) and float(new['fd1']) == 0,
            '重算结果含无效速度、半径、高度或非零多普勒')
    new.update(fdd1='0', fddd1='0')
    for key in GEOM:
        print(f'  {key:18} {meta.get(key, "-"):>16} -> {new[key]:>16}')
    updated = (base + ''.join(f'{k:24}= {new[k]}\n' for k in FIELDS)).encode()
    print('  已一致，跳过' if updated == original else '  待更新；fd1、fdd1、fddd1 均置零')
    return prm, led, original, orbit, updated


def apply(plans):
    # Prepare every backup and replacement before changing the first PRM.
    changes = [p for p in plans if p[2] != p[4]]
    if not changes:
        print('无需改写。')
        return
    backup = Path(tempfile.mkdtemp(prefix=datetime.now().strftime('prm_backup_%Y%m%d_%H%M%S_'), dir='.'))
    print('原始 PRM 备份目录:', backup.resolve(), flush=True)
    with tempfile.TemporaryDirectory(dir='.') as tmp:
        stage = Path(tmp)
        for prm, led, old, orbit, new in changes:
            shutil.copy2(prm, backup / prm.name)
            require((backup / prm.name).read_bytes() == old, f'{prm} 备份校验失败')
            (stage / prm.name).write_bytes(new)
            shutil.copymode(prm, stage / prm.name)
        for prm, led, old, orbit, new in plans:
            require(prm.read_bytes() == old and led.read_bytes() == orbit, '计算期间输入发生变化，停止写入')
        done = []
        try:
            for prm, _, _, _, new in changes:
                os.replace(stage / prm.name, prm)
                done.append(prm)
                require(prm.read_bytes() == new, f'{prm} 写入校验失败')
        except BaseException:
            for prm in done:
                shutil.copy2(backup / prm.name, stage / prm.name)
                os.replace(stage / prm.name, prm)
            raise
    print('更新并回读验证通过:', ', '.join(str(p) for p in done))


def main():
    parser = argparse.ArgumentParser(description='LT-1 轨道修复/滤波后重算 raw PRM，默认只预览。')
    parser.add_argument('dates', nargs='+', metavar='YYYYMMDD', help='日期，不带 .PRM')
    parser.add_argument('--apply', action='store_true', help='备份后替换 PRM')
    args = parser.parse_args()
    tool = shutil.which('calc_dop_orb') or '/usr/local/GMTSAR/bin/calc_dop_orb'
    require(os.access(tool, os.X_OK), '未找到 GMTSAR 的 calc_dop_orb')
    print('模式:', '备份并更新' if args.apply else '预览，不修改原文件', '|', tool)
    plans = []
    for date in dict.fromkeys(args.dates):
        require(re.fullmatch('[0-9]{8}', date), '日期格式应为 YYYYMMDD')
        print(f'[{date}]', flush=True)
        with tempfile.TemporaryDirectory() as tmp:
            plans.append(calculate(date, os.path.abspath(tool), Path(tmp)))
    if args.apply:
        apply(plans)
    else:
        print('预览完成，确认后在命令末尾加 --apply 执行。')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, IndexError, ArithmeticError) as exc:
        sys.exit(f'错误: {exc}')
