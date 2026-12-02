# BPL1 二值图版压缩格式约定（Specification）

版本：**BPL1 v1**（`FORMAT_VERSION = 1`）
实现：`platecodec/`（纯 Python 标准库），参考实现即编码器/解码器本身。
适用对象：黑白二值图版（line-art plate）——自制线稿、扫描形状、随机二值图、全白/全黑、极短交替游程等。

BPL1 是**本项目自定义的公开规格格式**，不是任何已有通用压缩格式的封装。编码只使用两类真实的二值图预测工具：

1. **行内游程编码（RLE）**：同一行内连续同色像素按游程长度做 Elias-gamma 编码；
2. **前一参考行边缘变化编码（EDGE_REF）**：提取每行的颜色翻转位置（edge），与参考行的边缘按序号对齐做差分预测。

不允许把输入先转成 PNG/其它格式再交给通用压缩器并宣称实现了行间预测；本仓库的 `platecodec` 内核不调用 zlib/gzip 等通用压缩（`plateio.py` 中的 zlib 仅用于读写作为**输入/导出容器**的 PNG）。

---

## 1. 基本约定

| 项目 | 约定 |
|---|---|
| 像素值 | `1 = 黑墨（ink）`，`0 = 白纸（paper）` |
| 位序 | 每个字节内 **MSB first**；行像素从左到右打包，第 `x` 个像素位于 `packed[x >> 3]` 的第 `7 - (x & 7)` 位 |
| 多行排列 | 行 `y=0` 为最上行，行按 `y` 从小到大顺序存储；每行独立打包，行字节数 `row_bytes = ceil(width / 8)`，不足的尾部 bit 为填充零 |
| 多字节整数 | 全部小端（little-endian）u16 |
| CRC | CRC-CCITT：`crc16(data) = binascii.crc_hqx(data, 0) & 0xFFFF`（初值 0，多项式 0x1021） |
| 比特编码 | 码字 MSB-first 写入；载荷末尾按字节补零，解码器必须校验填充位为零 |
| 文件扩展名 | `.bpl`（推荐）；MIME 可视为 `application/octet-stream` |
| 尺寸范围 | `1 ≤ width, height ≤ 65535`（帧头 u16）；Web 界面额外限制 `≤ 4096` 且像素总数 `≤ 4_000_000` |

### 1.1 比特原语

- **Elias-gamma 正整数** `gamma(x), x ≥ 1`：令 `k = floor(log2 x) = x.bit_length() - 1`，输出 `k` 个 `0`，后接 `x` 的 `k+1` 位二进制表示。

  | x | gamma(x) 比特串 |
  |---|---|
  | 1 | `1` |
  | 2 | `010` |
  | 3 | `011` |
  | 4 | `00100` |
  | 5 | `00101` |
  | 9 | `0001001` |

  例：单比特 `gamma(1)=1`，字节对齐补 7 个零后为 `0x80`。

- **非负计数** `exp0(v) = gamma(v + 1)`，使 `v = 0` 可编码为 `1`。
- **有符号整数**：先 zig-zag 映射 `zigzag(v) = 2v`（`v ≥ 0`）或 `-2v - 1`（`v < 0`），再 `exp0`。

  | v | zigzag(v) | 码字 |
  |---|---|---|
  | 0 | 0 | `1` |
  | 1 | 2 | `011` |
  | -1 | 1 | `010` |
  | 3 | 6 | `00111` |
  | 4 | 8 | `0001001` |

---

## 2. 帧结构（Frame）

一个 BPL1 码流 = **16 字节帧头** + `height` 个**行块（row block）**，行块顺序与图像行一一对应。

### 2.1 帧头（固定 16 字节）

