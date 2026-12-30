# modules/eval — P0 评测集框架（2026-12-30）

对齐魔搭 5.2 五维（grounding 精度/动作延迟/任务成本/鲁棒性/泛化）与 OSWorld-G 方法论。

- `eval.py`：grounding 五维评分（text/element/layout/fine/refusal，点入框+中心距+拒答）、任务运行聚合（成功率、perceive/plan/execute/verify 延迟 p50/p95、模型调用与成本）、重载查询证伪 bench（冷/热分离、热 P95<500ms 验收）、Markdown 报告、CLI。
- `grounding_seed.json`：25 条**合成种子**（每维 5），只验框架，**不是真实基线**；真机采集桌面/浏览器/会议截图各 ≥50 后替换，替换前任何数字不得对外报。
- `tasks_seed.json`：20 个任务定义（记事本/画图/浏览器/会议/文件/混合），含执行式 checker 描述；initial_state 待真机定义。
- 用法：`python3 eval.py --grounding cases.json --predictions preds.json --task-runs runs.json --out report.md`
- 测试：`python3 -m unittest test_eval`（8 项）。
