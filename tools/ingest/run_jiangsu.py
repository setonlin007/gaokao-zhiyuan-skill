"""江苏建库（投档线 PDF → 投档单位最低位次 + 选科要求；位次来自 OCR 一分一段换算）。

江苏 = 3+1+2 · 院校专业组（与广东同模式，算法复用）。投档线为公开文本 PDF（物理82页/历史36页），
官方只给【投档最低分】→ 用 ocr_yfyd_jiangsu 解析的一分一段把分换成【最低位次】(位次年际可比，分档基准)。
选科【再选要求内联在专业组名首括号】→ 解析为 选科要求.csv（投档单位级，复用广东 3+1+2 选科匹配器，真过滤）。
全程确定性：pypdf 抽文本 → 正则取数 → 一分一段查表换位次（不经 LLM）→ 校验闸门 → 留痕落库。

运行：python3 tools/ingest/run_jiangsu.py
"""
import hashlib
import os
import re
import sys

import pypdf

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import provenance
import validate
import ingest as ingest_mod
import ocr_yfyd_jiangsu as ocr

SKILL = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OUT_DIR = os.path.join(SKILL, "data", "provinces", "江苏")
RAW_DIR = os.path.join(SKILL, "data", "_raw", "江苏")
YEAR = 2025
FETCHED_AT = "2026-06-09"
ORG = "江苏省教育考试院"

# 科类 → (投档PDF路径, 首选科目, 官方直链, 公告页)
TD = {
    "物理类": ("/tmp/js_td_wl.pdf", "物理",
              "https://www.jseea.cn/webfile/upload/2025/07-18/09-33-5302461102655621.pdf",
              "https://www.jseea.cn/webfile/index/index_zkxx/2025-07-18/7351781448019349504.html"),
    "历史类": ("/tmp/js_td.pdf", "历史",
              "https://www.jseea.cn/webfile/upload/2025/07-18/09-33-380724-1917118608.pdf",
              "https://www.jseea.cn/webfile/index/index_zkxx/2025-07-18/7351781448019349504.html"),
}
# 行：院校代号(4) 院校名 组号(2)专业组 (选科)(办学...) 投档最低分(3) + 同分项...
ROW = re.compile(r"(\d{4})\s+([一-龥A-Za-z（）]+?)(\d{2})专业组((?:\([^()]*\))+)\s+(\d{3})\b")
SUBJ = {"物理", "化学", "生物", "政治", "历史", "地理"}

PASS, FAIL = "✅", "❌"
fails = []


def check(name, got, want):
    ok = got == want
    print(f"  {PASS if ok else FAIL} {name}: {got!r}" + ("" if ok else f"，期望 {want!r}"))
    if not ok:
        fails.append(name)


def parse_rexuan(paren_block):
    """首个括号 = 再选要求；'X和Y'=全须选(再选必选)，'不限'=空。返回 再选必选str。"""
    first = re.match(r"\(([^()]*)\)", paren_block).group(1)
    first = first.replace("思想政治", "政治")
    if first in ("不限", "不提科目要求") or not first:
        return ""
    parts = [p for p in re.split(r"[和，,、]", first) if p]
    if all(p in SUBJ for p in parts):
        return ",".join(parts)
    return "__UNKNOWN__"   # 出现未知形态(如"或") → 标记，落库前剔除并记账


def archive(path, label, kelei):
    with open(path, "rb") as f:
        raw = f.read()
    h = hashlib.sha256(raw).hexdigest()
    os.makedirs(RAW_DIR, exist_ok=True)
    with open(os.path.join(RAW_DIR, f"{label}-{kelei}-{YEAR}-{h[:12]}.pdf"), "wb") as f:
        f.write(raw)
    return h


