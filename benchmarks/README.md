# OONE Browser Reproducible 5-Metric Benchmark (Issue #12)

公开、可复现的五项硬指标本地评测套件，严格仅测试本机隔离环境与自有可控用例（绝不抓取外部未授权站点或绕过验证码）：

1. **风控自检（Anti-detection）**：核验零 `Runtime.enable`/`Console.enable`/`Log.enable`、默认禁止主世界降级、无 `--enable-automation`、点击非中心偏态散布率与贝塞尔轨迹多样性；
2. **准确性（Accuracy）**：核验 72 控件长列表下表单防淹没、禁用按钮零点击拦截、三步批处理闭环与人工接管控制门阻断；
3. **灵敏性（Responsiveness）**：实测 CLI 冷启动 p50/p95 毫秒耗时与人工接管控制门生效延迟；
4. **Token 成本（Token Cost）**：对比 72 控件紧凑快照、增量快照（`snapshot --since <snapshot_id>`，SPA 变更仅回传差异）与全量数组的字节数节省比例、估算 Token 数及配方 0 Token 回放；
5. **速度（Speed）**：实测包导入耗时、72 控件全量与增量快照耗时及三步批执行耗时。

> 最新公开实测结果归档见 [benchmarks/RESULTS.md](RESULTS.md)。

## 快速运行

```bash
# 输出 Markdown 汇总表
uv run python benchmarks/run_benchmark.py --offline

# 输出机器可读 JSON（便于自动化对比与归档）
uv run python benchmarks/run_benchmark.py --offline --json --runs 5
```
