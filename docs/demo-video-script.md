# JLC-BOM-Pilot 参赛演示视频脚本（2 分 30 秒高密度版）

> **必填发布话题**：`#嘉立创EDA AI生态热身赛`
> **目标**：同时击中 **大众评审（一眼看懂省钱+防烧板）** 与 **专家评审（硬核 `.eprj3` 底层格式 + 确定性安全门禁 + `lceda-pro` 真机闭环）**。

---

## 分镜时间轴

### 00:00 – 00:20｜开场痛点直击（Hook）
- **画面**：左半屏展示嘉立创 SMT 下单页“扩展库换料费 ¥180+ / 缺货标红”的痛点；右半屏切入终端一行命令运行 `jlc-bom-pilot optimize ... --live --apply`，瞬间基础库从 10% 飙升至 90%，换料费直降 ¥160，并弹出深色可视化仪表盘。
- **旁白**：“画完板去嘉立创贴片，最肉疼的不是板子贵，而是随手选了一堆扩展库阻容，5 片打样光换料费就多花一两百。更怕的是让普通 AI 帮着换基础库，它把你 20V PD 电源轨上的 50V 电容错换成 10V 电容，上电直接冒烟。这就是我开发 **JLC-BOM-Pilot** 的原因。”

### 00:20 – 00:50｜核心架构：大模型推理 + 确定性物理安全门禁
- **画面**：展示架构图（Host CLI/MCP/Skill → 10 家全球模型厂商 + ReAct 自纠 → R01~R10 电气安全门禁 → `.eprj3` + `lceda-pro` CLI 双通道）。
- **旁白**：“我们把‘决策’和‘安全’彻底解耦：大模型负责结合电路上下文做选型与料号合并，但**绝不盲信 LLM 的数值判断**。每一颗候选器件都必须闯过 10 道确定性物理门禁——包括网络轨压自动推断与 1.5 倍耐压降额、电容介质不降级、二极管/MOSFET 电流耐压 SOA、拦截 `C99` 社区伪编号以及严格同封装保护。”

### 00:50 – 01:30｜实机演示 1：高压 20V PD 供电板防烧板拦截 + 可视化报告
- **画面**：终端实时执行：
  ```bash
  jlc-bom-pilot optimize examples/case2_typec_pd_power --live --apply --output-html docs/sample_report_case2.html --export-bom bom_case2.csv
  ```
  浏览器打开生成的深色交互式 HTML 报告，特写“安全门禁拦截警报”红标区域（C1 拦截 10V `C19702` 与 25V `C96446`，C2 精准升至 50V 基础库 `C440198`），滑动展示 5/20/100/500 片多批量成本曲线。
- **旁白**：“看这块 Type-C PD 20V 供电板。Agent 从原理图导线网表自动识别出 `VBUS_20V`，触发 30V 以上耐压门槛。0603 封装下没有 50V 基础库，门禁果断拦截了 10V 和 25V 基础库电容并安全保留原件；而 0805 的 C2 被精准升级为 50V 基础库 `C440198`。同时一键导出符合嘉立创 SMT 标准的分组 BOM CSV。”

### 01:30 – 02:05｜实机演示 2：直连嘉立创 EDA 专业版实机替换 + `format validate` 零报错
- **画面**：分屏展示 **嘉立创 EDA 专业版桌面客户端 V4.1.140** 与终端，运行 `jlc-bom-pilot doctor`、`jlc-bom-pilot live-optimize --apply` 与 `jlc-bom-pilot verify`。
- **旁白**：“区别于‘纸上谈兵’的聊天工具，JLC-BOM-Pilot 通过嘉立创 EDA 原生 CLI 实时调取 `batchSearchDevices` 拉取官方基础库；回写时攻克了原生 `replace` 对不同厂家符号外框 5% 容差拒收的工程坑，实现两段式安全替换，100% 保持器件 `Unique ID` 与网表守恒，并通过官方 `lceda-pro format validate` 0 Error 0 Warning 验证，失败自动字节级回滚。”

### 02:05 – 02:30｜基线消融数据 + 全球多模型矩阵 + 结尾号召
- **画面**：展示 `ABLATION_REPORT.md`（无门禁基线 9 起烧板/失效隐患 vs JLC-BOM-Pilot 0 隐患、4 工程累计省 ¥544.50）与 `COMPATIBILITY_REPORT.md`（10 家全球模型厂商统一适配）+ GitHub 开源仓库首页 + MCP 接入演示。
- **旁白**：“在 4 块真实 `.eprj3` 工程的消融对比中，无门禁基线触发了 9 起致命电气违规，而 JLC-BOM-Pilot 实现 0 隐患、累计节省 544 元。项目纯 Python 零重依赖，支持 CLI、MCP Server 与 Agent Skill 一键接入 Antigravity、Claude Code、Cursor 等主流宿主。代码已全量开源，欢迎 Star 和试用！”
