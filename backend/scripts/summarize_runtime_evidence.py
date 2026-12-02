"""Create the evidence index from measured outputs; never manufactures human labels."""

from __future__ import annotations

import argparse
import json
import math
import shutil
from collections import Counter
from pathlib import Path

from scripts.collect_runtime_evidence import now, sha, write_json


def read(out, name):
    return json.loads((out / name).read_text(encoding="utf-8-sig"))


def percentile(values, ratio):
    return sorted(values)[math.ceil(len(values) * ratio) - 1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence-dir", required=True)
    args = parser.parse_args()
    out = Path(args.evidence_dir).resolve()
    schema = read(out, "physical-schema.json")
    consistency = read(out, "consistency-check.json")
    embedding = read(out, "embedding-probe.json")
    provenance = read(out, "embedding-download-provenance.json")
    dataset = read(out, "dataset-audit.json")
    runtime = read(out, "runtime-config.json")
    evaluation = read(out, "evaluation.json")
    concurrent = read(out, "concurrency-summary.json")
    after = read(out, "freeze-after-experiments.json")
    hardware = read(out, "hardware.json")
    probe = read(out, "llm-probe.json")
    scores = {(r["question_id"], r["experiment_mode"]): r for r in evaluation["scores"]}
    stats = {}
    names = {"direct_llm": "A 直接大模型", "rag": "B 大模型 + RAG", "multi_agent": "C 完整多智能体系统"}
    for mode in names:
        records = [r for r in evaluation["records"] if r["experiment_mode"] == mode]
        answerable = [r for r in records if r["should_answer"]]
        latency = [r["total_latency_ms"] for r in records]
        vals = [scores[(r["question_id"], mode)]["answer_correctness_auto"] for r in answerable]
        if any(v is None for v in vals):
            raise ValueError("Answerable case lacks required facts")
        stats[mode] = {
            "runs": len(records),
            "failed": sum(r["answer_status"] == "failed" for r in records),
            "answerable_n": len(answerable),
            "fact_coverage_auto": sum(vals) / len(vals),
            "all_facts_hit_n": sum(v == 1 for v in vals),
            "all_facts_hit_rate": sum(v == 1 for v in vals) / len(vals),
            "latency_avg_ms": sum(latency) / len(latency),
            "latency_p50_ms": percentile(latency, 0.5),
            "latency_p95_ms": percentile(latency, 0.95),
            "status_counts": dict(Counter(r["answer_status"] for r in records)),
            "route_source_counts": dict(Counter(r["route_source"] for r in records if r["route_source"])),
            "selected_domain_agent_count_distribution": dict(
                Counter(str(len(r["selected_agents"])) for r in records if mode == "multi_agent")
            ),
            "provider_models_observed": dict(
                Counter(x["model"] for r in records for x in r["observed_llm_responses"])
            ),
        }
    c = stats["multi_agent"]
    diffs = {}
    for mode in ["direct_llm", "rag"]:
        baseline = stats[mode]
        diffs[mode] = {
            "fact_coverage_difference_percentage_points": (
                c["fact_coverage_auto"] - baseline["fact_coverage_auto"]
            )
            * 100,
            "latency_difference_ms_C_minus_baseline": c["latency_avg_ms"] - baseline["latency_avg_ms"],
            "latency_reduction_percent": (1 - c["latency_avg_ms"] / baseline["latency_avg_ms"]) * 100,
            "human_accuracy_improvement": None,
            "human_hallucination_reduction": None,
        }
    write_json(
        out / "verified-metrics.json",
        {
            "generated_at": now(),
            "by_mode": stats,
            "C_versus_baseline": diffs,
            "formal_answer_accuracy": None,
            "formal_hallucination_rate": None,
            "human_review_count": 0,
            "latency_scope": "Real in-process service calls after explicit embedding warmup. HTTP timings are separate.",
            "percentile_method": "nearest-rank",
        },
    )
    migrations = sorted((out / "migrations").glob("*.py"))
    fk_count = sum(len(t["foreign_keys"]) for t in schema["tables"].values())
    cfg = runtime["settings"]
    result = [
        "# 校园问答系统实际运行与实验取证包",
        "",
        f"报告生成：{now()}（北京时间）；所有数值来自本目录原始记录。",
        "",
        "## 项目运行入口",
        "",
        "- 前端：[http://127.0.0.1:5173/](http://127.0.0.1:5173/)",
        "- API：[http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs)",
        "- 健康：[http://127.0.0.1:8000/health](http://127.0.0.1:8000/health)",
        "- 启动及最终 HTTP 核验：[startup-check.json](startup-check.json)",
        "",
        "本次恢复了 Docker 临时套接字错误；旧临时目录保留为 `C:\\Users\\27092\\AppData\\Local\\Docker\\run.stale-20261101-1816`。未清空数据卷，未升级或重建知识库。",
        "",
        "## 实际 E-R、关系模式、物理结构与迁移",
        "",
        f"运行库 `{schema['database']}`：**{len(schema['tables'])-1} 张业务表 + alembic_version，共 {fk_count} 条外键**。",
        "",
        "- [交互式 E-R 图](actual-er.html)：离线打开，点击表筛选关联；[SVG](actual-er.svg) / [PNG](actual-er.png) / [完整 Mermaid](actual-er.mmd)。",
        "- [关系模式](relational-schema.md)：各表属性、PK、FK、UK。",
        "- [物理表结构](physical-schema.md) / [运行库 SHOW CREATE TABLE 原始 SQL](physical-schema.sql) / [完整结构 JSON](physical-schema.json)。",
        f"- [迁移状态与完整链路](migration-state.json)：当前与唯一 head 均为 `{schema['alembic_version'][0]}`；实际复制 {len(migrations)} 个迁移源文件：",
    ]
    result += [f"  - [{p.name}](migrations/{p.name})" for p in migrations]
    result += [
        "",
        "**发现的结构差异**：`alembic current=head` 不能证明模型完全无漂移。[alembic check 原始日志](alembic-model-drift-check.log) 未通过，涉及字段/表注释，以及 `qa_trace_events.elapsed_ms` 的服务端默认值（运行库为 0，ORM 未声明 server_default）。本次保留现状供复核，没有在实验中途改表。未发现该检查报告新增/缺失业务表或业务列。",
        "联合 PK/UK 必须按整组理解，不能把联合唯一约束中的每个字段解释为各自唯一；`document_chunks(document_id, chunk_index)` 在当前物理库是普通索引，本次检查未发现重复，但没有数据库唯一约束。",
        "",
        "## 冻结知识库与跨存储一致性",
        "",
        f"冻结采集：{consistency['captured_at']}。有效且已索引、允许检索的文档 **{consistency['retrievable_documents']} 份**，对应 **{consistency['retrievable_chunks']:,} 个分块**。全库 {consistency['documents_total']} 份文档、{consistency['mysql_chunks_total']:,} 个分块。",
        "",
        f"- 文档状态：{consistency['documents_by_status']}；处理方式：{consistency['documents_by_ingest_action']}。父手册/归档/停用文档不计入有效检索文档数。",
        f"- MySQL {consistency['mysql_chunks_total']:,} 个分块 ↔ Milvus **{consistency['milvus_logical_rows']:,} 条强一致读得到的逻辑记录**；effective 向量 {consistency['milvus_effective_rows']:,} 条。不得用包含历史物理行的 collection stats 代替逻辑条数。",
        f"- 缺失/孤儿向量均为 0；主键、document_id、正文、版本、状态、标题、分类、部门、日期、页码、序号与 heading 对齐，无差异；{consistency['stored_vector_rows_checked']:,} 条向量全部为 1,024 维且有限。",
        f"- 原文件及版本文件引用共 {sum(consistency['file_result_counts'].values())} 条：{consistency['file_result_counts']}；均核对 SHA-256 和文件大小，并保留去重后的原始文件副本。无执行中的索引任务。",
        f"- 实验结束复核：MySQL、Milvus 元数据/正文、原始文件与应用源码全部保持不变：**{after['all_verified_unchanged']}**。",
        "- Redis PING 可用；当前服务代码未实现索引任务状态写入 Redis，不能宣称已完成 MySQL—Redis 任务缓存一致性。身份令牌/限流属于临时状态，本报告不导出其值。",
        "- 这是**内容快照冻结**：导出副本及 SHA-256 固定；运行应用仍可写，不是数据库只读锁。本次开始/结束对账证明观察区间内知识内容未漂移；不构成跨存储原子事务或故障恢复一致性的证明。",
        "- 当前分块/向量未逐条保存历史 Embedding 权重版本，下面的模型版本固定的是本次查询编码器，不能倒推全部历史向量的生成版本。",
        "",
        "证据：[逐项一致性记录](consistency-check.json)、[文件逐条检查](file-consistency.json)、[知识库清单](knowledge-documents.csv)、[MySQL 冻结内容](knowledge-freeze.json)、[Milvus 逻辑快照](milvus-logical-snapshot.json)、[逐向量维度](stored-vector-dimensions.json)、[实验后复核](freeze-after-experiments.json)。",
        "",
        f"知识快照指纹：`{consistency['snapshot_sha256']}`。原文件副本在 `frozen-files/`。",
        "",
        "## Embedding 版本及实测维度",
        "",
        f"- 模型：`{embedding['runtime']['model_name']}`；本地下载缓存记录的上游提交：`{', '.join(provenance['upstream_commit_ids'])}`。提交来源为本地缓存元数据，未联网核验；权重文件 SHA-256 已与下载 ETag 对齐。",
        f"- 本地模型文件清单整体指纹：`{embedding['model_content_fingerprint']}`；权重与 tokenizer 等各文件 SHA-256 见 [模型文件清单](embedding-model-files.json)。",
        f"- 三条中英文输入实际输出维度：`{embedding['actual_dimensions']}`；L2 范数约 1，FP16 会产生微小误差；运行设备 `{embedding['runtime']['device']}`、精度 `{embedding['runtime']['dtype']}`。",
        "- [编码实测](embedding-probe.json)、[本地下载版本溯源](embedding-download-provenance.json)、[Milvus 实际字段与索引](milvus-schema.json)。",
        "",
        "## 开发集、测试集与标注复核",
        "",
        f"- 现有问答实验题库：**{dataset['qa_dataset']['total']} 题**，{dataset['qa_dataset']['should_answer']} 题应回答、{dataset['qa_dataset']['should_refuse']} 题应拒答，8 类题型；三方案均执行同一批题。",
        f"- 独立路由功能用例：**{dataset['router_fixture_cases']} 条**，不混计为问答测试题。",
        "- **没有可核验的预先冻结开发集/独立留出测试集划分**，现有 60 题全部没有 split 字段，且此前已用于问题分析和改进；不能事后重命名为未见测试集。正式开发集规模、独立测试集规模均为“未建立/未核实”，不是伪造的 40/20 等划分。",
        "- 60/60 标准答案状态为 `ai_draft`；人工复核 **0/60**。未见双人复核、分歧仲裁或一致性系数记录。",
        "- [题库规模与分布审计](dataset-audit.json)、[冻结题库原文](campus_qa_testset.jsonl)、[标准答案待复核表](annotation-review.csv)、[本次三方案回答待复核表](answer-review.csv)。复核人、时间及结论均留空，空表不是已完成的复核记录。",
        f"- 本轮题库 SHA-256：`{dataset['qa_dataset_sha256']}`。",
        "",
        "## 硬件与模型配置",
        "",
        f"- CPU：{hardware['cpu']['Name']}，{hardware['cpu']['NumberOfCores']} 核/{hardware['cpu']['NumberOfLogicalProcessors']} 线程；可见内存 {hardware['os']['TotalVisibleMemorySize']/1024/1024:.2f} GiB；{hardware['os']['Caption']} {hardware['os']['Version']}。",
        "- NVIDIA GeForce RTX 4060 Laptop GPU，8,188 MiB 显存；实际驱动记录见 [nvidia-smi](nvidia-smi.csv)。Embedding 本地运行，生成模型通过远程 API 调用，不能把本地 GPU 视为远端大模型的推理硬件。远端硬件未知。",
        f"- LLM 配置别名及服务实返均为 `{probe['provider_returned_model']}`；没有返回不可变的底层权重修订号，不能据此证明特定 V4.1 等版本。temperature={cfg['llm_temperature']}，top_p={cfg['llm_top_p']}，max_tokens={cfg['llm_max_tokens']}，reasoning_effort={cfg['llm_reasoning_effort']}。",
        f"- 实际路线：{cfg['agent_route_provider']}，Jev 启用={cfg['jev_enabled']}，Jev 配置别名 `{cfg['jev_model']}`（不冒充已解析的固定版本）；单部门自适应快速路径开启，多智能体核验为规则核验，额外 LLM 核验关闭。",
        f"- 稠密/稀疏 Top-K={cfg['retrieval_dense_top_k']}/{cfg['retrieval_sparse_top_k']}，RRF k={cfg['retrieval_rrf_k']}，最终 Top-K={cfg['retrieval_final_top_k']}，reranker 启用={cfg['rerank_enabled']}；分块上限/重叠/下限={cfg['chunk_max_chars']}/{cfg['chunk_overlap_chars']}/{cfg['chunk_min_chars']} 字符。",
        "- 当前单 Uvicorn worker；Docker 本地多服务共用机器，未做专用硬件隔离或负载稳定性控制。",
        "证据：[硬件 JSON](hardware.json)、[软件及脱敏配置](runtime-config.json)、[容器版本/镜像 ID](docker-runtime.txt)、[LLM 实际请求探针](llm-probe.json)。",
        "",
        "## 本次三方案实测",
        "",
        "真实执行 60 × 3 = 180 次；按题固定随机顺序轮换 A/B/C（seed=20261101），每题每模式运行一次，固定题库/知识快照/模型参数。Embedding 单独预热后计时。这里是**进程内真实服务链路耗时**，不含 HTTP 传输和中间件；单独的并发实验包含 HTTP。",
        f"C 模式实际路由来源：{c['route_source_counts']}；选择的领域智能体数量分布：{c['selected_domain_agent_count_distribution']}（键为智能体数量，值为运行次数）。本轮体现当前系统的自适应路由行为。",
        "",
        "|方案|运行数|平均必要事实覆盖率（自动，54 题）|全部事实命中（自动）|平均响应时间|P50|P95|运行失败|",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for mode, name in names.items():
        s = stats[mode]
        result.append(
            f"|{name}|{s['runs']}|{s['fact_coverage_auto']*100:.2f}%|{s['all_facts_hit_n']}/{s['answerable_n']}|{s['latency_avg_ms']/1000:.3f} s|{s['latency_p50_ms']/1000:.3f} s|{s['latency_p95_ms']/1000:.3f} s|{s['failed']}|"
        )
    result += [
        "",
        "**准确率提升与幻觉率下降目前不能给出正式数值。** 上表只按 AI 草稿标准答案做归一化子串匹配，既不识别同义表达，也无法发现额外编造的断言。源码自动错误标签 `LLM_HALLUCINATION` 是启发式归类，不是人工测得的幻觉率。自动事实覆盖率的差值如下，不能改写为准确率提升：",
        "",
    ]
    for mode in ["direct_llm", "rag"]:
        diff = diffs[mode]
        result.append(
            f"- C 相比 {names[mode]}：事实覆盖率差 **{diff['fact_coverage_difference_percentage_points']:+.2f} 个百分点**；平均耗时 C−基线 **{diff['latency_difference_ms_C_minus_baseline']/1000:+.3f} 秒**（负数才代表更快）。"
        )
    result += [
        "",
        "另有计量限制：模式 C 的 retrieval_count 只数名为 retrieve 的节点，遗漏领域节点内检索，故本报告不使用该字段；B 的证据覆盖使用检索上下文，C 使用展示引用摘要，两者证据覆盖范围不同，不能直接解释为同口径的检索质量差异。拒答状态指标也需复核正文语义。单轮随机 API 测试没有重采样置信区间，不作统计显著性结论。",
        "证据：[实验预声明与顺序](evaluation-plan.json)、[每次运行增量原始 JSONL](evaluation-raw.jsonl)、[完整回答与分数 JSON](evaluation.json)、[CSV](evaluation.csv)、[逐步运行日志](evaluation-run.log)、[本报告复算指标](verified-metrics.json)。",
        "",
        "## HTTP 并发测试",
        "",
        "保持真实登录、鉴权、数据库落库、模型调用与限流；并发 1/2/4，每级两波屏障同步请求，共 14 个计量请求，另 1 个首次模型加载预热。客户端不重试；服务内部模型重试仍按实际配置启用。",
        "",
        "|并发|请求数|成功数|均值|P50|P95|观测吞吐量|HTTP 状态|",
        "|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    for s in concurrent["levels"]:
        result.append(
            f"|{s['concurrency']}|{s['requests']}|{s['successes']}|{s['latency_avg_ms']/1000:.3f} s|{s['latency_p50_ms']/1000:.3f} s|{s['latency_p95_ms']/1000:.3f} s|{s['throughput_rps']:.4f} req/s|{s['http_status_counts']}|"
        )
    result += [
        "",
        "该小样本只证明本地观测到的并发行为，不能称为持续压测、最大容量或 SLA；每组 2/4/8 个样本，P95 很不稳定。P50/P95 均为 nearest-rank；HTTP 耗时包含客户端排队、鉴权、中间件、服务、落库及传输，与上面的进程内耗时分开。",
        "证据：[并发计划](concurrency-plan.json)、[逐请求完整响应与 request_id](concurrency-requests.jsonl)、[并发汇总](concurrency-summary.json)、[首次预热](concurrency-warmup.json)、[并发运行日志](concurrency-run.log)。",
        "",
        "## 人工复核后才能填写的论文指标",
        "",
        "1. 两名复核者分别对全部 60 题标准答案逐条核实来源、条件与适用范围，记录姓名、时间、分歧及仲裁。",
        "2. 将 A/B/C 回答隐藏方案标签并打乱后复核：必要条件全对且无额外事实错误才为正确；应拒答题须正确表达不可确认且不夹带无依据结论。逐条标注无证据或与来源冲突的实质性断言，引用存在不等于断言有依据。",
        "3. 回答准确率 = 正确回答或正确拒答数 / 60；回答级幻觉率 = 至少包含一个无依据/冲突事实断言的回答数 / 60。必要时另报已作答子集，但必须保留同一分母口径。",
        "4. 提升百分点 = Acc(C)−Acc(A/B)；幻觉率下降百分点 = Hallu(A/B)−Hallu(C)。相对降幅只有基线非零时可计算。未完成复核前全部记“未测”，不能记 0%。",
        "5. 新建并预先固定与当前调参题库隔离的独立测试集，记录拆分策略与冻结时间，再运行最终对照。不能用本次已看过的题目声称无泄漏泛化结果。",
        "",
        "## 可复核性与复现",
        "",
        "- 69 项指标/实验模式隔离测试通过：[日志](metric-isolation-tests.log)；这是代码验证，不是问答人工准确率。",
        "- 新取证脚本静态检查：[日志](evidence-scripts-lint.log)；[原始应用源码哈希](source-files-sha256.json)。实际应用与迁移源码在本次取证期间未修改；取证脚本副本在 `reproduction-scripts/`。",
        "- 在 backend 目录使用现有虚拟环境，选择一个全新的输出目录：",
        "",
        "```powershell",
        ".\\.venv\\Scripts\\python.exe -m scripts.collect_runtime_evidence --out-dir ../docs/reports/<new-evidence-dir>",
        ".\\.venv\\Scripts\\python.exe -m scripts.run_frozen_evaluation --evidence-dir ../docs/reports/<new-evidence-dir>",
        ".\\.venv\\Scripts\\python.exe -m scripts.run_http_concurrency --evidence-dir ../docs/reports/<new-evidence-dir>",
        ".\\.venv\\Scripts\\python.exe -m scripts.collect_runtime_evidence --out-dir ../docs/reports/<new-evidence-dir> --verify-only",
        "```",
        "",
        "真实评测会调用配置的大模型/Jev，C 模式及 HTTP 测试会新增问答日志。原始实验不覆盖；若账号配置已更改需使用现有有效凭据。完整历史硬件/版本溯源及最后汇总仍以本次保存记录为准。",
        "",
        "[文件完整性 SHA-256 清单](artifact-sha256.json)；快照不包含用户表内容、口令、API Key、访问令牌或模型推理内容。",
    ]
    (out / "README.md").write_text("\n".join(result) + "\n", encoding="utf-8")
    scripts = out / "reproduction-scripts"
    scripts.mkdir(exist_ok=True)
    for name in [
        "collect_runtime_evidence.py",
        "run_frozen_evaluation.py",
        "run_http_concurrency.py",
        "render_evidence_er.py",
        "summarize_runtime_evidence.py",
    ]:
        shutil.copy2(Path(__file__).parent / name, scripts / name)
    manifest = [
        {"path": p.relative_to(out).as_posix(), "bytes": p.stat().st_size, "sha256": sha(p)}
        for p in sorted(out.rglob("*"))
        if p.is_file() and p.name != "artifact-sha256.json"
    ]
    write_json(out / "artifact-sha256.json", {"generated_at": now(), "files": manifest})
    print(
        json.dumps(
            {"by_mode": stats, "differences": diffs, "concurrency": concurrent}, ensure_ascii=False, indent=2
        )
    )


if __name__ == "__main__":
    main()