| 偏移 | 长度 | 字段 | 说明 |
|---|---|---|---|
| 0 | 4 | `magic` | 固定 ASCII `BPL1`（`42 50 4C 31`） |
| 4 | 1 | `version` | 格式版本，当前为 `1` |
| 5 | 2 | `width` | 图版宽（像素），u16 LE |
| 7 | 2 | `height` | 图版高（像素），u16 LE |
| 9 | 1 | `flags` | 帧标志；当前保留为 `0`（位定义预留） |
| 10 | 1 | `restart_interval` | 周期重启间隔 K（策略 `edge_restart` 使用；0 表示未按 K 周期重启） |
| 11 | 2 | `header_crc` | CRC-CCITT，计算范围 **字节 4..10**（version/width/height/flags/restart_interval） |
| 13 | 2 | `reserved` | 保留，编码写 `0` |
| 15 | 1 | `reserved` | 保留，编码写 `0` |

解码器首先校验 magic、version、帧头 CRC 与尺寸；任一不符抛出 `FormatError`，不进入拼图。

### 2.2 行块（Row Block）

每个行块 = **10 字节行前缀** + `payload_len` 字节载荷。

| 偏移（块内） | 长度 | 字段 | 说明 |
|---|---|---|---|
| 0 | 2 | `sync` | 固定同步字 `0x52 0x42`（ASCII `RB`） |
| 2 | 1 | `flags` | 行标志，见 §3 |
| 3 | 2 | `payload_len` | 载荷字节数，u16 LE；合法上界 `max_payload_bytes(w) = floor((34*w + 128)/8)` |
| 5 | 2 | `payload_crc` | CRC-CCITT，计算范围为**载荷全部字节** |
| 7 | 2 | `pixel_crc` | CRC-CCITT，计算范围为该行**规范 MSB 打包字节**（长度 `ceil(w/8)`，尾部补零） |
| 9 | 1 | `reserved` | 保留，编码写 `0`；解码器校验为 0 |
| 10 | `payload_len` | `payload` | 行载荷比特流，MSB-first，字节对齐补零 |

`ROW_PREFIX_SIZE = 10`，`FRAME_HEADER_SIZE = 16`。

双层校验的分工：`payload_crc` 捕获传输/存储损坏；`pixel_crc` 在解码重建后验证像素语义正确（损坏可能让比特流仍“可解”但像素错误，恢复器据此判定 `unverified`）。

---

## 3. 行标志与三种载荷模式

`flags` 低 2 位为模式码：

| 值 | 常量 | 模式 | 参考行 |
|---|---|---|---|
| 0 | `MODE_RLE` | `RLE_ABS` 行内游程（绝对起始色） | 无（自包含） |
| 1 | `MODE_EDGE` | `EDGE_REF` 边缘变化 + 参考行对齐差分 | 最近的已认证参考行 |
| 2 | `MODE_RAW` | `RAW` 每像素 1 bit | 无（自包含） |

位 `2 = 0x04` 为 `RESTART` 标志：该行是**独立重启行**，解码后把自身作为新的参考行，并重置边缘对齐状态。其余位（3..7）为保留位，出现非零保留位按格式错误拒绝（`FLAGS_KNOWN_MASK = 0x07`）。

### 3.1 RLE_ABS（模式 0）

载荷比特序列：

```
start_color(1 bit)  run_len_1 : gamma(≥1)
                    run_len_2 : gamma(≥1)
                    ...
```

- `start_color` 是该行最左像素 `x=0` 的颜色（`1` 黑 / `0` 白）。
- 游程交替变色：第 1 个游程颜色 = `start_color`，之后每个游程颜色翻转。
- **行结束规则**：解码器从 `pos=0` 开始逐个读取 gamma 游程，累计长度必须**恰好等于 `width`**。
  - 读到 `run ≤ 0` → `WidthOverflowError`；
  - `run > width - pos`（游程越过行宽）→ 立即 `WidthOverflowError`，拒绝该行且不继续拼后续图像；
  - 累计恰好在 `width` 结束后停止；若还有剩余比特，必须是字节填充零（`require_zero_padding`），否则 `BPLDecodeError`。
- 全白行：`start=0` + `gamma(width)`；全黑行：`start=1` + `gamma(width)`。二者都是真实可还原的紧凑码流（320 宽时单行载荷仅 2 字节左右）。

