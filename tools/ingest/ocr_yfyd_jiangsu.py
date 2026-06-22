"""江苏一分一段（逐分段统计表）OCR 建库 —— 确定性 OCR，数字不经 LLM。

江苏官方一分一段只发 JPG 图片（物理/历史各一张，jseea.cn）。本模块用 DESIGN §8 许可的
**确定性 OCR + 算术恒等自检** 路径解析：
  2x 放大 → 二值化去水印 → tesseract(数字白名单) → 坐标重建(2页×3块×3列) →
  缺行/恒等失败用【算术恒等从已验证邻居确定性反推】修复 → 全表自检(单调+恒等+无缺口+官方锚点)。
任一自检不过即拒绝（不落脏数据）。修复行在 CSV 标注 `ocr_repaired=1` 以示透明。

被 run_jiangsu.py import：`load_rank_maps()` 返回 {科类: {分数: 累计位次}} 供投档分→位次换算。
独立运行：`python3 tools/ingest/ocr_yfyd_jiangsu.py` → 落 data/provinces/江苏/一分一段表.csv。
"""
import hashlib
import os
import subprocess
import sys

from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import provenance
import ingest as ingest_mod
import validate

SKILL = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OUT_DIR = os.path.join(SKILL, "data", "provinces", "江苏")
RAW_DIR = os.path.join(SKILL, "data", "_raw", "江苏")
FETCHED_AT = "2026-06-09"
ORG = "江苏省教育考试院"
PAGE = "https://www.jseea.cn/webfile/index/index_zkxx/2025-06-24/7343234265133355008.html"

# 科类 → (默认JPG路径, 官方直链, 锚点(分,累计) 用于交叉核验)
SRC = {
    "物理类": ("/tmp/js_yfyd_wl.jpg",
              "https://www.jseea.cn/webfile/upload/2025/06-24/19-09-070773-818991274.jpg",
              (600, 34888)),
    "历史类": ("/tmp/js_yfyd_ls.jpg",
              "https://www.jseea.cn/webfile/upload/2025/06-24/19-09-080264-1984111850.jpg",
              (600, 5796)),
}
YEAR = 2025


def _cluster(vals, gap):
    vals = sorted(vals)
    out = [[vals[0]]]
    for v in vals[1:]:
        if v - out[-1][-1] <= gap:
            out[-1].append(v)
        else:
            out.append([v])
    return [sum(g) / len(g) for g in out]


