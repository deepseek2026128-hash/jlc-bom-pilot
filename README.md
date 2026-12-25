# JLC-BOM-Pilot（立创 BOM 智优 Agent）

[![CI](https://github.com/deepseek2026128-hash/jlc-bom-pilot/actions/workflows/ci.yml/badge.svg)](https://github.com/deepseek2026128-hash/jlc-bom-pilot/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.10%2B-blue)
![EasyEDA Pro](https://img.shields.io/badge/EasyEDA%20Pro%20CLI-v4.1.140%20Verified-brightgreen)
![License](https://img.shields.io/badge/License-MIT-green)

**#嘉立创EDA AI生态热身赛** · **AI Agent 赛道（Agent / Skill / Workflow）**

> 面向 **嘉立创 EDA 专业版（`.eprj3` & 原生 CLI）** 与 **立创商城 / 嘉立创 SMT 供应链** 的 AI 硬件 BOM 降本、缺货平替与基础库优化 Agent。
> **核心理念**：大模型负责供应链推理与中文工程解释，确定性物理/电气安全门禁（`R01~R10`）守住硬件零容错底线，原生 `.eprj3` / 实时编辑器两段式安全回写 + 官方 `lceda-pro format validate` & `sch_Drc` 双重验证，失败自动字节级回滚。

---

## 一、 核心痛点与差异化价值

在“嘉立创 EDA 画图 → 立创商城选料 → 嘉立创 SMT 贴片”的真实研发闭环中，硬件工程师高频踩坑：
1. **SMT 扩展库换料费居高不下**：随手选了十几种扩展库（Extended Part）阻容、二极管与 LDO，5 片打样光换料费就要多花 ¥140~¥300+。
2. **缺货/停产与社区伪编号埋雷**：复刻开源工程或老板改版时，BOM 混入零库存料号或立创社区伪编号（`C99xxxxxxx`），直到下单才被迫返工。
3. **纯 LLM / 朴素脚本盲选极易烧板**：无安全门禁的 AI 选型在 4 块实测板卡中触发了 **9 起致命电气隐患**（例如把 20V/24V 电源轨上的 50V 电容错降级为 10V/25V 基础库，或把 3A 肖特基 `SS34` 错降级为 1A `SS14`）。

### JLC-BOM-Pilot 亮点总览
- **零第三方重依赖**（纯 Python 3.10+ 标准库），1 秒安装，跨平台即开即用；
- **物理感知电气安全门禁（`R01~R10`）**：自动从原理图导线网络推断电源轨电压（`VBUS_20V`、`VIN_24V` 等），执行 **1.5× 轨压降额**、**介质等级不降级（C0G > X7R > X5R > Y5V）**、**MLCC DC-Bias 预警**、**电阻热功率 $V^2/R$ 预警**、**二极管/MOSFET 电压与电流 SOA 校验**、**LDO 引脚族与电流校验**、**拦截 `C99` 伪编号**，并在模型选错时触发 **ReAct 自纠循环**；
- **双通道原生 EDA 深度闭环（实测 `lceda-pro` v4.1.140）**：
  - **离线/文件通道**：确定性 `.eprj3` V3 日志解析 + `ticket+1` 增量回写 + 自动快照备份与一键 `rollback` + 官方 `lceda-pro format validate`（0 Error, 0 Warning）；
  - **在线实时会话通道（`live-optimize`）**：直连当前打开的嘉立创 EDA 桌面客户端，攻克原生 `replace` 对跨厂家符号外框 >5% 容差返回 `REPLACE_REJECTED` 的真实工程痛点，实现**两段式安全替换**（`replace` → 剥离 9 个结构保留键的 `update`），100% 保留 `Unique ID` 与网表，并联动 `eda.sch_Drc.check` 与 `eda.pcb_Document.importChanges` + `pcb_Drc.checkDetailed`；
- **工程交付一键就绪**：自动生成**深色交互式单文件 HTML 可视化仪表盘**（含 5/20/100/500 片多批量成本曲线、安全门禁拦截审计、可搜索筛选明细表）+ **嘉立创 SMT 标准分组 BOM CSV**；
- **全生态宿主兼容 & 10 家全球模型厂商矩阵**：CLI + 标准 **MCP Server（7 个工具）** + 通用 **Agent Skill**（兼容 Antigravity / Claude Code / Cursor / Codex / OpenClaw / Trae / Windsurf）+ `eval/run_matrix.py` 一键同任务评测。

---

## 二、 4 个真实 `.eprj3` 验收工程实测与基线消融对比

> 完整消融分析见 [`ABLATION_REPORT.md`](ABLATION_REPORT.md)；交互式可视化报告示例见 [`docs/sample_report_case2.html`](docs/sample_report_case2.html)。

| 测试工程 | 核心验证场景 | 无门禁基线致命隐患 | JLC-BOM-Pilot 拦截危险候选 | JLC-BOM-Pilot 隐患 | 基础库覆盖率 | SMT 换料费 (5片) | 综合节省 (5片) |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | ---: |
| `examples/case1_esp32_iot_node` | ESP32-C3 物联网节点：批量扩展库阻容 + LDO 降本 | 2 起 | 7 项 | **0** | **10.0% → 90.0%** | **¥180 → ¥20** | **¥161.29** |
| `examples/case2_typec_pd_power` | Type-C PD 20V 供电板：**20V 轨 1.5× (30V) 耐压门禁** | 3 起 | 10 项 | **0** | **0.0% → 75.0%** | **¥140 → ¥40** | **¥100.87** |
| `examples/case3_sensor_hub_shortage` | 工业传感器采集板：**缺货平替 + `C99` 伪编号拦截 + 3合1合并** | 1 起 | 5 项 | **0** | **0.0% → 88.9%** | **¥180 → ¥20** | **¥160.28** |
| `examples/case4_motor_24v_driver` | 24V 直流电机驱动板：**24V 轨 (36V) + 肖特基 3A SOA + MOSFET** | 3 起 | 5 项 | **0** | **0.0% → 75.0%** | **¥160 → ¥40** | **¥122.06** |
| **汇总（35 颗器件）** | **全部 4 个工程均通过 `lceda-pro format validate` (0 Error, 0 Warning)** | **9 起烧板风险** | **27 项拦截** | **0（零隐患）** | — | **累计省 ¥540** | **¥544.50** |

---

## 三、 快速上手与一键复现（AI 初审 / 评委复现指南）

### 1. 安装（纯 Python 标准库，零编译、零第三方依赖）

```bash
git clone https://github.com/deepseek2026128-hash/jlc-bom-pilot.git
cd jlc-bom-pilot
pip install -e .
```

### 2. 一键全场景体验（无需配置 API Key，不修改原工程文件）

```bash
# 10 秒跑完全部 4 个内置 .eprj3 工程，输出降本与安全门禁拦截总表
jlc-bom-pilot demo --no-eda-verify

# 一键运行全部 34 项自动化验收测试（含 12 项审计回归 + .epro2 归档 + ReAct + MCP）
# Windows PowerShell
$env:PYTHONPATH="src"; python -m unittest discover -s tests -v
# macOS / Linux
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

### 3. 核心 CLI 命令一览（同时支持 `.eprj3` 目录、`.eprj3` 文件以及在线版导出的 `.epro2` 压缩包）

```bash
# 检查本地嘉立创 EDA CLI 桥接连通性与已配置模型厂商
jlc-bom-pilot doctor

# 1) 审计 BOM 成本与供应链风险（非侵入式；支持 .eprj3 目录或 .epro2 文件）
jlc-bom-pilot audit examples/case2_typec_pd_power --qty 5

# 2) 执行优化 + 生成交互式 HTML 可视化仪表盘 + 导出嘉立创 SMT 标准 BOM CSV
jlc-bom-pilot optimize examples/case2_typec_pd_power --qty 5 \
  --output-html report_case2.html --export-bom bom_case2_jlc.csv

# 3) 支持直接优化立创在线版导出的 .epro2 压缩包（自动产出 *_optimized.epro2）
jlc-bom-pilot optimize my_board.epro2 --apply --output-epro2 my_board_optimized.epro2

# 4) 开启实时立创库搜索 + 安全回写 .eprj3 + 工程策略锁（位号锁/精密网络锁/最低库存/降额倍数）
jlc-bom-pilot init-policy examples/case1_esp32_iot_node
jlc-bom-pilot optimize examples/case1_esp32_iot_node --live --apply --min-stock 1000 --derating 1.5

# 5) 查看备份快照或一键字节级回滚
jlc-bom-pilot rollback examples/case1_esp32_iot_node --list
jlc-bom-pilot rollback examples/case1_esp32_iot_node

# 6) 直接连接当前已打开的嘉立创 EDA 专业版 GUI 工程执行实时优化 + DRC / PCB 同步
jlc-bom-pilot sessions
jlc-bom-pilot live-optimize --apply --sync-pcb --output-html live_report.html

# 7) 独立运行官方 V3 格式校验（含 lceda-pro format validate）
jlc-bom-pilot verify examples/case4_motor_24v_driver

# 8) 运行基线消融对比实验（无需手设 PYTHONPATH，直接刷新 ABLATION_REPORT.md）
python eval/ablation_benchmark.py
```

---

## 四、 全球多模型厂商同任务兼容性评测

内置零依赖适配器，支持 **10 家全球模型厂商**（OpenAI / Anthropic / Google Gemini / DeepSeek / 通义千问 Qwen / 智谱 GLM / 月之暗面 Kimi / MiniMax / 字节豆包 Doubao / xAI Grok），同时支持 **OpenRouter 单 Key 一键评测 9 家全球厂商**：

```bash
cp .env.example .env
# 方式 A：在 .env 中填入各厂商官方 API Key
python eval/run_matrix.py --config eval/models.example.json --only-configured

# 方式 B：在 .env 中仅填一个 OPENROUTER_API_KEY，一键同任务横评 9 家全球模型厂商
python eval/run_matrix.py --config eval/models.openrouter.example.json --only-configured
```

---

## 五、 接入主流 AI Agent 宿主（MCP Server & Agent Skill）

### MCP Server（7 个标准化工具，JSON-RPC 2.0 over stdio）

```json
{
  "mcpServers": {
    "jlc-bom-pilot": {
      "command": "python",
      "args": ["-m", "jlc_bom_pilot", "mcp"],
      "env": {
        "PYTHONPATH": "D:/jlc/src"
      }
    }
  }
}
```

暴露工具：`jlc_bom_inspect`、`jlc_bom_audit`、`jlc_bom_optimize`、`jlc_bom_verify`、`jlc_catalog_search`、`jlc_bom_export_csv`、`jlc_bom_rollback`。

### Agent Skill
直接加载 [`skills/jlc-bom-pilot/SKILL.md`](skills/jlc-bom-pilot/SKILL.md) 即可在 Google Antigravity、Claude Code、Cursor、Codex、OpenClaw、Trae、Windsurf 中按规范自动执行。

---

## 六、 文档与报告索引

- 基线消融实验报告：[`ABLATION_REPORT.md`](ABLATION_REPORT.md)
- 全球多模型兼容性实测报告：[`COMPATIBILITY_REPORT.md`](COMPATIBILITY_REPORT.md)
- 交互式可视化报告示例：[`docs/sample_report_case2.html`](docs/sample_report_case2.html)
- 量化目标验收表：[`docs/acceptance-matrix.md`](docs/acceptance-matrix.md)
- 系统架构与工程设计规范：[`docs/design-spec.md`](docs/design-spec.md)
- 演示视频分镜与脚本：[`docs/demo-video-script.md`](docs/demo-video-script.md)
- 连续开发日志：[`docs/devlog.md`](docs/devlog.md)

## License

[MIT License](LICENSE)