**示例**：`width=8`，行像素 `1 1 1 0 0 0 0 0`（黑 3、白 5）。
`start=1`，游程 `[3,5]`：`gamma(3)=011`，`gamma(5)=00101`。
比特串 `1 011 00101 = 101100101`，补 7 个零 → 载荷字节 `B2 80`（9 个有效比特）。

### 3.2 EDGE_REF（模式 1）

定义一行的**边缘位置序列** `edges(row) = [x₁, x₂, …, xₘ]`，其中 `1 ≤ xᵢ < width` 且 `row[xᵢ] ≠ row[xᵢ-1]`；即每次颜色翻转发生在“新颜色第一个像素”的 x 坐标。边缘严格递增。

设当前行 `cur`、参考行 `ref`，`ref_edges = edges(ref)`。载荷：

```
start_xor(1 bit)      = cur[0] XOR ref[0]
edge_count : exp0(m)
delta_i    : signed( e_i - pred_i )     for i = 0 .. m-1
```

**对齐预测 `pred_i`（编码器与解码器必须一致）**：

1. 若 `i < len(ref_edges)`：`pred_i = ref_edges[i]`（按序号对齐参考行同名边缘）；
2. 否则若 `i == 0`（参考行没有任何边缘且当前行至少有一个边缘）：`pred_0 = 0`；
3. 否则（当前行边缘数多于参考行）：`pred_i = cur_edges[i-1] + 1`（沿本行上一边缘外推）。

解码重建：

```
start = ref[0] XOR start_xor
e_0 = pred_0 + delta_0;  e_i = pred_i + delta_i
```

然后用边缘切分区间填充：`[0, e₀)` 填 `start`，`[e₀, e₁)` 填 `start ^ 1`，依此类推，最后 `[eₘ, width)` 填最后颜色。

**行结束与越界规则**：

- `edge_count > width - 1` → `WidthOverflowError`；
- 重建出的每个 `e_i` 必须满足 `1 ≤ e_i < width`，否则 `WidthOverflowError`；
- 边缘必须严格递增（`e_i <= e_{i-1}` 即拒绝）；
- 重建恰好覆盖 `width` 像素；载荷尾部必须为零填充。

**参考重置**：EDGE 行本身**不**设置 RESTART 位；它使用解码器当前持有的参考行。任何 `RESTART` 行（首行、策略指定的周期重启行、auto 选择的非 EDGE 行）解码成功后，参考行更新为该行重建像素。首行之前不存在参考行，因此**帧的第 0 行强制为 RLE + RESTART**（无论何种策略）。

**示例**：同样的行 `11100000`（`edges=[3]`），参考行为全白 `00000000`（`ref_edges=[]`）。
`start_xor = 1 XOR 0 = 1`；`m=1` → `exp0(1)=gamma(2)=010`；
`i=0` 且无参考边缘 → `pred=0`；`delta = 3-0 = 3` → `signed(3)`：zigzag(3)=6 → `exp0(6)=gamma(7)=00111`。
比特串 `1 010 00111 = 101000111`，补零 → 载荷字节 `A3 80`。

### 3.3 RAW（模式 2）

载荷为恰好 `width` 个像素比特，MSB-first，尾部补零。无预测、无歧义，作为对照基线与“边缘噪声导致预测变差”时的诚实兜底（auto 策略会在随机二值图上选择 RAW）。

---

## 4. 编码策略（参考模式）

编码器 `EncodeOptions(mode, restart_interval)` 支持五种策略，CLI 与 Web 界面可选：

| 策略 | 第 0 行 | 其余行选择 | 参考重置点 |
|---|---|---|---|
| `auto`（默认） | RLE+RESTART | 对每行计算 RLE/EDGE/RAW 三种载荷的**字节数**（同长再比比特数，再按 RLE > EDGE > RAW 优先），选最短；选中非 EDGE 模式的行自动带 RESTART | 所有 RLE/RAW 行 |
| `rle` | RLE+RESTART | 每行独立 RLE（每行均 RESTART） | 每行 |
| `edge` | RLE+RESTART | 其余全部 EDGE（纯行间预测，链最长） | 仅第 0 行 |
| `edge_restart` | RLE+RESTART | EDGE 为主；每 K 行（`y % K == 0`，K ∈ {2,4,8,16,32} 或 1..255）强制 RLE+RESTART 隔离点 | 第 0 行及周期点 |
| `raw` | RLE+RESTART | 其余全部 RAW（基线对照） | 第 0 行 |