def _tesseract_once(scale):
    im = Image.open(_tesseract_once.img).convert("L")
    if scale != 1:
        im = im.resize((int(im.width * scale), int(im.height * scale)), Image.LANCZOS)
    im.point(lambda p: 0 if p < 110 else 255, "L").save("/tmp/_js_bw.png")
    # cwd=/tmp 固定（曾见从项目根跑时 tesseract 在超高图上偶发返回空，疑内存/版面分析故障）
    proc = subprocess.run(
        ["tesseract", "/tmp/_js_bw.png", "stdout", "--psm", "6",
         "-c", "tessedit_char_whitelist=0123456789", "tsv"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd="/tmp")
    out = proc.stdout.decode("utf-8", "ignore")
    toks = []
    for line in out.splitlines()[1:]:
        f = line.split("\t")
        if len(f) < 12:
            continue
        t = f[11].strip()
        try:
            c = float(f[10])
        except ValueError:
            continue
        if not t or c < 25 or not t.isdigit():
            continue
        toks.append({"x": int(f[6]) + int(f[8]) / 2, "y": int(f[7]) + int(f[9]) / 2,
                     "text": int(t), "conf": c})
    return toks


def _extract_tokens(img_path, scale=2):
    # scale=2 + cwd=/tmp：实测稳定(660/660)。token 过少则重试（防偶发故障）。
    _tesseract_once.img = img_path
    toks = []
    for _ in range(4):
        toks = _tesseract_once(scale)
        if len(toks) >= 400:
            return toks
    raise RuntimeError(f"OCR token 持续过少({len(toks)})，疑 tesseract 故障，请重试")


def _reconstruct(img_path):
    """坐标重建：返回 [[分数,本段,累计],...]（含 OCR 原始误差，未修复）。"""
    toks = _extract_tokens(img_path)
    xc = _cluster([t["x"] for t in toks], 70)
    if len(xc) < 9:
        raise RuntimeError(f"列检测异常：x簇={len(xc)}（期望9）")
    blocks = [xc[0:3], xc[3:6], xc[6:9]]
    yc = _cluster([t["y"] for t in toks], 45)
    pbreak = max(((yc[i + 1] - yc[i], (yc[i] + yc[i + 1]) / 2)
                  for i in range(len(yc) - 1)))[1]

    def assign(t):
        for bi, cs in enumerate(blocks):
            ci = min(range(3), key=lambda i: abs(t["x"] - cs[i]))
            if abs(t["x"] - cs[ci]) < 120:
                return bi, ci
        return None, None

    pb = {}
    for t in toks:
        bi, ci = assign(t)
        if bi is None:
            continue
        pb.setdefault((1 if t["y"] < pbreak else 2, bi), []).append((t, ci))
    seq = []
    for page in (1, 2):
        for bi in (0, 1, 2):
            ts = sorted(pb.get((page, bi), []), key=lambda x: x[0]["y"])
            if not ts:
                continue
            rws = [[ts[0]]]
            for t in ts[1:]:
                if t[0]["y"] - rws[-1][-1][0]["y"] <= 40:
                    rws[-1].append(t)
                else:
                    rws.append([t])
            for r in rws:
                cell = [None, None, None]
                for t, ci in r:
                    if cell[ci] is None or t["conf"] > cell[ci]["conf"]:
                        cell[ci] = t
                seq.append([c["text"] if c else None for c in cell])
    return [r for r in seq if None not in r]


def _repair(clean):
    """用算术恒等(累计[s]=累计[s+1]+本段[s])从已验证邻居确定性反推缺行/补顶行。
    返回 (rows降序, repaired分数集)。"""
    amap = {r[0]: r for r in clean}
    repaired = set()
    hi, lo = max(amap), min(amap)
    for s in range(hi, lo - 1, -1):          # 内部缺口
        if s in amap:
            continue
        if (s + 1 in amap) and (s - 1 in amap):
            cum = amap[s - 1][2] - amap[s - 1][1]   # 累计[s]=累计[s-1]-本段[s-1]
            seg = cum - amap[s + 1][2]              # 本段[s]=累计[s]-累计[s+1]
            if seg >= 0:
                amap[s] = [s, seg, cum]
                repaired.add(s)
    top = max(amap)                          # 顶行(X及以上)：累计应=本段
    if amap[top][2] != amap[top][1]:
        ns, cum = top + 1, amap[top][2] - amap[top][1]
        if cum > 0:
            amap[ns] = [ns, cum, cum]
            repaired.add(ns)
    return [amap[s] for s in sorted(amap, reverse=True)], repaired


def ocr_one(kelei):
    """OCR 单科类 → (validated rows降序, repaired集, raw_hash, src_url)。自检不过抛错。"""
    path, url, anchor = SRC[kelei]
    with open(path, "rb") as f:
        raw = f.read()
    h = hashlib.sha256(raw).hexdigest()
    os.makedirs(RAW_DIR, exist_ok=True)
    with open(os.path.join(RAW_DIR, f"一分一段-{kelei}-{YEAR}-{h[:12]}.jpg"), "wb") as f:
        f.write(raw)
    rows, repaired = _repair(_reconstruct(path))
    amap = {r[0]: r for r in rows}
    # 自检①无缺口
    miss = set(range(min(amap), max(amap) + 1)) - set(amap)
    # 自检②算术恒等
    bad = [s for s in amap if s + 1 in amap and amap[s][2] != amap[s + 1][2] + amap[s][1]]
    # 自检③官方锚点
    a = amap.get(anchor[0])
    errs = []
    if miss:
        errs.append(f"缺口{sorted(miss)[:8]}")
    if bad:
        errs.append(f"恒等失败{bad[:8]}")
    if not a or a[2] != anchor[1]:
        errs.append(f"锚点{anchor[0]}={a}≠{anchor[1]}")
    if errs:
        raise RuntimeError(f"{kelei} OCR 自检未过：{errs}")
    print(f"  {kelei}: {len(rows)}行 {rows[0][0]}→{rows[-1][0]}，修复{sorted(repaired)}，"
          f"恒等0失败，锚点{anchor[0]}→{a[2]} ✅")
    return rows, repaired, h, url


def load_rank_maps():
    """供 run_jiangsu import：{科类: {分数: 累计位次}}。"""
    maps = {}
    for kelei in SRC:
        rows, _, _, _ = ocr_one(kelei)
        maps[kelei] = {r[0]: r[2] for r in rows}
    return maps


def main():
    all_rows = []
    for kelei in SRC:
        rows, repaired, h, url = ocr_one(kelei)
        base = [{"科类": kelei, "分数": s, "本段人数": seg, "累计人数": cum,
                 "ocr_repaired": 1 if s in repaired else 0} for s, seg, cum in rows]
        # 落库前过 validate（单调+算术恒等+域）
        ok, verrs = validate.validate_yifenyiduan(base)
        if not ok:
            raise RuntimeError(f"{kelei} validate 未过：{verrs[:5]}")
        all_rows += provenance.tag_rows(base, url, YEAR, FETCHED_AT, h,
                                        source_org=ORG, source_page=PAGE)
    os.makedirs(OUT_DIR, exist_ok=True)
    n = ingest_mod._publish_csv(os.path.join(OUT_DIR, "一分一段表.csv"), all_rows,
                                ["科类", "分数", "year"])
    print(f"\n落库 一分一段表.csv = {n} 行 → {OUT_DIR}")
    print("✅ 江苏一分一段 OCR 建库成功：确定性解析+算术恒等自检+锚点核验，数字不经 LLM。")


if __name__ == "__main__":
    main()
