# JLC-BOM-Pilot（立创 BOM 智优 Agent）

**#嘉立创EDA AI生态热身赛** · **AI Agent 赛道（Agent / Skill / Workflow）**

> 面向 **嘉立创 EDA 专业版（`.eprj3` & 原生 CLI）** 与 **立创商城 / 嘉立创 SMT 供应链** 的 AI 硬件 BOM 降本、缺货平替与基础库优化 Agent。
> **核心理念**：大模型做供应链决策与中文工程解释，确定性电气安全门禁守住硬件零容错底线，原生 `.eprj3` 增量回写 + `lceda-pro format validate` 闭环验证，失败自动字节级回滚。

---

## 一、 为什么做 JLC-BOM-Pilot？

在“嘉立创 EDA 画图 → 立创商城选料 → 嘉立创 SMT 贴片”的真实研发闭环中，硬件工程师高频踩坑：
1. **SMT 扩展库换料费爆炸**：随手选了十几种扩展库（Extended Part）阻容和 LDO，5 片打样光换料费就要多花 ¥140~¥300+。
2. **缺货/停产与社区伪编号埋雷**：复刻开源工程或老项目改版时，BOM 混入零库存料号或 `C99xxxxxxx` 社区伪编号，直到 SMT 下单才被迫返工。
3. **纯 LLM 盲选极易烧板**：普通 AI 聊天助手只看“容值+封装”，常把 **20V PD VBUS 轨上的 50V 电容错降级为 10V/16V 基础库电容**，或者把 `X7R` 降级成 `Y5V`、把 0603 错换成 0805。

**JLC-BOM-Pilot** 构建了完整的工程闭环：
- **零第三方重依赖**（纯 Python 3.10+ 标准库），1 秒安装，跨平台即开即用；
- **原生对接嘉立创 EDA 专业版 v4.1.70+ CLI**（实测版本 `4.1.140.8cc86230`）：实时调用 `eda.lib_Device.batchSearchDevices` 检索立创基础库/扩展库，并调用 `lceda-pro format validate` 做官方格式门禁；
- **三种宿主接入形态**：独立 CLI（`jlc-bom-pilot`）、标准 **MCP Server（stdio）**、通用 **Agent Skill（`skills/jlc-bom-pilot/SKILL.md`）**，兼容 Google Antigravity、Claude Code、Cursor、Codex、OpenClaw、Trae、Windsurf；
- **全球 10 家模型厂商统一适配 + 同任务自动化评测矩阵**（`eval/run_matrix.py`）。

---

## 二、 系统架构

```text
宿主层: CLI (jlc-bom-pilot) | MCP Server (JSON-RPC stdio) | Agent Skill (SKILL.md)
                                      │
                                      ▼
推理层: Multi-Provider LLM Adapter (10家全球厂商统一适配) + ReAct 门禁驳回自纠循环
                                      │
                                      ▼
门禁层: 确定性电气安全门禁 (R01~R10) + 嘉立创 SMT 换料费与冗余合并核算引擎
        • R01 拦截 C99 伪编号与零库存    • R02 严格封装匹配 (禁止跨封装毁焊盘)
        • R03 阻值/容值/输出电压精确匹配  • R04 高压轨 1.5x 耐压降额 (如 20V→>=30V)
        • R05 精度不降级 · R06 功率不降级 • R07 介质不降级 (C0G>X7R>X5R>Y5V)
        • R08 LDO 引脚族/电流/输入耐压校验
                                      │
                                      ▼
EDA 底座: .eprj3 V3 日志解析器 + ticket+1 增量回写器 (Unique ID/网表100%守恒)
          + 快照备份/一键回滚 + lceda-pro CLI Bridge (batchSearchDevices / format validate)
```

---

## 三、 3 个可一键复现的真实 `.eprj3` 验收案例（实测结果）

> 以下结果均经本地 `lceda-pro` v4.1.140.8cc86230 实时联调（`--live --apply`）与官方 `lceda-pro format validate` 实测验证（均为 **0 ERROR, 0 WARNING**）：

| 测试工程 | 核心验证场景 | 基础库覆盖率 | SMT 换料费 (5片) | 综合节省 (5片) | 关键门禁与验证结果 |
| :--- | :--- | :---: | :---: | :---: | :--- |
| `examples/case1_esp32_iot_node` | ESP32-C3 物联网节点：批量扩展库阻容 + LDO 基础库降本 | **10.0% → 90.0%** | **¥180 → ¥20 (-88.9%)** | **¥161.29** | U1(ESP32) 安全保留，U2/R1~R4/C1~C3 全部无损升级基础库；`Unique ID` & 网表 100% 守恒 |
| `examples/case2_typec_pd_power` | Type-C PD 20V 供电板：**高压轨 1.5x 耐压降额安全门禁** | **0.0% → 75.0%** | **¥140 → ¥40 (-71.4%)** | **¥100.87** | **100% 拦截**将 20V 轨 0603 电容 C1 降级为 10V(`C19702`)/25V(`C96446`) 的致命错误；同时安全将 0805 C2 升级为 50V 基础库 `C440198`、C3 升级为 50V `C307331` |
| `examples/case3_sensor_hub_shortage` | 工业传感器采集板：**缺货平替 + `C99` 伪编号拦截 + 3 合 1 料号合并** | **0.0% → 88.9%** | **¥180 → ¥20 (-88.9%)** | **¥160.28** | 100% 清除伪编号 `C9900003397`(U1→`C6186`) 与 2 颗缺货器件(R1/R2)；将 3 种不同扩展库 10k 0402 合并为 1 种基础库 `C25744` |