策略只影响码流中各块的 flags 与载荷，不改变 §3 的码型语义；因此任何策略产出的码流都能被同一个严格解码器读取。

**码长统计口径**（`EncodeResult.to_summary()`）：

- `size_bytes`：整个 `.bpl` 文件字节数（含 16 字节帧头与每块 10 字节成帧）；
- `payload_bytes`：所有行载荷字节之和；
- `frame_header_bytes = 16`；`row_framing_bytes = Σ(block_len - payload_len) = 10 × height`（前缀+CRC+保留）；
- `raw_bitmap_bytes = ceil(width/8) × height`（未压缩 1-bit 位图）；
- `ratio_vs_raw = size_bytes / raw_bitmap_bytes`（**含成帧开销**，所以短行宽/高图版上可能 > 1，这是如实呈现）；
- `bits_per_pixel = size_bytes × 8 / (width × height)`。

---

## 5. 分段读取与未决状态（Reader contract）

`StreamDecoder` 面向分段输入（网络流/分块读取/UI 流式喂入）：

- `feed(chunk: bytes)`：追加任意长度字节段；
- `decode_next() -> DecodedRow | None`：
  - 缓冲不足 16 字节帧头，或帧头 magic/CRC 未通过前 → 返回 `None`（`pending`），保留全部已收字节；
  - 帧头解析后消费 16 字节；
  - 不足 10 字节行前缀或不足 `10 + payload_len` 完整块 → 返回 `None`，**不消费**未完成块；
  - 块完整后做 sync/flags/reserved/plen 上界/`payload_crc`/像素解码（含宽度校验）/`pixel_crc`；全部通过才产出 `DecodedRow` 并消费该块、更新参考行；
  - 任何语义/校验错误抛出类型化异常（见 §6），调用方不得继续把后续字节拼凑成图。
- `decode_all_rows()`：收完后若仍未得到 `height` 行 → `TruncatedStreamError`；`height` 行之后存在多余字节 → `FormatError`。

码词级未决状态由 `platecodec.bits.ResumableExpReader` 提供：它是显式状态机（`zeros` 计数 / `payload` 阶段 / 已读载荷位），支持**逐字节喂入**并在任意码词中间挂起、下次继续；`BitReader` 的全局 bit 位置在 `NeedMoreBits` 时同样保留。自测以 1/2/7/64/1000 字节分块与逐字节码词两种方式验证重建结果与整段读取完全一致。

---

## 6. 拒绝与错误类型

| 异常 | 触发条件 |
|---|---|
| `FormatError` | magic/version 错误、帧头 CRC 错、未知模式、保留标志非零、尾部多余字节 |
| `BlockCRCError(row)` | 行块 `payload_crc` 不匹配（块损坏） |
| `PixelCRCError(row)` | 解码像素的 CRC 与块内 `pixel_crc` 不一致 |
| `WidthOverflowError(row, msg)` | RLE 游程越过行宽/非正；EDGE 计数超限、边缘越界 `[1,w-1]`、边缘非递增 |
| `TruncatedStreamError` | 流在完整帧/行之前结束 |
| `BPLDecodeError` | 载荷比特不足（`NeedMoreBits` 在整段解码路径中被转换）、零填充非零等 |

原则：**宽度违例立即拒绝该行与整个解码过程**，绝不“越过缓冲后继续拼凑图片”。Web API 把这些错误映射为 HTTP 400 `{ok:false, error:{type,message}}`，前端把消息显示在图版结果区的红色横幅与状态栏。

---

## 7. 损坏参考行实验与恢复策略

`platecodec.recovery` 在**干净码流的已知块偏移**上注入确定性故障（`FaultSpec`）：

- `kind="bitflip"`：在故障行块内翻转 `bits` 个比特（保帧长）；
- `kind="truncate"`：在 `cut_fraction` 处截断流（后续全部缺失）；
- `kind="drop"`：删除 `drop_bytes` 字节（造成失步，靠同步字重扫）；
- `seed` 决定翻转/选择位置，结果可复现。

