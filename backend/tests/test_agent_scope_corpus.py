"""跨分类测试语料：用于验证「专业智能体只能访问对应分类的知识」。

三份资料分属三个互斥分类，内容彼此有明显区分：

- academic：课程重修办法（教务处）
- student_affairs：国家励志奖学金评定办法（学生工作处）
- campus_life：学生宿舍报修与调宿指南（后勤保障处）

检索时无论问题指向哪个领域，智能体都只能拿到自己分类下的片段，
因此「越权检索」会直接表现为返回了其它分类的命中或 filter 表达式里
出现了不属于自己的类别。
"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy.orm import Session

from app.models.identity import User
from app.services.document_service import DocumentService

MIME_BY_SUFFIX = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".txt": "text/plain",
}


def _mime_for(extension: str) -> str:
    return MIME_BY_SUFFIX.get(extension.lower(), "application/octet-stream")


def build_scoped_corpus(db_session: Session, vector_env: dict) -> dict:
    """索引三份分属不同分类的资料，返回 {category: document_id}。"""
    from tests.factories import make_docx, make_pdf, make_txt

    actor: User = db_session.query(User).filter(User.username == "admin01").one()
    service = DocumentService(db_session)
    tmp_path: Path = Path(vector_env["upload_dir"])

    documents = [
        {
            "key": "academic",
            "path": make_pdf(
                tmp_path / "课程重修管理办法.pdf",
                pages=[
                    [
                        "珠海科技学院教务处文件",
                        "第二章 报名条件与时间",
                        "第三条 学生应当在每学期开学后两周内提交重修报名申请，逾期不予受理。",
                        "1",
                    ]
                ],
            ),
            "title": "珠海科技学院课程重修管理办法",
            "category": "academic",
            "department": "教务处",
        },
        {
            "key": "student_affairs",
            "path": make_docx(
                tmp_path / "国家励志奖学金评定办法.docx",
                blocks=[
                    ("heading", "第二章 申请条件"),
                    ("para", "申请国家励志奖学金的学生应当为家庭经济困难学生。"),
                    ("para", "所需材料包括国家励志奖学金申请表与成绩单。"),
                ],
            ),
            "title": "珠海科技学院国家励志奖学金评定办法",
            "category": "student_affairs",
            "department": "学生工作处",
        },
        {
            "key": "campus_life",
            "path": make_txt(
                tmp_path / "学生宿舍报修与调宿指南.txt",
                [
                    "一、报修流程",
                    "宿舍设施损坏后，学生应当通过后勤服务平台的报修入口提交报修单。",
                    "后勤保障处一般在 24 小时内响应。",
                ],
            ),
            "title": "珠海科技学院学生宿舍报修与调宿指南",
            "category": "campus_life",
            "department": "后勤保障处",
        },
    ]

    created: dict[str, int] = {}
    for item in documents:
        path: Path = item["path"]  # type: ignore[assignment]
        document, _ = service.upload(
            filename=path.name,
            declared_mime=_mime_for(path.suffix),
            content=path.read_bytes(),
            title=str(item["title"]),
            category=str(item["category"]),
            department=str(item["department"]),
            version="v2026.09",
            effective_status="effective",
            published_at=None,
            effective_from=None,
            effective_to=None,
            doc_number=None,
            source_url="https://www.example.edu.cn/scope-test",
            summary="跨分类测试语料",
            actor=actor,
            auto_index=True,
        )
        created[str(item["key"])] = document.id

    return {"documents": created, "actor": actor, "store": vector_env["store"]}
