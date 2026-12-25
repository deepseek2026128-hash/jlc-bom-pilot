# JLC-BOM-Pilot 系统架构与工程设计规范

## 1. 背景与目标

在嘉立创 EDA + 立创商城 + 嘉立创 SMT 贴片的真实硬件研发闭环中，工程师完成原理图与 PCB 设计后，经常面临三大高频痛点：

1. **SMT 扩展库换料费居高不下**：原理图里随手选用了 10~25 种扩展库（Extended Part）阻容、二三极管和 LDO，仅小批量打样（5 片）就需要额外支付数百元 SMT 扩展库换料费（约 ¥20/种）。
2. **物料缺货、停产与社区伪编号风险**：老工程或开源项目复刻时，BOM 中常混入停产/零库存料号，甚至包含立创社区伪编号（如 `C99xxxxxxx`），直到下单环节才被迫返工。
3. **人工平替效率低且极易引入电气隐患**：人工核对封装尺寸、耐压降额（例如 20V PD VBUS 轨绝不能降级为 10V/16V 电容）、容值精度、电容介质（C0G/X7R/X5R）、LDO 压差与输出电流耗时费力，一旦漏看参数就会烧板。

**JLC-BOM-Pilot（立创 BOM 智优 Agent）** 是面向嘉立创 EDA 专业版（`.eprj3` 工程格式 & 原生 CLI）的 AI 硬件供应链优化 Agent，实现：

> **`.eprj3` 网表与器件解析 → SMT 成本与风险审计 → 实时立创库/本地快照检索 → 大模型语义决策与证据链生成 → 确定性电气安全门禁校验 → 保留 Unique ID 安全回写工程 → 格式/网表守恒双重验证（失败自动回滚）**

## 2. 非目标与工程边界

- **不做盲目跨封装改板**：默认严格保持 `Footprint / Supplier Footprint` 一致，避免破坏已有 PCB 焊盘和布线（仅在报告中给出跨封装建议供人工评估）。
- **不信任纯 LLM 的电气数值判断**：大模型负责多候选权衡、BOM 料号合并策略、电路意图分析与中文工程理由生成；**所有耐压、精度、功率、介质、封装、C 编号合法性校验必须经过确定性电气安全门禁**。
- **严禁破坏器件身份**：回写工程时严格保留 `Unique ID`、元件坐标、旋转与引脚网络连接，不采用“先删后建”方式。

## 3. 核心四层架构

```text
┌──────────────────────────────────────────────────────────────────────────┐
│                 宿主生态层 (Host Agent & CLI / MCP / Skill)                │
│  CLI (`jlc-bom-pilot`) | MCP Server (`stdio`) | Agent Skill (`SKILL.md`) │
│  兼容: Antigravity / Claude Code / Cursor / Codex / OpenClaw / Trae 等   │
└────────────────────────────────────┬─────────────────────────────────────┘
                                     ▼
┌──────────────────────────────────────────────────────────────────────────┐
│                  AI Agent 推理与多模型适配层 (Agent Core)                  │
│  Multi-Provider LLM Adapter (10家全球厂商统一适配) + ReAct 修复重试循环     │
│  任务: 电路上下文理解 · 候选平替决策 · 阻容料号合并规划 · 工程理由生成       │
└────────────────────────────────────┬─────────────────────────────────────┘
                                     ▼
┌──────────────────────────────────────────────────────────────────────────┐
│                确定性电气安全与成本门禁层 (Deterministic Gates)            │
│  1. Electrical Safety Gate: 封装一致 / 阻容值精确 / 耐压>=原值且>=1.5x轨压 │
│     / 精度<=原值 / 功率>=原值 / 介质等级不降级 / LDO电流压差 / 拦截C99伪号 │
│  2. SMT Cost Engine: 基础库免换料费 vs 扩展库 ¥20/种 + 物料单价 + 合并收益  │
└────────────────────────────────────┬─────────────────────────────────────┘
                                     ▼
┌──────────────────────────────────────────────────────────────────────────┐
│               嘉立创 EDA 双通道工程底座 (.eprj3 + lceda-pro CLI)          │
│  • .eprj3 V3 日志解析器 (ticket 最终一致性 / 删除语义 / 网表与轨压推断)     │
│  • .eprj3 增量安全回写器 (ticket+1 追加写入 / 快照备份 / 一键回滚)          │
│  • lceda-pro CLI Bridge (batchSearchDevices / getByLcscIds / replace /   │
│    sch_Drc / format validate)                                            │
└──────────────────────────────────────────────────────────────────────────┘
```

## 4. 数据契约与双模式运行

1. **Live 模式（检测到已安装 `lceda-pro` 客户端且在线）**：
   - 实时通过 `lceda-pro invoke` 调用 `eda.lib_Device.batchSearchDevices` / `getByLcscIds` 检索立创系统库最新基础库候选；
   - 通过 `lceda-pro format validate` 验证回写后的 `.esch2` 文件；
   - 可选通过 `eda.sch_SourcePrimitiveComponent.replace` 在已登录会话中直接驱动编辑器源数据替换并执行 `eda.sch_Drc.check`。
2. **Deterministic Offline / Hybrid 模式（无网或 CI / AI 初审环境）**：
   - 使用从真实 `lceda-pro` 系统库采集的精选 `builtin_catalog.json` 快照（100% 真实 LCSC C 编号与参数）；
   - 通过确定性 `.eprj3` V3 日志回写器追加 `ticket+1` 记录更新器件属性，并用 `lceda-pro format validate`（若本地可用）+ 内置 V3 校验器完成双重门禁验证。

## 5. 多模型兼容性矩阵设计

为满足 AI Agent 赛道“同一任务实测通过的全球模型厂商越多，兼容性加分越多”的评分规则：
- 统一抽象 OpenAI-Compatible、Anthropic Messages API、Google Gemini REST API 三大协议族，**零第三方 SDK 依赖**即可直连 10 家全球主流厂商：
  1. OpenAI (`gpt-5.2` / `gpt-4o`)
  2. Anthropic (`claude-sonnet-4-5`)
  3. Google (`gemini-2.5-pro` / `gemini-2.5-flash`)
  4. DeepSeek (`deepseek-chat` / `deepseek-reasoner`)
  5. Alibaba Qwen (`qwen-plus` / `qwen-max`)
  6. Zhipu GLM (`glm-4-plus`)
  7. Moonshot Kimi (`kimi-k2-0905-preview` / `moonshot-v1-32k`)
  8. MiniMax (`MiniMax-M1` / `abab6.5s-chat`)
  9. ByteDance Doubao (`doubao-seed-1-6`)
  10. xAI (`grok-3-mini` / `grok-3`)
- 提供 `eval/run_matrix.py` 对同一组 4 个 `.eprj3` 工程批量实测并输出带时间戳、Trace 哈希、安全门禁通过率、降本指标和 Token 耗时的 `COMPATIBILITY_REPORT.md`；并在 `docs/real-world-case-study.md` 归档 4 个真实公开复杂 `.epro2` / `.eprj3` 工程及 `--live-price` 实时库存阶梯价实测验证。