恢复器是带同步重扫（`_resync` / `_candidate_valid`）的宽容行走器，对每个物理行给出状态：

`ok`（CRC 与像素校验全过）、`recovered`（延迟策略下最佳努力解码并通过 pixel_crc）、`unverified`（解出像素但 pixel_crc 不符，保留渲染但标记不可信）、`crc_fail` / `decode_fail` / `pix_mismatch` / `corrupt` / `truncated` / `missing` / `sync_error` / `hdr_error` / `lost_chain`。

两种可选策略（Web 界面与基准均可选）：

### 7.1 `isolate`（重启行隔离）

- 故障块所在行标记失败；此后所有依赖参考链的 EDGE 行标记 `lost_chain`，**不使用**任何可能被污染的参考；
- 直到遇到下一个合法的 `RESTART` 行（`edge_restart` 策略下即 `y = ceil((r+1)/K)*K` 之类的周期点；`rle` 策略下即下一整行）才重新建立参考链；
- 保证失效范围被重启间隔 **K 上界约束**（实测 K=8 时跨度 ≤ 8）。

### 7.2 `delay`（延迟恢复 / 冻结参考）

- 故障行本身尽力解码；解码器**冻结最后一个通过校验的行**作为参考，继续尝试后续 EDGE 行；
- 每行重建后用块内 `pixel_crc16` 验证：通过则状态 `recovered` 并把该行提升为新的已认证参考（链自愈）；不通过则 `unverified`（保留最佳努力渲染，差异图如实标红）或失败；
- 适用于故障只破坏局部边缘、后续行与稳定结构（边框、直线）对齐的内容；随机/高频内容可能长期无法自愈——这些结果同样如实统计。

### 7.3 计量字段（`RecoveryReport.to_dict()`）

`failure_start / failure_end / span_rows / bad_rows / recovered_at`（首个恢复行 y，无则 null）、`affected_code_bytes`（失效行块字节合计）、`lost_block_bytes`（确认丢失/拒绝块字节）、`unverified_block_bytes`（未验证块字节）、`restart_overhead_bytes`（周期强制 RLE 行的载荷减去“该行若用 EDGE 对真实前行编码”的载荷，即重启隔离的额外码长）、`framing_bytes`、`notes`；并附带 `statuses[y]`、每行明细与 `render_packed_b64`（恢复渲染图，供界面叠加）。

基准矩阵（`reports/benchmark.json`，`python3 -m platecodec.cli bench` 可复跑）对 8 类内容 × 5 策略做严格往返断言，并对 5 类内容 × 故障位置 × 两策略 × K=0/8 收集上述指标。边缘噪声使压缩变差的情形（如随机二值图强制 EDGE 达 raw 的 4.435 倍）**原样保留在统计中**，不做美化。

---

## 8. 与公开图像格式的互读（支持子集）

BPL1 是自定义格式；为便于从真实素材进入管线、以及导出可被外部工具查看的结果，`platecodec.plateio` 实现了**纯标准库**的图像读写子集，并在测试中与本机 ImageMagick 做互读检查：

- **输入读取**（自动阈值化由界面/CLI 完成，阈值默认 128，亮度公式 `0.299R + 0.587G + 0.114B`，`gray < threshold` → 黑）：
  - PNG：非隔行；位深 1/2/4/8；颜色类型 0（灰度）/2（RGB）/3（索引）/4（灰度+alpha）/6（RGBA）；支持 PNG 滤波 0–4（含 Paeth）与 zlib 解压；拒绝 interlace、16-bit 等不支持子集并报清晰错误；
  - BMP：1/4/8/24/32 bpp，BI_RGB 与 BI_BITFIELDS；
  - Netpbm：P1（ASCII 位图）、P4（二进制位图）、P2/P5（灰度）、P3/P6（RGB）。
