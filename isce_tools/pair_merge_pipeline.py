#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""pair_merge_pipeline.py - 逐对「生成 -> 合并 -> 删中间图」流水线（通用版）

为什么需要它
------------
ISCE2 topsStack 默认先跑完 generate 步骤（每对几十 GB 的 burst 中间图全部堆积），
再跑 merge 步骤（逐对读回来合并 + 多视）。中间图占 99% 的磁盘与 I/O，
而合并成品（60x20 looks）只有几十 MB。

本脚本把两步按「对」交错执行：

    for 每一对 (d1, d2):
        1) 生成：SentinelWrapper.py -c <generate config>
        2) 合并：SentinelWrapper.py -c <merge config>      # 产物 <outfile>
        3) 清理：删除该对的合并输入（大文件），只留 <outfile>

于是磁盘峰值 = 并发数 x 单对中间图大小，而不是 对数 x 单对大小。

通用性（不写死步骤号/文件名）
------------------------------
* 步骤用 -g / -m 指定，脚本名按 run_<NN>_* 匹配；
* 每个步骤的作业列表 = 脚本里所有 "SentinelWrapper.py -c <config>" 行；
* 生成/合并作业按 config 文件名的日期后缀 (_YYYYMMDD_YYYYMMDD) 一一配对；
* 合并是否成功 = 该 config 的 outfile 存在且大于 --min-out-mb；
* 要删哪些文件 = 合并 config 的 dirname + name_pattern（如 fine*int -> fine*.int），
  且只删大于 --min-del-mb 的文件，绝不碰 dirname 之外。

用法
----
    source /data1/user_work/isce_env.sh && export MKL_NUM_THREADS=1
    cd <stack 工作目录>            # 含 configs/ 与 run_files/
    python3 run_files/pair_merge_pipeline.py -g 13 -m 14 --dry-run --limit 3
    python3 run_files/pair_merge_pipeline.py -g 13 -m 14 -n 4 --limit 4 --keep-burst
    python3 run_files/pair_merge_pipeline.py -g 13 -m 14 -n 4

    # 只重做某些对 / 断点续跑：
    python3 run_files/pair_merge_pipeline.py -g 13 -m 14 -n 4 --only 20180102
    python3 run_files/pair_merge_pipeline.py -g 13 -m 14 -n 4 --start 300

注意
----
* --keep-burst 时不删任何中间文件（第一次验证用）；
* 断点续跑：并合并产物已存在则跳过；中间图数量不足会自动重新生成；
* 状态写在 --state（默认 <work>/pairmerge_state.jsonl），一行一对；
* 每对日志写在 --logdir（默认 <work>/logs_pairmerge/<pair>.log）。
"""

import argparse
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

PRINT_LOCK = threading.Lock()
STATE_LOCK = threading.Lock()

DATE_KEY = re.compile(r"(\d{8}_\d{8})$")
BURST_VRT = re.compile(r"^burst_\d+\.slc\.vrt$")
WRAPPER_CFG = re.compile(r"SentinelWrapper\.py\s+-c\s+(\S+)")


def now():
    return datetime.now().strftime("%m-%d %H:%M:%S")


def log(msg):
    with PRINT_LOCK:
        sys.stdout.write("[%s] %s\n" % (now(), msg))
        sys.stdout.flush()


def human(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return "%.1f %s" % (n, unit)
        n /= 1024.0


def read_config(path):
    """极简解析 topsStack 的 config：'key : value'，忽略 [] 与 # 行。"""
    cfg = {}
    if not os.path.isfile(path):
        return cfg
    with open(path, "r", errors="replace") as fh:
        for line in fh:
            s = line.strip()
            if not s or s.startswith("#") or s.startswith("["):
                continue
            if ":" not in s:
                continue
            k, v = s.split(":", 1)
            k = k.strip()
            if k and k not in cfg:
                cfg[k] = v.strip()
    return cfg


def parse_step_script(path):
    cfgs = []
    with open(path, "r", errors="replace") as fh:
        for line in fh:
            m = WRAPPER_CFG.search(line)
            if m:
                cfgs.append(m.group(1))
    return cfgs


def find_step_script(work, step):
    rdir = os.path.join(work, "run_files")
    if not os.path.isdir(rdir):
        sys.exit("错误: %s 不存在（-w 指向 topsStack 工作目录）" % rdir)
    pat = re.compile(r"^run_0*%d_" % step)
    hits = sorted(f for f in os.listdir(rdir)
                  if pat.match(f) and os.path.isfile(os.path.join(rdir, f)))
    if not hits:
        sys.exit("错误: run_files 里找不到 run_%02d_* 脚本" % step)
    if len(hits) > 1:
        sys.exit("错误: 步骤 %d 有多个候选脚本，请先清理: %s" % (step, hits))
    return os.path.join(rdir, hits[0])


