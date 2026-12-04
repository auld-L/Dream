#!/usr/bin/env python3
"""按顺序运行 run_files 里的 run_* 脚本。

关键点：每一步都等"整个进程组"退出，而不只是 bash 退出。
run_* 脚本里大量 `SentinelWrapper.py ... &` 后台任务，bash 会先返回，
此时后台任务还在读 SLC、写盘；直接跑下一步会读到半成品。
"""
import argparse
import os
import re
import shlex
import subprocess
import sys
import time
from datetime import datetime


def step_no(name):
    m = re.search(r"run_(\d+)", name)
    return int(m.group(1)) if m else None


def pick_scripts(run_dir, steps):
    """把 '13-16' / '13,14' 解析成按步骤排序的脚本名列表。"""
    wanted = set()
    for part in steps.split(","):
        lo, sep, hi = part.partition("-")
        wanted.update(range(int(lo), int(hi) + 1 if sep else int(lo) + 1))

    found = {}
    for name in os.listdir(run_dir):
        n = step_no(name)
        if n in wanted and not name.endswith(".log") and os.path.isfile(os.path.join(run_dir, name)):
            found.setdefault(n, []).append(name)

    dup = {n: v for n, v in found.items() if len(v) > 1}
    if dup:
        sys.exit(f"❌ 同一步有多个脚本，请手动确认: {dup}")
    missing = sorted(wanted - found.keys())
    if missing:
        sys.exit(f"❌ 缺步骤脚本: {missing}")
    return [v[0] for _, v in sorted(found.items())]


def group_alive(pgid):
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    return True


def run_step(script, run_dir, log_path):
    """跑一个脚本，返回 (bash 退出码, bash 退出后额外等后台任务的秒数)。"""
    with open(log_path, "w") as log:
        proc = subprocess.Popen(
            ["bash", script],
            cwd=run_dir,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,      # bash 成为进程组组长，pgid == proc.pid
        )
        rc = proc.wait()

        waited = 0
        while group_alive(proc.pid):     # bash 退出了，后台任务还在
            time.sleep(2)
            waited += 2
            if waited % 60 == 0:
                print(f"   ⏳ 后台任务仍在跑，已等 {waited}s", flush=True)
    return rc, waited


def main():
    p = argparse.ArgumentParser(description="顺序运行 run_* 脚本，等前一步彻底结束再跑下一步")
    p.add_argument("-s", "--steps", required=True, help="步骤，如 13-16 或 13,14")
    p.add_argument("--run-dir", default=".", help="run_files 目录，默认当前目录")
    p.add_argument("--log-dir", default=None, help="日志目录，默认 <run-dir>/isce_logs/session_<时间>")
    p.add_argument("--tmux", metavar="NAME", default="", help="不在 tmux 中时自动放进指定会话跑")
    p.add_argument("--dry-run", action="store_true", help="只打印将要运行的脚本")
    a = p.parse_args()

    if a.tmux and not os.environ.get("TMUX"):
        if subprocess.run(["tmux", "has-session", "-t", a.tmux],
                          stderr=subprocess.DEVNULL).returncode == 0:
            sys.exit(f"❌ tmux 会话 {a.tmux} 已存在，先 tmux kill-session -t {a.tmux} 或换个名字")
        cmd = shlex.join([sys.executable, os.path.abspath(__file__), *sys.argv[1:]])
        os.execvp("tmux", ["tmux", "new-session", "-s", a.tmux, cmd])

    run_dir = os.path.abspath(a.run_dir)
    scripts = pick_scripts(run_dir, a.steps)

    if a.dry_run:
        print("\n".join(scripts))
        return 0

    log_dir = a.log_dir or os.path.join(
        run_dir, "isce_logs", datetime.now().strftime("session_%Y%m%d_%H%M%S"))
    os.makedirs(log_dir, exist_ok=True)
    print(f"📊 依次运行 {len(scripts)} 步: {', '.join(scripts)}")
    print(f"📝 日志: {log_dir}\n", flush=True)

    for script in scripts:
        t0 = datetime.now()
        print(f"🚀 {script}  {t0:%H:%M:%S}", flush=True)
        rc, waited = run_step(script, run_dir, os.path.join(log_dir, script + ".log"))
        if rc != 0:
            print(f"❌ {script} 返回码 {rc}，停止。日志: {log_dir}/{script}.log")
            return rc
        note = f"，额外等了后台任务 {waited}s" if waited else ""
        print(f"✅ {script} 完成，耗时 {str(datetime.now() - t0).split('.')[0]}{note}\n", flush=True)

    print("🎉 全部完成")
    return 0


if __name__ == "__main__":
    sys.exit(main())
