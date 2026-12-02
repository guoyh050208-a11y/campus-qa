"""Read-only schema/corpus audit. Never exports credentials or identity table contents."""

from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.metadata
import json
import math
import platform
import shutil
import subprocess
import sys
import time
from collections import Counter
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import inspect, text

from app.core.config import settings
from app.core.database import engine
from app.core.milvus_client import get_milvus_client
from app.core.redis_client import get_redis
from app.eval.dataset import load_dataset, summarize

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
TZ = timezone(timedelta(hours=8))


def now():
    return datetime.now(TZ).isoformat(timespec="seconds")


def sha(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for b in iter(lambda: f.read(1024 * 1024), b""):
            h.update(b)
    return h.hexdigest()


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def write_json(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def write_csv(path, rows, fields=None):
    with Path(path).open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields or list(rows[0]), extrasaction="ignore")
        w.writeheader()
        for row in rows:
            w.writerow({k: canonical(v) if isinstance(v, dict | list) else v for k, v in row.items()})


def command(args, cwd=ROOT):
    p = subprocess.run(args, cwd=cwd, capture_output=True, timeout=30)
    return {
        "returncode": p.returncode,
        "stdout": p.stdout.decode("utf-8", errors="replace").strip(),
        "stderr": p.stderr.decode("utf-8", errors="replace").strip(),
    }


def corpus():
    with engine.connect() as conn:
        conn.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        conn.commit()
        conn.exec_driver_sql("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
        docs = [dict(r) for r in conn.execute(text("SELECT * FROM documents ORDER BY id")).mappings()]
        chunks = [dict(r) for r in conn.execute(text("SELECT * FROM document_chunks ORDER BY id")).mappings()]
        versions = [
            dict(r) for r in conn.execute(text("SELECT * FROM document_versions ORDER BY id")).mappings()
        ]
        tasks = [dict(r) for r in conn.execute(text("SELECT * FROM index_tasks ORDER BY id")).mappings()]
        conn.rollback()
    # Uploader/operator identity is not needed for a knowledge freeze.
    for d in docs:
        d.pop("uploaded_by", None)
    for v in versions:
        v.pop("created_by", None)
    return {"documents": docs, "chunks": chunks, "versions": versions, "index_tasks": tasks}


def export_schema(out):
    inspector = inspect(engine)
    tables = inspector.get_table_names()
    result = {"captured_at": now(), "database": settings.mysql_database, "tables": {}}
    ddl = []
    with engine.connect() as conn:
        result["server"] = dict(
            conn.execute(
                text(
                    "SELECT VERSION() AS version, @@character_set_database AS charset, @@collation_database AS collation, @@session.time_zone AS session_time_zone"
                )
            )
            .mappings()
            .one()
        )
        result["alembic_version"] = list(
            conn.execute(text("SELECT version_num FROM alembic_version")).scalars()
        )
        for name in tables:
            safe = name.replace("`", "``")
            columns = inspector.get_columns(name)
            fk = inspector.get_foreign_keys(name)
            info = {
                "columns": [{**c, "type": str(c["type"])} for c in columns],
                "primary_key": inspector.get_pk_constraint(name),
                "foreign_keys": fk,
                "indexes": inspector.get_indexes(name),
                "unique_constraints": inspector.get_unique_constraints(name),
                "comment": inspector.get_table_comment(name),
                "row_count": conn.execute(text(f"SELECT COUNT(*) FROM `{safe}`")).scalar_one(),
            }
            result["tables"][name] = info
            ddl.append(conn.execute(text(f"SHOW CREATE TABLE `{safe}`")).one()[1] + ";")
    write_json(out / "physical-schema.json", result)
    (out / "physical-schema.sql").write_text(
        "-- Live SHOW CREATE TABLE; " + now() + "\n\n" + "\n\n".join(ddl), encoding="utf-8"
    )
    lines = [
        "# 实际物理表结构",
        "",
        f"采集时间：{result['captured_at']}；MySQL {result['server']['version']}；共 {len(tables)} 张表（含 alembic_version）。",
        "",
        "来自运行库 SHOW CREATE TABLE 与 information_schema/SQLAlchemy Inspector；不是模型推断。完整默认值、索引、外键、字符集见 physical-schema.sql/json。",
        "",
    ]
    relation = [
        "# 实际关系模式",
        "",
        "PK=主键，FK=外键，UK=唯一约束。以下只写数据库实际约束；普通索引不视为唯一约束。",
        "",
    ]
    mermaid = ["erDiagram"]
    for name, info in result["tables"].items():
        lines += [
            f"## {name}",
            "",
            f"行数（结构采集时）：{info['row_count']}；{info['comment'].get('text') or ''}",
            "",
            "|字段|类型|可空|默认值|说明|",
            "|---|---|---|---|---|",
        ]
        pk = set(info["primary_key"].get("constrained_columns") or [])
        fks = {c for fk in info["foreign_keys"] for c in fk["constrained_columns"]}
        uks = {c for uk in info["unique_constraints"] for c in uk["column_names"]}
        mermaid.append(f"    {name} {{")
        for col in info["columns"]:
            lines.append(
                "|"
                + "|".join(
                    str(x).replace("|", "\\|").replace("\n", " ")
                    for x in [
                        col["name"],
                        col["type"],
                        col["nullable"],
                        col.get("default"),
                        col.get("comment") or "",
                    ]
                )
                + "|"
            )
            tags = ",".join(k for k, s in [("PK", pk), ("FK", fks), ("UK", uks)] if col["name"] in s)
            typ = col["type"].split("(")[0].replace(" ", "_")
            mermaid.append(f"        {typ} {col['name']} {tags}".rstrip())
        mermaid.append("    }")
        relation += [f"- **{name}**({', '.join(c['name'] for c in info['columns'])})；PK({', '.join(pk)})"]
        for fk in info["foreign_keys"]:
            cols = ",".join(fk["constrained_columns"])
            nullable = any(c["nullable"] for c in info["columns"] if c["name"] in fk["constrained_columns"])
            # Unique FK means at most one referencing row. Detect composite constraints too.
            unique_sets = [set(x["column_names"]) for x in info["unique_constraints"]] + [pk]
            unique = set(fk["constrained_columns"]) in unique_sets
            left = "|o" if nullable else "||"
            right = "o|" if unique else "o{"
            mermaid.append(f"    {fk['referred_table']} {left}--{right} {name} : {cols}")
            relation.append(
                f"  FK({cols}) → {fk['referred_table']}({','.join(fk['referred_columns'])})；{fk.get('options') or {}}"
            )
        for uk in info["unique_constraints"]:
            relation.append(f"  UK({','.join(uk['column_names'])})")
        lines += [
            "",
            "约束与索引：`"
            + canonical(
                {k: info[k] for k in ("primary_key", "foreign_keys", "indexes", "unique_constraints")}
            )
            + "`",
            "",
        ]
    (out / "physical-schema.md").write_text("\n".join(lines), encoding="utf-8")
    (out / "relational-schema.md").write_text("\n".join(relation), encoding="utf-8")
    (out / "actual-er.mmd").write_text("\n".join(mermaid) + "\n", encoding="utf-8")
    (out / "actual-er.md").write_text(
        "# 运行库实际 E-R 图\n\n```mermaid\n"
        + "\n".join(mermaid)
        + "\n```\n\nMilvus 逻辑关联：document_chunks.id ↔ Milvus.chunk_id；str(id) ↔ Milvus.pk ↔ document_chunks.vector_id。跨库关联不具有 MySQL 外键约束。\n",
        encoding="utf-8",
    )
    migration_dir = out / "migrations"
    migration_dir.mkdir()
    for p in (BACKEND / "alembic" / "versions").glob("*.py"):
        shutil.copy2(p, migration_dir / p.name)
    alembic = {
        verb: command([sys.executable, "-m", "alembic", verb], BACKEND)
        for verb in ["current", "heads", "history"]
    }
    write_json(out / "migration-state.json", alembic)
    return result


def freeze_and_check(out):
    captured_at = now()
    data = corpus()
    write_json(out / "knowledge-freeze.json", data)
    docs = data["documents"]
    chunks = data["chunks"]
    docmap = {d["id"]: d for d in docs}
    counts = Counter(c["document_id"] for c in chunks)
    effective = [
        d
        for d in docs
        if d["effective_status"] == "effective"
        and d["ingest_action"] == "index"
        and d["index_status"] == "indexed"
    ]
    effective_ids = {d["id"] for d in effective}
    files = []
    raw_dir = out / "frozen-files"
    raw_dir.mkdir()
    for kind, records in [("document", docs), ("version", data["versions"])]:
        for d in records:
            rel = d.get("file_path")
            if not rel:
                files.append({"kind": kind, "id": d["id"], "path": rel, "result": "no_file_reference"})
                continue
            path = (settings.upload_path.parent / rel).resolve()
            if not path.is_relative_to(settings.upload_path.parent.resolve()):
                files.append({"kind": kind, "id": d["id"], "path": rel, "result": "outside_storage_root"})
                continue
            exists = path.is_file()
            h = sha(path) if exists else None
            size = path.stat().st_size if exists else None
            expected = d.get("content_hash")
            expected_size = d.get("file_size")
            status = "ok" if exists and expected == h and expected_size == size else "mismatch_or_missing"
            if exists:
                dst = raw_dir / (h + path.suffix)
                if not dst.exists():
                    shutil.copy2(path, dst)
            files.append(
                {
                    "kind": kind,
                    "id": d["id"],
                    "path": rel,
                    "exists": exists,
                    "sha256": h,
                    "expected_sha256": expected,
                    "size": size,
                    "expected_size": expected_size,
                    "frozen_copy": (h + path.suffix) if exists else None,
                    "result": status,
                }
            )
    write_json(out / "file-consistency.json", files)
    client = get_milvus_client()
    name = settings.milvus_collection
    schema = client.describe_collection(collection_name=name)
    indexes = {
        i: client.describe_index(collection_name=name, index_name=i)
        for i in client.list_indexes(collection_name=name)
    }
    write_json(
        out / "milvus-schema.json",
        {
            "captured_at": now(),
            "schema": schema,
            "indexes": indexes,
            "stats": client.get_collection_stats(collection_name=name),
            "note": "stats row_count may include stale physical rows. Logical count below uses Strong-consistency iterator.",
        },
    )
    fields = [
        "pk",
        "chunk_id",
        "document_id",
        "content",
        "title",
        "department",
        "category",
        "published_at",
        "effective_status",
        "version",
        "source_url",
        "page_number",
        "chunk_index",
        "heading",
    ]
    it = client.query_iterator(
        collection_name=name, filter="", output_fields=fields, batch_size=500, consistency_level="Strong"
    )
    vectors = []
    try:
        while True:
            batch = it.next()
            if not batch:
                break
            vectors.extend(batch)
    finally:
        it.close()
    vectors.sort(key=lambda x: int(x["chunk_id"]))
    write_json(out / "milvus-logical-snapshot.json", vectors)
    vm = {str(v["pk"]): v for v in vectors}
    cm = {str(c["id"]): c for c in chunks}
    missing = sorted(set(cm) - set(vm))
    orphan = sorted(set(vm) - set(cm))
    mismatches = []
    dims = []
    for k in sorted(set(cm) & set(vm), key=int):
        c, v = cm[k], vm[k]
        d = docmap[c["document_id"]]
        expected = {
            "pk": k,
            "chunk_id": c["id"],
            "document_id": c["document_id"],
            "content": c["content"][:8192],
            "title": d["title"][:512],
            "department": (d["department"] or "")[:128],
            "category": d["category"][:64],
            "effective_status": d["effective_status"],
            "version": c["version"],
            "source_url": (d["source_url"] or "")[:1024],
            "page_number": c["page_number"] or 0,
            "chunk_index": c["chunk_index"],
            "heading": (c["heading"] or "")[:512],
            "published_at": int(d["published_at"].strftime("%Y%m%d")) if d["published_at"] else 0,
        }
        diff = {
            field: {"mysql": x, "milvus": v.get(field)} for field, x in expected.items() if x != v.get(field)
        }
        if c["vector_id"] != k:
            diff["mysql_vector_id"] = {"expected": k, "actual": c["vector_id"]}
        if diff:
            mismatches.append({"chunk_id": c["id"], "fields": diff})
    # Full dimension check; batches keep response size bounded. Never dump vector floats.
    for start in range(0, len(vectors), 100):
        batch = client.get(
            collection_name=name,
            ids=[v["pk"] for v in vectors[start : start + 100]],
            output_fields=["pk", "dense_vector"],
            consistency_level="Strong",
        )
        dims.extend(
            {
                "pk": v["pk"],
                "dimension": len(v["dense_vector"]),
                "finite": all(math.isfinite(float(x)) for x in v["dense_vector"]),
            }
            for v in batch
        )
    write_json(out / "stored-vector-dimensions.json", dims)
    try:
        redis = get_redis()
        redis_status = {
            "ping": redis.ping(),
            "key_count": sum(1 for _ in redis.scan_iter(match=settings.redis_key_prefix + "*")),
            "index_task_cache_keys": sum(
                1 for _ in redis.scan_iter(match=settings.redis_key_prefix + "*task*")
            ),
            "note": "Source scan found no Redis task-state writer in current services; index_tasks in MySQL is authoritative. Redis health/key counts do not establish task-cache consistency. No session/token values exported.",
        }
    except Exception as exc:
        redis_status = {"error_type": type(exc).__name__}
    parent_issues = []
    for d in docs:
        if d.get("parent_document_id"):
            parent = docmap.get(d["parent_document_id"])
            if parent is None or (
                d.get("parent_sha256") and d["parent_sha256"] != parent.get("content_hash")
            ):
                parent_issues.append(d["id"])
    summary = {
        "captured_at": captured_at,
        "snapshot_sha256": digest(data),
        "documents_total": len(docs),
        "documents_by_status": dict(Counter(d["effective_status"] for d in docs)),
        "documents_by_index_status": dict(Counter(d["index_status"] for d in docs)),
        "documents_by_ingest_action": dict(Counter(d["ingest_action"] for d in docs)),
        "retrievable_documents": len(effective),
        "retrievable_chunks": sum(counts[i] for i in effective_ids),
        "mysql_chunks_total": len(chunks),
        "milvus_logical_rows": len(vectors),
        "milvus_effective_rows": sum(v["effective_status"] == "effective" for v in vectors),
        "missing_vector_ids": missing,
        "orphan_vector_ids": orphan,
        "duplicate_vector_primary_keys": len(vectors) - len(vm),
        "metadata_content_mismatches": mismatches,
        "document_chunk_count_mismatches": [
            {"id": d["id"], "declared": d["chunk_count"], "actual": counts[d["id"]]}
            for d in docs
            if d["chunk_count"] != counts[d["id"]]
        ],
        "orphan_mysql_chunks": [c["id"] for c in chunks if c["document_id"] not in docmap],
        "duplicate_document_chunk_indexes": [
            list(k) for k, n in Counter((c["document_id"], c["chunk_index"]) for c in chunks).items() if n > 1
        ],
        "parent_hash_issues": parent_issues,
        "file_result_counts": dict(Counter(f["result"] for f in files)),
        "stored_vector_dimensions": dict(Counter(str(v["dimension"]) for v in dims)),
        "stored_vector_rows_checked": len(dims),
        "nonfinite_vectors": sum(not v["finite"] for v in dims),
        "pending_running_index_tasks": [
            t for t in data["index_tasks"] if t["status"] in ("pending", "running")
        ],
        "redis": redis_status,
        "freeze_scope": "Immutable exported corpus files + MySQL snapshot + logical Milvus snapshot. Live application remains writable; compare fingerprint after experiment to detect drift. Not an OS-enforced read-only database.",
    }
    summary["core_consistency_pass"] = not any(
        [
            missing,
            orphan,
            mismatches,
            summary["duplicate_vector_primary_keys"],
            summary["document_chunk_count_mismatches"],
            summary["orphan_mysql_chunks"],
            summary["duplicate_document_chunk_indexes"],
            parent_issues,
            summary["pending_running_index_tasks"],
            summary["nonfinite_vectors"],
            len(dims) != len(chunks),
            set(summary["stored_vector_dimensions"]) != {str(settings.embedding_dense_dim)},
            any(f["result"] not in ("ok", "no_file_reference") for f in files),
        ]
    )
    write_json(out / "consistency-check.json", summary)
    write_csv(
        out / "knowledge-documents.csv",
        [{**d, "actual_chunk_count": counts[d["id"]], "retrievable": d["id"] in effective_ids} for d in docs],
    )
    return summary


def model_and_dataset(out):
    import torch

    from app.vector.embedding import get_embedder

    config_keys = [
        k
        for k in type(settings).model_fields
        if k.startswith(("embedding_", "retrieval_", "rerank_", "chunk_", "llm_", "agent_", "jev_"))
        and not any(x in k for x in ["api_key", "base_url", "extra_body"])
    ]
    config = {k: getattr(settings, k) for k in config_keys}
    config.update(
        {
            "llm_api_key_configured": bool(settings.llm_api_key),
            "jev_api_key_configured": bool(settings.jev_api_key),
            "rate_limit_enabled": settings.rate_limit_enabled,
            "rate_limit_ask": settings.rate_limit_ask,
            "api_worker_count": 1,
            "api_start_command": "python -m uvicorn app.main:app --host 127.0.0.1 --port 8000",
        }
    )
    packages = {}
    for name in [
        "torch",
        "transformers",
        "tokenizers",
        "pymilvus",
        "SQLAlchemy",
        "alembic",
        "fastapi",
        "uvicorn",
        "langgraph",
        "pydantic",
        "numpy",
    ]:
        try:
            packages[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            packages[name] = None
    paths = [p for p in settings.embedding_model_path.rglob("*") if p.is_file() and ".cache" not in p.parts]
    model_files = [
        {
            "path": str(p.relative_to(settings.embedding_model_path)),
            "bytes": p.stat().st_size,
            "sha256": sha(p),
        }
        for p in paths
    ]
    write_json(out / "embedding-model-files.json", model_files)
    provenance = []
    for metadata in (settings.embedding_model_path / ".cache/huggingface/download").glob("*.metadata"):
        provenance.append(
            {
                "file": str(metadata.relative_to(settings.embedding_model_path)),
                "metadata_lines": metadata.read_text(encoding="utf-8").splitlines(),
            }
        )
    weight_hash = next((row["sha256"] for row in model_files if row["path"] == "pytorch_model.bin"), None)
    cached_weight_etag = next(
        (
            row["metadata_lines"][1]
            for row in provenance
            if row["file"].endswith("pytorch_model.bin.metadata") and len(row["metadata_lines"]) > 1
        ),
        None,
    )
    write_json(
        out / "embedding-download-provenance.json",
        {
            "source": "local Hugging Face download cache metadata",
            "upstream_commit_ids": sorted(
                {row["metadata_lines"][0] for row in provenance if row["metadata_lines"]}
            ),
            "metadata": provenance,
            "network_validation": False,
            "weight_sha256_matches_download_etag": bool(weight_hash and weight_hash == cached_weight_etag),
        },
    )
    embedder = get_embedder()
    samples = ["校园事务知识库向量维度核验", "学生证丢失后如何补办？", "How do I apply for a scholarship?"]
    t = time.perf_counter()
    vectors = embedder.encode(samples)
    probe = {
        "captured_at": now(),
        "inputs": samples,
        "actual_dimensions": [len(v) for v in vectors],
        "l2_norms": [math.sqrt(sum(x * x for x in v)) for v in vectors],
        "finite": [all(math.isfinite(x) for x in v) for v in vectors],
        "encode_including_load_ms": round((time.perf_counter() - t) * 1000, 2),
        "runtime": asdict(embedder.info()),
        "model_content_fingerprint": digest(model_files),
        "version_note": "Repository alias alone is not an immutable revision; exact local bytes are pinned with per-file SHA256. No upstream commit is invented.",
    }
    write_json(out / "embedding-probe.json", probe)
    write_json(
        out / "runtime-config.json",
        {
            "captured_at": now(),
            "settings": config,
            "packages": packages,
            "python": sys.version,
            "platform": platform.platform(),
            "cuda_available": torch.cuda.is_available(),
            "torch_cuda_version": torch.version.cuda,
            "cuda_devices": [
                {
                    "name": torch.cuda.get_device_name(i),
                    "total_memory": torch.cuda.get_device_properties(i).total_memory,
                }
                for i in range(torch.cuda.device_count())
            ],
            "torch_threads": torch.get_num_threads(),
            "git_head": command(["git", "rev-parse", "HEAD"]),
            "git_status": command(["git", "status", "--short"]),
        },
    )
    dataset = BACKEND / "data/eval/campus_qa_testset.jsonl"
    shutil.copy2(dataset, out / dataset.name)
    cases = load_dataset(dataset)
    router = json.loads((BACKEND / "tests/fixtures/router_cases.json").read_text(encoding="utf-8"))
    router_cases = router.get("questions", [])
    write_json(
        out / "dataset-audit.json",
        {
            "captured_at": now(),
            "qa_dataset": summarize(cases),
            "qa_dataset_sha256": sha(dataset),
            "qa_explicit_split_fields": dict(
                Counter(
                    str(json.loads(line).get("split", "absent"))
                    for line in dataset.read_text(encoding="utf-8").splitlines()
                    if line.strip() and not line.startswith("#")
                )
            ),
            "formal_development_set": None,
            "formal_independent_test_set": None,
            "split_note": "No predeclared independent dev/test split found. Existing 60-question set was inspected and used for tuning previously; do not relabel it as an untouched holdout.",
            "router_fixture_cases": len(router_cases),
            "router_fixture_sha256": sha(BACKEND / "tests/fixtures/router_cases.json"),
            "human_review_completed": sum(c.is_human_verified for c in cases),
        },
    )
    write_csv(
        out / "annotation-review.csv",
        [
            {
                "id": c.id,
                "question": c.question,
                "gold_answer": c.gold_answer,
                "required_facts": c.required_facts,
                "expected_sources": c.expected_sources,
                "status": c.annotation_status,
                "recorded_annotation": c.annotation,
                "reviewer_1": "",
                "reviewed_at_1": "",
                "reviewer_2": "",
                "reviewed_at_2": "",
                "disagreement": "",
                "adjudicator": "",
                "final_gold_answer": "",
                "notes": "",
            }
            for c in cases
        ],
    )
    code_files = []
    for sub in [
        "backend/app",
        "backend/alembic",
        "backend/scripts",
        "backend/tests",
        "frontend/src",
        "deploy",
    ]:
        for p in (ROOT / sub).rglob("*"):
            if (
                p.is_file()
                and p.suffix in (".py", ".ts", ".vue", ".json", ".yml", ".sh")
                and not any(x in p.parts for x in ["__pycache__", "tools", "minio-data"])
            ):
                code_files.append({"path": p.relative_to(ROOT).as_posix(), "sha256": sha(p)})
    write_json(out / "source-files-sha256.json", code_files)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--out-dir", required=True)
    p.add_argument("--verify-only", action="store_true")
    args = p.parse_args()
    out = Path(args.out_dir).resolve()
    if args.verify_only:
        prior = json.loads((out / "consistency-check.json").read_text(encoding="utf-8"))
        current = corpus()
        frozen_vectors = json.loads((out / "milvus-logical-snapshot.json").read_text(encoding="utf-8"))
        client = get_milvus_client()
        iterator = client.query_iterator(
            collection_name=settings.milvus_collection,
            filter="",
            output_fields=list(frozen_vectors[0]) if frozen_vectors else ["pk", "chunk_id"],
            batch_size=500,
            consistency_level="Strong",
        )
        current_vectors = []
        try:
            while True:
                rows = iterator.next()
                if not rows:
                    break
                current_vectors.extend(rows)
        finally:
            iterator.close()
        current_vectors.sort(key=lambda row: int(row["chunk_id"]))
        file_rows = json.loads((out / "file-consistency.json").read_text(encoding="utf-8"))
        file_changes = []
        for row in file_rows:
            if not row.get("exists"):
                continue
            path = (settings.upload_path.parent / row["path"]).resolve()
            if not path.is_file() or sha(path) != row["sha256"]:
                file_changes.append({"kind": row["kind"], "id": row["id"]})
        source_rows = json.loads((out / "source-files-sha256.json").read_text(encoding="utf-8"))
        source_changes = []
        for row in source_rows:
            if not row["path"].startswith(("backend/app/", "backend/alembic/", "frontend/src/")):
                continue
            path = ROOT / row["path"]
            if not path.is_file() or sha(path) != row["sha256"]:
                source_changes.append(row["path"])
        write_json(
            out / "freeze-after-experiments.json",
            {
                "checked_at": now(),
                "before_sha256": prior["snapshot_sha256"],
                "after_sha256": digest(current),
                "unchanged": prior["snapshot_sha256"] == digest(current),
                "milvus_logical_rows": len(current_vectors),
                "milvus_metadata_content_unchanged": digest(current_vectors) == digest(frozen_vectors),
                "original_file_changes": file_changes,
                "pipeline_source_changes": source_changes,
                "all_verified_unchanged": prior["snapshot_sha256"] == digest(current)
                and digest(current_vectors) == digest(frozen_vectors)
                and not file_changes
                and not source_changes,
                "scope": "documents, document_chunks, document_versions, index_tasks; question logs may change as expected",
            },
        )
        print("Freeze rechecked", flush=True)
        return
    out.mkdir(parents=True, exist_ok=False)
    print("Collecting actual MySQL schema", flush=True)
    export_schema(out)
    print("Freezing corpus and reconciling stores", flush=True)
    summary = freeze_and_check(out)
    print(
        canonical(
            {
                k: summary[k]
                for k in [
                    "retrievable_documents",
                    "retrievable_chunks",
                    "mysql_chunks_total",
                    "milvus_logical_rows",
                    "core_consistency_pass",
                ]
            }
        ),
        flush=True,
    )
    print("Hashing local model weights and measuring embeddings", flush=True)
    model_and_dataset(out)
    print("Evidence collection completed", flush=True)


if __name__ == "__main__":
    main()
