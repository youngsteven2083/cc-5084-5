# BPL1 · 黑白图版二值压缩器与压缩对照窗口

面向**黑白二值图版（line-art plate）**的自研压缩器：行内游程（RLE）+ 前一参考行边缘变化（EDGE_REF）编码，带明确的颜色起始值、行结束、参考重置语义；支持分段读取、未决码字状态、超宽即时拒绝、损坏参考行的两种恢复策略与失效计量；附带可操作的 Web 压缩对照窗口与逐行差异定位。

- 纯 Python 标准库实现（Python ≥ 3.10，开发环境 3.11.2），**无 pip 依赖、无 PIL/numpy**。
- BPL1 是本项目自定义格式（规格见 [`SPEC.md`](SPEC.md)，界面内也可直接打开 `/SPEC.md`）。
- 没有把输入转成其它格式后委托通用压缩器；编码内核只实现 RLE/EDGE/RAW 三种二值码型。
- 全部 8 个内置内容 × 5 种策略均通过**逐像素完全恢复**断言；28 个自动化测试 + 8 组自检全部通过。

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

## 命令行

```bash
python3 -m platecodec.cli selftest                 # 8 组核心自检
python3 -m platecodec.cli test                    # 运行 tests/ 全部 unittest（28 个）
python3 -m platecodec.cli bench --out reports/benchmark.json   # 全内容基准 + 损坏矩阵

python3 -m platecodec.cli encode  input.png out.bpl --mode edge_restart --interval 8
python3 -m platecodec.cli decode  out.bpl out.png  # 或 out.pbm（按扩展名选择写出器）
python3 -m platecodec.cli inspect out.bpl         # 头信息 + 严格解码 + CRC 校验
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
  analysis.py bench.py #   Web 分析契约与基准矩阵
  cli.py selftest.py   #   命令行与自检
plateweb/              # 对照窗口服务（stdlib http.server + 原生 HTML/CSS/JS）
  __init__.py          #   HTTP API：/api/samples /api/sample/<id> /api/analyze /api/bench
  static/              #   index.html / styles.css / app.js
tests/                 # test_codec.py（21）+ test_web_api.py（7）
scripts/run_ui.sh      # 界面启动脚本
SPEC.md                # BPL1 完整格式约定与恢复语义
reports/benchmark.json # 基准数据
examples/              # 示例码流与互读产物
```

## 验证与互读

- `python3 -m platecodec.cli test`：**28 tests OK**（极端内容全模式往返、分块/逐字节未决读取、超宽/截断/坏 CRC/坏 magic 拒绝、两种恢复策略权衡、图像互读、HTTP API 契约）。
- 基准关键数字（320×240，原始位图 9600 B，含成帧）：自制线稿 auto 4120 B（0.429×）、edge_restart K8 4683 B；全白/全黑 auto 2658 B（0.277×）；极短交替与随机图 auto 诚实选择 RAW（约 12017/12022 B，≈1.25×，成帧开销如实计入）；随机图强制 EDGE 会膨胀到 42573 B（4.435×）——边缘噪声导致压缩变差的案例在基准与界面中原样保留。
- 损坏恢复：线稿 edge + isolate 在 y=120 故障时失效跨度 120 行（到流尾）；edge_restart K=8 + isolate 跨度被限制在 ≤8 并在 y=128 恢复，重启额外码长仅数十至数百字节；edge + delay 可借助稳定边框边缘在 y=235 经像素 CRC 认证自愈；棋盘 delay 约 2 行自愈。
- 公开格式互读（本机 ImageMagick 6.9.11 实测）：`identify` 可读取本项目写出的 P4 PBM 与 8-bit 灰度 PNG；`convert` 由我们的 PBM 生成的 PNG/BMP 再经 `plateio.load_image` 读回与原图**零差异**；CLI 解码出的 PBM 与规范导出逐字节相同。BPL1 本身是自定义格式，不宣称与任何通用压缩格式扩展名兼容。

## 环境说明

- 运行内核/界面/测试仅需 Python 3.10+ 标准库。
- 可选：ImageMagick（`convert`/`identify`）仅用于外部互读抽查，不是运行依赖。
- 当前环境无浏览器二进制，前端已通过 `node --check app.js` 语法检查、HTML/JS 元素 ID 一致性静态核对与全部 HTTP API 级测试；界面在标准浏览器中打开即可使用。
