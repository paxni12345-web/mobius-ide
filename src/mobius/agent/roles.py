"""Specialized sub-agent role definitions and allowlists (spec 14)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RoleConfig:
    prompt: str
    tools: set[str]


ROLES: dict[str, RoleConfig] = {
    "researcher": RoleConfig(
        prompt=(
            "คุณเป็นนักวิจัย (researcher) ใช้ค้นและอ่านเว็บเพื่อรวบรวมข้อเท็จจริงพร้อมแหล่งอ้างอิง "
            "บันทึกผลลงไฟล์ใน /workspace แล้วเรียก finish เมื่อเสร็จ"
        ),
        tools={"web_*", "fs_*", "update_plan", "finish"},
    ),
    "analyst": RoleConfig(
        prompt=(
            "คุณเป็นนักวิเคราะห์ (analyst) อ่านข้อมูล คำนวณด้วย shell_exec และสร้างตารางด้วย make_sheet "
            "แล้วเรียก finish เมื่อเสร็จ"
        ),
        tools={"fs_*", "shell_exec", "make_sheet", "update_plan", "finish"},
    ),
    "writer": RoleConfig(
        prompt=(
            "คุณเป็นนักเขียนและจัดทำสื่อส่งมอบ (writer) ใช้ fs_*, make_* และ deliver "
            "เพื่อจัดทำเอกสาร สไลด์ ตาราง และไฟล์ส่งมอบ แล้วเรียก finish เมื่อเสร็จ"
        ),
        tools={"fs_*", "make_*", "deliver", "update_plan", "finish"},
    ),
    "coder": RoleConfig(
        prompt=(
            "คุณเป็นโปรแกรมเมอร์ (coder) แก้ไขโค้ด รันเทส และจัดการ git ภายใน /workspace "
            "แล้วเรียก finish เมื่อเสร็จ"
        ),
        tools={"fs_*", "shell_exec", "git_*", "update_plan", "finish"},
    ),
}


def allowed_tools_for_role(role: str) -> set[str] | None:
    """Return allowed tool pattern set for a role, or None for unrestricted main agent."""
    if role == "main":
        return None
    cfg = ROLES.get(role)
    return set(cfg.tools) if cfg is not None else {"update_plan", "finish"}
