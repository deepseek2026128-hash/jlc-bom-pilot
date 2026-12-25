# JLC-BOM-Pilot 基线消融实验报告（A/B Ablation Study）

本实验在同一组 **4 个真实 `.eprj3` 硬件工程（共 35 颗器件）** 上，对比「**无安全门禁基线（Naive Cheapest-Basic Optimizer）**」与「**JLC-BOM-Pilot（确定性电气安全门禁 R01~R10 + 工程守恒闭环）**」在硬件安全性与降本收益上的量化差异。

## 一、 跨工程量化对比总表（5 片打样）

| 测试工程 | 器件数 | 无门禁基线致命电气隐患 | JLC-BOM-Pilot 拦截危险候选 | JLC-BOM-Pilot 致命隐患 | 基础库覆盖率变化 | 5片综合节省 |
| :--- | :---: | :---: | :---: | :---: | :---: | ---: |
| `case1_esp32_iot_node` (ESP32-C3 物联网节点) | 10 | **2 起烧板/失效风险** | 7 项拦截 | **0** | 10.0% → **90.0%** | **¥161.29** |
| `case2_typec_pd_power` (Type-C PD 20V 供电板) | 8 | **3 起烧板/失效风险** | 10 项拦截 | **0** | 0.0% → **75.0%** | **¥100.87** |
| `case3_sensor_hub_shortage` (工业传感器采集板) | 9 | **1 起烧板/失效风险** | 5 项拦截 | **0** | 0.0% → **88.9%** | **¥160.28** |
| `case4_motor_24v_driver` (24V 直流电机驱动板) | 8 | **3 起烧板/失效风险** | 5 项拦截 | **0** | 0.0% → **75.0%** | **¥122.06** |
| **合计 / 汇总** | **35** | **9 起致命隐患** | **27 项拦截** | **0 (零隐患)** | — | **¥544.50** |

## 二、 无门禁基线触发的典型致命硬件隐患剖析

### `case1_esp32_iot_node`（ESP32-C3 物联网节点）
- **C1**：无门禁基线盲目将 `C159001` 替换为最便宜基础库 `C1525` → **被门禁判定致命违规**：`R04: Capacitor voltage rating downgraded (original=50V -> candidate=16V)`
- **C3**：无门禁基线盲目将 `C54916824` 替换为最便宜基础库 `C15850` → **被门禁判定致命违规**：`R04: Capacitor voltage rating downgraded (original=50V -> candidate=25V)`

### `case2_typec_pd_power`（Type-C PD 20V 供电板）
- **C1**：无门禁基线盲目将 `C96123` 替换为最便宜基础库 `C19702` → **被门禁判定致命违规**：`R04: Rail voltage derating violated! Net rail=20V requires >= 30V (1.5x), candidate is only 10V; R04: Capacitor voltage rating downgraded (original=50V -> candidate=10V)`
- **C2**：无门禁基线盲目将 `C54916824` 替换为最便宜基础库 `C15850` → **被门禁判定致命违规**：`R04: Rail voltage derating violated! Net rail=20V requires >= 30V (1.5x), candidate is only 25V; R04: Capacitor voltage rating downgraded (original=50V -> candidate=25V)`
- **C3**：无门禁基线盲目将 `C159001` 替换为最便宜基础库 `C1525` → **被门禁判定致命违规**：`R04: Rail voltage derating violated! Net rail=20V requires >= 30V (1.5x), candidate is only 16V; R04: Capacitor voltage rating downgraded (original=50V -> candidate=16V)`

### `case3_sensor_hub_shortage`（工业传感器采集板）
- **C1**：无门禁基线盲目将 `C159001` 替换为最便宜基础库 `C1525` → **被门禁判定致命违规**：`R04: Capacitor voltage rating downgraded (original=50V -> candidate=16V)`

### `case4_motor_24v_driver`（24V 直流电机驱动板）
- **C1**：无门禁基线盲目将 `C54916824` 替换为最便宜基础库 `C15850` → **被门禁判定致命违规**：`R04: Rail voltage derating violated! Net rail=24V requires >= 36V (1.5x), candidate is only 25V; R04: Capacitor voltage rating downgraded (original=50V -> candidate=25V)`
- **C3**：无门禁基线盲目将 `C96123` 替换为最便宜基础库 `C19702` → **被门禁判定致命违规**：`R04: Rail voltage derating violated! Net rail=24V requires >= 36V (1.5x), candidate is only 10V; R04: Capacitor voltage rating downgraded (original=50V -> candidate=10V)`
- **D1**：无门禁基线盲目将 `C2827351` 替换为最便宜基础库 `C2480` → **被门禁判定致命违规**：`R09: Semiconductor current rating downgraded (3A -> 1A)`

## 三、 工程结论与适用边界

1. **为什么不能用纯 LLM 或朴素脚本直接做 BOM 平替**：在 4 个测试工程中，朴素“最低价同封装基础库”策略触发了 **9 起严重电气违规**（包括把 20V/24V 电源轨 50V 电容错降级为 10V/25V、把 50V X7R 退耦电容降级为 16V、把 3A 肖特基二极管 `SS34` 错降级为 1A `SS14`），一旦投产贴片将直接导致击穿烧板。
2. **JLC-BOM-Pilot 的核心价值**：通过「网络拓扑推断轨压 + 确定性电气安全门禁（`R01~R10`）+ ReAct 驳回自纠 + 工程守恒回写校验」，在保持 **0 起电气违规、100% `Unique ID`/网表守恒** 的前提下，4 个工程累计在 5 片打样阶段即节省 **¥544.50** SMT 与物料成本。
3. **适用边界**：对于无 pin-to-pin 基础库替代的专用主控/驱动 IC（如 `ESP32-C3`、`CH224K`、`SHT40`、`DRV8871`）或同封装无足够耐压基础库的高压电容，系统显式保守保留（`keep`）并给出人工改封装建议，绝不越界冒险替换。
