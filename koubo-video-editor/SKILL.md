---
name: koubo-video-editor
description: 把长口播/自拍原片重新剪辑成爆款短视频。当用户提供一段本人出镜口播视频（.mov/.mp4，几分钟到几十分钟）并要求重剪、剪成爆款、加速、去废话、美颜、加字幕、加配图配乐、控时长（如压到6-8分钟）、突出重点、生成封面标题时使用。覆盖素材体检、词级/句级转录、去废词、爆款重排、节奏体检、强调规划（定格留白/音量/高亮/音效/金句条）、保结构自动删减、美颜调色、统一字幕条、章节卡、章节进度标、BGM与7种音效、封面与标题、成片质检全链路。不适用于纯图文、直播录屏无口播、或非人像出镜视频。
agent_created: true
---

# 口播视频精剪

把本人出镜的长口播原片，剪成"前几秒抓人、节奏紧凑、视觉统一、可投流可转发"的成片。核心不是把片子剪短，而是**用爆款结构重排内容 + 统一视觉与声音标准**。

## 何时使用

用户提供一段口播视频原片，并提出以下任一诉求时使用：
- "帮我重剪 / 剪成爆款 / 剪短一点 / 突出重点"
- "加速 / 去废话 / 去啰嗦 / 加字幕 / 美颜"
- "配图 / 配乐 / 加卡片 / 做封面"
- 直接把视频文件丢进来，说"剪一下"

不适用：非人像出镜、无口播、纯 B-roll、直播录屏。

## 铁律（不可跳过）

1. **人工确认门**：机械处理和剪辑方案跑完后，先把「切点对照表 + 关键帧预览」给用户看，得到确认再出成片。禁止一次跑到底直接交付。
2. **合规门控**：成片内容必须过一遍 `medical-content-viral-auditor`（爆款审核员）。医美内容不得出现患者面部术前术后对比、承诺疗效、C 端价格钩子，以及**客户可识别信息**（姓名/电话/店名/消费金额）。客户案例一律去标识化。
3. **不虚构**：字幕、卡片、标题只能来自原片口播内容，不得添加原片没说的数字或结论。脚本能算的（字数/时长/语速）用脚本算，不靠估。
4. **切点只落在真停顿**：所有剪切点必须落在语音停顿或词边界上，避免吞字。切完必须整片再转录一次核对内容完整性——这是唯一可靠的验收方式。
5. **参数写回**：每次剪完把实际参数（平台/语速/美颜档/字幕字号）记进 `cutplan.json` 的 `meta`，下次同风格直接复用。
6. **字幕条常驻**：任何一帧没有字幕内容时也必须画底条。留白段、卡与卡之间、片头片尾都要覆盖——只要缺一块，原片自己烧的字幕就会从缺口透上来。
7. **字幕不截断**：宁可把字号从 68 缩到 48、或允许排三行，也绝不丢字。观众听得到的字，必须在屏幕上看得见。

## 前置检查

运行前确认环境（缺什么就装，装不上就降级并告知用户）：

```bash
ffmpeg -version | head -1                                    # 需要 ffmpeg（本机 8.0.1 无 libass，字幕走 PIL 方案）
python3 -c "import PIL; print(PIL.__version__)"
python3 -c "import mlx_whisper; print('word-level OK')"      # 词级转录；缺失则走句级降级
```

词级转录未安装时执行 `pip3 install -i https://pypi.tuna.tsinghua.edu.cn/simple mlx-whisper`（走清华源，约 2 分钟；默认源会卡住）。

**模型下载需要走 HF 镜像**（本机直连 HuggingFace 会 502）：

```bash
export HF_ENDPOINT=https://hf-mirror.com
python3 -c "import mlx_whisper; mlx_whisper.transcribe('x.wav', path_or_hf_repo='mlx-community/whisper-large-v3-turbo')"
```

模型约 1.6GB，只下一次。网络不稳时改用 `mlx-community/whisper-small-mlx`（约 500MB，中文略差但够用）。

装不上或模型下不动，走**句级降级**：用 AudioTranscribe 取句级文本，由 AI 决策保留哪些句子——脚本仍能完成裁剪与全部视觉处理，只是不能精确删单个"嗯/这个"。

