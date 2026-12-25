# JLC-BOM-Pilot 全球多模型厂商同任务兼容性实测报告

- **评测时间 (UTC)**：`20261225T142204Z`
- **测试工程集**：`case1_esp32_iot_node, case2_typec_pd_power, case3_sensor_hub_shortage, case4_motor_24v_driver`（同一代码版本、同一组 3 个 `.eprj3` 样例）
- **已通过全部 3 项验收的模型厂商数**：**0**（尚未配置在线模型 API Key，当前仅完成本地基线验证）
- **详细 Trace 归档目录**：`eval/runs/20261225T142204Z/`

## 厂商实测总览

| 厂商 (Vendor) | Provider | 模型 (Model) | 状态 | 通过案例 | 平均节省 (5片) | 总耗时 (ms) |
| :--- | :--- | :--- | :--- | :---: | ---: | ---: |
| Deterministic Baseline | `deterministic` | `rule-engine-v1` | **PASS** | 4/4 | ¥136.12 | 3944 |
| OpenAI | `openai` | `gpt-4o-mini` | **SKIPPED (API key not set)** | 0/4 | ¥0.00 | 0 |
| Anthropic | `anthropic` | `claude-3-5-sonnet-20241022` | **SKIPPED (API key not set)** | 0/4 | ¥0.00 | 0 |
| Google | `google` | `gemini-2.5-flash` | **SKIPPED (API key not set)** | 0/4 | ¥0.00 | 0 |
| DeepSeek | `deepseek` | `deepseek-chat` | **SKIPPED (API key not set)** | 0/4 | ¥0.00 | 0 |
| Alibaba Qwen | `qwen` | `qwen-plus` | **SKIPPED (API key not set)** | 0/4 | ¥0.00 | 0 |
| Zhipu GLM | `glm` | `glm-4-plus` | **SKIPPED (API key not set)** | 0/4 | ¥0.00 | 0 |
| Moonshot Kimi | `kimi` | `moonshot-v1-32k` | **SKIPPED (API key not set)** | 0/4 | ¥0.00 | 0 |
| MiniMax | `minimax` | `MiniMax-Text-01` | **SKIPPED (API key not set)** | 0/4 | ¥0.00 | 0 |
| ByteDance Doubao | `doubao` | `doubao-1-5-pro-32k-250115` | **SKIPPED (API key not set)** | 0/4 | ¥0.00 | 0 |
| xAI | `xai` | `grok-3-mini` | **SKIPPED (API key not set)** | 0/4 | ¥0.00 | 0 |

## 如何复现与扩展实测厂商

1. 复制 `.env.example` 为 `.env`，填入你拥有的全球模型厂商 API Key（支持最多 10 家：OpenAI / Anthropic / Google / DeepSeek / Qwen / GLM / Kimi / MiniMax / Doubao / xAI，亦支持 OpenRouter）。
2. 运行以下命令一键执行同任务矩阵实测并刷新本报告：

```bash
python -m eval.run_matrix --config eval/models.example.json --only-configured
```