def pair_by_date(gens, merges):
    mkeys = {}
    for m in merges:
        hit = DATE_KEY.search(os.path.basename(m))
        if hit:
            mkeys.setdefault(hit.group(1), []).append(m)
    pairs = []
    for g in gens:
        hit = DATE_KEY.search(os.path.basename(g))
        key = hit.group(1) if hit else None
        cand = mkeys.get(key, []) if key else []
        if len(cand) != 1:
            sys.exit("错误: 无法唯一配对 %s（候选 %s）" % (os.path.basename(g), cand))
        pairs.append((g, cand.pop()))
    if len(pairs) != len(merges):
        sys.exit("错误: 生成 %d 个 / 合并 %d 个，数量不一致" % (len(pairs), len(merges)))
    return pairs


def expected_igrams(gcfg):
    """返回 (干涉图目录, 前缀, 期望的 burst 干涉图个数)"""
    cfg = read_config(gcfg)
    ref = cfg.get("reference")
    sec = cfg.get("secondary")
    outdir = cfg.get("interferogram", "")
    prefix = cfg.get("interferogram_prefix") or "fine"
    total = 0
    if ref and sec and os.path.isdir(ref) and os.path.isdir(sec):
        for swath in sorted(os.listdir(ref)):
            pr = os.path.join(ref, swath)
            ps = os.path.join(sec, swath)
            if not (os.path.isdir(pr) and os.path.isdir(ps)):
                continue
            a = set(f for f in os.listdir(pr) if BURST_VRT.match(f))
            b = set(f for f in os.listdir(ps) if BURST_VRT.match(f))
            total += len(a & b)
    return outdir, prefix, total


def have_igrams(outdir, prefix):
    """返回 (非空 burst 干涉图个数, 0 字节个数)"""
    good = 0
    empty = 0
    if not os.path.isdir(outdir):
        return 0, 0
    for swath in os.listdir(outdir):
        d = os.path.join(outdir, swath)
        if not os.path.isdir(d):
            continue
        for f in os.listdir(d):
            if f.startswith(prefix) and f.endswith(".int"):
                p = os.path.join(d, f)
                try:
                    if os.path.getsize(p) > 0:
                        good += 1
                    else:
                        empty += 1
                except OSError:
                    pass
    return good, empty


def delete_inputs(mcfg, outfile, min_bytes, dry):
    """删除合并输入（大文件）。只在 dirname 下、只删匹配 name_pattern 前缀的文件。"""
    cfg = read_config(mcfg)
    dirname = cfg.get("dirname")
    pattern = cfg.get("name_pattern") or ""
    prefix = pattern.split("*")[0]
    if not dirname or not prefix:
        return 0, 0, "配置缺少 dirname/name_pattern"
    dirname = os.path.abspath(dirname)
    outfile = os.path.abspath(outfile) if outfile else ""
    targets = []
    if os.path.isdir(dirname):
        for swath in sorted(os.listdir(dirname)):
            d = os.path.join(dirname, swath)
            if not os.path.isdir(d):
                continue
            for f in sorted(os.listdir(d)):
                if not (fnmatch.fnmatch(f, prefix + "*.int") or
                        fnmatch.fnmatch(f, prefix + "*.int.vrt")):
                    continue
                p = os.path.join(d, f)
                if p == outfile:
                    continue
                try:
                    if os.path.getsize(p) >= min_bytes:
                        targets.append(p)
                except OSError:
                    pass
    freed = 0
    for p in targets:
        try:
            freed += os.path.getsize(p)
        except OSError:
            pass
    if dry:
        return len(targets), freed, None
    for p in targets:
        try:
            os.remove(p)
        except OSError as exc:
            return len(targets), freed, str(exc)
    return len(targets), freed, None


def run_cfg(cfg, work, logpath, dry):
    cmd = ["SentinelWrapper.py", "-c", cfg]
    if dry:
        log("    dry-run: (cd %s && %s)" % (work, " ".join(cmd)))
        return 0
    env = dict(os.environ)
    env.setdefault("OMP_NUM_THREADS", "1")
    env.setdefault("MKL_NUM_THREADS", "1")
    with open(logpath, "a") as fh:
        fh.write("\n=== %s  %s\n" % (datetime.now().strftime("%F %T"), " ".join(cmd)))
        fh.flush()
        proc = subprocess.Popen(cmd, cwd=work, stdout=fh, stderr=subprocess.STDOUT, env=env)
        return proc.wait()