def main():
    print("=== OCR 一分一段(分→位次映射) ===")
    rank_maps = ocr.load_rank_maps()        # {科类: {分: 累计位次}}

    all_min, all_plan_unused, all_xk = [], [], []
    for kelei, (pdf, first, url, page) in TD.items():
        print(f"\n=== 投档建库 {kelei} ===")
        h = archive(pdf, "投档", kelei)
        full = re.sub(r"\s+", " ", " ".join((p.extract_text() or "") for p in pypdf.PdfReader(pdf).pages))
        rmap = rank_maps[kelei]
        min_rows, xk_rows = [], []
        bad_xk = no_rank = top_capped = 0
        top_score = max(rmap)          # 一分一段顶行分(X分及以上)
        top_rank = rmap[top_score]     # 顶行累计=该档位次上界
        seen = set()
        for m in ROW.finditer(full):
            code, name, grp, parens, score = m.group(1), m.group(2).strip(), m.group(3), m.group(4), int(m.group(5))
            uid = f"{code}-{grp}"
            if uid in seen:
                continue
            seen.add(uid)
            rank = rmap.get(score)
            capped = 0
            if rank is None:
                if score > top_score:
                    # 投档分超一分一段顶档(如清北交本部最高组,684/686) → 位次必 ≤ 顶行累计，
                    # 用顶行累计保守恢复(不丢顶尖校)，并标 位次封顶=1 以示该位次为上界。
                    rank, capped, top_capped = top_rank, 1, top_capped + 1
                else:
                    no_rank += 1   # 低于一分一段底(本科线下) → 真无法换，剔除记账
                    continue
            base = {"投档单位id": uid, "院校名": name, "专业组代码": grp, "科类": kelei}
            min_rows.append({**base, "最低分": score, "最低位次": rank, "位次封顶": capped})
            rx = parse_rexuan(parens)
            if rx == "__UNKNOWN__":
                bad_xk += 1
                continue
            xk_rows.append({**base, "首选": first, "再选必选": rx, "再选可选": ""})
        print(f"  投档单位 {len(min_rows)}；选科行 {len(xk_rows)}；未知选科形态剔除 {bad_xk}；"
              f"分低于本科线无法换位次剔除 {no_rank}；超一分一段顶档·位次封顶恢复 {top_capped}")
        check(f"{kelei} 投档单位 > 800", len(min_rows) > 800, True)
        check(f"{kelei} 未知选科形态 ≤ 5", bad_xk <= 5, True)
        ok_r, errs_r = validate.validate_min_ranks(min_rows)
        check(f"{kelei} 投档位次校验通过", ok_r, True)
        if not ok_r:
            print("    ", errs_r[:5])
        ok_x, errs_x = validate.validate_subject(xk_rows)
        check(f"{kelei} 选科要求校验通过", ok_x, True)
        if not ok_x:
            print("    ", errs_x[:5])
        all_min += provenance.tag_rows(min_rows, url, YEAR, FETCHED_AT, h, source_org=ORG, source_page=page)
        all_xk += provenance.tag_rows(xk_rows, url, YEAR, FETCHED_AT, h, source_org=ORG, source_page=page)

    # 已知事实抽查（南大03专业组 历史类 643 → 位次 应为一分一段(历史)累计[643]）
    nd = next((r for r in all_min if r["投档单位id"] == "1101-03" and r["科类"] == "历史类"), None)
    if nd:
        print(f"\n  抽查 南京大学03专业组(历史) 最低分{nd['最低分']}→位次{nd['最低位次']}")
        check("南大历史03组 最低分=643", nd["最低分"], 643)

    if not fails:
        os.makedirs(OUT_DIR, exist_ok=True)
        n1 = ingest_mod._publish_csv(os.path.join(OUT_DIR, "投档单位最低位次.csv"), all_min, ["投档单位id", "year"])
        n2 = ingest_mod._publish_csv(os.path.join(OUT_DIR, "选科要求.csv"), all_xk, ["投档单位id", "year"])
        print(f"\n落库 → {OUT_DIR}")
        print(f"  投档单位最低位次.csv={n1}行  选科要求.csv={n2}行")

    print()
    if fails:
        print(f"{FAIL} 失败 {len(fails)} 项：{fails}")
        sys.exit(1)
    print(f"{PASS} 江苏投档建库成功：投档PDF解析→一分一段换位次→选科内联，确定性、数字不经 LLM。")


if __name__ == "__main__":
    main()