- **导出**：
  - **P4 PBM**：`P4\n{w} {h}\n` + 规范打包行（每像素 1 bit，1=黑）；
  - **8-bit 灰度 PNG**：filter 0 扫描线 + zlib，黑色像素写 0、白色写 255，含正确 CRC 的 chunk。
- 互读检查不以扩展名为准：`tests/test_codec.py::TestImageInterop` 验证我们写出的 PBM/PNG 能被我们自己的读取器还原；并可用外部工具（如 `convert out.pbm out.png`、`identify`）独立读取导出文件；外部生成的 PNG/BMP/PBM 也可经 `platecodec.plateio.load_image` 进入同一内核。

---

## 9. 参考实现与验证

- 内核包：`platecodec/`（`bits.py` 比特层与可恢复码字读取器；`plate.py` 图版模型；`codec.py` 本规格的编码器/严格流式解码器；`samples.py` 自制内容生成；`plateio.py` 图像互读；`recovery.py` 损坏注入与恢复计量；`migration.py` BPL1→BPL2 锚段迁移、密封目录、全局恢复行走与跨参考移植诊断；`analysis.py`/`bench.py` 统计；`cli.py` 命令行；`selftest.py` 自检）。
- Web 对照窗口：`plateweb/`（`server.py` 风格的 `__init__.py` + `static/index.html` + `styles.css` + `app.js`），所有编解码/统计/恢复/迁移数字均来自同一内核的 JSON API，浏览器只做渲染与交互。
- 迁移固定夹具：`scripts/build_migration_fixtures.py` 生成 `tests/fixtures/migration/` 下的窄幅尾组、锚前缀截断、长白行、受损参考、同载荷异参考移植产物与 `migration_fixtures.json`（含 SHA-256 和期望恢复快照）；生成器重复运行应得到相同哈希。
- 验证：`python3 -m platecodec.cli selftest`（8 组核心自检）、`python3 -m platecodec.cli test`（45 个 unittest：21 内核 + 7 Web API + 13 BPL2 迁移 + 4 迁移 HTTP API）、`python3 -m platecodec.cli bench --out reports/benchmark.json`。全部 8 个内置样本（自制线稿、扫描形状、随机/稀疏随机、棋盘、极短交替、全白、全黑）× 5 种策略均断言**逐像素完全恢复**（`total_diff == 0`）。

## 10. 最小解码伪代码

```text
read 16-byte header; verify magic "BPL1", version==1, header_crc
ref = None
for y in 0..height-1:
    sync, flags, plen, payload_crc, pixel_crc, _ = read 10-byte prefix
    payload = read(plen)
    verify sync == 52 42, reserved == 0, payload_crc
    mode = flags & 3
    if mode == RLE:   row = decode_rle(payload, width)   # runs sum == width
    elif mode == EDGE: row = decode_edge(payload, width, ref)
    else:             row = decode_raw(payload, width)
    verify zero padding of payload; verify crc16(pack_msb(row)) == pixel_crc
    if flags & RESTART or mode != EDGE: ref = row
    emit row y
```

---

## 11. BPL2 重启锚与参考代次迁移容器

BPL2 是迁移/恢复容器，不是对 BPL1 行码型的替换。它同时保存：

1. `LEG1`：旧连续 BPL1 流的**逐字节副本**，仍由第 2–4 节的原始工具读取；
2. `ROW1`：把历史板解码后重新编码得到的合法 BPL1 流，按段插入行级重启锚；
3. `MNF1`：带封印的 JSON 分段恢复目录，记录段边界、锚身份、每行参考行身份/代次、载荷与像素校验值。

所有历史行和迁移行都复用 `platecodec.codec.decode_row_payload`，不另写一套 EDGE 预测器。

### 11.1 BPL2 固定头（40 字节，小端）

