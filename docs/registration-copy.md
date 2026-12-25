# 报名立项表填写文案（可直接复制到 OSHWHub 报名页）

> 对应活动：`嘉立创EDA AI驱动硬件开发工具生态热身赛` — **AI Agent 赛道（Agent / Skill / Workflow）**

---

## 1. 赛道选择
- [x] **AI Agent 赛道（Agent / Skill / Workflow）**

## 2. 项目名称
`JLC-BOM-Pilot：立创供应链驱动的 BOM 降本、缺货平替与 SMT 基础库优化 Agent`

（简短版：`JLC-BOM-Pilot（立创 BOM 智优 Agent）`）

## 3. 项目目标简述（约 680 字，直接粘贴替换输入框模板）

```text
1. 场景与痛点：
面向硬件研发中“原理图定型后 → 嘉立创 SMT 贴片打样与小批量投产前”的 BOM 选型与供应链优化环节。工程师完成电路设计后，往往因随手选用大量扩展库器件、复刻老工程遇到缺货/停产料号或混入社区伪编号（C99xxxxxxx），导致单板 SMT 扩展库换料费高达数百元；而人工逐颗核对封装、耐压降额、电容介质（C0G/X7R/X5R）、LDO 压差与电流并手动改图耗时极长，一旦漏看高压轨降额极易引发烧板事故。

2. 核心功能：
构建 JLC-BOM-Pilot（立创 BOM 智优 Agent），提供 CLI、标准 MCP Server 与通用 Agent Skill 三种接入形态，实现四大核心能力：
（1）BOM 成本与供应链体检：解析 .eprj3 工程器件与网络拓扑，自动识别扩展库器件、缺货/停产风险、社区伪编号与可合并重复料号，量化核算 SMT 换料费与物料成本；
（2）上下文感知平替推理：结合电路网络电压语义（如 VBUS_20V、3V3、I2C）与立创系统库实时候选，由大模型规划最优基础库替换与料号合并方案并输出中文工程理由；
（3）确定性电气安全门禁：不盲信 LLM 输出，硬性校验封装一致、阻容值精确匹配、耐压 >= 原值且满足 1.5x 轨压降额、精度/功率不降级、介质等级不降级及拦截伪编号，不安全方案自动驳回并触发 ReAct 重试；
（4）安全回写与闭环验证：保留器件 Unique ID 与网表连接，回写 .eprj3 工程并执行格式校验与网表守恒验证，失败自动回滚快照。
与通用聊天式选型工具的差异点：不是“纸上谈兵给建议”，而是具备“确定性电气门禁 + 原生 EDA 工程回写 + 校验自证”的工业级工程闭环。

3. EDA 接入方案：
采用“.eprj3 文件夹工程 + 嘉立创EDA专业版 CLI（V4.1.70+）+ 宿主 Agent 生态”双通道方案：
（1）通过 .eprj3 V3 日志解析器直接读取工程元件、属性与网络拓扑，按 ticket 最终一致性机制增量回写并调用 `lceda-pro format validate` 校验；
（2）通过 `lceda-pro open / invoke` 调用官方 `eda.lib_Device.batchSearchDevices` 与 `getByLcscIds` 实时检索立创基础库/扩展库器件，并在会话中支持 `eda.sch_SourcePrimitiveComponent.replace` 与 `eda.sch_Drc.check` 闭环验证；
（3）同步提供标准 MCP Server（stdio）与 `SKILL.md`，无缝接入 Google Antigravity、Claude Code、Cursor、Codex、OpenClaw、Trae 等主流 Agent 宿主，并内置统一多模型适配器实测全球多厂商兼容性。
```

## 4. 计划接入的全球模型厂商（建议按你实际可获取 API Key 的数量填写 6~10 家）

> 注意：评分说明要求“通过同一任务实测的厂商越多，兼容性加分越多，以提交作品时的验证记录为准”。下面列出 10 家已内置适配的全球主流厂商（如果你能通过 OpenRouter / 硅基流动 / 各家官方 API 实测，可全部填上；如只测其中几家，请按你最终能跑出实测记录的厂商填写）：

1. `OpenAI`
2. `Anthropic`
3. `Google`
4. `DeepSeek`
5. `Alibaba Qwen (通义千问)`
6. `Zhipu GLM (智谱)`
7. `Moonshot Kimi (月之暗面)`
8. `MiniMax`
9. `ByteDance Doubao (字节豆包)`
10. `xAI`
