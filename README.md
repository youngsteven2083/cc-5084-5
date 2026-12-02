# BPL1 · 黑白图版二值压缩器与压缩对照窗口

面向**黑白二值图版（line-art plate）**的自研压缩器：行内游程（RLE）+ 前一参考行边缘变化（EDGE_REF）编码，带明确的颜色起始值、行结束、参考重置语义；支持分段读取、未决码字状态、超宽即时拒绝、损坏参考行的两种恢复策略与失效计量；附带可操作的 Web 压缩对照窗口与逐行差异定位。

- 纯 Python 标准库实现（Python ≥ 3.10，开发环境 3.11.2），**无 pip 依赖、无 PIL/numpy**。
- BPL1 是本项目自定义格式（规格见 [`SPEC.md`](SPEC.md)，界面内也可直接打开 `/SPEC.md`）；BPL2 是在同一 BPL1 行码之上增加的重启锚/参考代次迁移容器，完整语义见 [`SPEC.md` 第 11 节](SPEC.md#11-bpl2-重启锚与参考代次迁移容器)。
- 没有把输入转成其它格式后委托通用压缩器；编码内核只实现 RLE/EDGE/RAW 三种二值码型。
- 全部 8 个内置内容 × 5 种策略均通过**逐像素完全恢复**断言；**45 个自动化测试 + 8 组自检全部通过**。
- BPL2 迁移会字节级保留旧连续 `LEG1` 流、转码带行级重启锚的 `ROW1`，并封存 `MNF1` 段目录；覆盖窄幅尾组截断、锚前缀假锚、长白行、受损参考传播、中断重试、同载荷异参考移植与跨文件错误引用诊断。

## 启动压缩对照窗口（界面）

```bash
# 方式一：启动脚本（推荐）
bash scripts/run_ui.sh

# 方式二：直接用模块启动（在仓库根目录 /workspace 下）
python3 -m plateweb
# 自定义端口 / 自动打开浏览器
python3 -m plateweb --host 127.0.0.1 --port 9000 --open
```

启动后终端打印 `interface: http://127.0.0.1:8765/`，用浏览器打开该地址即可。
（脚本会把仓库根目录加入 `PYTHONPATH`；若从其它目录运行模块，请先 `export PYTHONPATH=/workspace`。）

界面是**内核驱动**的：浏览器只负责渲染，所有编码、严格解码、逐行差异、恢复计量、基准数字都由 `platecodec` 内核经 `/api/analyze`、`/api/bench` 返回；内核错误以红色横幅反馈到图版结果区。

### 界面操作

1. **图版来源**：点击 8 张内置样本卡（自制线稿 / 扫描形状 / 随机二值图 / 稀疏随机 / 棋盘 / 极短交替 / 全白 / 全黑），或选择本地图片（浏览器内按阈值/反相二值化，支持 PNG/JPEG/WebP/BMP）。随机样本可用种子 + “换种子预览”复现。
2. **参考模式**：`auto`（逐行择短）、`rle`（每行独立重启）、`edge`（纯行间边缘）、`edge_restart`（边缘 + 周期重启 K=2/4/8/16/32，默认 K=8）、`raw`（原始位图基线）。
3. **损坏实验（可选）**：勾选后指定故障行 y、故障类型（位翻转/截断/字节丢失）、翻转位数、种子与恢复策略（`isolate` 重启隔离 / `delay` 冻结参考延迟恢复 + 逐行 CRC 校验）。
4. 点击 **编码 · 解码 · 逐行比对**：结果区显示解码图版（红色叠加=与原始不一致像素）、原始图版、损坏恢复图版三个标签页；下方**逐行差异柱状图**可点击定位，图版本身也可点击/悬停选行；右侧显示码长、压缩率、bpp、成帧开销、行模式芯片、五策略对照条（点击切换结果视图）、损坏计量卡片与逐行状态列表。
5. **导出**：下载本次主策略的 `.bpl` 码流（`primary.encoded_b64`），或导出当前画布 PNG；顶部“运行全内容基准”弹窗展示码长/压缩率/损坏矩阵。
6. **BPL2 迁移实验室**：点击顶部“BPL2 迁移实验室”或中间标签页 `BPL2 迁移`。可选择 K=2/4/8/16 与 `edge_restart`/`rle`，迁移当前来源图版，或一键运行五个确定性场景。结果画布用红框/红带标出坏行与错误引用范围，橙带标出 EDGE 错误传播，绿框/圆点标出认证恢复锚和后续合法重启，蓝框标出所选段；下方行状态列表可点击定位，段选择器支持从任意目录有效锚解码并设置 `stop_y`，还可下载 `.bpl2` 与跨参考实验的三块 `.bpl`。

## BPL2 迁移与恢复实验

迁移入口位于 `platecodec/migration.py`。它不是另起一套预测器：旧连续 BPL1 先由原有 `parse_bpl1`/`decode_row_payload` 读取，历史板重新编码为带周期 RLE/RAW 重启锚的 BPL1 `ROW1`；旧字节流原样存入 `LEG1`，段边界、锚 SHA/CRC、每行参考行身份与代次、payload/pixel CRC、段块校验和以及 manifest CRC 封印写入 `MNF1`。

确定性场景与预期边界：

| 场景 | 固定输入 | 注入/实验 | 已验证结果 |
|---|---|---|---|
| 窄幅尾组截断 | 8×12 `0x55` 条纹，K=4，锚 y=0/4/8 | y=7 尾块局部截断 | 错误 `y7`，传播 1 行，`y8` 认证恢复 |
| 锚行前缀截断 | 同上 | y=8 锚块前 25% 被切 | y8 拒绝进入锚列表，y9–11 `missing`；可用锚仅 `[0,4]`，确认 `y0..7` |
| 长白行 + 中断重试 | 256×24 全白，K=8 | 写一半 `.partial`，再原子重试 | 重试包与一次生成逐字节相同；完好行与独立 `decode_bytes(legacy)` 逐行相等；y12 位翻转为 `12..15` 传播、y16 恢复 |
| 受损参考 | 32×32 条纹，K=8 | y10 单 bit 翻转（seed 7） | y10 `crc_fail`，y11–15 `propagated`，y16 `recovered` |
| 同载荷/异参考移植 | 16×3，A 白参考/B 黑参考 | 移植相同 EDGE payload `c0` 的 y1 | 严格解码报 `PixelCRCError`，与源原行差 16 px、与目标原行差 0；y2 RLE 重启仍验证为 `recovered` |

重新生成 `tests/fixtures/migration/` 下的全部确定性码流/截断产物与 `migration_fixtures.json`（含 SHA-256 和期望恢复快照）：

```bash
python3 -I scripts/build_migration_fixtures.py
```

Python API 示例：

```python
from platecodec import (
    migrate_bpl1_bytes,
    load_migration_package,
    decode_segment,
    run_migration_recovery,
    build_cross_reference_pair,
)

package = migrate_bpl1_bytes(legacy_bpl, interval=4, strategy="edge_restart")
loaded = load_migration_package(package.data)
segment = decode_segment(loaded, anchor_y=8, stop_y=11)
report = run_migration_recovery(loaded, {"row": 7, "kind": "local_truncate", "cut_fraction": 0.5})
source, target, transplanted, transplant_report = build_cross_reference_pair()
```

HTTP 接口由同一内核驱动：`POST /api/migrate`、`POST /api/migration/segment`、`GET /api/migration/cross-reference`；请求/响应字段见 `tests/test_migration_api.py`。

## 命令行

```bash
python3 -m platecodec.cli selftest                 # 8 组核心自检
python3 -m platecodec.cli test                    # 运行 tests/ 全部 unittest（45 个）
python3 -m platecodec.cli bench --out reports/benchmark.json   # 全内容基准 + 损坏矩阵

python3 -m platecodec.cli encode  input.png out.bpl --mode edge_restart --interval 8
python3 -m platecodec.cli decode  out.bpl out.png  # 或 out.pbm（按扩展名选择写出器）
python3 -m platecodec.cli inspect out.bpl         # 头信息 + 严格解码 + CRC 校验

python3 -m platecodec.cli migrate old.bpl new.bpl2 --interval 8 --strategy edge_restart
python3 -m platecodec.cli migration-inspect new.bpl2
```

`encode` 成功后会立即用内核严格读回并断言逐像素一致，退出码非 0 表示恢复失败。
`examples/` 下附带 6 个示例 `.bpl` 与 PBM/PNG 预览；`reports/benchmark.json` 是最近一次基准结果。

## 目录结构

```
platecodec/            # 二值图版内核（格式 + 编解码 + 恢复 + 统计 + CLI）
  bits.py              #   MSB 比特 writer/reader、Elias-gamma/zigzag、可恢复码字状态机
  plate.py             #   Plate 1-bit 图版模型与逐行差异
  codec.py             #   BPL1 规格实现：帧/行块、RLE/EDGE/RAW、StreamDecoder
  samples.py           #   自制线稿、扫描形状、随机/极端内容（确定性种子）
  plateio.py           #   PNG/BMP/PBM 读取子集 + PBM/PNG 写出（纯 stdlib）
  recovery.py          #   故障注入、isolate/delay 恢复、失效范围与额外码长计量
  migration.py         #   BPL2 容器、MNF1 封印目录、锚段解码、全局恢复行走、移植诊断
  analysis.py bench.py #   Web 分析契约与基准矩阵
  cli.py selftest.py   #   命令行与自检（含 migrate/migration-inspect）
plateweb/              # 对照窗口服务（stdlib http.server + 原生 HTML/CSS/JS）
  __init__.py          #   HTTP API：samples、analyze、bench、migration、cross-reference
  static/              #   index.html / styles.css / app.js（含 BPL2 迁移实验室）
tests/                 # test_codec.py（21）+ test_web_api.py（7）+ test_migration.py（13）+ test_migration_api.py（4）
tests/fixtures/migration/  # 确定性 BPL1/BPL2/截断/移植产物与 SHA 清单
scripts/run_ui.sh      # 界面启动脚本
scripts/build_migration_fixtures.py  # 重建迁移固定夹具并断言期望恢复边界
SPEC.md                # BPL1 完整格式约定、恢复语义与 BPL2 迁移容器（第 11 节）
reports/benchmark.json # 基准数据
examples/              # 示例码流与互读产物
```

## 验证与互读

- `python3 -m platecodec.cli test`：**45 tests OK**（21 个 BPL1 内核、7 个 Web API、13 个 BPL2 迁移、4 个迁移 HTTP API）。迁移测试覆盖 BPL2 往返与封印篡改、任意锚/`stop_y` 段解码、目录 lineage、窄幅局部/前缀截断、受损参考传播、夹具 SHA 校验、中断原子重试与独立逐行解码、同载荷异参考移植、CLI 子进程。
- 迁移场景的确定性数值已由测试固定：窄幅局部截断 `(error_start, error_end, recovered_at)=(7,7,8)`；锚前缀截断为 `(8,None)` 且拒绝锚 8；32×32 受损参考为 `(10,15,16)`；跨参考移植检出 `PixelCRCError`、16 个源像素差异且 y2 重启保持验证。
- 基准关键数字（320×240，原始位图 9600 B，含成帧）：自制线稿 auto 4120 B（0.429×）、edge_restart K8 4683 B；全白/全黑 auto 2658 B（0.277×）；极短交替与随机图 auto 诚实选择 RAW（约 12017/12022 B，≈1.25×，成帧开销如实计入）；随机图强制 EDGE 会膨胀到 42573 B（4.435×）——边缘噪声导致压缩变差的案例在基准与界面中原样保留。
- 损坏恢复：线稿 edge + isolate 在 y=120 故障时失效跨度 120 行（到流尾）；edge_restart K=8 + isolate 跨度被限制在 ≤8 并在 y=128 恢复，重启额外码长仅数十至数百字节；edge + delay 可借助稳定边框边缘在 y=235 经像素 CRC 认证自愈；棋盘 delay 约 2 行自愈。
- 公开格式互读（本机 ImageMagick 6.9.11 实测）：`identify` 可读取本项目写出的 P4 PBM 与 8-bit 灰度 PNG；`convert` 由我们的 PBM 生成的 PNG/BMP 再经 `plateio.load_image` 读回与原图**零差异**；CLI 解码出的 PBM 与规范导出逐字节相同。BPL1 本身是自定义格式，不宣称与任何通用压缩格式扩展名兼容。

## 环境说明

- 运行内核/界面/测试仅需 Python 3.10+ 标准库。
- 可选：ImageMagick（`convert`/`identify`）仅用于外部互读抽查，不是运行依赖。
- 当前环境无浏览器二进制，前端已通过 `node --check app.js` 语法检查、HTML/JS 元素 ID 一致性静态核对与全部 HTTP API 级测试；界面在标准浏览器中打开即可使用。
