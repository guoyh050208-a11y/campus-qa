"""权限点与内置角色定义。

权限点由系统预置，管理端不提供自由新增，避免权限体系失控。
前端只根据返回的权限点决定「是否展示入口」，真正的校验一律在后端完成。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PermissionDef:
    code: str
    name: str
    module: str
    description: str = ""


@dataclass(frozen=True)
class RoleDef:
    code: str
    name: str
    description: str
    permissions: tuple[str, ...]


# ------------------------------ 权限点 ------------------------------

PERMISSIONS: tuple[PermissionDef, ...] = (
    # 学生端
    PermissionDef("qa:ask", "发起事务问答", "qa", "向系统提出校园事务问题"),
    PermissionDef("qa:history", "查看本人问答记录", "qa", "查看自己的历史会话与问答"),
    PermissionDef("qa:feedback", "提交回答反馈", "qa", "对回答点赞、点踩与反馈"),
    PermissionDef("document:read", "查看公开资料", "document", "查看知识库中已生效的公开资料"),
    # 个人信息
    PermissionDef("profile:read", "查看个人资料", "profile", "查看自己的账号信息"),
    PermissionDef("profile:update", "修改个人资料", "profile", "修改姓名、学院、专业等非关键信息"),
    PermissionDef("profile:password", "修改密码", "profile", "修改自己的登录密码"),
    # 管理端
    PermissionDef("user:read", "查看用户列表", "user", "查看用户列表与详情"),
    PermissionDef("user:manage", "管理用户", "user", "启用、禁用、锁定用户账号"),
    PermissionDef("role:read", "查看角色权限", "role", "查看角色与权限点清单"),
    PermissionDef("role:manage", "管理角色授权", "role", "调整用户角色（不能授予超级管理员）"),
    PermissionDef("document:upload", "上传知识文档", "document", "上传校园规章、办事指南与通知"),
    PermissionDef(
        "document:manage", "管理知识文档", "document", "修改分类、部门、版本与生效状态，重新索引或删除文档"
    ),
    PermissionDef("qa:read_all", "查看全部问答记录", "qa", "查看所有用户的问答与检索记录"),
    PermissionDef("feedback:read", "查看用户反馈", "feedback", "查看并处理用户反馈"),
    PermissionDef("stats:read", "查看系统统计", "stats", "查看问答量、检索量与反馈统计"),
    PermissionDef("config:read", "查看系统配置", "config", "查看模型、检索参数与提示词配置"),
    PermissionDef("config:manage", "修改系统配置", "config", "修改模型、检索参数与系统提示词"),
    PermissionDef("audit:read", "查看审计日志", "audit", "查看关键操作留痕"),
)

ALL_PERMISSION_CODES: tuple[str, ...] = tuple(item.code for item in PERMISSIONS)


# ------------------------------ 内置角色 ------------------------------

STUDENT_PERMISSIONS: tuple[str, ...] = (
    "qa:ask",
    "qa:history",
    "qa:feedback",
    "document:read",
    "profile:read",
    "profile:update",
    "profile:password",
)

# 助管角色：可维护知识库与处理反馈，但不能管理用户与系统配置
ASSISTANT_PERMISSIONS: tuple[str, ...] = (
    *STUDENT_PERMISSIONS,
    "role:read",  # 需要知道有哪些角色才能协助分配文档维护人
    "document:upload",
    "document:manage",
    "qa:read_all",
    "feedback:read",
    "stats:read",
    "audit:read",
)

ADMIN_PERMISSIONS: tuple[str, ...] = ALL_PERMISSION_CODES

ROLES: tuple[RoleDef, ...] = (
    RoleDef("student", "学生用户", "校园事务问答的普通使用者", STUDENT_PERMISSIONS),
    RoleDef("assistant", "知识库助管", "协助维护知识文档与处理反馈", ASSISTANT_PERMISSIONS),
    RoleDef("admin", "系统管理员", "拥有全部管理权限", ADMIN_PERMISSIONS),
)

# 学生自主注册时固定授予的角色
DEFAULT_REGISTER_ROLE = "student"
# 管理相关角色，用于判断是否为管理端用户
ADMIN_ROLE_CODES = ("admin", "assistant")
