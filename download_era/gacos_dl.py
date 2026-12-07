#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""gacos_dl.py —— 给 Sentinel-1 影像名，自动申请并下载 GACOS 对流层延迟产品。

GACOS 没有 API，只有网页表单 + 邮件发结果。本脚本把这条链全自动化：

    影像名 ──► 日期 / UTC 时刻
       └────► ASF 查询足迹 ──┐
                             ├──► POST gacos.net ──► 等邮件 ──► 下载 tar.gz ──► 解压 *.ztd
    邮箱(IMAP) ──────────────┘

与 jinhucoco/insar-genie 的 gacos_download.py 的区别：那边用 Playwright 开无头浏览器填表，
这里直接 POST 表单（字段已核对 www.gacos.net 的真实 HTML），不需要 chromium，也不需要 playwright。

依赖：requests（仅此一个）。

-------------------------------------------------------------------------------
最省事的用法（bbox 自动从 ASF 查，邮箱写在配置文件里）：

    python gacos_dl.py S1A_IW_SLC__1SDV_20200104T231104_20200104T231131_030657_038379_E8DE

一次给一整条轨道（把影像名逐行写进 scenes.txt）：

    python gacos_dl.py --list scenes.txt --email you@163.com --bbox 101.4 36.2 104.6 38.2

只提交、稍后再收（GACOS 常常要等几十分钟到几小时）：

    python gacos_dl.py --list scenes.txt --submit-only
    python gacos_dl.py --fetch-only --out ./gacos

完全离线自检（打印要提交的表单内容，不联网提交）：

    python gacos_dl.py --list scenes.txt --bbox 101 36 105 39 --dry-run

配置文件（可选）gacos_dl.json，放在当前目录或 ~/.gacos_dl.json：

    {
      "email": "you@163.com",
      "authcode": "IMAP授权码",
      "imap_host": "imap.163.com",
      "imap_port": 993,
      "bbox": [101.4, 36.2, 104.6, 38.2],
      "out": "./gacos",
      "pad": 0.05
    }