def process_pair(job):
    idx, total, gcfg, mcfg, args = job
    tag = os.path.basename(mcfg)
    logpath = os.path.join(args.logdir, tag + ".log")
    rec = {"pair": tag, "start": datetime.now().isoformat(timespec="seconds")}
    mcfg_cfg = read_config(mcfg)
    outfile = mcfg_cfg.get("outfile") or ""
    min_out = args.min_out_mb * 1e6
    ok = True
    why = ""

    merged = bool(outfile) and os.path.isfile(outfile) and os.path.getsize(outfile) >= min_out
    if merged and not args.force:
        log("[%d/%d] %s 已合并过，跳过生成与合并" % (idx, total, tag))
        if args.keep_burst:
            rec["stage"] = "skip-merged"
        elif args.dry_run:
            n, freed, _ = delete_inputs(mcfg, outfile, args.min_del_mb * 1e6, True)
            rec["stage"] = "dry-run"
            log("[%d/%d] %s dry-run：将删除 %d 个中间文件，共 %s" % (idx, total, tag, n, human(freed)))
        else:
            n, freed, err = delete_inputs(mcfg, outfile, args.min_del_mb * 1e6, False)
            rec["stage"] = "skip-merged-deleted"
            rec["deleted_files"] = n
            rec["freed_bytes"] = freed
            log("[%d/%d] %s 清理中间图 %d 个 %s" % (idx, total, tag, n, human(freed)))
            if err:
                ok = False
                why = "删除失败: %s" % err
    else:
        outdir, prefix, exp = expected_igrams(gcfg)
        have, empty = have_igrams(outdir, prefix)
        if args.complete_only and (have < exp or empty):
            rec["stage"] = "deferred"
            rec["ok"] = True
            rec["end"] = datetime.now().isoformat(timespec="seconds")
            log("[%d/%d] %s 中间图不齐（%d/%d），deferred 跳过" % (idx, total, tag, have, exp))
            with STATE_LOCK:
                with open(args.state, "a") as fh:
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            return rec
        if args.force or have < exp or empty:
            log("[%d/%d] %s 生成（现有 %d/%d，0 字节 %d）" % (idx, total, tag, have, exp, empty))
            rc = run_cfg(gcfg, args.work, logpath, args.dry_run)
            if rc != 0:
                ok = False
                why = "generate 返回 %d" % rc
        if ok:
            log("[%d/%d] %s 合并" % (idx, total, tag))
            rc = run_cfg(mcfg, args.work, logpath, args.dry_run)
            if rc != 0:
                ok = False
                why = "merge 返回 %d" % rc
            elif not args.dry_run and not (outfile and os.path.isfile(outfile)
                                       and os.path.getsize(outfile) >= min_out):
                ok = False
                why = "合并后没有产物 %s" % outfile
        if ok and args.dry_run:
            n, freed, _ = delete_inputs(mcfg, outfile, args.min_del_mb * 1e6, True)
            log("[%d/%d] %s dry-run：合并后将删除 %d 个文件，共 %s" % (idx, total, tag, n, human(freed)))
            rec["stage"] = "dry-run"
        elif ok:
            if args.keep_burst:
                rec["stage"] = "merged-keep"
                log("[%d/%d] %s 合并完成（保留中间图）" % (idx, total, tag))
            else:
                n, freed, err = delete_inputs(mcfg, outfile, args.min_del_mb * 1e6, False)
                rec["stage"] = "merged-deleted"
                rec["deleted_files"] = n
                rec["freed_bytes"] = freed
                if err:
                    ok = False
                    why = "删除失败: %s" % err
                log("[%d/%d] %s 合并完成，清理 %d 个文件 %s" % (idx, total, tag, n, human(freed)))

    rec["ok"] = ok
    if not ok:
        rec["error"] = why
        log("[%d/%d] %s 失败: %s" % (idx, total, tag, why))
    rec["end"] = datetime.now().isoformat(timespec="seconds")
    with STATE_LOCK:
        with open(args.state, "a") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec


