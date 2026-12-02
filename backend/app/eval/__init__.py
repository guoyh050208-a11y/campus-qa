"""论文对比实验包：数据集、三种隔离模式、指标统计与结果导出。

模块划分
--------
- `dataset`  测试集 Schema、加载与校验（含人工标注字段）
- `modes`    三种**严格隔离**的实验模式 A/B/C
- `metrics`  指标定义、自动评分与错误案例分类
- `report`   CSV / JSON 导出

诚实性约定（贯穿本包）
----------------------
1. 每条记录都带 `data_origin`：`actual`（真实执行）/ `mock`（故障注入或桩）/
   `example`（示例数据）。三者不得混用，导出时逐条保留。
2. 自动评分只作为**辅助指标**，记录在 `*_auto` 字段；人工标注字段
   （`answer_correctness_human` 等）在未标注时为 `null`，绝不填充推测值。
3. 接口未返回的数据（如 Jev 的 `cost_usd`）一律 `null` 并标注 `unavailable`，
   不按 token 数推算。
"""
