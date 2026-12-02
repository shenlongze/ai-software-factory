"""验收 域命令注册（apps/cli/domains/validation）。

本域命令（依据 `apps/cli/registry.py`）:
    verification  Verification SSOT (P0-F3): list/get — ver-* 事实查询
    evd / evidence / eval   待搬（本刀只做 verification）

搬迁来源: 老 CLI `_pending_migration/factory_console/cli_factory.py`
          · 参数注册 p_ver（L9593）· 处理 verification_cmd（L8151）
底层能力: **已在新地基** `services/validation/verification_store.py`
          （该模块 2026-09-15 从老区迁入, 所以本刀不涉及任何老区依赖）
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any


def register(sub: Any, json_opt: Callable[[Any], None]) -> None:
    """注册 validation 域的命令。sub = 主 subparsers 容器; json_opt = 共享的 --json 选项。"""
    # factory verification [list|get|create] [id] [--task-run X] [--exs X]
    p_ver = sub.add_parser(
        "verification",
        help="Verification SSOT (P0-F3): list/get/create — ver-* 事实查询与正式写入",
    )
    json_opt(p_ver)
    p_ver.add_argument("action", nargs="?", default="list",
                       choices=["list", "get", "create", "trace", "plan"],
                       help="动作: list 全部(可过滤) / get 单条 / create 跑真实检查并落盘 "
                            "/ trace 看某叶的执行与验证追溯（completed≠verified）"
                            "/ plan 执行前查看自动选出的检查集（只读）")
    p_ver.add_argument("verification_id", nargs="?", help="ver-* id (get 用)")
    p_ver.add_argument("--task-run", default="", help="按 task_run_id (run-*) 过滤")
    p_ver.add_argument("--exs", default="", help="按 exs_id (EXS-*) 过滤")
    # ---- create 专用（★ 只有这里能产生新的 ver-*；状态由实际结果算出, 不提供 --status）
    p_ver.add_argument("--plan", default="", help="任务树 id（create 必填）")
    p_ver.add_argument("--task", default="", help="任务节点 id（create 必填, 须属该树）")
    p_ver.add_argument("--execution", default="", help="真实执行 id EXR-*（create 必填）")
    p_ver.add_argument("--artifact", action="append", default=None,
                       help="产物 art-*/执行产物 id（可重复; 须属该执行）")
    p_ver.add_argument("--checks-json", default="",
                       help='检查定义 JSON 数组 或 "-" 读 stdin。'
                            '例: [{"kind":"build","command":["npm","run","build"]},'
                            '{"kind":"file_exists","paths":["dist/server.js"]}]')
    p_ver.add_argument("--workdir", default="", help="检查工作目录（缺省取执行的项目目录）")
    p_ver.add_argument("--type", dest="verification_type", default="artifact_acceptance",
                       help="verification_type（缺省 artifact_acceptance）")
    p_ver.add_argument("--method", default="", help="方法说明（缺省按实际检查自动生成）")
    p_ver.add_argument("--actor", default="verification", help="执行者标识")
    p_ver.add_argument("--note", default="", help="备注")
    p_ver.add_argument("--attempt", type=int, default=None,
                       help="尝试序号（给了才按它做幂等收敛）")
    p_ver.add_argument("--dry-run", action="store_true", help="只跑检查不落盘")
    p_ver.add_argument("--auto", action="store_true",
                       help="★ 按任务类型确定性选检查集（check_policy）；显式给了 --checks-json 则以它为准")
    p_ver.add_argument("--http-url", default="",
                       help="自动选检查时的探活地址（给了才会加 http 检查）")
    p_ver.add_argument("--kind", default="",
                       help="强制任务类型 backend/frontend/documentation/unknown（缺省自动判）")

    # factory evd [list|get] [id] [--verification X] —— Evidence SSOT (P0-F4)
    # 搬迁来源: 老 CLI p_evd（cli_factory L9607）· handler evd_cmd（L8217）
    # 底层: 已在新地基 `services/validation/evidence_store.py`（今天从老区迁入）⇒ 零老区依赖 ✓
    p_evd = sub.add_parser("evd", help="Evidence (P0-F4): list/get — canonical EVD-*")
    json_opt(p_evd)
    p_evd.add_argument("action", nargs="?", default="list", choices=["list", "get"],
                       help="动作: list 全部 / get 单条")
    p_evd.add_argument("evidence_id", nargs="?", help="EVD-* id (get 用)")
    p_evd.add_argument("--verification", default="", help="按 verification_id (ver-*) 过滤")