def main():
    ap = argparse.ArgumentParser(
        description="逐对「生成 -> 合并 -> 删中间图」流水线（topsStack 通用）",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-w", "--work", default=".", help="工作目录（含 configs/ 与 run_files/），默认当前目录")
    ap.add_argument("-g", "--generate-step", type=int, required=True, help="生成步骤号，如 13")
    ap.add_argument("-m", "--merge-step", type=int, required=True, help="合并步骤号，如 14")
    ap.add_argument("-n", "--concurrency", type=int, default=4, help="并发对数，默认 4")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 对（试验用）")
    ap.add_argument("--start", type=int, default=1, help="从第 N 对开始（1 起）")
    ap.add_argument("--only", default="", help="只处理 config 名含该子串的对")
    ap.add_argument("--keep-burst", action="store_true", help="只生成+合并，不删除任何中间文件")
    ap.add_argument("--complete-only", action="store_true",
                    help="只处理中间图已齐的对（快速合并已生成的部分），不齐的标记 deferred 跳过")
    ap.add_argument("--dry-run", action="store_true", help="只打印命令与将删除的文件")
    ap.add_argument("--force", action="store_true", help="忽略「已合并」跳过")
    ap.add_argument("--min-out-mb", type=float, default=1.0, help="合并产物最小 MB 视为成功，默认 1")
    ap.add_argument("--min-del-mb", type=float, default=1.0, help="只删除大于该 MB 的中间文件，默认 1")
    ap.add_argument("--state", default="", help="状态文件，默认 <work>/pairmerge_state.jsonl")
    ap.add_argument("--logdir", default="", help="日志目录，默认 <work>/logs_pairmerge")
    args = ap.parse_args()

    args.work = os.path.abspath(args.work)
    # 容错：在 run_files 目录里运行时（-w 默认 .）自动退到上一级工作目录
    if os.path.basename(args.work) == "run_files" and os.path.isdir(
            os.path.join(os.path.dirname(args.work), "configs")):
        log("提示: 当前在 run_files 里，工作目录自动改为 %s" % os.path.dirname(args.work))
        args.work = os.path.dirname(args.work)
    if not args.state:
        args.state = os.path.join(args.work, "pairmerge_state.jsonl")
    if not args.logdir:
        args.logdir = os.path.join(args.work, "logs_pairmerge")
    os.makedirs(args.logdir, exist_ok=True)

    gscript = find_step_script(args.work, args.generate_step)
    mscript = find_step_script(args.work, args.merge_step)
    gens = parse_step_script(gscript)
    merges = parse_step_script(mscript)
    log("生成步骤 %s -> %d 个作业" % (os.path.basename(gscript), len(gens)))
    log("合并步骤 %s -> %d 个作业" % (os.path.basename(mscript), len(merges)))

    pairs = pair_by_date(gens, merges)
    if args.only:
        pairs = [p for p in pairs if args.only in os.path.basename(p[1])]
    if args.start > 1:
        pairs = pairs[args.start - 1:]
    if args.limit:
        pairs = pairs[:args.limit]
    if not pairs:
        sys.exit("错误: 筛选后没有作业")
    if not args.dry_run and shutil.which("SentinelWrapper.py") is None:
        sys.exit("错误: PATH 里没有 SentinelWrapper.py，请先 source 你的 isce 环境脚本")

    # 预筛分母：区分「需生成+合并」与「已合并、只需清理中间图」，避免把 924 当成实工作量
    if args.force:
        n_todo = len(pairs)
    else:
        min_out = args.min_out_mb * 1e6
        n_todo = 0
        for _g, _m in pairs:
            _out = read_config(_m).get("outfile") or ""
            if _out and os.path.isfile(_out) and os.path.getsize(_out) >= min_out:
                continue
            n_todo += 1
    log("待处理 %d 对：需生成+合并 %d 对，已合并仅清理 %d 对；并发 %d，中间图%s"
        % (len(pairs), n_todo, len(pairs) - n_todo, args.concurrency,
           "保留" if args.keep_burst else "合并后删除"))
    log("状态文件: %s" % args.state)
    log("日志目录: %s" % args.logdir)

    t0 = time.time()
    jobs = [(i + 1, len(pairs), g, m, args) for i, (g, m) in enumerate(pairs)]
    results = []
    with ThreadPoolExecutor(max_workers=args.concurrency) as ex:
        for rec in ex.map(process_pair, jobs):
            results.append(rec)

    failed = [r for r in results if not r.get("ok")]
    skipped = [r for r in results if str(r.get("stage", "")).startswith("skip-merged")]
    freed = sum(r.get("freed_bytes", 0) for r in results)
    log("总计处理 %d 对：实际合并 %d 对，仅清理已合并 %d 对，失败 %d 对；耗时 %.1f 分钟，清理 %s"
        % (len(results), len(results) - len(failed) - len(skipped), len(skipped), len(failed),
           (time.time() - t0) / 60.0, human(freed)))
    if failed:
        log("失败清单（详见 %s）:" % args.state)
        for r in failed[:20]:
            log("  %s  %s" % (r["pair"], r.get("error", "")))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