注意：GACOS 单次提交限制「≤20 个日期」且「区域 ≤10°×10°」，本脚本会自动按 20 日期分批，
超过 10° 会直接报错让你缩小范围（不自动切块，避免同名 ztd 互相覆盖）。
"""

from __future__ import annotations

import argparse
import hashlib
import imaplib
import json
import os
import re
import sys
import tarfile
import time
import zipfile
from datetime import datetime
from email.header import decode_header
from pathlib import Path

GACOS_HOME = "http://www.gacos.net/"
GACOS_SUBMIT = "http://www.gacos.net/M/action_page.php"
ASF_API = "https://api.daac.asf.alaska.edu/services/search/param"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 gacos_dl/1.0"

# GACOS 邮件里的结果链接形如 https://www.gacos.net/pub/gacosresult/xxxx.tar.gz
LINK_RE = re.compile(
    r"https?://(?:www\.)?gacos\.net/pub/gacosresult/[\w\-.]+\.(?:tar\.gz|tgz|zip)", re.I
)
# 手动贴链接时放宽：任意主机，只要是压缩包
ANY_LINK_RE = re.compile(r"https?://[^\s\"'<>]+\.(?:tar\.gz|tgz|zip)", re.I)
S1_DT = re.compile(r"(20\d{2})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})")
ANY_DT = re.compile(
    r"(?<!\d)(20\d{2})(\d{2})(\d{2})(?:[T_]?(\d{2})(\d{2})(\d{2}))?(?!\d)"
)
DATE_FILE_RE = re.compile(r"(20\d{2})(\d{2})(\d{2})")

MAX_DATES = 20
MAX_SPAN = 10.0  # GACOS 单次区域上限（度）


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def die(msg: str, code: int = 2) -> None:
    print(f"\n[错误] {msg}\n", file=sys.stderr)
    raise SystemExit(code)


def round_time(t: str, step: int) -> str:
    """把 HH:MM 按 step 分钟取整，用来合并同轨道逐年秒级漂移。"""
    if not step:
        return t
    try:
        hh, mm = (int(x) for x in t.split(":"))
    except ValueError:
        return t
    total = int(round((hh * 60 + mm) / step)) * step % (24 * 60)
    return f"{total // 60:02d}:{total % 60:02d}"


def valid_date(y: str, m: str, d: str) -> bool:
    try:
        datetime(int(y), int(m), int(d))
        return True
    except ValueError:
        return False


# --------------------------------------------------------------------------- #
# 1. 影像名 -> (日期, UTC 时刻)
# --------------------------------------------------------------------------- #
def parse_scene(name: str) -> tuple[str, str] | tuple[None, None]:
    """从影像名/路径里提取 (YYYYMMDD, 'HH:MM')。提取不到返回 (None, None)。

    支持：
      S1A_IW_SLC__1SDV_20200104T231104_..._E8DE.SAFE / .zip
      S1A_IW_SLC__1SDV_20200104T231104_..._E8DE
      .../20200104/...            任意含 8 位日期（+可选 6 位时刻）的名字
      ALOS-2 风格 20200104_HHMMSS
    """
    stem = os.path.basename(str(name).strip())
    stem = re.sub(r"\.(SAFE|zip|tar\.gz|tgz|tiff?|h5|hdf5|nc)$", "", stem, flags=re.I)

    m = S1_DT.search(stem)  # S1 名字里有 start/stop 两个时间，取第一个
    if m:
        y, mo, d, hh, mm, _ss = m.groups()
        if valid_date(y, mo, d):
            return f"{y}{mo}{d}", f"{hh}:{mm}"

    m = ANY_DT.search(stem)
    if m:
        y, mo, d, hh, mm, _ss = m.groups()
        if valid_date(y, mo, d):
            return f"{y}{mo}{d}", (f"{hh}:{mm}" if hh else None)  # type: ignore[return-value]

    return None, None


def collect_dates(scenes: list[str], dates_opt: str | None, time_opt: str | None,
                  verbose: bool = False, round_min: int = 10) -> dict[str, str]:
    """返回 {YYYYMMDD: 'HH:MM'}。"""
    out: dict[str, str] = {}
    bad: list[str] = []

    for s in scenes:
        d, t = parse_scene(s)
        if d is None:
            bad.append(s)
            continue
        t = round_time(time_opt or t or "23:00", 0 if time_opt else round_min)
        if d in out and out[d] != t and verbose:
            log(f"  ! {d} 出现两个时刻 {out[d]} / {t}，保留 {out[d]}")
        out.setdefault(d, t)

    if dates_opt:
        for d in re.split(r"[,\s]+", dates_opt.strip()):
            if not d:
                continue
            if not re.fullmatch(r"\d{8}", d) or not valid_date(d[:4], d[4:6], d[6:]):
                die(f"--dates 里有非法日期：{d!r}（需 YYYYMMDD）")
            out.setdefault(d, time_opt or "23:00")

    if bad:
        die("这些名字里找不到 YYYYMMDD 日期，请用 --dates 手工给日期：\n  " + "\n  ".join(bad[:10]))
    if not out:
        die("没有拿到任何日期。请给影像名（--list 文件或位置参数）或 --dates 20200104,20200209")
    return out


# --------------------------------------------------------------------------- #
# 2. 区域 bbox：ASF 足迹 / 本地 SAFE manifest / 手工
# --------------------------------------------------------------------------- #
def parse_wkt_polygon(wkt: str) -> list[tuple[float, float]]:
    m = re.search(r"\(\s*\((.*?)\)\s*\)", wkt or "", re.S)
    if not m:
        return []
    pairs = re.findall(r"(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)", m.group(1))
    pts = [(float(a), float(b)) for a, b in pairs]
    return [p for p in pts if -180 <= p[0] <= 180 and -90 <= p[1] <= 90]


def bbox_of(points: list[tuple[float, float]]) -> tuple[float, float, float, float]:
    lons = [p[0] for p in points]
    lats = [p[1] for p in points]
    return min(lons), min(lats), max(lons), max(lats)


def asf_footprint(granule: str, cache_dir: Path, timeout: int = 60
                  ) -> tuple[float, float, float, float] | None:
    """用 ASF 公开检索接口（无需账号）按 granule 名取足迹。"""
    import requests

    key = re.sub(r"[^A-Za-z0-9_.-]", "_", granule)[:120]
    cp = cache_dir / f"asf_{key}.json"
    if cp.exists():
        try:
            return tuple(json.loads(cp.read_text())["bbox"])  # type: ignore[return-value]
        except Exception:
            pass

    try:
        r = requests.get(
            ASF_API,
            params={"granule_list": granule, "output": "json"},
            timeout=timeout,
            headers={"User-Agent": UA},
        )
        r.raise_for_status()
        payload = r.json()
    except Exception as exc:
        log(f"  ASF 查询失败（{type(exc).__name__}: {str(exc)[:60]}）")
        return None

    recs = payload[0] if isinstance(payload, list) and payload and isinstance(payload[0], list) else []
    for rec in recs:
        pts = parse_wkt_polygon(rec.get("stringFootprint", ""))
        if pts:
            bb = bbox_of(pts)
            cache_dir.mkdir(parents=True, exist_ok=True)
            cp.write_text(json.dumps({"granule": granule, "bbox": bb}, indent=1))
            return bb
    return None


def bbox_from_safe(path: Path) -> tuple[float, float, float, float] | None:
    """从本地 .SAFE 目录 / .zip 的 manifest.safe（或 annotation）里读足迹。"""
    text = None
    try:
        if path.is_dir():
            man = next(iter(path.glob("manifest.safe")), None) or next(
                iter(path.glob("*/manifest.safe")), None)
            if man:
                text = man.read_text(errors="replace")
        elif path.suffix.lower() == ".zip" and path.exists():
            with zipfile.ZipFile(path) as z:
                name = next((n for n in z.namelist() if n.endswith("manifest.safe")), None)
                if name:
                    text = z.read(name).decode("utf-8", "replace")
    except Exception:
        return None
    if not text:
        return None

    # S1 manifest 里是十进制度：<coordinates>104.2,36.6 104.6,37.8 ...</coordinates>
    pts: list[tuple[float, float]] = []
    for block in re.findall(r"<(?:gml:)?coordinates[^>]*>(.*?)</(?:gml:)?coordinates>", text, re.S):
        nums: list[float] = []
        for tok in re.split(r"[,\s]+", block.strip()):
            try:
                nums.append(float(tok))
            except ValueError:
                pass
        for i in range(0, len(nums) - 1, 2):
            lon, lat = nums[i], nums[i + 1]
            if -180 <= lon <= 180 and -90 <= lat <= 90:
                pts.append((lon, lat))

    if not pts:  # 退一步：annotation 里的 geolocationGridPoint
        lats = [float(x) for x in re.findall(r"<latitude>(-?\d+\.?\d*)</latitude>", text)]
        lons = [float(x) for x in re.findall(r"<longitude>(-?\d+\.?\d*)</longitude>", text)]
        pts = list(zip(lons, lats))
    return bbox_of(pts) if pts else None


def resolve_bbox(scenes: list[str], args, cfg: dict, cache_dir: Path
                 ) -> tuple[float, float, float, float]:
    if args.bbox:
        bb = [float(x) for x in args.bbox]
    elif args.point:
        lon, lat = float(args.point[0]), float(args.point[1])
        pad = args.pad if args.pad is not None else 0.5
        bb = [lon - pad, lat - pad, lon + pad, lat + pad]
    elif cfg.get("bbox"):
        bb = [float(x) for x in cfg["bbox"]]
        log(f"区域取自配置文件：{bb}")
    else:
        bb = None
        for name in scenes:
            p = Path(str(name))
            local = bbox_from_safe(p) if p.exists() else None
            src = "本地 SAFE"
            if local is None:
                granule = re.sub(r"\.(SAFE|zip)$", "", p.name, flags=re.I)
                local = asf_footprint(granule, cache_dir)
                src = "ASF"
            if local:
                log(f"区域来自{src}：{p.name} -> {[round(v, 4) for v in local]}")
                bb = list(local)
                break
        if bb is None:
            die(
                "无法自动确定研究区。名字里没有地理范围，ASF 也查不到。\n"
                "  请加 --bbox 最小经度 最小纬度 最大经度 最大纬度\n"
                "  例：--bbox 101.4 36.2 104.6 38.2"
            )

    w, s, e, n = bb[0], bb[1], bb[2], bb[3]
    if w > e:
        w, e = e, w
    if s > n:
        s, n = n, s
    pad = args.pad if args.pad is not None else float(cfg.get("pad", 0.0) or 0.0)
    w, s, e, n = w - pad, s - pad, e + pad, n + pad
    if not (-180 <= w < e <= 180 and -90 <= s < n <= 90):
        die(f"区域不合法：{w}, {s}, {e}, {n}")
    if (e - w) > MAX_SPAN + 1e-9 or (n - s) > MAX_SPAN + 1e-9:
        die(
            f"区域 {e - w:.2f}° × {n - s:.2f}° 超过 GACOS 单次上限 {MAX_SPAN:.0f}°×{MAX_SPAN:.0f}°。\n"
            "  请缩小 --bbox，或分块单独提交（脚本不自动切块，因为不同块的 ztd 同名会互相覆盖）。"
        )
    return w, s, e, n


# --------------------------------------------------------------------------- #
# 3. 提交
# --------------------------------------------------------------------------- #
def plan_jobs(date_times: dict[str, str], force_time: str | None) -> list[dict]:
    """GACOS 一次提交只能有一个 UTC 时刻，所以按时刻分组，再按 20 日期切批。"""
    groups: dict[str, list[str]] = {}
    for d, t in date_times.items():
        groups.setdefault(force_time or t, []).append(d)
    jobs = []
    for t in sorted(groups):
        dates = sorted(set(groups[t]))
        for i in range(0, len(dates), MAX_DATES):
            jobs.append({"time": t, "dates": dates[i:i + MAX_DATES]})
    return jobs


def job_signature(job: dict, bbox, email: str, fmt: str) -> str:
    raw = json.dumps([list(bbox), job["time"], job["dates"], email, fmt], sort_keys=True)
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


def visible_text(html: str) -> str:
    """把 HTML 压成一行纯文本，用来读 GACOS 的报错/成功提示。"""
    html = re.sub(r"<script.*?</script>", " ", html, flags=re.S | re.I)
    html = re.sub(r"<style.*?</style>", " ", html, flags=re.S | re.I)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)).strip()


# 成功页面的特征（GACOS 回执："Thanks for using GACOS! We have received your request…"）
SUCCESS_WORDS = ("received your request", "received your submission", "thanks for using gacos",
                 "will be sent to", "will send you", "been received")
# 站点去重：同一 bbox+时刻+日期 重复提交会提示 "Please do not submit the same task."
DUP_WORDS = ("do not submit the same task", "already submitted", "duplicate")
FAIL_WORDS = ("wrong", "invalid", "error", "fail", "exceed", "maximum", "not exist", "cannot")


def submit_job(session, job: dict, bbox, email: str, fmt: str, dry: bool = False):
    w, s, e, n = bbox
    hh, mm = job["time"].split(":")
    data = {
        "N": f"{n:.4f}",
        "W": f"{w:.4f}",
        "E": f"{e:.4f}",
        "S": f"{s:.4f}",
        "H": str(int(hh)),
        "M": str(int(mm)),
        "date": "\n".join(job["dates"]),
        "email": email,
        "type": "1" if fmt == "ztd" else "2",   # 1=Binary grid(ztd)  2=Geotiff
        "seq": "OSM Map",
    }
    if dry:
        return data, ""

    r = session.post(GACOS_SUBMIT, data=data, timeout=180,
                     headers={"User-Agent": UA, "Referer": GACOS_HOME})
    text = visible_text(r.text or "")
    low = text.lower()

    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}：{text[:160]}")
    if low.strip() == "error":
        raise RuntimeError("服务器返回 error（通常是邮箱或区域字段被拒）")
    if any(w in low for w in SUCCESS_WORDS):
        return data, text[:400]
    if any(w in low for w in DUP_WORDS):
        return data, "任务此前已提交（站点去重：" + text[:200] + "）"
    if any(w in low for w in FAIL_WORDS):
        raise RuntimeError(text[:400] or "未知错误")
    return data, text[:400]


# --------------------------------------------------------------------------- #
# 4. 收邮件
# --------------------------------------------------------------------------- #
def imap_config(args, cfg: dict) -> dict:
    mail = {
        "address": args.email or cfg.get("email"),
        "authcode": args.authcode or cfg.get("authcode") or os.environ.get("GACOS_MAIL_AUTHCODE"),
        "imap_host": cfg.get("imap_host"),
        "imap_port": int(cfg.get("imap_port", 993)),
    }
    if not mail["address"] or not mail["authcode"]:
        die(
            "收邮件需要邮箱和 IMAP 授权码（不是登录密码）。三种给法任选：\n"
            "  1) 配置文件 gacos_dl.json: {\"email\": \"you@163.com\", \"authcode\": \"...\", \"imap_host\": \"imap.163.com\"}\n"
            "  2) 命令行 --email you@163.com --authcode xxxx --imap-host imap.163.com\n"
            "  3) 环境变量 GACOS_MAIL_AUTHCODE\n"
            "  或者用 --links 手动贴链接、用 --submit-only 只提交。"
        )
    if not mail["imap_host"]:
        dom = str(mail["address"]).split("@")[-1].lower()
        mail["imap_host"] = {
            "163.com": "imap.163.com", "126.com": "imap.126.com",
            "qq.com": "imap.qq.com", "foxmail.com": "imap.qq.com",
            "gmail.com": "imap.gmail.com", "outlook.com": "outlook.office365.com",
            "hotmail.com": "outlook.office365.com", "sina.com": "imap.sina.com",
        }.get(dom, f"imap.{dom}")
    return mail


def scan_mailbox(mail: dict, limit: int = 80) -> list[tuple[str, str]]:
    """返回最近的 (主题, 正文) 列表，正文取 text/plain + text/html。"""
    imaplib.Commands["ID"] = ("AUTH", "NONAUTH", "SELECTED")
    M = imaplib.IMAP4_SSL(mail["imap_host"], mail["imap_port"], timeout=45)
    try:
        M.login(mail["address"], mail["authcode"])
        try:  # 163/126 必须先发 ID
            M._simple_command("ID", '("name" "gacos_dl" "version" "1.0" "vendor" "local")')
        except Exception:
            pass
        M.select("INBOX")
        _, data = M.search(None, "ALL")
        ids = data[0].split()[-limit:]
        out = []
        for num in ids:
            _, md = M.fetch(num, "(RFC822)")
            if not md or not isinstance(md[0], tuple):
                continue
            import email as email_mod
            msg = email_mod.message_from_bytes(md[0][1])
            subj = "".join(
                b.decode(p or "utf-8", "replace") if isinstance(b, bytes) else b
                for b, p in decode_header(msg.get("Subject", ""))
            )
            chunks = []
            if msg.is_multipart():
                for part in msg.walk():
                    if part.get_content_type() in ("text/plain", "text/html"):
                        payload = part.get_payload(decode=True)
                        if payload:
                            chunks.append(payload.decode("utf-8", "replace"))
            else:
                payload = msg.get_payload(decode=True)
                if payload:
                    chunks.append(payload.decode("utf-8", "replace"))
            out.append((subj, "\n".join(chunks)))
        return out
    finally:
        try:
            M.logout()
        except Exception:
            pass


def download_and_extract(url: str, out: Path) -> list[str]:
    import requests

    name = url.split("/")[-1]
    dest = out / name
    if not (dest.exists() and dest.stat().st_size > 1000):
        with requests.get(url, stream=True, timeout=600, headers={"User-Agent": UA}) as r:
            r.raise_for_status()
            total = int(r.headers.get("Content-Length") or 0)
            done = 0
            with open(dest, "wb") as f:
                for chunk in r.iter_content(1 << 20):
                    f.write(chunk)
                    done += len(chunk)
                    if total:
                        print(f"\r    {name} {done * 100 // total}%", end="", flush=True)
            print()

    return extract_archive(dest, out)


def extract_archive(dest: Path, out: Path) -> list[str]:
    """安全解压（防路径穿越），并把产品文件摊平到 out 根目录。"""
    name = dest.name
    added = []
    if dest.suffix == ".zip" or name.endswith(".zip"):
        with zipfile.ZipFile(dest) as z:
            for m in z.namelist():
                if m.startswith("/") or ".." in m.split("/"):
                    raise ValueError(f"不安全的压缩包成员：{m}")
            z.extractall(out)
            added = [m for m in z.namelist() if m.lower().endswith((".ztd", ".rsc", ".tif", ".tiff"))]
    else:
        with tarfile.open(dest, "r:gz") as t:
            members = t.getmembers()
            for m in members:
                if m.name.startswith("/") or ".." in m.name.split("/") or (":" in m.name.split("/")[0]):
                    raise ValueError(f"不安全的压缩包成员：{m.name}")
            t.extractall(out)
            added = [m.name for m in members if m.name.lower().endswith((".ztd", ".rsc", ".tif", ".tiff"))]

    # 把嵌套目录里的产品文件摊平到 out 根目录，方便 gacos.py 的 glob('*.ztd')
    for rel in added:
        src = out / rel
        if src.exists() and src.parent != out:
            target = out / src.name
            if not target.exists():
                src.replace(target)
    for d in sorted((p for p in out.rglob("*") if p.is_dir()), key=lambda p: -len(p.parts)):
        try:
            d.rmdir()
        except OSError:
            pass
    return [Path(r).name for r in added]


# --------------------------------------------------------------------------- #
# 5. 主流程
# --------------------------------------------------------------------------- #
def load_config(path: str | None) -> tuple[dict, Path]:
    cands = [Path(path)] if path else [Path("gacos_dl.json"), Path.home() / ".gacos_dl.json"]
    for c in cands:
        if c and c.exists():
            try:
                return json.loads(c.read_text(encoding="utf-8")), c
            except Exception as exc:
                die(f"配置文件 {c} 解析失败：{exc}")
    return {}, Path("gacos_dl.json")


def main() -> None:
    ap = argparse.ArgumentParser(
        description="给 Sentinel-1 影像名，自动提交并下载 GACOS 对流层延迟（.ztd / Geotiff）。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("-------------------------------------------------------------------------------")[-1],
    )
    ap.add_argument("scenes", nargs="*", help="影像名或路径（.SAFE / .zip / 裸 granule 名），可给多个")
    ap.add_argument("--list", help="影像名清单文件（每行一个）")
    ap.add_argument("--dates", help="直接给日期，逗号分隔 YYYYMMDD")
    ap.add_argument("--bbox", nargs=4, type=float, metavar=("W", "S", "E", "N"),
                    help="研究区：最小经度 最小纬度 最大经度 最大纬度（度）")
    ap.add_argument("--point", nargs=2, type=float, metavar=("LON", "LAT"), help="用中心点+--pad 代替 bbox")
    ap.add_argument("--pad", type=float, metavar="DEG",
                    help="区域外扩度数：对最终 bbox 四条边各加减 DEG；给 --point 时是半径（默认 0.5）")
    ap.add_argument("--time", help="强制统一 UTC 时刻 HH:MM（默认从影像名解析，按时刻分组）")
    ap.add_argument("--time-round", type=int, default=10, metavar="MIN",
                    help="把解析出的时刻按 N 分钟取整，合并逐年秒级漂移（默认 10，0=不取整）")
    ap.add_argument("--format", choices=("ztd", "geotiff"), default=None,
                    help="ztd=二进制 4 字节 float（默认，gacos.py 读这个）；geotiff=体积更小")
    ap.add_argument("--out", default=None, help="输出目录（默认 ./gacos）")
    ap.add_argument("--email", help="接收结果的邮箱")
    ap.add_argument("--authcode", help="邮箱 IMAP 授权码")
    ap.add_argument("--imap-host", help="IMAP 服务器（可省略，按邮箱域名猜）")
    ap.add_argument("--mail-config", help="邮箱配置 JSON 文件")
    ap.add_argument("--links", help="跳过 IMAP，从一个装着结果链接的文本文件里读")
    ap.add_argument("--submit-only", action="store_true", help="只提交，立刻退出")
    ap.add_argument("--fetch-only", action="store_true", help="只收邮件/下载，不提交")
    ap.add_argument("--no-wait", action="store_true", help="提交后不等邮件")
    ap.add_argument("--dry-run", action="store_true", help="打印要提交的内容，不联网")
    ap.add_argument("--force", action="store_true", help="忽略已提交记录，强制重提")
    ap.add_argument("--interval", type=int, default=60, help="两次提交之间等待秒数（默认 60）")
    ap.add_argument("--timeout", type=int, default=7200, help="等邮件最长秒数（默认 7200）")
    ap.add_argument("--expect", type=int, help="期望收到的压缩包个数（默认=本次提交的作业数）")
    ap.add_argument("--config", help="配置文件路径")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    cfg, cfg_path = load_config(args.config)
    if args.mail_config:
        try:
            cfg.update(json.loads(Path(args.mail_config).read_text(encoding="utf-8")))
        except Exception as exc:
            die(f"--mail-config 读取失败：{exc}")

    fmt = args.format or cfg.get("format") or "ztd"
    out = Path(args.out or cfg.get("out") or "./gacos")
    out.mkdir(parents=True, exist_ok=True)
    cache_dir = out / ".cache"
    cache_dir.mkdir(exist_ok=True)

    # ---- 影像名 -> 日期 ----
    scenes = list(args.scenes)
    if args.list:
        try:
            with open(args.list, encoding="utf-8") as f:
                scenes += [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]
        except OSError as exc:
            die(f"--list 读取失败：{exc}")

    date_times = (collect_dates(scenes, args.dates, args.time, args.verbose, args.time_round)
                  if (scenes or args.dates) else {})
    if not date_times and not args.fetch_only:
        die("没有日期可提交。给影像名（位置参数/--list）或 --dates。")

    if date_times:
        log(f"共 {len(date_times)} 个日期：{min(date_times)} … {max(date_times)}")

    # ---- 提交 ----
    jobs: list[dict] = []
    if not args.fetch_only:
        bbox = resolve_bbox(scenes, args, cfg, cache_dir)
        log(f"区域 bbox (W,S,E,N) = [{bbox[0]:.4f}, {bbox[1]:.4f}, {bbox[2]:.4f}, {bbox[3]:.4f}]"
            f"  跨度 {bbox[2] - bbox[0]:.2f}° × {bbox[3] - bbox[1]:.2f}°")
        jobs = plan_jobs(date_times, args.time)
        log(f"拆成 {len(jobs)} 个作业：" + "，".join(
            f"{j['time']} UTC / {len(j['dates'])} 日期" for j in jobs))

        email = args.email or cfg.get("email")
        if not email and not args.dry_run:
            die("需要 --email（接收 GACOS 结果的邮箱），或在配置文件里写 email。")

        ledger = out / "submitted.jsonl"
        done = set()
        if ledger.exists():
            for line in ledger.read_text(encoding="utf-8").splitlines():
                try:
                    done.add(json.loads(line)["sig"])
                except Exception:
                    pass

        import requests
        session = requests.Session()

        for i, job in enumerate(jobs, 1):
            sig = job_signature(job, bbox, email or "", fmt)
            if sig in done and not args.force:
                log(f"作业 {i}/{len(jobs)} 已提交过，跳过（--force 可重提）")
                continue
            try:
                payload, msg = submit_job(session, job, bbox, email or "", fmt, dry=args.dry_run)
            except Exception as exc:
                log(f"作业 {i}/{len(jobs)} 提交失败：{type(exc).__name__}: {str(exc)[:100]}")
                continue
            if args.dry_run:
                log(f"作业 {i}/{len(jobs)} [dry-run] POST {GACOS_SUBMIT}")
                for k, v in payload.items():
                    v = str(v).replace("\n", " ")
                    print(f"    {k:5s} = {v}")
            else:
                log(f"作业 {i}/{len(jobs)} 提交成功：{job['dates'][0]} … {job['dates'][-1]}"
                    f"（{len(job['dates'])} 个日期，{job['time']} UTC，{fmt}）")
                if msg and args.verbose:
                    log(f"  站点回执：{msg[:400]}")
                with open(ledger, "a", encoding="utf-8") as f:
                    f.write(json.dumps({"sig": sig, "ts": int(time.time()), "bbox": list(bbox),
                                        "time": job["time"], "dates": job["dates"],
                                        "format": fmt, "email": email}, ensure_ascii=False) + "\n")
            if i < len(jobs) and not args.dry_run:
                log(f"  等待 {args.interval}s 再提交下一批（避免被限流）…")
                time.sleep(args.interval)

        if args.dry_run:
            log("dry-run 结束，未联网提交。")
            return
        if args.submit_only or args.no_wait:
            log("已提交。GACOS 算完后会发邮件；之后用 --fetch-only 收件。")
            return
        log("全部提交完毕，开始等邮件（GACOS 通常几分钟到几小时）。")

    # ---- 收邮件 / 下载 ----
    expect = args.expect or max(len(jobs), 1)
    links_file = Path(args.links) if args.links else None
    link_seen = out / "links.jsonl"
    known: set[str] = set()
    if link_seen.exists():
        for line in link_seen.read_text(encoding="utf-8").splitlines():
            try:
                known.add(json.loads(line)["url"])
            except Exception:
                pass

    mail = None
    if not links_file:
        mail = imap_config(args, cfg)
        log(f"邮箱 {mail['address']} @ {mail['imap_host']}，每轮扫描最近 80 封邮件")

    t0 = time.time()
    got_files = len(known)          # 上次运行已处理过的压缩包，接着算
    delays = [20, 40, 60, 120, 300, 600]
    round_no = 0

    while True:
        urls: list[str] = []
        if links_file:
            if not links_file.exists():
                die(f"--links 文件不存在：{links_file}")
            urls = ANY_LINK_RE.findall(links_file.read_text(encoding="utf-8", errors="replace"))
        else:
            try:
                mails = scan_mailbox(mail)  # type: ignore[arg-type]
            except Exception as exc:
                log(f"IMAP 出错（{type(exc).__name__}: {str(exc)[:70]}），稍后重试")
                mails = []
            for subj, body in mails:
                found = LINK_RE.findall(body)
                if found:
                    log(f"邮件：{subj[:40]} -> {len(found)} 个链接")
                    urls += found

        fresh = [u for u in dict.fromkeys(urls) if u not in known]
        for u in fresh:
            try:
                log(f"下载 {u.split('/')[-1]}")
                files = download_and_extract(u, out)
                got_files += 1
                known.add(u)
                with open(link_seen, "a", encoding="utf-8") as f:
                    f.write(json.dumps({"url": u, "ts": int(time.time()),
                                        "files": files}, ensure_ascii=False) + "\n")
                log(f"  解压出 {len(files)} 个产品文件")
            except Exception as exc:
                log(f"  处理失败：{type(exc).__name__}: {str(exc)[:90]}")

        n_ztd = len(list(out.glob("*.ztd")))
        n_tif = len(list(out.glob("*.tif"))) + len(list(out.glob("*.tiff")))
        log(f"本地已有 .ztd {n_ztd} 个 / .tif {n_tif} 个；已收到压缩包 {got_files}/{expect}")

        if got_files >= expect:
            break
        if time.time() - t0 > args.timeout:
            log(f"等待超时（{args.timeout}s）。已收到 {got_files}/{expect}，可稍后用 --fetch-only 继续。")
            break
        if links_file:
            break
        wait = delays[min(round_no, len(delays) - 1)]
        round_no += 1
        log(f"  {wait}s 后再查邮箱…")
        time.sleep(wait)

    # ---- 校验 ----
    have = set()
    for p in out.iterdir():
        m = DATE_FILE_RE.match(p.name)
        if m and p.suffix.lower() in (".ztd", ".tif", ".tiff"):
            have.add(m.group(0))
    want = set(date_times) if date_times else have
    missing = sorted(want - have)
    log(f"完成。产品目录：{out.resolve()}")
    if missing:
        log(f"缺少 {len(missing)} 个日期：" + ", ".join(missing[:10]) + (" …" if len(missing) > 10 else ""))
    else:
        log("所有请求的日期都已到齐。")
    if fmt == "ztd" and n_ztd == 0 and n_tif > 0:
        log("提示：拿到的是 Geotiff；gacos.py 读的是 .ztd，需要 --format ztd 重下或改用 tif 流程。")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n中断。")
        sys.exit(130)