---

## 四、 快速上手与一键复现（AI 初审 / 评委复现指南）

### 1. 安装（无需编译，无第三方依赖）

```bash
git clone https://github.com/deepseek2026128-hash/jlc-bom-pilot.git
cd jlc-bom-pilot
pip install -e .
# 若不方便 pip install，直接设置 PYTHONPATH=src 即可用 python -m jlc_bom_pilot 运行
```

### 2. 检查环境与嘉立创 EDA CLI 连通性

```bash
python -m jlc_bom_pilot doctor
```

### 3. 一键运行全部 14 项自动化验收测试（单元测试 + 3 大案例端到端 + 回滚 + MCP）

```bash
# Windows PowerShell
$env:PYTHONPATH="src"; python -m unittest discover -s tests -v

# macOS / Linux
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

### 4. 运行 3 个独立测试案例（可先 Dry-Run 预演，或加 `--apply` 真实回写工程）

```bash
# 案例 1：ESP32-C3 物联网节点（审计 + 优化预演）
python -m jlc_bom_pilot audit examples/case1_esp32_iot_node --qty 5
python -m jlc_bom_pilot optimize examples/case1_esp32_iot_node --qty 5

# 案例 2：Type-C PD 20V 供电板（重点观察 C1 高压 20V 轨 1.5x 耐压降额门禁拦截）
python -m jlc_bom_pilot optimize examples/case2_typec_pd_power --qty 5

# 案例 3：工业传感器采集板（缺货平替 + C99 伪编号拦截 + 冗余合并）
python -m jlc_bom_pilot optimize examples/case3_sensor_hub_shortage --qty 5

# 启用嘉立创 EDA 实时系统库搜索 + 接入真实大模型（示例：DeepSeek / OpenAI / Gemini / Claude）
python -m jlc_bom_pilot optimize examples/case1_esp32_iot_node --provider deepseek --live --output-report report_case1.md

# 实时验证工程格式（含官方 lceda-pro format validate）
python -m jlc_bom_pilot verify examples/case1_esp32_iot_node
```

---

## 五、 全球多模型厂商同任务兼容性评测

本项目内置零依赖多厂商适配器，支持 **10 家全球模型厂商**（OpenAI / Anthropic / Google Gemini / DeepSeek / 通义千问 Qwen / 智谱 GLM / 月之暗面 Kimi / MiniMax / 字节豆包 Doubao / xAI Grok，以及 OpenRouter）：

```bash
# 1. 复制配置模板并填入你已有的 API Key
cp .env.example .env

# 2. 在同一代码版本、同一组 3 个 .eprj3 工程上批量实测并生成 COMPATIBILITY_REPORT.md
python -m eval.run_matrix --config eval/models.example.json --only-configured
```

评测结果及每家厂商的完整 JSON Trace 将自动归档在 `eval/runs/<timestamp>/` 与根目录 [COMPATIBILITY_REPORT.md](COMPATIBILITY_REPORT.md)。

---

## 六、 接入主流 AI Agent 宿主（MCP & Agent Skill）

### 方式 A：作为标准 MCP Server 接入（Antigravity / Claude Code / Cursor / Codex / Trae / Windsurf）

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

暴露工具：`jlc_bom_inspect`、`jlc_bom_audit`、`jlc_bom_optimize`、`jlc_bom_verify`、`jlc_catalog_search`。

### 方式 B：直接加载 Agent Skill
将 [`skills/jlc-bom-pilot/SKILL.md`](skills/jlc-bom-pilot/SKILL.md) 放入对应宿主的 Skills 目录即可按规范自动驱动全链路工作流。

---

## 七、 目标验收表与文档索引

- 目标验收表（含逐项状态）：[`docs/acceptance-matrix.md`](docs/acceptance-matrix.md)
- 系统架构与工程设计规范：[`docs/design-spec.md`](docs/design-spec.md)
- 开发日志：[`docs/devlog.md`](docs/devlog.md)
- 多模型兼容性实测报告：[`COMPATIBILITY_REPORT.md`](COMPATIBILITY_REPORT.md)

## License

MIT License