| 偏移 | 长度 | 字段 | 约束 |
|---:|---:|---|---|
| 0 | 4 | magic | ASCII `BPL2` |
| 4 | 1 | version | `2` |
| 5 | 1 | header flags | `0` |
| 6 | 2 | width | `1..4096`（Web 上限） |
| 8 | 2 | height | `1..4096`（Web 上限） |
| 10 | 1 | anchor interval `K` | `edge_restart` 为用户 K；`rle` 策略目录 K=1 |
| 11 | 1 | reserved | `0` |
| 12 | 2 | segment count | `ceil(height / K)` |
| 14 | 2 | header CRC16 | `crc16(bytes[4:14])`，算法同 BPL1（`binascii.crc_hqx(..., 0)`） |
| 16 | 4 | manifest offset | 通常为 40 |
| 20 | 4 | manifest length | `MNF1` payload 长度 |
| 24 | 4 | legacy offset | `LEG1` chunk 起点 |
| 28 | 4 | legacy length | 旧 BPL1 字节数 |
| 32 | 4 | row-stream offset | `ROW1` chunk 起点 |
| 36 | 4 | row-stream length | 新 BPL1 字节数 |

### 11.2 TLV chunk

每个 chunk 为：

```text
kind[4] | length u32LE | chunk_crc16 u16LE | flags u16LE | payload[length]
```

- `kind`：`MNF1`、`LEG1`、`ROW1`；写入顺序固定为 manifest、legacy、row stream。
- `chunk_crc16` 覆盖精确 payload；`flags` 保留且必须为 `0`。
- 容器加载时校验 BPL2 头 CRC、各 chunk 边界、chunk CRC 和 kind；偏移/长度越界即 `MigrationFormatError`。

`MNF1` payload 是 UTF-8 JSON。文件中的 JSON 使用缩进以便检查；目录封印另对“删除 `manifest_crc16` 后、`sort_keys=True, separators=(",",":")` 的规范 JSON”计算 CRC16，并把整数写入 `manifest_crc16`。因此修改任意目录字段都会使 `verify_manifest_seal` 失败。

### 11.3 目录 schema

Schema 名：

```text
bpl2-anchored-segment-catalog/v2
```

顶层包含 `schema`、`format="BPL2"`、`format_version=2`、`width/height`、`anchor_strategy`、`anchor_interval`、`segment_count`、`legacy_stream`、`anchored_stream`、`segments[]`、`rows[]`。两个流记录均保存 `length/crc16/sha256`；`legacy_stream` 还声明其为逐字节保留的历史连续流。

每个 `rows[y]` 记录：

- 逻辑行号 `y`；
- `generation`：所属段 ID（从 0 开始）；
- 稳定行身份 `row_id = bpl2:y{y:05d}:g{generation:003}:{pixel_crc16:04x}:{sha256(packed_row)[:24]}`；
- `pixel_crc16` 与 `row_sha256`（均针对 MSB 打包、零填充后的规范行字节）；
- BPL1 模式、flags、restart、`payload_len`、`payload_crc16`、物理 `block_offset/payload_offset/block_len`；
- 非锚行的 `reference_y=y-1`、`reference_row_id` 与 `reference_generation`；锚行三者为 `null`。

每个 `segments[s]` 记录：

- `segment_id/generation`；
- 闭区间 `start_y..end_y` 与半开 `end_exclusive`；
- `anchor_y=start_y`、`anchor_row_id`、`anchor_pixel_crc16`、`anchor_sha256`；
- 锚块物理偏移/长度、整段首块偏移与 `last_block_end`；
- `segment_blocks_crc16 = crc16(concat(segment 内所有 ROW1 row blocks))`；
- `rows` 逻辑行号列表。

目录在生成时必须满足：每个段首块带 `RESTART_FLAG`，模式只能是 `RLE(0)` 或 `RAW(2)`，并用 `ref=None` 自包含解码成功；整包 `decode_all_migrated` 必须与独立 `decode_bytes(LEG1)` 得到同一 `Plate`。

### 11.4 从任意有效锚预览一段

`decode_segment(package, segment_id=..., anchor_y=..., stop_y=..., verify_identity=True)`：

1. 用目录中的段物理范围定位 `ROW1` 块；
2. 从该段目录锚开始，以 `ref=None` 调用原 BPL1 行解码器；
3. 对每行复核 payload CRC、像素 CRC、打包行 SHA-256 和目录 `row_id`；
4. `stop_y` 只截断输出，不改变锚验证；未验证身份的行不能作为恢复结果。