## 参数默认值

| 参数 | 默认 | 说明 |
|---|---|---|
| 平台 | `wechat`（视频号 B 端） | `douyin` 为 C 端，节奏更快、字幕更大 |
| 语速 | `1.2`（原片硬加速） | 用户指定值。脚本会算成片有效语速，>7.4 字/秒对 B 端告警 |
| 目标时长 | 视频号 `480s`（8 分钟上限） | 只用来算删减预算，**不硬裁**。抖音 150s |
| 美颜 | `light` | `light` 轻度自然（推荐）/ `medium` 中 / `strong` 强 |
| 字幕 | 不透明底条覆盖原字幕 | 参数在 `scripts/koubo.py` 的 `BRAND` 常量，改一处全片一致 |
| 高亮 | 开（`BRAND["hl_on"]`） | 字幕里的数字证据/判断词染金色，每句最多 2 个 |
| 进度标 | 开（`BRAND["progress_on"]`） | 右上角 "02 / 04"，需 ≥2 张章节卡 |
| 章节卡时长 | 4.5s 上限 | 超了会被裁到 4.5s，否则整段字幕被卡盖掉 |
| BGM | 合成 pad，峰值 -21dBFS | 无版权风险；不需要就 `--bgm ""` |

## 工作流

工作目录统一 `./kb_work`（中间产物在此，成片输出到用户指定位置）。

### 第 1 步 · 素材体检

```bash
python3 scripts/koubo.py probe <video> --out kb_work/probe.json
```

读 `warnings`：偏暗要调美颜档或补光；峰值超 0 要限幅；音量低要在渲染时拉平。素材本身有严重问题（糊、抖、持续爆音、环境嘈杂）先告诉用户，别硬剪。

### 第 2 步 · 转录

```bash
python3 scripts/koubo.py transcribe <video> --work kb_work
```

输出 `kb_work/words.json`，同时打印原片字/秒。**原片语速 ≥6.5 字/秒时主动提醒用户**：再乘 1.2 会到 8 字/秒以上，B 端受众容易划走，建议降到 1.05-1.1。

句级降级：用 AudioTranscribe 取带时间戳文本，整理成 `{"duration":…, "sentences":[{start,end,text}]}` 存 `kb_work/transcript.json`，直接进第 3 步。

### 第 3 步 · 生成切点方案（机械层）

```bash
python3 scripts/koubo.py plan kb_work/words.json --platform wechat --speed 1.2 \
       --keep-sentences --out kb_work/cutplan.json
# 句级降级：
python3 scripts/koubo.py plan kb_work/transcript.json --platform wechat --speed 1.2 \
       --keep-sentences --out kb_work/cutplan.json
# 原片明显超长、想先看"能压到多少"：
python3 scripts/koubo.py plan kb_work/transcript.json --target-max 480 --auto-trim \
       --keep-sentences --out kb_work/cutplan.json
```

`--keep-sentences` 必须带（`emphasis` / `pace` 依赖逐句时间轴）。

`cutplan.md` 里有四样必读的东西：

1. **时长预算**：原片 → 机械处理后 → 变速后 → 目标差多少秒（这是后面所有决策的前提）。
2. **分层预算**：L1 论点 / L2 支撑 / L3 冗余 / L4 枝节各多少句。
3. **主题重复分布**：哪个论点讲了两三遍、各占多少分钟——**砍长片先看这张表**。
4. **强调事件**：已自动注入的定格留白位置。

`--auto-trim` 是"保结构删减"：L1 一句不删、每段保首尾、含数字的证据句不删、**下一句是"这/那/所以/但"开头的句子也不删**（删了就成断头句）。删不到目标时会明确报 `shortfall`，**这时不要硬压**，见下面「长片压不到目标怎么办」。

### 第 4 步 · 节奏体检

```bash
python3 scripts/koubo.py pace kb_work/cutplan.json
```

输出 `pace.md`：按窗口（B 端 40s）扫"多久没有任何视觉/听觉事件"，列出黑洞区间、该段在说什么、以及建议（插卡/插金句条/补定格）。**只诊断不改方案**，改不改由人定。

### 第 5 步 · 强调规划

