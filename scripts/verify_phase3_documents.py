"""阶段 3 端到端验证：一份文档从上传到可检索的完整链路。

对照阶段 3 的 14 项要求逐条验证：
    上传校验 → 安全落盘 → 解析（正文/页码）→ 清洗（页眉页脚）
    → 标题感知分块 → 元数据入库 → BGE-M3 稠密向量 → Milvus 字段与 BM25
    → 重新索引 → 停用 → 检索过滤 → 删除（同步删向量）→ 任务状态

用法（后端已在 127.0.0.1:8000 运行，Milvus 已启动）：
    .venv\\Scripts\\python.exe ..\\scripts\\verify_phase3_documents.py
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import urlencode

BASE = "http://127.0.0.1:8000"
API = f"{BASE}/api/v1"
PROJECT_DIR = Path(__file__).resolve().parents[1]
ADMIN_USERNAME = "admin"
ADMIN_PASSWORD = "Admin@12345"

PASSED = 0
FAILED = 0
STEPS: list[str] = []


def call(
    method: str,
    path: str,
    body: dict | None = None,
    token: str | None = None,
    params: dict | None = None,
    timeout: int = 300,
) -> tuple[int, dict]:
    url = path if path.startswith("http") else f"{API}{path}"
    if params:
        url = f"{url}?{urlencode(params)}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw}


def upload_multipart(
    path: str,
    fields: dict[str, str],
    file_name: str,
    file_bytes: bytes,
    token: str,
    timeout: int = 600,
    content_type: str | None = None,
) -> tuple[int, dict]:
    """手工构造 multipart/form-data 请求上传文件（不依赖第三方库）。

    content_type 用于模拟客户端声明的 MIME；默认按扩展名推断，
    以便验证「MIME 白名单」与「内容签名」两道独立校验。
    """
    boundary = f"----CampusQABoundary{uuid.uuid4().hex}"
    parts: list[bytes] = []

    for key, value in fields.items():
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
            f"{value}\r\n".encode("utf-8")
        )

    declared = content_type or _mime_for(file_name)
    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{file_name}"\r\n'
        f"Content-Type: {declared}\r\n\r\n".encode("utf-8")
        + file_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    payload = b"".join(parts)

    req = urllib.request.Request(f"{API}{path}", data=payload, method="POST")
    req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
    req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw}


def _mime_for(file_name: str) -> str:
    """按扩展名推断 MIME，与后端白名单保持一致。"""
    suffix = Path(file_name).suffix.lower()
    return {
        ".pdf": "application/pdf",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".doc": "application/msword",
        ".txt": "text/plain",
        ".md": "text/markdown",
        ".html": "text/html",
        ".htm": "text/html",
    }.get(suffix, "application/octet-stream")


def check(name: str, condition: bool, detail: str = "") -> bool:
    global PASSED, FAILED
    if condition:
        PASSED += 1
        print(f"  [OK]   {name}")
    else:
        FAILED += 1
        print(f"  [FAIL] {name} {detail}")
    return bool(condition)


def section(title: str) -> None:
    print(f"\n{'=' * 78}\n{title}\n{'=' * 78}")
    STEPS.append(title)


def build_sample_pdf(target: Path, *, title: str | None = None, body: str | None = None) -> Path:
    """生成一份带页眉页脚的三页校园规章 PDF。

    title/body 不为空时生成单页的简化文件（用于校验类用例）。
    """
    sys.path.insert(0, str(PROJECT_DIR / "backend"))
    from tests.factories import make_pdf

    if title is not None or body is not None:
        return make_pdf(
            target,
            pages=[["珠海科技学院教务处文件", title or "临时文件", body or "临时内容", "1"]],
        )

    return make_pdf(
        target,
        pages=[
            [
                "珠海科技学院教务处文件",
                "第一章 总则",
                "第一条 为规范课程重修管理工作，保障教学秩序，制定本办法。",
                "第二条 本办法适用于全日制本科学生的课程重修。",
                "1",
            ],
            [
                "珠海科技学院教务处文件",
                "第二章 报名条件与时间",
                "第三条 学生应当在每学期开学后两周内提交重修报名申请。",
                "第四条 报名需填写《课程重修申请表》，并经所在学院审核。",
                "2",
            ],
            [
                "珠海科技学院教务处文件",
                "第三章 办理流程与材料",
                "第五条 办理流程：网上申请、学院审核、教务处审批、缴纳重修费用。",
                "第六条 所需材料包括课程重修申请表与本人学生证复印件。",
                "3",
            ],
        ],
    )


def count_items(collection: str | None = None) -> int:
    """直接向 Milvus 查询当前**有效**向量条数（count(*) 聚合）。

    为什么不用接口返回的 row_count：它来自 get_collection_stats，统计物理写入行数，
    重复索引与删除墓碑都会让它虚高，不能反映真实可用数据量。
    """
    sys.path.insert(0, str(PROJECT_DIR / "backend"))
    from app.vector.store import MilvusStore

    return MilvusStore(collection_name=collection).count()


def reset_rate_limit() -> None:
    """清空 Redis 中的限流计数。

    本脚本会连续发起多次上传请求以验证各类校验分支，会触发
    RATE_LIMIT_UPLOAD（默认 30/hour）。这是限流生效的正确表现，
    因此脚本在开始前主动清空计数，而不是放宽线上限流配置。
    """
    import subprocess

    try:
        result = subprocess.run(
            [
                "docker",
                "exec",
                "campus-redis",
                "redis-cli",
                "EVAL",
                "local k=redis.call('keys','campusqa:rl:*') for i=1,#k do redis.call('del',k[i]) end return #k",
                "0",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        print(f"   已重置限流计数：{result.stdout.strip() or result.stderr.strip()}")
    except Exception as exc:  # noqa: BLE001 - 无法重置时继续执行，仅提示
        print(f"   未能重置限流计数（{type(exc).__name__}），若出现 429 请手动清理")


def main() -> int:
    print("=" * 78)
    print("阶段 3 端到端验证：文档上传 → 解析清洗 → 分块 → 向量化 → Milvus → 可检索")
    print("=" * 78)

    reset_rate_limit()

    # ---------------- 1. 依赖健康 ----------------
    section("步骤 1／12：检查运行依赖（MySQL / Redis / Milvus / BGE-M3）")
    status, body = call("GET", f"{BASE}/health")
    components = {item["name"]: item for item in body.get("data", {}).get("components", [])}
    check("MySQL 正常", components.get("mysql", {}).get("status") == "ok", str(components.get("mysql")))
    check("Redis 正常", components.get("redis", {}).get("status") == "ok", str(components.get("redis")))
    check("Milvus 正常", components.get("milvus", {}).get("status") == "ok", str(components.get("milvus")))
    check(
        "BGE-M3 向量化可用",
        components.get("embedding", {}).get("status") == "ok",
        str(components.get("embedding")),
    )
    print(f"   向量化状态：{components.get('embedding', {}).get('detail')}")

    # ---------------- 2. 管理员登录 ----------------
    section("步骤 2／12：管理员登录并确认权限")
    status, body = call("POST", "/auth/login", {"username": ADMIN_USERNAME, "password": ADMIN_PASSWORD})
    if status != 200:
        print(f"  管理员登录失败：{status} {body}")
        return 1
    token = body["data"]["token"]["access_token"]
    permissions = body["data"]["permissions"]
    check("登录成功", bool(token))
    check("具备 document:upload 权限", "document:upload" in permissions)
    check("具备 document:manage 权限", "document:manage" in permissions)

    # 清理上次运行残留的验证文档，保证脚本可重复执行
    # 注意：统一响应中 data 在失败时为 null，因此必须用 (body.get("data") or {}) 兜底
    cleaned = 0
    for title in (
        "珠海科技学院课程重修管理办法",
        "路径穿越校验",
        "课程重修管理办法（校验用）",
    ):
        status, body = call(
            "GET", "/admin/documents", token=token, params={"keyword": title, "page_size": 50}
        )
        for item in (body.get("data") or {}).get("items", []):
            call(
                "DELETE",
                f"/admin/documents/{item['id']}",
                {"confirm": True, "reason": "验证脚本前置清理"},
                token=token,
            )
            cleaned += 1
    if cleaned:
        print(f"   已清理上次残留的验证文档：{cleaned} 份", flush=True)

    # ---------------- 3. 上传校验（负向） ----------------
    section("步骤 3／12：上传校验（文件类型 / MIME / 内容签名 / 大小 / 文件名）")
    base_fields = {
        "title": "课程重修管理办法（校验用）",
        "category": "academic",
        "department": "教务处",
        "version": "v1.0",
        "effective_status": "draft",
        "auto_index": "false",
    }

    status, body = upload_multipart(
        "/admin/documents/upload", base_fields, "恶意脚本.exe", b"MZ\x90\x00virus", token
    )
    check("拒绝 .exe 扩展名", status == 400 and "不支持的文件类型" in body.get("message", ""), str(body))

    status, body = upload_multipart(
        "/admin/documents/upload",
        base_fields,
        "伪装文件.pdf",
        b"MZ\x90\x00not-a-pdf",
        token,
        content_type="application/pdf",
    )
    check(
        "拒绝声明为 PDF 但内容不是 PDF 的文件（内容签名校验）",
        status == 400 and "%PDF-" in body.get("message", ""),
        str(body),
    )

    status, body = upload_multipart(
        "/admin/documents/upload",
        base_fields,
        "未知类型.pdf",
        build_sample_pdf(PROJECT_DIR / "backend" / "storage" / "tmp" / "mime.pdf").read_bytes(),
        token,
        content_type="application/x-msdownload",
    )
    check(
        "拒绝不在白名单内的 MIME",
        status == 400 and "不支持的内容类型" in body.get("message", ""),
        str(body),
    )

    status, body = upload_multipart("/admin/documents/upload", base_fields, "空文件.txt", b"", token)
    check("拒绝空文件", status == 400, str(body))

    # 路径穿越校验使用与主文档不同的独立文件，避免触发内容查重
    traversal_pdf = build_sample_pdf(
        PROJECT_DIR / "backend" / "storage" / "tmp" / "路径穿越校验.pdf",
        title="临时校验文件",
        body="本文件仅用于验证文件名净化与路径穿越防护。",
    )
    traversal_name = "..\\..\\..\\windows\\system32\\evil.pdf"
    status, body = upload_multipart(
        "/admin/documents/upload",
        {**base_fields, "title": "路径穿越校验", "auto_index": "false"},
        traversal_name,
        traversal_pdf.read_bytes(),
        token,
    )
    check("接受内容合法但文件名含路径的请求（文件名被净化）", status == 200, str(body)[:200])
    if status == 200:
        stored_name = body["data"]["document"]["file_name"]
        check(
            "文件名已净化，不含路径分隔符",
            "\\" not in stored_name and "/" not in stored_name and ".." not in stored_name,
            f"stored={stored_name}",
        )
        print(f"   原始文件名：{traversal_name}")
        print(f"   净化后文件名：{stored_name}")

    # ---------------- 4. 正常上传 ----------------
    section("步骤 4／12：上传真实 PDF 并建立索引（解析 → 分块 → 向量化 → Milvus）")
    doc_title = "珠海科技学院课程重修管理办法"
    sample_pdf = build_sample_pdf(PROJECT_DIR / "backend" / "storage" / "tmp" / "重修管理办法.pdf")
    started = time.perf_counter()
    status, body = upload_multipart(
        "/admin/documents/upload",
        {
            "title": doc_title,
            "category": "academic",
            "department": "教务处",
            "version": "v2026.09",
            "effective_status": "effective",
            "published_at": "2026-09-01",
            "doc_number": "校教字〔2026〕12 号",
            "source_url": "https://www.zcst.edu.cn/jwc/notice/12.html",
            "summary": "规定课程重修的报名条件、办理流程与所需材料",
            "auto_index": "true",
        },
        "重修管理办法.pdf",
        sample_pdf.read_bytes(),
        token,
    )
    elapsed = time.perf_counter() - started
    if not check("上传并索引成功", status == 200, str(body)[:400]):
        return 1

    upload_data = body["data"]
    document = upload_data["document"]
    outcome = upload_data["index_result"]
    doc_id = document["id"]

    print(f"   文档 ID：{doc_id}")
    print(f"   文件：{document['file_name']}（{document['file_size']} 字节，SHA-256 {str(document['content_hash'])[:16]}…）")
    print(f"   存储路径：{document['file_path']}")
    print(f"   页数：{outcome['page_count']}　分块：{outcome['chunk_count']}　向量：{outcome['vector_count']}")
    print(f"   端到端耗时：{elapsed:.1f}s（索引内部 {outcome['elapsed_ms']} ms）")
    print(f"   识别到的章节：{outcome['headings']}")
    check("索引状态为已索引", document["index_status"] == "indexed")
    check("分块数大于 0", outcome["chunk_count"] > 0)
    check("向量数与分块数一致", outcome["vector_count"] == outcome["chunk_count"])
    check("解析出真实页码（3 页）", outcome["page_count"] == 3, f"page_count={outcome['page_count']}")
    check("识别到章节标题", len(outcome["headings"]) >= 3, str(outcome["headings"]))
    check("存储路径为 uploads/ 下的相对路径", str(document["file_path"]).startswith("uploads/"))

    # ---------------- 5. 清洗校验 ----------------
    section("步骤 5／12：校验清洗效果（页眉与页码行已剔除，正文完整保留）")
    status, body = call("GET", f"/admin/documents/{doc_id}/chunks", token=token, params={"page": 1, "page_size": 50})
    chunks = body["data"]["items"]
    contents = [item["content"] for item in chunks]
    joined = "\n".join(contents)

    check("分块可查询", len(chunks) == outcome["chunk_count"], f"chunks={len(chunks)}")
    check("重复页眉已剔除", "珠海科技学院教务处文件" not in joined)
    check("页码行已剔除", not any(line.strip() in {"1", "2", "3"} for line in joined.splitlines()))
    check("正文内容保留", "重修报名" in joined or "重修申请" in joined)
    check("分块携带页码", any(item["page_number"] for item in chunks))
    check("分块携带章节标题", any(item["heading"] for item in chunks))
    check("向量主键与分块 ID 对应", all(item["vector_id"] == str(item["id"]) for item in chunks))
    for item in chunks[:3]:
        print(f"   [分块 {item['chunk_index']}] 页码={item['page_number']} 章节={item['heading']}")
        print(f"      {item['content'][:70].replace(chr(10), ' ')}…")

    # ---------------- 6. Milvus 结构 ----------------
    section("步骤 6／12：校验 Milvus Collection 字段与 BM25 配置")
    status, body = call("GET", "/admin/documents/vector-store", token=token)
    if not check("向量库自检接口可用", status == 200 and body.get("data"), str(body)[:400]):
        return 1
    store_info = body["data"]
    # vector-store 的 row_count 取自 get_collection_stats，它统计的是物理写入行数
    # （重复索引与删除墓碑都会让它虚高）。这里以 count_items 作为「当前有效向量数」。
    store_info["live_row_count"] = count_items(store_info["collection"])
    field_names = {item["name"] for item in store_info["fields"]}
    required_fields = {
        "pk",
        "document_id",
        "chunk_id",
        "content",
        "dense_vector",
        "sparse_vector",
        "title",
        "department",
        "category",
        "published_at",
        "effective_status",
        "version",
        "source_url",
        "page_number",
    }
    missing = required_fields - field_names
    print(
        f"   集合：{store_info['collection']}　有效向量条数：{store_info['live_row_count']}"
        f"　维度：{store_info['dimension']}"
    )
    print(f"   字段（{len(field_names)}）：{'、'.join(sorted(field_names))}")
    print(f"   BM25 函数：{store_info['functions']}")
    print(f"   索引类型：{store_info['index_types']}")

    check("Collection 存在", store_info["exists"] is True)
    check("要求的 14 个字段全部存在", not missing, f"缺少 {missing}")
    check("稠密向量维度为 1024", store_info["dimension"] == 1024)
    check("存在 BM25 Function", len(store_info["functions"]) >= 1)
    if store_info["functions"]:
        fn = store_info["functions"][0]
        check(
            "BM25 输入 content、输出 sparse_vector",
            fn["input_field_names"] == ["content"] and fn["output_field_names"] == ["sparse_vector"],
            str(fn),
        )
    check(
        "dense_vector 使用 HNSW 索引",
        "HNSW" in str(store_info["index_types"].get("dense_vector", "")),
        str(store_info["index_types"]),
    )
    check(
        "sparse_vector 使用倒排索引",
        "SPARSE" in str(store_info["index_types"].get("sparse_vector", "")).upper(),
        str(store_info["index_types"]),
    )
    check(
        "有效向量条数与分块数一致",
        store_info["live_row_count"] == outcome["chunk_count"],
        f"live={store_info['live_row_count']} 期望={outcome['chunk_count']}",
    )

    # ---------------- 7. 可检索 ----------------
    section("步骤 7／12：检索验证（元数据过滤 → 稠密 → BM25 → RRF）")
    semantic_query = "我有一门课要重修，什么时候要提交报名申请？"
    status, body = call(
        "POST",
        "/admin/documents/retrieval-preview",
        {"query": semantic_query, "final_top_k": 5},
        token=token,
    )
    if not check("语义检索请求成功", status == 200, str(body)[:300]):
        return 1
    result = body["data"]
    print(f"   查询：{semantic_query}")
    print(f"   过滤条件：{result['filter_expr']}")
    print(
        f"   稠密 {len(result['dense_hits'])} 条　BM25 {len(result['sparse_hits'])} 条　"
        f"融合 {len(result['fused_hits'])} 条　耗时 {result['elapsed_ms']} ms"
    )
    check("稠密向量检索有命中", len(result["dense_hits"]) > 0)
    check("RRF 融合后有结果", len(result["fused_hits"]) > 0)
    if result["fused_hits"]:
        top = result["fused_hits"][0]
        print(f"   首位命中：{top['title']}　第 {top['page_number']} 页　通道={top['channel']}　得分={top['score']}")
        print(f"      内容：{top['content'][:80].replace(chr(10), ' ')}…")
        check("命中本文档", top["document_id"] == doc_id)
        check("命中带页码", top["page_number"] >= 1)
        check("命中带来源链接", bool(top["source_url"]))
        check("命中带部门", bool(top["department"]))

    keyword_query = "课程重修申请表"
    status, body = call(
        "POST", "/admin/documents/retrieval-preview", {"query": keyword_query, "final_top_k": 5}, token=token
    )
    keyword_result = body["data"]
    print(f"\n   关键词查询：{keyword_query}")
    print(f"   BM25 命中 {len(keyword_result['sparse_hits'])} 条（中文分析器分词生效）")
    check("BM25 全文检索有命中", len(keyword_result["sparse_hits"]) > 0)
    if keyword_result["sparse_hits"]:
        hit = keyword_result["sparse_hits"][0]
        print(f"   BM25 首位：{hit['content'][:70].replace(chr(10), ' ')}…（score={hit['score']:.3f}）")
        check("BM25 命中含关键词的片段", "重修申请表" in hit["content"])

    # ---------------- 8. 索引任务状态 ----------------
    section("步骤 8／12：索引任务状态查询")
    status, body = call("GET", "/admin/documents/tasks/list", token=token, params={"document_id": doc_id})
    tasks = body["data"]["items"]
    check("存在索引任务记录", len(tasks) >= 1, str(tasks)[:200])
    if tasks:
        latest = tasks[0]
        print(f"   任务 {latest['id']}：{latest['task_type']} / {latest['status']} / {latest['progress']}% / {latest['stage']}")
        check("任务状态为成功", latest["status"] == "succeeded")
        check("任务进度为 100%", latest["progress"] == 100)
        check("任务记录分块总数", latest["total_chunks"] == outcome["chunk_count"])

        status, body = call("GET", f"/admin/documents/tasks/{latest['id']}", token=token)
        check("按任务 ID 查询进度成功", status == 200 and body["data"]["status"] == "succeeded")

    # ---------------- 9. 重新索引 ----------------
    section("步骤 9／12：重新索引（覆盖写入，向量不重复）")
    status, body = call("POST", f"/admin/documents/{doc_id}/reindex", None, token=token)
    if check("重新索引成功", status == 200, str(body)[:300]):
        reindex_outcome = body["data"]
        print(
            f"   分块 {reindex_outcome['chunk_count']}　向量 {reindex_outcome['vector_count']}　"
            f"耗时 {reindex_outcome['elapsed_ms']} ms"
        )
        check("重新索引后分块数不变", reindex_outcome["chunk_count"] == outcome["chunk_count"])

        live = count_items()
        check(
            "有效向量数未因重复索引翻倍",
            live == outcome["chunk_count"],
            f"live={live} 期望={outcome['chunk_count']}",
        )

    # ---------------- 10. 停用后不参与检索 ----------------
    section("步骤 10／12：停用文档后不再参与正常检索")
    status, body = call(
        "PATCH",
        f"/admin/documents/{doc_id}/status",
        {"effective_status": "disabled", "reason": "端到端验证：验证停用过滤"},
        token=token,
    )
    check("停用成功", status == 200 and body["data"]["effective_status"] == "disabled", str(body)[:200])

    status, body = call(
        "POST", "/admin/documents/retrieval-preview", {"query": semantic_query, "final_top_k": 5}, token=token
    )
    disabled_hits = [item for item in body["data"]["fused_hits"] if item["document_id"] == doc_id]
    check("停用后默认检索不再命中该文档", len(disabled_hits) == 0, f"仍命中 {len(disabled_hits)} 条")

    status, body = call(
        "POST",
        "/admin/documents/retrieval-preview",
        {"query": semantic_query, "include_inactive": True, "final_top_k": 5},
        token=token,
    )
    included_hits = [item for item in body["data"]["fused_hits"] if item["document_id"] == doc_id]
    check("显式包含停用资料时仍可命中（供管理端排查）", len(included_hits) > 0)

    # 恢复为生效，便于后续步骤
    call(
        "PATCH",
        f"/admin/documents/{doc_id}/status",
        {"effective_status": "effective", "reason": "验证完成，恢复生效"},
        token=token,
    )
    status, body = call(
        "POST", "/admin/documents/retrieval-preview", {"query": semantic_query, "final_top_k": 5}, token=token
    )
    check(
        "恢复生效后重新可检索",
        any(item["document_id"] == doc_id for item in body["data"]["fused_hits"]),
    )

    # ---------------- 11. 删除清理用文档 ----------------
    section("步骤 11／12：删除校验用文档（验证向量同步删除）")
    status, body = call("GET", "/admin/documents", token=token, params={"keyword": "路径穿越校验"})
    cleanup_items = body["data"]["items"]
    if cleanup_items:
        cleanup_id = cleanup_items[0]["id"]
        status, body = call(
            "DELETE", f"/admin/documents/{cleanup_id}", {"confirm": True, "reason": "校验用文档清理"}, token=token
        )
        check("删除文档成功", status == 200, str(body)[:200])
        if status == 200:
            print(
                f"   删除结果：向量 {body['data']['removed_vectors']} 条、"
                f"分块 {body['data']['removed_chunks']} 条、文件已删={body['data']['file_deleted']}"
            )

    # ---------------- 12. 删除主文档并确认向量清空 ----------------
    section("步骤 12／12：删除主文档，确认向量与分块同步清空")
    before_rows = count_items()
    print(f"   删除前有效向量条数：{before_rows}（本任务文档 {outcome['chunk_count']} 条）")

    status, body = call(
        "DELETE", f"/admin/documents/{doc_id}", {"confirm": True, "reason": "端到端验证完成"}, token=token
    )
    if check("删除成功", status == 200, str(body)[:300]):
        deleted = body["data"]
        print(
            f"   删除结果：向量 {deleted['removed_vectors']} 条、分块 {deleted['removed_chunks']} 条、"
            f"物理文件已删={deleted['file_deleted']}"
        )
        check("删除的向量数等于索引时的向量数", deleted["removed_vectors"] == outcome["chunk_count"])
        check("删除的分块数等于索引时的分块数", deleted["removed_chunks"] == outcome["chunk_count"])
        check("物理文件已删除", deleted["file_deleted"] is True)

    after_rows = count_items()
    check("Milvus 中该文档向量已清空", after_rows == before_rows - outcome["chunk_count"], f"{before_rows} → {after_rows}")

    status, body = call("GET", f"/admin/documents/{doc_id}", token=token)
    check("文档记录已删除（返回 404）", status == 404)

    status, body = call("POST", "/admin/documents/retrieval-preview", {"query": semantic_query}, token=token)
    check(
        "删除后检索不到该文档内容",
        not any(item["document_id"] == doc_id for item in body["data"]["fused_hits"]),
    )

    # ---------------- 汇总 ----------------
    print("\n" + "=" * 78)
    print(f"验证结果：通过 {PASSED} 项，失败 {FAILED} 项")
    print("=" * 78)
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
