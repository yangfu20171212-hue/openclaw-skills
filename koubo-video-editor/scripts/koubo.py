#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
koubo.py — 口播视频精剪工具链（单文件 CLI）

子命令：
  probe      素材体检（分辨率/帧率/响度/底噪/亮度）
  transcribe 词级转录（mlx-whisper 优先，失败提示降级）
  plan       生成切点方案（机械去废词＋缩停顿＋候选清单），输出 cutplan.json + 对照表
  graphics   生成图形层（字幕条/章节卡/金句条）→ alpha 视频
  render     主渲染（美颜→拼接→变速→音频修复→图形层→BGM音效）
  cover      封面 + 3 个标题
  check      成片自检

所有时间单位：秒。
"""
import argparse, json, math, os, re, shutil, subprocess, sys, wave
from pathlib import Path

FONT = "/System/Library/Fonts/Hiragino Sans GB.ttc"
FONT_FALLBACK = "/System/Library/Fonts/Supplemental/Songti.ttc"
W, H = 1080, 1920

# ---------- 品牌视觉规范（可改这里统一换风格） ----------
BRAND = dict(
    bg_top=(15, 42, 37), bg_btm=(7, 18, 15),
    gold=(201, 168, 106), gold2=(227, 194, 129),
    cream=(244, 239, 230), mute=(159, 180, 172), dim=(95, 122, 114),
    sub_box=(9, 26, 22, 255), sub_gold_line=3,
    sub_y0=1412, sub_y1=1920,
    sub_font=68, sub_line_max=15,
    card_font=104, banner_main=44, banner_sub=31,
    hl=(227, 194, 129),          # 字幕关键词高亮色（金）
    hl_on=True,                  # 字幕关键词自动高亮（数字证据/判断词/经营词）
    progress_on=True,            # 右上角章节进度标 "02 / 04"
)

# 口播常见废词（候选删除，最终由 AI 审核）
FILLERS = set("嗯 呃 啊 哦 唉 哎 呀 呐 嘿 哈 噢".split())
FILLER_PHRASES = ["就是说", "然后就是", "这个这个", "那个那个", "对吧", "你知道吧",
                  "怎么说呢", "反正就是", "其实就是", "然后然后", "就是就是"]

# 目标时长（秒）。6-8 分钟是深度口播的舒适区：讲得透，又不至于让人中途退出。
PLATFORM = {
    "wechat": dict(name="视频号B端", target_min=360, target_max=480, atempo=1.2,
                   hook="前20秒讲透一个判断", sub_size=68, card_style="chapter",
                   pace_window=40, min_events_per_window=2),
    "douyin": dict(name="抖音C端", target_min=45, target_max=150, atempo=1.2,
                   hook="前3秒给冲突", sub_size=76, card_style="chapter",
                   pace_window=20, min_events_per_window=2),
}


def sh(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def ffprobe_json(path):
    r = sh(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", path])
    if r.returncode != 0:
        raise RuntimeError(f"ffprobe 失败: {r.stderr[:400]}")
    return json.loads(r.stdout)


def dur_of(path):
    return float(ffprobe_json(path)["format"]["duration"])


# ---------------- probe ----------------
def cmd_probe(a):
    info = ffprobe_json(a.video)
    v = next((s for s in info["streams"] if s["codec_type"] == "video"), None)
    au = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
    if not v:
        raise RuntimeError("没有视频流")
    d = float(info["format"]["duration"])
    fr = v.get("r_frame_rate", "30/1")
    num, den = (fr.split("/") + ["1"])[:2]
    fps = float(num) / float(den or 1)

    # 响度 / 峰值（ebur128 会周期性输出，必须取最后一组=最终统计）
    r = sh(["ffmpeg", "-hide_banner", "-i", a.video, "-af", "ebur128=peak=true", "-f", "null", "-"])
    txt = r.stderr
    Iv = re.findall(r"I:\s+(-?[\d.]+)\s+LUFS", txt)
    TPv = re.findall(r"Peak:\s+(-?[\d.]+)\s+dBFS", txt)
    LRAv = re.findall(r"LRA:\s+([\d.]+)\s+LU", txt)
    I = Iv[-1] if Iv else None
    TP = TPv[-1] if TPv else None
    LRA = LRAv[-1] if LRAv else None

    # 亮度 / 对比
    r2 = sh(["ffmpeg", "-hide_banner", "-t", "30", "-i", a.video,
             "-vf", "signalstats,metadata=print:key=lavfi.signalstats.YAVG", "-f", "null", "-"])
    yavgs = [float(m) for m in re.findall(r"signalstats\.YAVG=([\d.]+)", r2.stderr)]
    yavg = sum(yavgs) / len(yavgs) if yavgs else None

    report = dict(
        file=os.path.abspath(a.video), duration=round(d, 2),
        duration_hms=f"{int(d // 60)}:{d % 60:04.1f}",
        width=v.get("width"), height=v.get("height"), fps=round(fps, 2),
        vcodec=v.get("codec_name"), size_mb=round(float(info["format"]["size"]) / 1e6, 1),
        bitrate_mbps=round(float(info["format"].get("bit_rate", 0)) / 1e6, 1),
        audio=dict(codec=au.get("codec_name") if au else None,
                   sample_rate=au.get("sample_rate") if au else None,
                   channels=au.get("channels") if au else None),
        loudness_i=float(I) if I else None,
        true_peak=float(TP) if TP else None,
        lra=float(LRA) if LRA else None,
        yavg=round(yavg, 1) if yavg else None,
    )
    # 告警
    warn = []
    if not au:
        warn.append("❌ 无音轨，无法剪口播")
    if d > 1800:
        warn.append("⚠️ 素材超 30 分钟，词级转录会很久，建议先切分")
    if report["loudness_i"] is not None and report["loudness_i"] < -22:
        warn.append(f"⚠️ 整体音量偏低（{report['loudness_i']} LUFS），渲染时会拉平")
    if report["true_peak"] is not None and report["true_peak"] > -0.5:
        warn.append(f"⚠️ 峰值 {report['true_peak']} dBFS 已接近削波，可能有爆音")
    if report["yavg"] and report["yavg"] < 60:
        warn.append(f"⚠️ 画面偏暗（YAVG {report['yavg']}），建议美颜档位调到 strong 或补光")
    if v.get("width") != 1080 or v.get("height") != 1920:
        warn.append(f"ℹ️ 分辨率 {v.get('width')}×{v.get('height')}，将统一缩放到 1080×1920")
    report["warnings"] = warn

    print(json.dumps(report, ensure_ascii=False, indent=2))
    if a.out:
        Path(a.out).write_text(json.dumps(report, ensure_ascii=False, indent=2))
    return report


# ---------------- transcribe ----------------
def _load_whisper():
    try:
        import mlx_whisper
        return mlx_whisper
    except Exception:
        return None


def cmd_transcribe(a):
    wav = Path(a.work) / "audio16k.wav"
    Path(a.work).mkdir(parents=True, exist_ok=True)
    sh(["ffmpeg", "-y", "-v", "error", "-i", a.video, "-vn", "-ar", "16000", "-ac", "1", str(wav)])

    mw = _load_whisper()
    if mw is None:
        print(json.dumps({"ok": False,
                          "reason": "未安装 mlx-whisper，无法出词级时间戳",
                          "fallback": "pip3 install mlx-whisper，或改用 AudioTranscribe 取句级文本后走段级剪辑",
                          "wav": str(wav)}, ensure_ascii=False, indent=2))
        sys.exit(2)

    model = a.model
    mwargs = dict(path_or_hf_repo=model, language="zh", word_timestamps=True, verbose=False)
    if a.prompt:
        mwargs["initial_prompt"] = a.prompt
    print(f"[transcribe] 模型 {model}（首次运行会自动下载，约 1.5GB）", file=sys.stderr)
    r = mw.transcribe(str(wav), **mwargs)

    words, segs = [], []
    for s in r.get("segments", []):
        segs.append(dict(start=round(s["start"], 3), end=round(s["end"], 3), text=s["text"].strip()))
        for w in s.get("words", []) or []:
            words.append(dict(w=w["word"].strip(), start=round(w["start"], 3), end=round(w["end"], 3)))
    out = dict(text=r.get("text", "").strip(), words=words, segments=segs,
               duration=dur_of(a.video), video=os.path.abspath(a.video))
    p = Path(a.work) / "words.json"
    p.write_text(json.dumps(out, ensure_ascii=False, indent=1))
    # 语速体检
    chars = len(re.sub(r"\s", "", out["text"]))
    cps = chars / max(1e-6, out["duration"])
    print(json.dumps(dict(ok=True, words=len(words), chars=chars,
                          chars_per_sec=round(cps, 2),
                          note="原片语速已≥6.5字/秒，再乘 1.2 会到 8 字/秒以上" if cps >= 6.5 else "语速正常，加速空间充足",
                          out=str(p)), ensure_ascii=False, indent=2))
    return out


# ---------------- plan ----------------
def _norm(t):
    return re.sub(r"[\s，。！？、,.!?；;：:\"'“”‘’（）()…—\-]", "", t)


# 字幕关键词高亮的候选词：数字证据 > 判断词 > 经营词
_HL_KEYS = ["本质上", "关键是", "核心是", "真正的", "最危险", "最贵", "最便宜", "反过来",
            "记住", "结论是", "问题就在", "不是", "而是", "双美模式", "皮肤管理",
            "复购", "客单价", "毛利", "现金流", "成本结构", "转化率", "人效", "坪效"]
_HL_NUM = re.compile(r"\d+(?:\.\d+)?\s*(?:万|元|块|%|倍|个月|年|天|次|条|人|家|个|单)")


def _key_phrases(text, max_n=2):
    """从一句话里挑出该高亮的词（金句词/数字证据）。只返回原文里真实存在的子串。"""
    if not text:
        return []
    picks = []
    for m in _HL_NUM.finditer(text):
        picks.append(m.group(0).strip())
        if len(picks) >= max_n:
            return picks[:max_n]
    for k in _HL_KEYS:
        if k in text and k not in picks:
            picks.append(k)
            if len(picks) >= max_n:
                break
    return picks[:max_n]


def _auto_trim(layers, target_sec, speed, keep_ratio_max=0.45):
    """在保住逻辑链的前提下删到目标时长。
    原则（比逐句按分数删安全得多）：
      1. L1 论点句永不删；
      2. 每句话按"主题"切段，段内保第一句（立论）、保最后一句（结论/过渡）；
      3. 含数字的句子是证据，不删；
      4. 只删段中间的铺陈句，从最长的段开始删，删到目标为止。
    返回 (保留 idx 集合, 统计)。"""
    n = len(layers)
    if not n:
        return set(), dict(dropped=0, shortfall=0.0)

    def final_sec(l):
        return l["dur"] / speed

    runs, cur = [], []
    for l in layers:
        if cur:
            prev = cur[-1]
            both = l["topics"] and prev["topics"]
            disjoint = both and not (set(l["topics"]) & set(prev["topics"]))
            jump = l["src_start"] - prev["src_end"] > 4.0
            if disjoint or jump or l.get("turn"):
                runs.append(cur); cur = []
        cur.append(l)
    if cur:
        runs.append(cur)

    keep = {l["idx"] for l in layers}
    total = sum(final_sec(l) for l in layers)
    # 接缝保护：某句一旦删掉，下一句可能变成"这个才是…""承担另一套…"这种断头句。
    # 判据＝下一句以指代/转折/连接词开头。这类句子删了必然断链，直接从候选里剔除。
    SEAM = ("这", "那", "其", "该", "它", "他", "她", "所以", "因此", "但", "而", "若", "如果",
            "可以", "就", "也", "还", "却", "并", "从而", "于是", "最后", "结果")
    by_idx = {l["idx"]: l for l in layers}
    order = [l["idx"] for l in layers]
    guarded = set()
    for pos, l in enumerate(layers):
        if pos + 1 < len(layers):
            nxt = (layers[pos + 1].get("text") or "").lstrip()
            if nxt.startswith(SEAM):
                guarded.add(l["idx"])

    dropped = 0
    # 段内可删：非首、非尾、非 L1、无数字
    pool = []
    for r in runs:
        if len(r) < 3:
            continue
        for l in r[1:-1]:
            if l["layer"] == "L1" or re.search(r"\d", l["text"] or "") or l["idx"] in guarded:
                continue
            pool.append((len(r), l))
    pool.sort(key=lambda x: (-x[0], -x[1]["dur"]))
    for _rl, l in pool:
        if total <= target_sec:
            break
        if l["idx"] not in keep:
            continue
        keep.discard(l["idx"]); dropped += 1; total -= final_sec(l)
    # 第二轮：段内可删的都删完了还超，就只能合并"同一主题讲第二遍"的段
    if total > target_sec:
        seen_topic, dup_runs = set(), []
        for r in runs:
            counts = {}
            for l in r:
                for t in l["topics"]:
                    counts[t] = counts.get(t, 0) + 1
            prim = max(counts, key=counts.get) if counts else None
            if prim in seen_topic and len(r) >= 2:
                body = [l for l in r[1:]
                        if l["layer"] != "L1" and not re.search(r"\d", l["text"] or "")
                        and l["idx"] not in guarded]
                dup_runs.append((sum(final_sec(l) for l in body), prim, body))
            if prim:
                seen_topic.add(prim)
        dup_runs.sort(key=lambda x: -x[0])
        for _s, _prim, body in dup_runs:
            if total <= target_sec:
                break
            for l in body:
                if total <= target_sec:
                    break
                if l["idx"] in keep:
                    keep.discard(l["idx"]); dropped += 1; total -= final_sec(l)
    return keep, dict(dropped=dropped, shortfall=round(max(0.0, total - target_sec), 1),
                      runs=len(runs), dropped_sec=round(sum(final_sec(l) for l in layers
                                                             if l["idx"] not in keep), 1))


def _bigrams(t):
    t = _norm(t)
    return {t[i:i + 2] for i in range(len(t) - 1)} if len(t) > 2 else {t}


# 经营类口播的主题词典：用来发现"同一个论点讲了三遍"——这才是长片砍不动时最该看的东西
TOPIC_LEX = [
    ("客户信任", ["信任", "认可"]),
    ("成本账", ["成本", "耗材", "人工", "场地", "设备"]),
    ("利润结构", ["利润", "毛利", "亏", "贡献"]),
    ("现金流", ["现金流", "房租", "工资", "资金"]),
    ("医美转化", ["转化", "成交", "转介绍"]),
    ("到店频次", ["到店", "频次", "来4次", "次数"]),
    ("团队与分工", ["团队", "美容师", "咨询师", "医生", "岗位", "分工", "培训"]),
    ("合规资质", ["合规", "资质", "法律", "边界", "风险"]),
    ("客户认知", ["认知", "科普", "理解"]),
    ("模式本身", ["双美模式", "两套业务", "两种业务", "经营体系"]),
]


def _topics_of(text):
    n = _norm(text)
    return [t for t, kws in TOPIC_LEX if any(k in n for k in kws)]


def _layer_analysis(units, target_max, speed=1.0):
    """给每句打 L1-L4 分层标签并算删减预算。L1=论点骨架(必保) L2=支撑证据 L3=可删冗余 L4=枝节"""
    import difflib
    total = sum(u["dur"] for u in units)
    keys = ["所以", "因此", "关键是", "本质上", "最危险", "问题在", "不是", "而是", "为什么", "判断", "核心"]
    nums = ["元", "万", "%", "倍", "次", "个月", "年", "块", "条"]
    fills = ["顺便", "题外话", "扯远", "另外一个事", "说回来"]
    turns = ["第一", "第二", "第三", "接下来", "再说", "最后", "另外一个", "换个角度", "先说"]
    out, seen = [], []
    for u in units:
        n = _norm(u.get("text", ""))
        dur = max(0.1, u["dur"])
        cps = u.get("cps") or len(n) / dur
        layer, why = "L2", "支撑/展开"
        if any(k in n for k in keys):
            layer, why = "L1", "论点或因果句"
        if any(k in n for k in nums) and any(c.isdigit() for c in n):
            layer, why = ("L1" if layer == "L1" else "L2"), "含数字证据"
        if cps < 3.2 and dur > 6:
            layer, why = "L3", "语速慢且长，疑似拖沓"
        best, bo = 0.0, None
        for j, p in enumerate(seen):
            r = difflib.SequenceMatcher(None, n, p).ratio()
            if r > best:
                best, bo = r, j
        if best > 0.55 and len(n) > 8:
            layer, why = "L3", f"与第 {bo} 句字面重复 {best:.0%}"
        if any(k in n for k in fills):
            layer, why = "L4", "枝节/跑题"
        turn = next((k for k in turns if k in n), None)
        seen.append(n)
        out.append(dict(idx=u.get("idx"), layer=layer, why=why,
                        src_start=round(float(u.get("src_start", 0)), 3),
                        src_end=round(float(u.get("src_end", 0)), 3),
                        dur=round(dur, 2), chars=len(n), cps=round(cps, 1),
                        hl=_key_phrases(u.get("text", "")),
                        topics=_topics_of(u.get("text", "")),
                        turn=turn, dup=round(best, 2),
                        text=u.get("text", "")[:46]))
    # 主题聚合：同一个论点反复讲，才是长片砍不动的真正原因
    tops = {}
    for l in out:
        for t in l["topics"]:
            tops.setdefault(t, []).append(l)
    topics = [dict(topic=t, count=len(v), sec=round(sum(x["dur"] for x in v), 1),
                   share=round(sum(x["dur"] for x in v) / max(total, 1e-6), 3),
                   at=[x["src_start"] for x in v]) for t, v in tops.items()]
    topics.sort(key=lambda x: -x["sec"])
    # 注意：target_max 是"成片"秒数，原声要乘语速才可比——否则缺口会被高估
    allow_src = target_max * max(speed, 1e-6)
    budget = dict(source=round(total, 1), target_max=target_max, allow_src=round(allow_src, 1),
                  cut_need=round(max(0.0, total - allow_src), 1),
                  cut_ratio=round(max(0.0, total - allow_src) / max(total, 1e-6), 3),
                  counts={k: sum(1 for x in out if x["layer"] == k) for k in ("L1", "L2", "L3", "L4")},
                  topics=topics[:8])
    return out, budget


def _inject_emphasis(plan, gap_min=None, gap_max=6.0):
    """对 L1 论点段注入强调事件：
       · 段前 0.30s 定格留白（pause，成片秒数）
       · 本段人声 +1.5dB（gain）
       · 留白处配一次低频 impact（sfx，掩住静默、把注意力拉回来）
    只在"段起点落在 L1 句附近"时注入；两个强调点之间至少隔 gap_min 秒，
    避免整片都在"咚、咚、咚"，反而没有重点。"""
    units = plan.get("sentences") or []
    if not units or not plan.get("segments"):
        return []
    l1 = [u for u in units if u.get("layer") == "L1"]
    if not l1:
        return []
    if gap_min is None:
        gap_min = float(PLATFORM.get(plan.get("platform", "wechat"), {}).get("pace_window", 40))
    speed = plan.get("speed", 1.2)
    seg_starts = [s["src_start"] for s in plan["segments"] if not s.get("pause")]
    used, hits = [], []
    for u in l1:
        # 找离这句最近的段起点，容忍 1.2 秒（合并段后起点会略微偏移）
        cand = min(seg_starts, key=lambda x: abs(x - u["src_start"]), default=None)
        if cand is None or abs(cand - u["src_start"]) > 1.2:
            continue
        if any(abs(cand - x) < gap_max for x in used):
            continue
        if used and abs(cand - used[-1]) * 1.0 / speed < gap_min:
            continue
        used.append(cand)
        hits.append((cand, u))
    if not hits:
        return []
    new = []
    for s in plan["segments"]:
        if s.get("pause"):
            new.append(s); continue
        hit = next((u for st, u in hits if abs(st - s["src_start"]) < 0.02), None)
        if hit is not None:
            new.append(dict(pause=0.30, src_start=round(max(0.0, s["src_start"] - 0.04), 3),
                            src_end=round(s["src_start"], 3), sfx="impact"))
            new.append(dict(src_start=s["src_start"], src_end=s["src_end"], gain=1.5,
                            hl=_key_phrases(hit.get("text", ""))))
        else:
            new.append(s)
    plan["segments"] = new
    return [dict(src_start=round(st, 3), text=(u.get("text", "") or "")[:40],
                 hl=_key_phrases(u.get("text", ""))) for st, u in hits]


def _recalc(plan):
    sp = plan["speed"]
    tot = sum((s["src_end"] - s["src_start"]) / sp if not s.get("pause") else float(s["pause"])
              for s in plan["segments"])
    plan["kept_duration"] = round(sum((s["src_end"] - s["src_start"]) if not s.get("pause") else 0
                                     for s in plan["segments"]), 2)
    plan["est_final"] = round(tot, 2)
    return tot


def _finish_plan(plan, units, platform, a, out, md):
    """分层 → 时长预算 → 强调注入 → 落盘 + 人读报告"""
    target_max = a.target_max or platform["target_max"]
    layers, budget = _layer_analysis(units, target_max, plan.get('speed', 1.0))
    plan["layers"] = layers
    plan["budget"] = budget
    # 把 layer 写回 sentences，供 _inject_emphasis 使用（注入后再按 keep_sentences 决定是否落盘）
    for u, l in zip(units, layers):
        u["layer"] = l["layer"]
        u["hl"] = l.get("hl") or []
    prev_sents = plan.get("sentences")
    plan["sentences"] = units
    em = [] if a.no_emphasis else _inject_emphasis(plan)
    plan["emphasis"] = em
    plan["emphasis_count"] = len(em)
    plan["sentences"] = units if a.keep_sentences else (prev_sents or [])
    _recalc(plan)
    out.write_text(json.dumps(plan, ensure_ascii=False, indent=1))

    eff = sum(l["chars"] for l in layers) / max(1e-6, plan["est_final"])
    est_min = plan["est_final"] / 60
    lines = [f"# 切点方案 · {platform['name']}", "",
             f"- 原片 **{plan['source_duration'] / 60:.1f} 分钟** → 机械处理后 **{plan['kept_duration'] / 60:.1f} 分钟**"
             f" → 变速 ×{plan['speed']} 后 **{est_min:.1f} 分钟**",
             f"- 目标时长 **{target_max / 60:.0f} 分钟**；当前超出 **{max(0.0, plan['est_final'] - target_max):.0f} 秒**"
             f"（需再砍 {max(0.0, plan['est_final'] - target_max) / max(plan['est_final'], 1e-6):.0%}）",
             f"- 成片有效语速 **{eff:.1f} 字/秒** | 强调留白注入 **{plan['emphasis_count']} 处**", "",
             "## 分层预算（删什么、留什么）", "",
             "| 层 | 含义 | 句数 | 处理 |", "|---|---|---|---|",
             f"| L1 | 论点骨架 | {budget['counts']['L1']} | **一句不删** |",
             f"| L2 | 支撑/证据 | {budget['counts']['L2']} | 同类重复才删 |",
             f"| L3 | 冗余/拖沓 | {budget['counts']['L3']} | 优先删 |",
             f"| L4 | 枝节/跑题 | {budget['counts']['L4']} | 直接删 |", ""]
    if est_min > target_max / 60 + 0.5:
        lines += [f"> ⚠️ 超目标 {est_min - target_max / 60:.1f} 分钟。**先删 L3/L4，再删 L2 的重复项；L1 不动**。"
                  f"宁可让某一段讲得长一点，也不要砍掉一个论点。", ""]
    if budget["cut_ratio"] > 0.30:
        lines += [f"> 🔴 缺口 {budget['cut_ratio']:.0%}（要删 {budget['cut_need'] / 60:.1f} 分钟原声）。"
                  f"**这个量级已经不是「精简」，是「重写结构」**——硬删会把逻辑链砍断。三条可行路径：",
                  "> 1. **拆两集**：按主题切成上/下集（各 6-7 分钟），第 2 集片头做 30 秒前情回顾；",
                  "> 2. **接受长版**：只删本页标 L3/L4 的句子 + 提速，成片通常落在 9-11 分钟；",
                  "> 3. **重录**：同一主题按 8 分钟稿重讲一遍，比剪 14 分钟省时间。", ""]
    if plan.get("trim"):
        t = plan["trim"]
        lines += ["## 自动删减结果（保结构模式）", "",
                  f"- 删掉 **{t['dropped']} 句 / {t['dropped_sec'] / 60:.1f} 分钟**"
                  f"（保 L1 论点、保段首尾、保数字证据、保接缝）",
                  f"- 成片 **{plan['est_final'] / 60:.1f} 分钟** | 目标 {t['target'] / 60:.0f} 分钟"
                  f" | 仍差 **{t['shortfall']:.0f} 秒**", ""]
        if t["shortfall"] > 30:
            lines += ["> ⚠️ **删不下去了**：再删就会把论点的上下文删掉（自动保护已挡住）。",
                      "> 这不是脚本的问题，是原片信息量的问题——14 分钟的内容装不进 8 分钟。",
                      "> 要么**拆两集**，要么接受这个时长。**别硬压**。", ""]
    if budget.get("topics"):
        lines += ["## 主题重复分布（砍长片先看这张表）", "",
                  "| 主题 | 出现 | 累计 | 占全片 | 时间点 |", "|---|---|---|---|---|"]
        for t in budget["topics"]:
            at = " / ".join(f"{x / 60:.1f}′" for x in t["at"][:6])
            more = f" 等 {t['count']} 处" if t["count"] > 6 else ""
            lines.append(f"| {t['topic']} | {t['count']} 句 | {t['sec'] / 60:.1f} 分 | "
                         f"{t['share']:.0%} | {at}{more} |")
        lines += ["", "> 同一主题出现 3 次以上：**留最具体的那次（有数字/有案例），"
                  "其余压成一句过渡**。这是把 14 分钟压到 8 分钟的主要抓手，比逐句删更不伤结构。", ""]
    if eff > 7.4 and plan["platform"] == "wechat":
        lines += [f"> ⚠️ 语速 {eff:.1f} 字/秒对 B 端偏快（舒适区 5.5-7.2），建议 speed 降到 1.05-1.1", ""]
    if em:
        lines += ["## 强调事件（已注入 segments）", "",
                  "| 源起点 | 手法 | 高亮词 | 该句 |", "|---|---|---|---|"]
        for e in em:
            lines.append(f"| {e['src_start']:.1f}s | 定格 0.30s + 音量 +1.5dB + impact | "
                         f"{' / '.join(e.get('hl') or []) or '—'} | {e['text']} |")
        lines.append("")
    lines += ["## 逐句清单（AI 按层取舍）", "", "| # | 层 | 起点 | 时长 | 语速 | 高亮词 | 文本 | 备注 |", "|---|---|---|---|---|---|---|---|"]
    for l in layers:
        lines.append(f"| {l['idx']} | {l['layer']} | {l['src_start']:.1f} | {l['dur']:.1f}s | "
                     f"{l['cps']} | {' / '.join(l.get('hl') or []) or '—'} | {l['text']} | {l['why']} |")
    lines += ["", "**下一步**：编辑 cutplan.json 的 segments（按层取舍、可重排），补 subtitles/cards/banners/meta，",
              "然后跑 `pace` 查节奏黑洞 → `graphics` → `render`。"]
    md.write_text("\n".join(lines))
    return plan


def cmd_plan(a):
    data = json.loads(Path(a.words).read_text())
    platform = PLATFORM[a.platform]
    out = Path(a.out) if a.out else Path(a.work) / "cutplan.json"
    md = Path(a.out).with_suffix(".md") if a.out else Path(a.work) / "cutplan.md"
    has_words = bool(data.get("words"))

    if not has_words:
        sents = data.get("sentences") or data.get("segments") or []
        if not sents:
            raise RuntimeError("输入既没有 words 也没有 sentences/segments")
        units = [dict(idx=i, src_start=round(s["start"], 3), src_end=round(s["end"], 3),
                      dur=round(s["end"] - s["start"], 2),
                      chars=len(_norm(s.get("text", ""))),
                      cps=round(len(_norm(s.get("text", ""))) / max(0.1, s["end"] - s["start"]), 1),
                      text=s.get("text", "")) for i, s in enumerate(sents)]
        plan = dict(platform=a.platform, platform_name=platform["name"], speed=a.speed,
                    source_duration=data.get("duration", sents[-1]["end"]), mode="sentence",
                    kept_duration=0, est_final=0,
                    segments=[dict(src_start=u["src_start"], src_end=u["src_end"]) for u in units],
                    sentences=units if a.keep_sentences else [],
                    dropped=[],
                    subtitles=[] if a.no_subs else _split_long_subs(units, max_chars=22),
                    cards=[], banners=[],
                    meta=dict(topic="", kicker="", line1="", line2="", question1="", question2="", titles=[]))
        if a.auto_trim:
            tgt = a.target_max or platform["target_max"]
            pre_layers, _b = _layer_analysis(units, tgt, a.speed)
            keep_idx, stat = _auto_trim(pre_layers, tgt, a.speed)
            units = [u for u in units if u["idx"] in keep_idx]
            plan["trim"] = stat
            plan["trim"]["target"] = tgt
            plan["segments"] = [dict(src_start=u["src_start"], src_end=u["src_end"]) for u in units]
            if not a.no_subs:
                plan["subtitles"] = _split_long_subs(units, max_chars=22)
        _finish_plan(plan, units, platform, a, out, md)
        print(json.dumps(dict(ok=True, mode="sentence", plan=str(out), report=str(md),
                              sentences=len(units), est_final=plan["est_final"],
                              budget=plan["budget"], emphasis=plan["emphasis_count"]),
                         ensure_ascii=False, indent=2))
        return

    # ---- 词级模式 ----
    words = data["words"]
    for i, w in enumerate(words):
        w["i"] = i
        nw = _norm(w["w"])
        w["_drop"] = False
        w["_why"] = ""
        if nw in FILLERS:
            nxt = _norm(words[i + 1]["w"]) if i + 1 < len(words) else ""
            prev = _norm(words[i - 1]["w"]) if i > 0 else ""
            if nxt and prev:
                w["_drop"], w["_why"] = True, "语气词"
        for ph in FILLER_PHRASES:
            if nw == _norm(ph):
                w["_drop"], w["_why"] = True, "口头禅"

    for i in range(len(words) - 1):
        if _norm(words[i]["w"]) and _norm(words[i]["w"]) == _norm(words[i + 1]["w"]):
            words[i + 1]["_drop"], words[i + 1]["_why"] = True, "重复"

    pad = 0.02
    kept = [w for w in words if not w["_drop"]]
    segs, cur = [], None
    for w in kept:
        s, e = w["start"] - pad, w["end"] + pad
        if cur is None:
            cur = [s, e]
        elif s - cur[1] <= a.merge_gap:
            cur[1] = max(cur[1], e)
        else:
            segs.append(cur); cur = [s, e]
    if cur:
        segs.append(cur)

    tightened = [dict(src_start=round(max(0.0, s), 3), src_end=round(min(data["duration"], e), 3))
                 for s, e in segs]
    plan = dict(platform=a.platform, platform_name=platform["name"], speed=a.speed,
                source_duration=data["duration"], mode="word", kept_duration=0, est_final=0,
                segments=tightened,
                dropped=[dict(t=round(w["start"], 2), w=w["w"], why=w["_why"]) for w in words if w["_drop"]],
                subtitles=_auto_subs(data, kept, a.speed) if not a.no_subs else [],
                cards=[], banners=[],
                meta=dict(topic="", kicker="", line1="", line2="", question1="", question2="", titles=[]))
    units = [dict(idx=i, src_start=s["src_start"], src_end=s["src_end"],
                  dur=round(s["src_end"] - s["src_start"], 2),
                  chars=len(_norm(s["text"])), cps=round(len(_norm(s["text"])) / max(0.1, s["src_end"] - s["src_start"]), 1),
                  text=s["text"]) for i, s in enumerate(plan["subtitles"])]
    _finish_plan(plan, units, platform, a, out, md)
    print(json.dumps(dict(ok=True, mode="word", plan=str(out), report=str(md),
                          est_final=plan["est_final"], dropped=len(plan["dropped"]),
                          segments=len(plan["segments"]), budget=plan["budget"],
                          emphasis=plan["emphasis_count"]), ensure_ascii=False, indent=2))

def _text_in_range(kept_words, s, e):
    return "".join(w["w"] for w in kept_words if w["start"] >= s - 0.05 and w["end"] <= e + 0.05)


def _split_long_subs(units, max_chars=22):
    """句级转录没有词级时间戳，只能整句当一条字幕。
    超过 max_chars 的句子按标点/长度等分时间轴切开，避免一条字幕占满 3 行。"""
    subs = []
    for u in units:
        text = (u.get("text") or "").strip()
        if not text:
            continue
        s0, s1 = float(u["src_start"]), float(u["src_end"])
        n = len(_norm(text))
        if n <= max_chars or n < 4:
            subs.append(dict(src_start=round(s0, 3), src_end=round(s1, 3), text=text))
            continue
        parts = [p for p in re.split(r"(?<=[，。！？、；：,.!?;:])", text) if p.strip()]
        if len(parts) <= 1:
            parts = [text[i:i + max_chars] for i in range(0, len(text), max_chars)]
        # 贪心合并短句到 max_chars
        merged, buf = [], ""
        for p in parts:
            if len(_norm(buf + p)) <= max_chars or not buf:
                buf += p
            else:
                merged.append(buf); buf = p
        if buf:
            merged.append(buf)
        # 尾巴只剩一两个字（如"吗？"）并回上一条，别让它单独闪 0.2 秒
        if len(merged) > 1 and len(_norm(merged[-1])) < 4:
            merged[-2] += merged[-1]; merged.pop()
        total = sum(len(_norm(m)) for m in merged) or 1
        t = s0
        for m in merged:
            d = (s1 - s0) * len(_norm(m)) / total
            subs.append(dict(src_start=round(t, 3), src_end=round(min(s1, t + d), 3), text=m.strip()))
            t += d
    return subs


def _auto_subs(data, kept, speed):
    subs, buf, s0 = [], [], None
    for w in kept:
        if s0 is None:
            s0 = w["start"]
        buf.append(w)
        t = "".join(x["w"] for x in buf)
        end_of_sentence = bool(re.search(r"[。！？!?]$", w["w"]))
        if end_of_sentence or len(_norm(t)) >= 18:
            subs.append(dict(src_start=round(s0, 3), src_end=round(w["end"], 3),
                             text=t.strip(), speed=speed))
            buf, s0 = [], None
    if buf:
        subs.append(dict(src_start=round(s0, 3), src_end=round(buf[-1]["end"], 3),
                         text="".join(x["w"] for x in buf).strip(), speed=speed))
    return subs


# ---------------- timeline 映射 ----------------
def build_timeline(plan):
    """源时间 → 成片时间（已变速）。pause 段是定格/留白，不参与变速。"""
    speed = plan["speed"]
    t = 0.0
    segs = []
    for s in plan["segments"]:
        if s.get("pause"):
            d = float(s["pause"])
            segs.append(dict(pause=d, src_start=s.get("src_start"), src_end=s.get("src_end"),
                             out_start=round(t, 3), out_end=round(t + d, 3),
                             gain=s.get("gain")))
            t += d
        else:
            d = s["src_end"] - s["src_start"]
            segs.append(dict(src_start=s["src_start"], src_end=s["src_end"],
                             out_start=round(t, 3), out_end=round(t + d / speed, 3),
                             gain=s.get("gain")))
            t += d / speed
    for k in ("subtitles", "cards", "banners"):
        for item in plan.get(k, []):
            if "src_start" in item and item.get("out_start") is None:
                item["out_start"], item["out_end"] = map_src(item["src_start"], item["src_end"], segs, speed)
    return segs, round(t, 3)


def map_src(s, e, segs, speed):
    """把源时间区间映射到成片时间区间。
    边界点要区分"起点"和"终点"：某个源时间既是一段的结尾、又是下一段的开头时，
    中间可能插着留白（pause）。起点必须落到后一段（含留白之后），终点落到前一段，
    否则字幕会提前 pause 那么久出现。"""
    real = [g for g in segs if not g.get("pause")]

    def one(x, is_start=False):
        if is_start:      # 先认"正好是某段起点"，这样跳过前面插入的留白
            for g in real:
                if abs(x - g["src_start"]) <= 1e-3:
                    return g["out_start"]
        for g in real:
            if g["src_start"] - 0.05 <= x <= g["src_end"] + 0.05:
                rel = min(max(x - g["src_start"], 0), g["src_end"] - g["src_start"])
                return g["out_start"] + rel / speed
        best, bd = 0.0, 1e9
        for g in real:
            d = min(abs(x - g["src_start"]), abs(x - g["src_end"]))
            if d < bd:
                bd, best = d, (g["out_start"] if abs(x - g["src_start"]) < abs(x - g["src_end"]) else g["out_end"])
        return best
    return round(one(s, True), 3), round(one(e, False), 3)


# ---------------- pace（节奏黑洞检测） ----------------
def _final_events(plan, segs, speed):
    """成片时间轴上的"注意力事件"：章节卡、金句条、强调留白。"""
    ev = []
    for c in plan.get("cards", []):
        if c.get("out_start") is None:
            c["out_start"], c["out_end"] = map_src(c["src_start"], c["src_end"], segs, speed)
        ev.append(dict(t=c["out_start"], kind="card", label=(c.get("kicker") or "章节卡")))
    for b in plan.get("banners", []):
        if b.get("out_start") is None:
            b["out_start"], b["out_end"] = map_src(b["src_start"], b["src_end"], segs, speed)
        ev.append(dict(t=b["out_start"], kind="banner", label=(b.get("main") or "金句条")))
    for g in segs:
        if g.get("pause"):
            ev.append(dict(t=g["out_start"], kind="pause", label="强调留白"))
    for s in (plan.get("subtitles") or plan.get("sentences") or []):
        if s.get("out_start") is None and "src_start" in s:
            s["out_start"], s["out_end"] = map_src(s["src_start"], s["src_end"], segs, speed)
    return sorted(ev, key=lambda x: x["t"])


def _window_text(subs, w0, w1):
    return "".join(s.get("text", "") for s in subs
                   if s.get("out_end", 0) > w0 and s.get("out_start", 0) < w1)


def cmd_pace(a):
    """扫"节奏黑洞"：某段成片里长时间没有任何视觉/听觉事件，观众就会走。
    只诊断、不改方案——改不改由人决定。"""
    plan = json.loads(Path(a.plan).read_text())
    segs, total = build_timeline(plan)
    pt = PLATFORM.get(plan.get("platform", "wechat"), PLATFORM["wechat"])
    win = a.window or pt["pace_window"]
    need = a.min_events or pt["min_events_per_window"]
    ev = _final_events(plan, segs, plan["speed"])
    subs = plan.get("subtitles") or plan.get("sentences") or []

    rows = []
    n = max(1, math.ceil(total / win))
    for i in range(n):
        w0, w1 = round(i * win, 2), round(min(total, (i + 1) * win), 2)
        if w1 - w0 < 1.0:
            continue
        inside = [e for e in ev if w0 <= e["t"] < w1]
        txt = _window_text(subs, w0, w1)
        chars = len(_norm(txt))
        cps = chars / max(0.1, w1 - w0)
        rows.append(dict(w0=w0, w1=w1, events=len(inside), kinds=[e["kind"] for e in inside],
                         cps=round(cps, 1), chars=chars, sample=txt[:38],
                         hole=len(inside) < need))

    holes, cur = [], None
    for r in rows:
        if r["hole"]:
            cur = r if cur is None else dict(w0=cur["w0"], w1=r["w1"], events=cur["events"] + r["events"],
                                             kinds=cur["kinds"] + r["kinds"],
                                             cps=round((cur["chars"] + r["chars"]) / max(0.1, r["w1"] - cur["w0"]), 1),
                                             chars=cur["chars"] + r["chars"],
                                             sample=cur["sample"] or r["sample"], hole=True)
        elif cur:
            holes.append(cur); cur = None
    if cur:
        holes.append(cur)
    for h in holes:
        k = set(h["kinds"])
        if h["cps"] < 5.0:
            h["fix"] = "先删冗余句（拖沓是根因），再考虑加卡"
        elif h["cps"] > 8.2:
            h["fix"] = "语速过密，插 1 条金句条做呼吸"
        elif "card" not in k and "banner" not in k:
            h["fix"] = "插章节卡/图示，或在该段最强判断句前加 0.3s 定格"
        elif "pause" not in k:
            h["fix"] = "有图无声，补一处强调留白（定格 + impact）"
        else:
            h["fix"] = "事件偏少但已有卡，可再补一条金句条"

    out_md = Path(a.plan).parent / "pace.md"
    lines = [f"# 节奏体检 · {pt['name']}", "",
             f"- 成片时长 **{total / 60:.1f} 分钟**｜窗口 {win:.0f}s｜每窗口至少 {need} 个事件",
             f"- 总计 **{len(rows)}** 个窗口，其中 **{len(holes)}** 处疑似黑洞", ""]
    if holes:
        lines += ["| 成片区间 | 事件数 | 已有什么 | 语速 | 该段内容 | 建议 |", "|---|---|---|---|---|---|"]
        for h in holes:
            lines.append(f"| {h['w0']:.0f}-{h['w1']:.0f}s | {h['events']} | "
                         f"{'/'.join(h['kinds']) or '无'} | {h['cps']} 字/秒 | {h['sample']} | {h['fix']} |")
    else:
        lines.append("✅ 没有节奏黑洞，事件密度达标。")
    lines += ["", "> 判定口径：事件 = 章节卡切换 / 金句条出现 / 强调留白。字幕换行不算事件（太密，无意义）。"]
    out_md.write_text("\n".join(lines))
    print(json.dumps(dict(ok=True, total=round(total, 2), window=win, need=need,
                          holes=len(holes), detail=holes, report=str(out_md)),
                     ensure_ascii=False, indent=2))


# ---------------- emphasis（强调事件规划） ----------------
_STRONG = ["不是", "而是", "本质上", "关键", "真正的", "最危险", "我告诉你", "记住",
           "反过来", "结论", "一句话", "问题就在", "核心是", "别再", "千万别"]
_TURNS = ["第一", "第二", "第三", "接下来", "再说", "最后", "另外一个", "换个角度", "先说"]


def cmd_emphasis(a):
    """挑出值得强调的句子，给出"用什么手法强调"的方案。
    默认只出方案；--apply 才写回 cutplan（定格/音量/音效），--apply-banners 连金句条一起写。"""
    plan = json.loads(Path(a.plan).read_text())
    segs, total = build_timeline(plan)
    pt = PLATFORM.get(plan.get("platform", "wechat"), PLATFORM["wechat"])
    gap = a.gap or pt["pace_window"]
    units = plan.get("sentences") or plan.get("layers") or []
    if not units:
        raise RuntimeError("plan 里没有 sentences/layers，先跑 plan --keep-sentences")

    existing = [g["out_start"] for g in segs if g.get("pause")]
    picked, last_t = [], -1e9
    for u in units:
        text = u.get("text") or ""
        n = _norm(text)
        if len(n) < 8:
            continue
        score, why = 0, []
        if u.get("layer") == "L1":
            score += 3; why.append("论点句")
        if _HL_NUM.search(text):
            score += 2; why.append("含数字")
        if any(k in text for k in _STRONG):
            score += 3; why.append("金句式")
        if 12 <= len(n) <= 32:
            score += 2; why.append("长度适合上条")
        if len(n) > 44:
            score -= 2; why.append("过长")
        if score < 4:
            continue
        os_, _oe = map_src(u.get("src_start", 0), u.get("src_end", 0), segs, plan["speed"])
        if os_ < 1.5:          # 片头不插定格：观众刚进来就静止 = 划走
            continue
        if os_ - last_t < gap:
            continue
        if any(abs(os_ - e) < 3.0 for e in existing):
            continue
        last_t = os_
        hl = u.get("hl") or _key_phrases(text)
        turn = next((k for k in _TURNS if k in text), None)
        picked.append(dict(src_start=u.get("src_start"), src_end=u.get("src_end"),
                           out_start=os_, score=score, why=why, hl=hl, text=text,
                           gain=1.5, sfx=("sub" if _HL_NUM.search(text) else "impact"),
                           banner=(text if len(n) <= 14 else (hl[0] if hl else None)),
                           card=turn))

    if a.apply:
        new = []
        for s in plan["segments"]:
            if s.get("pause"):
                new.append(s); continue
            hit = next((p for p in picked if abs(p["src_start"] - s["src_start"]) < 0.02), None)
            if hit:
                new.append(dict(pause=0.30, src_start=round(max(0.0, s["src_start"] - 0.04), 3),
                                src_end=round(s["src_start"], 3), sfx=hit["sfx"]))
                new.append(dict(src_start=s["src_start"], src_end=s["src_end"],
                                gain=hit["gain"], hl=hit["hl"]))
            else:
                new.append(s)
        plan["segments"] = new
        if a.apply_banners:
            have = {(b.get("main") or "") for b in plan.get("banners", [])}
            for p in picked:
                if p["banner"] and p["banner"] not in have:
                    plan["banners"].append(dict(src_start=p["src_start"],
                                                src_end=round(p["src_start"] + 6.0, 3),
                                                main=p["banner"], sub="", draft=True))
                    have.add(p["banner"])
        plan["emphasis"] = [dict(src_start=p["src_start"], text=p["text"][:40],
                                 hl=p["hl"], gain=p["gain"], sfx=p["sfx"]) for p in picked]
        plan["emphasis_count"] = len(picked)
        _recalc(plan)
        Path(a.plan).write_text(json.dumps(plan, ensure_ascii=False, indent=1))

    out_md = Path(a.plan).parent / "emphasis.md"
    lines = [f"# 强调方案 · {pt['name']}", "",
             f"- 成片 {total / 60:.1f} 分钟｜最小间隔 {gap:.0f}s｜共 **{len(picked)}** 处",
             f"- 已写入方案：{'是' if a.apply else '否（加 --apply 才写回）'}", "",
             "| 成片位置 | 手法 | 高亮词 | 分数 | 理由 | 该句 |", "|---|---|---|---|---|---|"]
    for p in picked:
        lines.append(f"| {p['out_start']:.0f}s | 定格+音量+{p['sfx']}"
                     f"{' + 金句条' if p['banner'] and a.apply_banners else ''}"
                     f"{' + 章节卡' if p['card'] else ''} | "
                     f"{' / '.join(p['hl']) or '—'} | {p['score']} | {'、'.join(p['why'])} | {p['text'][:34]} |")
    if not picked:
        lines.append("| — | — | — | — | — | 本片没有明显强调点，保持原节奏 |")
    lines += ["", "> 强调三件套：**定格留白（听得见停顿）+ 音量推高（听得见力度）+ 音效/图卡（看得见变化）**。",
              "> 密度上限 = 每 {:.0f} 秒最多 1 处，超过就变成噪音，反而没有重点。".format(gap)]
    out_md.write_text("\n".join(lines))
    print(json.dumps(dict(ok=True, total=round(total, 2), gap=gap, applied=bool(a.apply),
                          count=len(picked), plan=str(a.plan), report=str(out_md),
                          picks=picked), ensure_ascii=False, indent=2))


# ---------------- graphics ----------------
def _font(size, bold=True):
    from PIL import ImageFont
    for p in (FONT, FONT_FALLBACK):
        if os.path.exists(p):
            return ImageFont.truetype(p, size, index=2 if bold else 0)
    raise RuntimeError("找不到中文字体")


def _wrap(draw, text, font, max_w):
    lines, cur = [], ""
    for ch in text:
        if draw.textlength(cur + ch, font=font) > max_w and cur:
            lines.append(cur); cur = ch
        else:
            cur += ch
    if cur:
        lines.append(cur)
    return lines


def _hl_flags(text, hl):
    """标出每个字是否要染金色。hl 是按原文出现的子串列表。"""
    flags = [False] * len(text)
    for h in (hl or []):
        if not h:
            continue
        i, start = text.find(h), 0
        while i >= 0:
            for j in range(i, min(len(text), i + len(h))):
                flags[j] = True
            start = i + len(h)
            i = text.find(h, start)
    return flags


def _fit_lines(d, text, max_w, fs0, fs_min=48, max_lines=2):
    """先缩字号凑两行；缩到 fs_min 还超就允许三行。
    绝不截断文字——听得到就必须看得见，丢字比字小严重得多。"""
    fs = fs0
    while fs >= fs_min:
        font = _font(fs, True)
        lines = _wrap(d, text, font, max_w)
        if len(lines) <= max_lines:
            return font, lines, fs
        fs -= 2
    font = _font(fs_min, True)
    return font, _wrap(d, text, font, max_w)[:3], fs_min


def _draw_sub_layer(img, text, spec, hl=None):
    from PIL import ImageDraw
    d = ImageDraw.Draw(img)
    y0, y1 = spec["sub_y0"], spec["sub_y1"]
    d.rectangle([0, y0, W, y1], fill=spec["sub_box"])
    d.rectangle([0, y0, W, y0 + spec["sub_gold_line"]], fill=BRAND["gold"])
    font, lines, fs = _fit_lines(d, text, W - 92, spec["sub_font"])
    # 避免末行只剩 1-2 字（寡妇行）：从上一行末尾挪 1-2 字下来
    if len(lines) == 2 and len(_norm(lines[1])) <= 2 and len(_norm(lines[0])) > 3:
        move = 2 if len(_norm(lines[0])) > 6 else 1
        lines[1] = lines[0][-move:] + lines[1]
        lines[0] = lines[0][:-move]
    flags = _hl_flags(text, hl) if BRAND.get("hl_on") else [False] * len(text)
    lh = int(fs * 1.28)
    total_h = lh * len(lines)
    ty = y0 + max(8, ((y1 - y0) - total_h) // 2)
    pos = 0
    for ln in lines:
        seg = flags[pos:pos + len(ln)]
        pos += len(ln)
        gold = BRAND["hl"] + (255,)
        if not any(seg):
            wd = d.textlength(ln, font=font)
            d.text(((W - wd) / 2, ty), ln, font=font, fill=(255, 255, 255, 255),
                   stroke_width=2, stroke_fill=(0, 0, 0, 90))
        else:
            # 有高亮词：逐字排版，保证染色位置精确
            adv = [d.textlength(ch, font=font) for ch in ln]
            x = (W - sum(adv)) / 2
            for ch, g in zip(ln, seg):
                d.text((x, ty), ch, font=font, fill=gold if g else (255, 255, 255, 255),
                       stroke_width=2, stroke_fill=(0, 0, 0, 90))
                x += d.textlength(ch, font=font)
        ty += lh


def _draw_progress(img, idx, total):
    """右上角章节进度标：02 / 04 + 一排小节条。idx 从 1 开始。"""
    if not BRAND.get("progress_on") or total < 2 or idx < 1:
        return
    from PIL import ImageDraw
    d = ImageDraw.Draw(img)
    fs = 32
    f_b, f_r = _font(fs, True), _font(fs, False)
    cur, rest = f"{idx:02d}", f" / {total:02d}"
    w1, w2 = d.textlength(cur, font=f_b), d.textlength(rest, font=f_r)
    xr, y = W - 72, 204
    x0 = xr - (w1 + w2)
    d.text((x0, y), cur, font=f_b, fill=BRAND["gold2"] + (255,),
           stroke_width=2, stroke_fill=(0, 0, 0, 120))
    d.text((x0 + w1, y + 2), rest, font=f_r, fill=BRAND["dim"] + (255,),
           stroke_width=2, stroke_fill=(0, 0, 0, 100))
    bw, gap, by = 9, 7, y + 54
    bx = xr - (bw + gap) * total + gap
    dim = (58, 82, 74)   # 未到达的条也要有存在感，但明显弱于金色
    for i in range(total):
        on = i < idx
        h = 28 if i == idx - 1 else 16
        c = BRAND["gold"] if i == idx - 1 else (BRAND["mute"] if on else dim)
        d.rectangle([bx + i * (bw + gap), by + (28 - h), bx + i * (bw + gap) + bw, by + 28],
                    fill=c + (255,))


def _draw_chapter(img, item):
    from PIL import ImageDraw, ImageFilter
    d = ImageDraw.Draw(img)
    top = BRAND["bg_top"]; btm = BRAND["bg_btm"]
    for y in range(H):
        t = y / (H - 1)
        c = tuple(int(a + (b - a) * t) for a, b in zip(top, btm))
        d.line([(0, y), (W, y)], fill=c + (255,))
    g = BRAND["gold"]
    d.rectangle([96, 120, 102, 176], fill=g)
    _spaced(d, (132, 120), "李刚只讲真话", _font(34, False), BRAND["dim"] + (255,), 6)
    d.rectangle([96, 600, 184, 606], fill=g)
    if item.get("kicker"):
        _spaced(d, (96, 646), item["kicker"], _font(40, False), g + (255,), 7)
    y = 740
    for i, ln in enumerate(item.get("lines", [])):
        d.text((96, y), ln, font=_font(104, True),
               fill=(BRAND["gold2"] + (255,)) if i == len(item["lines"]) - 1 and len(item["lines"]) > 1
               else (BRAND["cream"] + (255,)))
        y += 150
    if item.get("sub"):
        d.text((96, y + 18), item["sub"], font=_font(46, False), fill=BRAND["mute"] + (255,))
    _spaced(d, (96, 1720), "李刚只讲真话 · 医美经营", _font(28, False), BRAND["dim"] + (255,), 4)


def _draw_banner(img, item):
    from PIL import Image, ImageDraw, ImageFilter
    d = ImageDraw.Draw(img)
    bw, bh, x, y = 980, 132, 50, 55
    sh = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(sh).rounded_rectangle([x + 10, y + 12, x + bw - 10, y + bh - 6], radius=20, fill=(0, 0, 0, 120))
    img.alpha_composite(sh.filter(ImageFilter.GaussianBlur(10)))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([x + 10, y + 2, x + bw - 10, y + bh - 14], radius=18, fill=(7, 24, 20, 222))
    d.rectangle([x + 38, y + 34, x + 44, y + bh - 46], fill=BRAND["gold"])
    d.text((x + 70, y + 30), item["main"], font=_font(44, True), fill=(255, 255, 255, 255))
    if item.get("sub"):
        f2 = _font(31, False)
        wd = d.textlength(item["sub"], font=f2)
        d.text((x + bw - 50 - wd, y + 40), item["sub"], font=f2, fill=BRAND["mute"] + (255,))


def _spaced(d, xy, text, font, fill, sp=8):
    x, y = xy
    for ch in text:
        d.text((x, y), ch, font=font, fill=fill)
        x += d.textlength(ch, font=font) + sp


def cmd_graphics(a):
    from PIL import Image
    plan = json.loads(Path(a.plan).read_text())
    segs, total = build_timeline(plan)
    speed = plan["speed"]

    events = []   # (start, end, kind, payload)
    for s in plan.get("subtitles", []):
        if s.get("out_start") is None:
            s["out_start"], s["out_end"] = map_src(s["src_start"], s["src_end"], segs, speed)
        events.append([s["out_start"], s["out_end"], "sub", s])
    for c in plan.get("cards", []):
        if c.get("out_start") is None:
            c["out_start"], c["out_end"] = map_src(c["src_start"], c["src_end"], segs, speed)
        # 章节卡只该"闪一下"就交回人像+字幕。给整段都盖卡会让观众长时间看不到字幕
        hold = float(c.get("hold", 0) or 0) or a.card_max
        events.append([c["out_start"], min(c["out_end"], c["out_start"] + hold), "card", c])
    for b in plan.get("banners", []):
        if b.get("out_start") is None:
            b["out_start"], b["out_end"] = map_src(b["src_start"], b["src_end"], segs, speed)
        events.append([b["out_start"], b["out_end"], "banner", b])
    events.sort(key=lambda x: x[0])

    # 留白段没有字幕 → 字幕条会消失，原片自己烧的字幕就透出来了。
    # 用"上一句"顶住这 0.3 秒：定格 + 字幕不动 + 音效，才像强调，不像卡顿。
    subs_sorted = sorted(((s.get("out_start", 0), s.get("out_end", 0), s)
                          for s in plan.get("subtitles", [])), key=lambda x: x[0])
    for g in segs:
        if not g.get("pause"):
            continue
        prev = None
        for st, en, s in subs_sorted:
            if en <= g["out_start"] + 1e-3:
                prev = s
        events.append([g["out_start"], g["out_end"], "sub", dict(prev or {"text": ""})])
    events.sort(key=lambda x: x[0])

    # 生成"状态帧"：每个变化点一张 1080×1920 RGBA
    frames, t = [], 0.0
    capacities = []
    for st, en, kind, payload in events:
        gaps = [g for g in [(st, en)] if en > st]
        capacities.append((st, en, kind, payload))
    # 采样：只在事件起止点切状态
    points = sorted({0.0, total} | {round(x[0], 3) for x in events} | {round(x[1], 3) for x in events})
    card_starts = sorted(float(c.get("out_start", 0)) for c in plan.get("cards", []))

    def chap_idx(t0):
        return max(1, sum(1 for x in card_starts if x <= t0 + 1e-6))
    outdir = Path(a.out)
    if outdir.exists():
        shutil.rmtree(outdir)
    outdir.mkdir(parents=True, exist_ok=True)

    idx = 0
    png_list = []
    for i in range(len(points) - 1):
        p0, p1 = points[i], points[i + 1]
        if p1 - p0 < 0.02:
            continue
        img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        active = [(k, pl) for (st, en, k, pl) in capacities if st <= p0 + 1e-6 and en >= p1 - 1e-6]
        card = next((pl for k, pl in active if k == "card"), None)
        if card:
            _draw_chapter(img, card)
        else:
            has_sub = False
            for k, pl in active:
                if k == "sub":
                    _draw_sub_layer(img, pl.get("text", ""), BRAND,
                                    pl.get("hl") or _key_phrases(pl.get("text", "")))
                    has_sub = True
                elif k == "banner":
                    _draw_banner(img, pl)
            if not has_sub:
                # 字幕条常驻：任何没字幕的瞬间都不能留缺口，否则原片烧的字幕会透上来
                _draw_sub_layer(img, "", BRAND)
        _draw_progress(img, chap_idx(p0), len(card_starts))
        fp = outdir / f"g{idx:05d}.png"
        img.save(fp)
        png_list.append((fp, round(p1 - p0, 3)))
        idx += 1

    # 连续相同内容可合并（简单哈希去重）
    dedup = []
    prev = None
    for fp, d in png_list:
        h = fp.stat().st_size
        if dedup and dedup[-1][2] == h and fp.read_bytes() == Path(dedup[-1][0]).read_bytes():
            dedup[-1][1] = round(dedup[-1][1] + d, 3)
        else:
            dedup.append([str(fp.resolve()), d, h])
    for old, _d, _h in dedup:
        pass

    # concat 列表
    listfile = outdir / "list.txt"
    with open(listfile, "w") as f:
        for fp, d, _h in dedup:
            f.write(f"file '{fp}'\nduration {d}\n")
        f.write(f"file '{dedup[-1][0]}'\n")

    layer = Path(a.plan).parent / "graphics.mov"
    r = sh(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(listfile),
            "-vsync", "vfr", "-c:v", "qtrle", "-pix_fmt", "argb", str(layer)])
    if r.returncode != 0:
        raise RuntimeError(r.stderr[:500])
    print(json.dumps(dict(ok=True, layer=str(layer), total=total,
                          frames=len(dedup),
                          size_mb=round(layer.stat().st_size / 1e6, 1)), ensure_ascii=False, indent=2))


# ---------------- render ----------------
BEAUTY = {
    "light": "bilateral=sigmaS=6:sigmaR=0.05,eq=brightness=0.015:contrast=1.03:saturation=1.02,unsharp=5:5:0.65:5:5:0.3",
    "medium": "bilateral=sigmaS=10:sigmaR=0.07,eq=brightness=0.018:contrast=1.03:saturation=1.02,unsharp=5:5:0.55:5:5:0.25",
    "strong": "bilateral=sigmaS=18:sigmaR=0.12,eq=brightness=0.025:contrast=1.04:saturation=1.03:gamma=0.99,unsharp=5:5:0.35:5:5:0",
}


def cmd_render(a):
    plan = json.loads(Path(a.plan).read_text())
    segs, total = build_timeline(plan)
    speed = plan["speed"]
    beauty = BEAUTY[a.beauty]
    work = Path(a.plan).parent
    layer = work / "graphics.mov"

    # 音轨参数跟源片对齐：留白段用 anullsrc，声道/采样率不一致会让 concat 直接报错
    info = ffprobe_json(a.video)
    ast = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
    ar = int(ast.get("sample_rate", 44100)) if ast else 44100
    ach = int(ast.get("channels", 2)) if ast else 2
    acl = "mono" if ach == 1 else "stereo"

    # 1) 每段 trim + 美颜 → 分片（pause 段改走定格）
    parts = []
    for i, s in enumerate(segs):
        p = work / f"p{i:03d}.mp4"
        vf = (f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
              f"fps=30,setsar=1,{beauty}")
        if s.get("pause"):
            # 定格留白：抽一帧铺满 pause×speed 的原始时长，再由全局变速压回 pause 秒
            raw = round(float(s["pause"]) * speed, 3)
            fp = work / f"freeze{i:03d}.png"
            r = sh(["ffmpeg", "-y", "-v", "error", "-ss", f"{s['src_start']:.3f}",
                    "-i", a.video, "-frames:v", "1", "-vf", vf, str(fp)])
            if r.returncode != 0 or not fp.exists():
                raise RuntimeError(f"定格抽帧 {i} 失败: {r.stderr[:300]}")
            r = sh(["ffmpeg", "-y", "-v", "error", "-loop", "1", "-i", str(fp),
                    "-f", "lavfi", "-i", f"anullsrc=r={ar}:cl={acl}",
                    "-t", f"{raw:.3f}",
                    "-vf", "fps=30,setsar=1,format=yuv420p",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                    "-c:a", "pcm_s16le", str(p)])
            if r.returncode != 0:
                raise RuntimeError(f"定格段 {i} 失败: {r.stderr[:300]}")
            parts.append(p)
            continue
        af = "highpass=f=85,afftdn=nr=8:nf=-42,deesser=i=0.35,afade=t=in:st=0:d=0.012"
        d = s["src_end"] - s["src_start"]
        af += f",afade=t=out:st={max(0, d-0.02):.3f}:d=0.02"
        g = s.get("gain")
        if g:
            af += f",volume={float(g):+.2f}dB"
        r = sh(["ffmpeg", "-y", "-v", "error", "-ss", f"{s['src_start']:.3f}",
                "-t", f"{d:.3f}", "-i", a.video,
                "-vf", vf, "-af", af,
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                "-c:a", "pcm_s16le", str(p)])
        if r.returncode != 0:
            raise RuntimeError(f"分片 {i} 失败: {r.stderr[:300]}")
        parts.append(p)

    # 2) concat + 变速
    listf = work / "parts.txt"
    listf.write_text("".join(f"file '{p.resolve()}'\n" for p in parts))  # 必须绝对路径
    base = work / "base.mp4"
    atempo = speed
    tempo_chain = []
    while atempo > 2.0:
        tempo_chain.append("atempo=2.0"); atempo /= 2.0
    tempo_chain.append(f"atempo={atempo:.4f}")
    vf_speed = f"setpts=PTS/{speed}"
    r = sh(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(listf),
            "-vf", vf_speed, "-af", ",".join(tempo_chain),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
            "-c:a", "pcm_s16le", str(base)])
    if r.returncode != 0:
        raise RuntimeError(f"变速失败: {r.stderr[:400]}")

    # 3) 音频：BGM + 音效 + 响度与限幅，图形层叠加
    inputs = ["-i", str(base)]
    fc = []
    if layer.exists():
        inputs += ["-i", str(layer)]
        fc.append(f"[0:v][1:v]overlay=0:0:format=auto[vo]")
        vlabel = "[vo]"
    else:
        vlabel = "[0:v]"

    extra_in = 1 if layer.exists() else 0
    amix_labels = ["[0:a]"]
    if a.bgm:
        inputs += ["-i", a.bgm]
        bi = extra_in + 1
        fc.append(f"[{bi}:a]aresample=44100,aformat=channel_layouts=stereo,atrim=0:{total},"
                  f"asetpts=PTS-STARTPTS,volume={a.bgm_vol},afade=t=in:st=0:d=2,"
                  f"afade=t=out:st={max(0,total-5):.2f}:d=5[bgm]")
        amix_labels.append("[bgm]")
    # 音效统一排队：章节卡→whoosh、金句条→impact、强调留白→seg 自带 sfx、plan.sfx→自定义
    fxdir = Path(a.fx_dir) if a.fx_dir else None
    if fxdir and fxdir.exists() and not a.no_fx:
        fx = [(c.get("out_start", 0), "whoosh", 0.80) for c in plan.get("cards", [])]
        fx += [(b.get("out_start", 0), "impact", 0.62) for b in plan.get("banners", [])]
        for g in segs:
            if g.get("pause") and g.get("sfx"):
                fx.append((g["out_start"], g["sfx"], 0.95))
        for x in (plan.get("sfx") or []):
            t = x.get("out_start")
            if t is None and x.get("src_start") is not None:
                t, _ = map_src(x["src_start"], x["src_start"], segs, speed)
            fx.append((t or 0.0, x.get("name", "impact"), float(x.get("vol", 0.8))))
        for j, (t, name, vol) in enumerate(fx):
            fp = fxdir / f"{name}.wav"
            if not fp.exists():
                continue
            inputs += ["-i", str(fp)]
            k = len(inputs) // 2 - 1
            ms = int(max(0.0, float(t)) * 1000)
            fc.append(f"[{k}:a]aresample=44100,aformat=channel_layouts=stereo,"
                      f"volume={vol},adelay={ms}|{ms}[fx{j}]")
            amix_labels.append(f"[fx{j}]")

    fc.append(f"[0:a]loudnorm=I=-16:TP=-1.5:LRA=11[voc]")
    amix_labels[0] = "[voc]"
    fc.append("".join(amix_labels) + f"amix=inputs={len(amix_labels)}:normalize=0:duration=first[amx]")
    fc.append("[amx]alimiter=limit=0.95:level=false[aout]")
    fc.append(f"{vlabel}null[vout]")

    out = Path(a.out) if a.out else work / "final.mp4"
    r = sh(["ffmpeg", "-y", "-v", "error"] + inputs +
           ["-filter_complex", ";".join(fc), "-map", "[vout]", "-map", "[aout]",
            "-c:v", "libx264", "-preset", "medium", "-crf", a.crf, "-pix_fmt", "yuv420p",
            "-profile:v", "high", "-level", "4.0", "-c:a", "aac", "-b:a", "192k",
            "-ar", "44100", "-movflags", "+faststart", str(out)])
    if r.returncode != 0:
        raise RuntimeError(f"渲染失败: {r.stderr[:800]}")
    print(json.dumps(dict(ok=True, out=str(out), duration=dur_of(str(out)),
                          size_mb=round(Path(out).stat().st_size / 1e6, 1),
                          target=total), ensure_ascii=False, indent=2))


# ---------------- audio assets ----------------
def cmd_audio(a):
    import numpy as np
    SR = 44100
    outdir = Path(a.out)
    outdir.mkdir(parents=True, exist_ok=True)

    def write(path, data, ch=1):
        d = np.clip(data, -1, 1)
        if ch == 2:
            d = np.stack([d, d], axis=1).reshape(-1)
        pcm = (d * 32767).astype("<i2")
        with wave.open(str(path), "w") as w:
            w.setnchannels(ch); w.setsampwidth(2); w.setframerate(SR); w.writeframes(pcm.tobytes())

    # BGM: C-Am-F-G pad
    D = float(a.duration)
    n = int(SR * D)
    sig = np.zeros(n)
    chords = [[130.81, 164.81, 196.00, 261.63], [110.00, 130.81, 164.81, 220.00],
              [87.31, 110.00, 130.81, 174.61], [98.00, 123.47, 146.83, 196.00]]
    seg = 8.0
    for i in range(int(D / seg) + 2):
        st = i * seg
        if st >= D:
            break
        idx0, idx1 = int(st * SR), min(n, int((st + seg * 1.15) * SR))
        if idx1 <= idx0:
            continue
        tt = np.arange(idx1 - idx0) / SR
        env = np.ones_like(tt); ramp = 1.5; L = (idx1 - idx0) / SR
        env *= np.clip(tt / ramp, 0, 1); env *= np.clip((L - tt) / ramp, 0, 1)
        w_ = np.zeros_like(tt)
        for fi, f in enumerate(chords[i % 4]):
            w_ += np.sin(2 * np.pi * f * tt + fi * 0.7) * (0.55 if fi == 0 else 0.28)
            w_ += np.sin(2 * np.pi * f * 1.003 * tt) * 0.12
        w_ *= (0.85 + 0.15 * np.sin(2 * np.pi * 0.06 * tt))
        sig[idx0:idx1] += w_ * env
    acc = 0.0; lp = np.zeros_like(sig)
    for i in range(len(sig)):
        acc += 0.12 * (sig[i] - acc); lp[i] = acc
    sig = lp / max(1e-9, np.max(np.abs(lp))) * 0.085
    write(outdir / "bgm.wav", sig)

    # whoosh
    d = 0.85; n = int(SR * d); t = np.arange(n) / SR
    noise = np.random.default_rng(7).normal(0, 1, n)
    acc = 0.0; bp = np.zeros(n)
    for i in range(n):
        acc += 0.28 * (noise[i] - acc); bp[i] = acc
    wh = bp * np.exp(-((t - 0.28) / 0.22) ** 2)
    wh = wh / max(1e-9, np.max(np.abs(wh))) * 0.34 + np.sin(2 * np.pi * 90 * t) * np.exp(-t / 0.18) * 0.30
    wh = wh / max(1e-9, np.max(np.abs(wh))) * 0.42
    write(outdir / "whoosh.wav", wh)

    # impact
    d = 0.45; n = int(SR * d); t = np.arange(n) / SR
    im = np.sin(2 * np.pi * 62 * t) * np.exp(-t / 0.09) + np.sin(2 * np.pi * 124 * t) * np.exp(-t / 0.05) * 0.4
    im = im / max(1e-9, np.max(np.abs(im))) * 0.38
    write(outdir / "impact.wav", im)

    # sub —— 低频轰（扎心句/数字句专用，比 impact 更闷、更沉）
    d = 0.70; n = int(SR * d); t = np.arange(n) / SR
    sb = (np.sin(2 * np.pi * 44 * t) * np.exp(-t / 0.22)
          + np.sin(2 * np.pi * 66 * t) * np.exp(-t / 0.14) * 0.35)
    sb = sb / max(1e-9, np.max(np.abs(sb))) * 0.34
    write(outdir / "sub.wav", sb)

    # riser —— 上升音，用于"下一个板块"前的过渡
    d = 1.20; n = int(SR * d); t = np.arange(n) / SR
    f = 180 * np.exp(t / d * 1.4)
    rs = np.sin(2 * np.pi * np.cumsum(f) / SR) * (t / d) ** 2.2
    nz = np.random.default_rng(11).normal(0, 1, n)
    k = np.exp(-np.arange(0, 2.0, 2.0 / n)[:n] / 0.5)
    rs = rs * 0.8 + nz * k * (t / d) ** 2 * 0.15
    rs = rs / max(1e-9, np.max(np.abs(rs))) * 0.30
    write(outdir / "riser.wav", rs)

    # ding —— 清脆提示音，落在数字/结论上
    d = 1.10; n = int(SR * d); t = np.arange(n) / SR
    dg = (np.sin(2 * np.pi * 1180 * t) * np.exp(-t / 0.35)
          + np.sin(2 * np.pi * 1770 * t) * np.exp(-t / 0.22) * 0.42
          + np.sin(2 * np.pi * 2360 * t) * np.exp(-t / 0.14) * 0.18)
    dg = dg / max(1e-9, np.max(np.abs(dg))) * 0.26
    write(outdir / "ding.wav", dg)

    # tick —— 极短点击，用于字幕关键词弹出（可密集使用）
    d = 0.09; n = int(SR * d); t = np.arange(n) / SR
    tk = np.sin(2 * np.pi * 2400 * t) * np.exp(-t / 0.012)
    tk = tk / max(1e-9, np.max(np.abs(tk))) * 0.20
    write(outdir / "tick.wav", tk)

    names = ["bgm", "whoosh", "impact", "sub", "riser", "ding", "tick"]
    print(json.dumps(dict(ok=True, dir=str(outdir), bgm=str(outdir / "bgm.wav"),
                          sfx=names[1:]), ensure_ascii=False))


# ---------------- cover ----------------
def cmd_cover(a):
    from PIL import Image, ImageDraw, ImageFilter
    plan = json.loads(Path(a.plan).read_text())
    meta = plan.get("meta", {})
    kicker = meta.get("kicker", f"2027 · {meta.get('topic', '口播')}")
    l1 = meta.get("line1", "两套成本，")
    l2 = meta.get("line2", "一份利润")
    q1 = meta.get("question1", "")
    q2 = meta.get("question2", "")

    img = Image.new("RGBA", (W, H))
    d = ImageDraw.Draw(img)
    for y in range(H):
        t = y / (H - 1)
        c = tuple(int(a1 + (b1 - a1) * t) for a1, b1 in zip(BRAND["bg_top"], BRAND["bg_btm"]))
        d.line([(0, y), (W, y)], fill=c + (255,))
    g = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(g).ellipse([300, -350, 1300, 450], fill=BRAND["gold"] + (30,))
    img.alpha_composite(g.filter(ImageFilter.GaussianBlur(350)))
    d = ImageDraw.Draw(img)
    d.rectangle([96, 150, 102, 206], fill=BRAND["gold"])
    _spaced(d, (132, 150), "李刚只讲真话", _font(34, False), BRAND["dim"] + (255,), 6)
    _spaced(d, (96, 420), kicker, _font(44, False), BRAND["gold"] + (255,), 6)
    d.text((96, 500), l1, font=_font(122, True), fill=BRAND["cream"] + (255,))
    d.text((96, 660), l2, font=_font(122, True), fill=BRAND["gold2"] + (255,))
    d.rectangle([96, 860, 216, 866], fill=BRAND["gold2"])
    if q1:
        d.text((96, 910), q1, font=_font(44, False), fill=BRAND["mute"] + (255,))
    if q2:
        d.text((96, 976), q2, font=_font(44, False), fill=BRAND["mute"] + (255,))
    _spaced(d, (96, 1700), "15 年医美一线经营 · 只讲真话", _font(30, False), (140, 168, 158, 255), 4)
    out = Path(a.out) if a.out else Path(a.plan).parent / "cover.png"
    img.convert("RGB").save(out, quality=95)
    print(json.dumps(dict(ok=True, cover=str(out), titles=meta.get("titles", [])), ensure_ascii=False, indent=2))


# ---------------- check ----------------
def cmd_check(a):
    info = ffprobe_json(a.video)
    d = float(info["format"]["duration"])
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    r = sh(["ffmpeg", "-hide_banner", "-i", a.video, "-af", "ebur128=peak=true", "-f", "null", "-"])
    Iv = re.findall(r"I:\s+(-?[\d.]+)\s+LUFS", r.stderr)
    TPv = re.findall(r"Peak:\s+(-?[\d.]+)\s+dBFS", r.stderr)
    I = Iv[-1] if Iv else None
    TP = TPv[-1] if TPv else None
    res = dict(duration=round(d, 2), w=v.get("width"), h=v.get("height"), fps=v.get("r_frame_rate"),
               loudness=float(I) if I else None,
               true_peak=float(TP) if TP else None)
    bad = []
    if res["w"] != 1080 or res["h"] != 1920:
        bad.append("分辨率不是 1080×1920")
    if res["loudness"] is not None and abs(res["loudness"] + 16) > 1.5:
        bad.append(f"响度 {res['loudness']} LUFS 偏离 -16")
    if res["true_peak"] is not None and res["true_peak"] > -1.0:
        bad.append(f"真峰值 {res['true_peak']} dBFS 偏高")
    res["pass"] = not bad
    res["issues"] = bad
    print(json.dumps(res, ensure_ascii=False, indent=2))


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("probe"); p.add_argument("video"); p.add_argument("--out")
    p.set_defaults(fn=cmd_probe)

    p = sub.add_parser("transcribe")
    p.add_argument("video"); p.add_argument("--work", default="./kb_work")
    p.add_argument("--model", default="mlx-community/whisper-large-v3-turbo")
    p.add_argument("--prompt", default="以下是医美行业经营者口播，含双美模式、皮肤管理、轻医美、医美转化、客单价、复购、咨询师等词。")
    p.set_defaults(fn=cmd_transcribe)

    p = sub.add_parser("plan")
    p.add_argument("words"); p.add_argument("--work", default="./kb_work")
    p.add_argument("--platform", default="wechat", choices=list(PLATFORM))
    p.add_argument("--speed", type=float, default=1.2)
    p.add_argument("--merge-gap", type=float, default=0.22)
    p.add_argument("--target-max", type=float, default=None,
                   help="成片时长上限（秒）。默认视频号 480 / 抖音 150；只用来算删减预算，不硬裁")
    p.add_argument("--keep-sentences", action="store_true",
                   help="把逐句时间轴写进 cutplan（emphasis/pace 需要它）")
    p.add_argument("--no-emphasis", action="store_true", help="不自动注入强调留白")
    p.add_argument("--auto-trim", action="store_true",
                   help="按主题段自动删到 --target-max：保 L1、保段首尾、保数字证据，只删中间铺陈")
    p.add_argument("--out")
    p.add_argument("--no-subs", action="store_true")
    p.set_defaults(fn=cmd_plan)

    p = sub.add_parser("pace")
    p.add_argument("plan")
    p.add_argument("--window", type=float, default=None, help="检测窗口秒数，默认按平台")
    p.add_argument("--min-events", type=int, default=None, help="每窗口最少事件数")
    p.set_defaults(fn=cmd_pace)

    p = sub.add_parser("emphasis")
    p.add_argument("plan")
    p.add_argument("--gap", type=float, default=None, help="两处强调最小间隔（秒，默认按平台）")
    p.add_argument("--apply", action="store_true", help="把定格/音量/音效写回 cutplan")
    p.add_argument("--apply-banners", action="store_true", help="连金句条一起写回（文案待人工确认）")
    p.set_defaults(fn=cmd_emphasis)

    p = sub.add_parser("graphics")
    p.add_argument("plan"); p.add_argument("--out", default="./kb_work/gframes")
    p.add_argument("--card-max", type=float, default=4.5,
                   help="单张章节卡最长显示秒数（避免整段盖住字幕）")
    p.set_defaults(fn=cmd_graphics)

    for name in ("audio", "sfx"):
        p = sub.add_parser(name)
        p.add_argument("--duration", type=float, required=True)
        p.add_argument("--out", default="./kb_work/fx")
        p.set_defaults(fn=cmd_audio)

    p = sub.add_parser("render")
    p.add_argument("video"); p.add_argument("plan")
    p.add_argument("--beauty", default="light", choices=list(BEAUTY))
    p.add_argument("--bgm", default="./kb_work/fx/bgm.wav")
    p.add_argument("--bgm-vol", type=float, default=0.55)
    p.add_argument("--fx-dir", default="./kb_work/fx")
    p.add_argument("--no-fx", action="store_true", help="不铺任何音效（只留人声+BGM）")
    p.add_argument("--crf", default="21")
    p.add_argument("--out")
    p.set_defaults(fn=cmd_render)

    p = sub.add_parser("cover"); p.add_argument("plan"); p.add_argument("--out")
    p.set_defaults(fn=cmd_cover)

    p = sub.add_parser("check"); p.add_argument("video")
    p.set_defaults(fn=cmd_check)

    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