```bash
python3 scripts/koubo.py emphasis kb_work/cutplan.json            # 只出方案，看 emphasis.md
python3 scripts/koubo.py emphasis kb_work/cutplan.json --apply     # 写回定格/音量/音效
python3 scripts/koubo.py emphasis kb_work/cutplan.json --apply --apply-banners  # 连金句条一起（文案待人工改）
```

挑句规则：论点句 + 含数字 + 金句式（不是…而是 / 最危险 / 记住）+ 长度适合上条；密度上限一个窗口一处，超过就变噪音。金句条文案若为自动截取，会标 `draft: true`，**必须人工改成人话再发**。

## 长片压不到目标怎么办（重要）

14 分钟的原片要剪成 8 分钟，**要删掉约 33% 的原声（4.7 分钟）**。这不是"精简"，是"重写结构"。实测数据（14'16" 双美口播，1.2 倍速）：

| 做法 | 结果 | 代价 |
|---|---|---|
| 只加速 1.2 | 12.0 分钟 | 无 |
| 保结构自动删减（`--auto-trim`） | 10.6 分钟（删 23 句 / 1.3 分钟） | 无断链 |
| 强行删到 8 分钟（关掉接缝保护） | 8.2 分钟（删 45 句） | **6-7 处断链**：指代丢失、"这个才是…"没前文 |

结论：**缺口 >30% 时，正确回答是"拆两集"或"接受长版"，不是硬删**。`plan` 会在 `cut_ratio > 0.30` 时直接打印三条路径，照它说的做。

拆集方式：按主题重复分布表，在"主题切换"处切一刀，每集 6-7 分钟各自完整；第 2 集片头加 30 秒前情回顾（用第 1 集的结尾 3 句原文，不新录）。

## 工作流（续）

### 第 6 步 · 爆款重排（AI 决策，最关键）

读 `cutplan.md` 与完整转录，按 `references/viral-rules.md` 重排；重点元素怎么选、配音强调的边界在哪，看 `references/emphasis-design.md`，然后**直接改写 `cutplan.json`**：

- `segments`：只留要用的源区间，按**播出顺序**排列（顺序可与原片不同，这就是重排）。
- `subtitles`：每句 `{src_start, src_end, text}`，文字改写为可读短句（保留原话但断句、去"然后/就是说"）。
- `cards`：章节卡 `{src_start, src_end, kicker, lines, sub}`，2-4 张、每张 1.4-1.6s，插在**段落接缝**处，不要插在句中断。
- `banners`：金句/数字条 `{src_start, src_end, main, sub}`，2-5 条，只在真正的记忆点出现。
- `meta`：`topic`、`kicker`、`line1`、`line2`、`question1`、`question2`、`titles`（3 个封面标题）。

接缝自检：每一刀的"前句尾 + 后句头"连起来念一遍，必须语义通顺。不通就换句子，不要靠字幕卡硬圆。

### 第 7 步 · 人工确认门

把 `cutplan.md` + 预估时长 + 3 个封面标题给用户，等一句"可以/继续"。**不要跳过**。

### 第 8 步 · 图形层

```bash
python3 scripts/koubo.py graphics kb_work/cutplan.json --out kb_work/gframes
```

生成 `kb_work/graphics.mov`（1080×1920 RGBA，qtrle）。字幕条、章节卡、金句条全部合成在这一层，渲染时一次 overlay。

### 第 9 步 · 音频素材

```bash
python3 scripts/koubo.py audio --duration <成片时长> --out kb_work/fx   # sfx 亦可
```

7 个素材，全部 numpy 合成、无版权风险：`bgm`（C-Am-F-G pad）、`whoosh`（换章）、`impact`（金句/留白）、`sub`（低频轰，数字句）、`riser`（上升音，切板块）、`ding`（清脆提示音）、`tick`（极短点击，可密集）。

音效落点由 `cutplan.json` 决定：章节卡→whoosh、金句条→impact、留白段→该段自带的 `sfx` 字段、`plan["sfx"]` 里的自定义事件。**不要手动往音频里叠音效**，写进 plan 才可复现。

### 第 10 步 · 渲染

```bash
python3 scripts/koubo.py render <video> kb_work/cutplan.json \
  --beauty light --bgm kb_work/fx/bgm.wav --fx-dir kb_work/fx --out <输出路径>
```

