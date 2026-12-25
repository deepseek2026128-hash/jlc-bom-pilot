---
name: jlc-bom-pilot
description: 面向嘉立创 EDA (.eprj3 & CLI) 与立创供应链的 AI BOM 降本、缺货平替与 SMT 基础库优化 Skill。适用于硬件原理图完成后的 SMT 换料费优化、基础库升级、缺货/停产与社区伪编号排查、高压电容耐压降额安全审计及工程安全回写。
---

# JLC-BOM-Pilot Agent Skill

## 适用场景
当用户需要对一个嘉立创 EDA 专业版 `.eprj3` 工程进行以下操作时激活本 Skill：
- 降低嘉立创 SMT 贴片成本、减少扩展库（Extended Part）换料费；
- 提升基础库（Basic Part）覆盖率、合并重复阻容料号；
- 排查 BOM 中的缺货/停产器件与立创社区伪编号（`C99xxxxxxx`）；
- 在保证封装一致、高压轨 1.5x 耐压降额、介质/精度/功率不降级的前提下安全回写 `.eprj3` 工程。

## 执行工作流

1. **环境检查**
   ```bash
   jlc-bom-pilot doctor
   ```
   确认 `lceda-pro` 本地桥接状态与已配置的模型厂商。

2. **非侵入式审计（先看账单与风险；支持 `.eprj3` 目录/文件及 `.epro2` 压缩包）**
   ```bash
   jlc-bom-pilot audit <project_path> --qty 5 --live-price
   ```
   向用户汇报当前基础库覆盖率、扩展库独立料号数、SMT 换料费、实时库存与阶梯价（带 24h 本地缓存）、缺货/伪编号风险以及高压电源轨保护点。

3. **预演优化方案（Dry-Run）**
   ```bash
   jlc-bom-pilot optimize <project_path> --qty 5 --provider <vendor> --live --live-price
   ```
   检查逐器件替换方案、确定性电气安全门禁拦截记录以及预计节省金额。

4. **安全回写与闭环验证（Apply + Dual-Gate Verify）**
   ```bash
   jlc-bom-pilot optimize <project_path> --qty 5 --provider <vendor> --live --live-price --apply --output-html bom_report.html --export-bom bom_jlc.csv
   ```
   - 自动创建 `.jlc_bom_pilot_backup/<timestamp>/` 快照；
   - 按 EasyEDA Pro V3 日志 `ticket+1` 规则增量回写，100% 保留 `Unique ID`、位号、坐标与网表；
   - 自动执行内置 V3 结构校验 + 工程守恒校验 + `lceda-pro format validate`；
   - 任一校验失败自动字节级回滚。

## MCP 接入配置示例（兼容 Antigravity / Claude Code / Cursor / Codex / Trae / Windsurf）

```json
{
  "mcpServers": {
    "jlc-bom-pilot": {
      "command": "python",
      "args": ["-m", "jlc_bom_pilot", "mcp"]
    }
  }
}
```
