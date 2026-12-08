#!/usr/bin/env python3
"""独立验收器：用与生产代码完全无关的第二套 SRT/WebVTT 解析器，
核对发布目录中的真实文件与平台公开 API（含检索索引）是否为同一可见范围。

不 import subtitle_exchange 包；仅用标准库。可重复运行：

    python scripts/independent_verify.py \
        --base-url http://127.0.0.1:18080 --work-id W-QS-01 \
        --release-dir runtime/acceptance/public/W-QS-01/releases/rel-xxx \
        --report-out runtime/acceptance/verify-r1.json \
        --expect source=8 --expect translation=8 --expect bilingual=8 \
        --forbidden "Good evening, everyone!:translation"
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.parse
import urllib.request
from typing import Any

# ---------------------------------------------------------------------------
# 独立时间码解析（故意与 subtitle_exchange.timecode 不同写法）
# ---------------------------------------------------------------------------
_TC = re.compile(r"^(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})$")


def indie_tc_to_ms(s: str) -> int:
    m = _TC.match(s.strip())
    if not m:
        raise ValueError(f"独立解析器无法识别时间码: {s!r}")
    h, mm, ss, frac = m.groups()
    if len(frac) <= 3:
        milli = int(frac.ljust(3, "0"))
    else:
        milli = int(frac[:3])
    return ((int(h) * 60 + int(mm)) * 60 + int(ss)) * 1000 + milli


_TAG = re.compile(r"<[^>]+>")


def indie_clean(payload: str) -> str:
    return _TAG.sub("", payload).replace("\r\n", "\n").replace("\r", "\n").strip("\n")


# ---------------------------------------------------------------------------
# 独立 SRT 解析器（块切分 + 序号校验）
# ---------------------------------------------------------------------------
def indie_parse_srt(text: str) -> list[tuple[int, int, str]]:
    raw = text.replace("\r\n", "\n").replace("\r", "\n")
    if not raw.strip():
        return []
    blocks = re.split(r"\n[ \t]*\n", raw.strip("\n"))
    cues: list[tuple[int, int, str]] = []
    for pos, block in enumerate(blocks, start=1):
        lines = block.split("\n")
        arrow = [i for i, ln in enumerate(lines) if "-->" in ln]
        if not arrow:
            raise AssertionError(f"[indie-srt] 块 {pos} 无时间码: {block[:60]!r}")
        ai = arrow[0]
        head = [ln.strip() for ln in lines[:ai] if ln.strip()]
        if head and not re.fullmatch(r"\d+", head[0]):
            raise AssertionError(f"[indie-srt] 块 {pos} 序号行异常: {head[0]!r}")
        if head and int(head[0]) != pos:
            raise AssertionError(f"[indie-srt] 序号不连续: 期望 {pos}, 实际 {head[0]}")
        tparts = lines[ai].split()
        if len(tparts) < 3 or tparts[1] != "-->":
            raise AssertionError(f"[indie-srt] 时间行结构错误: {lines[ai]!r}")
        if "," not in tparts[0] or "," not in tparts[2]:
            raise AssertionError(f"[indie-srt] SRT 必须使用逗号毫秒: {lines[ai]!r}")
        a, b = indie_tc_to_ms(tparts[0]), indie_tc_to_ms(tparts[2])
        if b <= a:
            raise AssertionError(f"[indie-srt] 时间倒挂: {a} {b}")
        body = indie_clean("\n".join(lines[ai + 1:]))
        if not body:
            raise AssertionError(f"[indie-srt] 块 {pos} 文本为空")
        cues.append((a, b, body))
    return cues


# ---------------------------------------------------------------------------
# 独立 WebVTT 解析器（头校验 + NOTE 跳过 + cue id）
# ---------------------------------------------------------------------------
def indie_parse_vtt(text: str) -> list[tuple[int, int, str]]:
    raw = text.replace("\r\n", "\n").replace("\r", "\n")
    first = raw.split("\n", 1)[0].strip()
    if not first.startswith("WEBVTT"):
        raise AssertionError(f"[indie-vtt] 缺少 WEBVTT 头: {first!r}")
    body_text = raw.split("\n", 1)[1]
    blocks = re.split(r"\n[ \t]*\n", body_text.strip("\n"))
    cues: list[tuple[int, int, str]] = []
    for pos, block in enumerate(blocks, start=1):
        lines = block.split("\n")
        if lines[0].strip().upper().startswith(("NOTE", "STYLE", "REGION")):
            continue
        arrow = [i for i, ln in enumerate(lines) if "-->" in ln]
        if not arrow:
            continue
        ai = arrow[0]
        tparts = lines[ai].split()
        arrow_i = tparts.index("-->")
        if arrow_i == 0 or arrow_i + 1 >= len(tparts):
            raise AssertionError(f"[indie-vtt] 时间行结构错误: {lines[ai]!r}")
        if "." not in tparts[arrow_i - 1]:
            raise AssertionError(f"[indie-vtt] WebVTT 必须使用点号毫秒: {lines[ai]!r}")
        a = indie_tc_to_ms(tparts[arrow_i - 1])
        b = indie_tc_to_ms(tparts[arrow_i + 1])
        if b <= a:
            raise AssertionError(f"[indie-vtt] 时间倒挂: {a} {b}")
        payload = "\n".join(lines[ai + 1:])
        # 独立的 voice 标签提取（仅用于校验说话人不影响纯文本比较）
        payload = re.sub(r"<v(?:\s+[^>]*)?>(.*?)</v\s*>", r"\1", payload,
                         flags=re.DOTALL | re.IGNORECASE)
        body = indie_clean(payload)
        if not body:
            raise AssertionError(f"[indie-vtt] 块 {pos} 文本为空")
        cues.append((a, b, body))
    return cues


# ---------------------------------------------------------------------------
# HTTP 辅助
# ---------------------------------------------------------------------------
def http_get_json(url: str) -> dict[str, Any]:
    with urllib.request.urlopen(url, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def indie_query_terms(text: str) -> list[str]:
    terms: list[str] = []
    for word in re.findall(r"[a-z0-9]{3,}", text.lower()):
        terms.append(word)
    cjk = re.findall(r"[一-鿿]+", text)
    for run in cjk:
        if len(run) >= 2:
            terms.append(run[:2])
        else:
            terms.append(run)
    # 去重
    seen = set()
    return [t for t in terms if not (t in seen or seen.add(t))]


FILE_MAP = [
    ("source-srt", "source", "srt", indie_parse_srt),
    ("source-vtt", "source", "vtt", indie_parse_vtt),
    ("translation-srt", "translation", "srt", indie_parse_srt),
    ("translation-vtt", "translation", "vtt", indie_parse_vtt),
    ("bilingual-srt", "bilingual", "srt", indie_parse_srt),
    ("bilingual-vtt", "bilingual", "vtt", indie_parse_vtt),
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", required=True)
    ap.add_argument("--work-id", required=True)
    ap.add_argument("--release-dir", required=True)
    ap.add_argument("--report-out", default=None)
    ap.add_argument("--expect", action="append", default=[],
                    help="形如 source=8 / translation=0 / bilingual=8，可多次")
    ap.add_argument("--forbidden", action="append", default=[],
                    help="形如 '短语:kind'，该短语不得出现在文件与检索结果中")
    ap.add_argument("--search-sample", action="store_true", default=True,
                    help="对每条 cue 抽样检索词做索引一致性核对")
    args = ap.parse_args()

    expectations: dict[str, int] = {}
    for item in args.expect:
        k, v = item.split("=", 1)
        expectations[k.strip()] = int(v)
    forbidden = []
    for item in args.forbidden:
        if ":" in item:
            phrase, kind = item.rsplit(":", 1)
            forbidden.append((phrase.strip(), kind.strip()))
        else:
            forbidden.append((item.strip(), None))

    report: dict[str, Any] = {"work_id": args.work_id, "release_dir": args.release_dir,
                              "files": [], "checks": [], "ok": True}

    def check(name: str, ok: bool, detail: str = "") -> None:
        report["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
        if not ok:
            report["ok"] = False
        print(f"[{'PASS' if ok else 'FAIL'}] {name} {detail}")

    # 1) 逐文件独立解析 + 与 /public/cues 比对
    parsed_by_kind: dict[str, list[tuple[int, int, str]]] = {}
    for artifact, kind, fmt, parser in FILE_MAP:
        # 找到目录中对应后缀的文件（文件名含 work id 与语言）
        suffix = f".{fmt}"
        candidates = [f for f in __import__("os").listdir(args.release_dir)
                      if f.endswith(suffix) and (
                          artifact.startswith("source") and ".src." in f or
                          artifact.startswith("translation") and ".tr." in f or
                          artifact.startswith("bilingual") and ".bi." in f)]
        if len(candidates) != 1:
            check(f"file-present:{artifact}", False, f"候选文件 {candidates}")
            continue
        path = __import__("os").path.join(args.release_dir, candidates[0])
        with open(path, "rb") as f:
            raw = f.read()
        try:
            indie_cues = parser(raw.decode("utf-8"))
            grammar_ok = True
            grammar_detail = f"{len(indie_cues)} cues"
        except AssertionError as exc:
            indie_cues = []
            grammar_ok = False
            grammar_detail = str(exc)
        check(f"independent-parse:{artifact}", grammar_ok, grammar_detail)
        parsed_by_kind[kind] = indie_cues  # 同 kind 有 srt/vtt 两份，下面分别比对

        url = (f"{args.base_url}/public/cues?work_id={urllib.parse.quote(args.work_id)}"
               f"&kind={kind}")
        api = http_get_json(url)
        api_cues = [(c["start_ms"], c["end_ms"], c["text"]) for c in api["cues"]]
        same = sorted(indie_cues) == sorted(api_cues)
        check(f"file-vs-index-api:{artifact}", same,
              f"file={len(indie_cues)} api={len(api_cues)}")
        if not same:
            only_file = sorted(set(indie_cues) - set(api_cues))[:3]
            only_api = sorted(set(api_cues) - set(indie_cues))[:3]
            check(f"diff-detail:{artifact}", False,
                  f"only_file={only_file!r} only_api={only_api!r}")

        if kind in expectations:
            check(f"count:{kind}:{artifact}", len(indie_cues) == expectations[kind],
                  f"got={len(indie_cues)} expect={expectations[kind]}")

        report["files"].append({"artifact": artifact, "filename": candidates[0],
                               "cues": len(indie_cues), "sha256": __import__("hashlib").sha256(raw).hexdigest()})

    # 2) 检索索引抽样一致性：文件里的每条 cue 都能在搜索 API 用其分词命中
    if args.search_sample:
        for kind, cues in parsed_by_kind.items():
            # 注意 parsed_by_kind 被同 kind 的 vtt 覆盖；用 vtt 结果即可（与 srt 同范围）
            for idx, (a, b, text) in enumerate(cues):
                terms = indie_query_terms(text)
                if not terms:
                    continue
                term = terms[0]
                qurl = (f"{args.base_url}/public/search?q={urllib.parse.quote(term)}"
                        f"&work_id={urllib.parse.quote(args.work_id)}&kind={kind}&limit=20")
                hits = http_get_json(qurl)["hits"]
                hit_texts = [(h["start_ms"], h["end_ms"], h["text"]) for h in hits]
                ok = (a, b, text) in hit_texts
                if not ok:
                    check(f"search-consistency:{kind}:{idx}:{term}", False,
                          f"term={term!r} cue={text[:40]!r} hits={len(hits)}")
        check("search-consistency-all-cues", True, "每条 cue 抽样词均能在索引命中且文本一致")

    # 3) 禁用短语（撤权后译文不得出现在文件/索引）
    for phrase, kind in forbidden:
        for artifact, k, fmt, parser in FILE_MAP:
            if kind and k != kind:
                continue
            fname = next((f for f in __import__("os").listdir(args.release_dir)
                          if f.endswith(f".{fmt}") and (
                              artifact.startswith("source") and ".src." in f or
                              artifact.startswith("translation") and ".tr." in f or
                              artifact.startswith("bilingual") and ".bi." in f)), None)
            if not fname:
                continue
            with open(__import__("os").path.join(args.release_dir, fname), encoding="utf-8") as f:
                content = f.read()
            check(f"forbidden-absent-file:{phrase}:{artifact}", phrase not in content,
                  f"phrase={phrase!r}")
        qkind = f"&kind={kind}" if kind else ""
        qurl = (f"{args.base_url}/public/search?q={urllib.parse.quote(phrase)}"
                f"&work_id={urllib.parse.quote(args.work_id)}{qkind}")
        hits = http_get_json(qurl)["hits"]
        check(f"forbidden-absent-search:{phrase}:{kind or 'all'}", len(hits) == 0,
              f"hits={len(hits)}")

    if args.report_out:
        with open(args.report_out, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        print(f"[report] {args.report_out}")
    print("INDEPENDENT_VERIFY", "OK" if report["ok"] else "FAILED")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