链路：逐段 trim + 美颜调色 → concat → 变速（`setpts` + `atempo`，保音高）→ 音频修复（highpass 去手持低频、降噪、de-ess）→ 图形层 overlay → BGM/音效混音 → loudnorm -16 LUFS → 限幅。

两个特殊段：
- `{pause: 0.30, src_start, src_end, sfx}`：抽一帧定格 0.3 秒 + 静音 + 音效，用于强调留白。
- `{src_start, src_end, gain: 1.5}`：该段人声 +1.5dB。

### 第 11 步 · 质检（不可省）

```bash
python3 scripts/koubo.py check <成片>
```

必须 `pass: true`。然后**整片再转录一次**，与预期文本逐段核对：有没有吞字、残句、错序。发现就回第 4 步改切点，不要交付带瑕疵的片子。再抽 8-12 帧做九宫格目视：字幕是否盖住原字幕、卡片是否压脸、有无黑帧花帧。

### 第 12 步 · 封面与交付

```bash
python3 scripts/koubo.py cover kb_work/cutplan.json --out <封面路径>
```

交付物：成片 + 封面 + `cutplan.md` + 3 个标题 + 转发钩子 + 置顶评论。用 `present_files` 推给用户。

### 第 13 步 · 落库

把成片路径、平台、语速、美颜档、切点数、时长写进当天 `.workbuddy/memory/YYYY-MM-DD.md`。文案按需同步飞书（走 `sync_final_content_to_feishu.py`）。

## 常见问题

| 现象 | 处理 |
|---|---|
| 字幕露出旧字幕残影 | 底条 alpha 必须 255（`BRAND["sub_box"]` 第 4 位） |
| 字幕单字成行 | 已内置寡妇行修正；仍出现就缩短 `text` 或减字数 |
| 卡片压脸 | 章节卡全屏无妨（1.4s）；顶部 banner 固定 y=55，人物凑近镜头时会压发际线，可缩到 900 宽 |
| 切点吞字 | 切点两侧各让 0.08s；仍吞就换相邻停顿点 |
| 变速后音画不同步 | 视频 `setpts=PTS/speed` 与音频 `atempo=speed` 必须同值 |
| 成片偏闷 | BGM 降 3dB（`--bgm-vol 0.4`）；低频 pad 手机外放本就弱，别靠加音量 |
| 语速过快 | 降 `--speed` 到 1.05-1.1，同时多删 10% 内容，而不是靠删停顿提速 |
| 某帧透出原片烧录字幕 | 字幕条已改为常驻（无字幕也画空条）。仍透出就查这一帧是不是被章节卡覆盖、或底条 alpha 不是 255 |
| 字幕最后一行丢字 | 已改自动缩字号（68→48，最多 3 行）不再截断。字还是挤就缩短该句 text |
| 章节卡盖掉整段字幕 | 卡显示时长被裁到 4.5s（`graphics --card-max`）；plan 里别把卡设成整段时长 |
| 字幕比语音早约 0.3 秒 | 留白边界映射已区分"起点/终点"。手改了 segments 顺序后必须重跑 graphics |
| "咚"得太密、整片都在强调 | 强调密度上限＝一个窗口一处；`emphasis --gap` 调大，或 `plan --no-emphasis` 关掉自动注入 |

## 交付标准

- 时长：视频号 B 端 **6-8 分钟（完整版）/ 2-4 分钟（精华版）**，抖音 C 端 45-90 秒
- 强调点：完整版每 40-60 秒一处（定格+音量+音效），密度过高等于没有重点
- 视觉事件：任意 40 秒窗口内至少 1 个（章节卡 / 金句条 / 强调留白），`pace` 必须无黑洞
- 有效语速：B 端 5.5-7.2 字/秒，C 端 7-9 字/秒
- 响度：-16 LUFS ±1，真峰值 ≤ -1 dBFS
- 前 20 秒（B 端）/ 前 3 秒（C 端）必须含：痛点场景 + 反常识判断 + 继续看的理由
- 至少 1 句可被单独转发的金句，并做成 banner
- 结尾有任务化互动（评论/DM/转发的具体动作），不是"你怎么看"