HTTP 对应 `POST /api/migration/segment`，请求可传 `package_b64` 与 `segment_id` 或 `anchor_y`，可选 `stop_y`。

### 11.5 截断、错误传播与“假锚”禁令

恢复行走全局逻辑 Y 顺序，而不是各自独立扫描段：

- 从 `ROW1` 的 16 字节 BPL1 帧头后按物理块前进，逻辑 Y 从 0 递增；
- 行前缀不完整、sync/保留字非法、flags/长度越界、声明块超出流尾：标记 `truncated/hdr_error/sync_error`；
- payload CRC 失败：`crc_fail`；预测解码拒绝：`decode_fail`；像素 CRC 不符：`pix_mismatch`；解码像素与目录身份不符：`identity_mismatch`；
- 发生故障后，当前 EDGE 参考链冻结；后续不能确认的非锚完整块标记 `propagated`，直到遇到下一个通过全部认证的目录锚；
- 只有同时满足以下条件的候选位置才能成为恢复锚：
  1. 位于当前故障逻辑 Y 之后且对应目录中 `anchor_y >= after_y` 的段锚；
  2. 块前缀/sync/flags/长度合法且 payload CRC 正确；
  3. 带 `RESTART_FLAG` 且模式为 RLE/RAW；
  4. 以 `ref=None` 和正确逻辑 Y 经原始预测器解码成功；
  5. 像素 CRC、完整 SHA-256、`row_id` 与目录锚完全一致。

不完整锚（例如只切到锚行前缀或半个 payload）最多进入 `anchors_rejected`，绝不能写入 `anchors_available` 或被报告为 `recovered`。第一个认证锚在故障之后被标记 `recovered`，并设置 `recovered_at`；错误范围为首个坏行到最后一个传播/未确认行。若到流尾仍无认证锚，`recovered_at=null`，尾部逻辑行标记 `missing`。

标准状态词为：`ok`、`anchor_ok`、`recovered`、`truncated`、`unconfirmed`、`crc_fail`、`decode_fail`、`pix_mismatch`、`identity_mismatch`、`wrong_reference`、`sync_error`、`hdr_error`、`anchor_unavailable`、`propagated`、`missing`。

### 11.6 跨文件同载荷/异参考移植

固定对照为 16×3、K=2：

- 源 A：`y0=全白`、`y1=全黑`、`y2=交替条纹`；
- 目标 B：`y0=全黑`、`y1=全白`、`y2=同一交替条纹`；
- A/B 的 y1 均为 EDGE、零边缘且 `start_xor=1`，物理 payload 都是 `b"\xc0"`；
- 同一 payload 在白色参考下解出全黑行，在黑色参考下解出全白行。

把源 y1 物理块移植到目标文件后，payload CRC 仍可正确，但该块携带源图的像素 CRC；在目标前一参考行下严格 `decode_bytes` 会抛出 `PixelCRCError`，诊断报告给出 `wrong_reference=true`、`strict_error_type="PixelCRCError"`、存储/重算像素 CRC、与源原行及目标原行的像素差，以及两个参考行身份。`y=2` 是 RLE 重启锚，独立解码且像素 CRC/内容正确，因此错误引用不会污染后续合法重启点。

### 11.7 命令、API 与夹具入口

```bash
python3 -m platecodec.cli migrate old.bpl new.bpl2 --interval 8 --strategy edge_restart
python3 -m platecodec.cli migration-inspect new.bpl2
python3 scripts/build_migration_fixtures.py
```

Web API：

- `POST /api/migrate`：来源图版 + `interval/strategy/recovery`，返回 BPL2 包、封印目录、校验、板图与可选恢复报告；
- `POST /api/migration/segment`：按 `segment_id`/`anchor_y`/`stop_y` 解码并验证一段；
- `GET /api/migration/cross-reference`：返回三块跨参考 BPL1 与移植诊断。

界面的 “BPL2 迁移” 标签页提供五个确定性场景、段选择、`stop_y`、BPL2/跨参考文件下载，并用画布叠加红色错误范围、橙色传播行、绿色认证/恢复锚与蓝色段边界。
