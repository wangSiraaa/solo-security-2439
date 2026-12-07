"""照明档案正常交班演练：馆内档案方与外勤一起取件。

覆盖：
0. 对照页分层公开：值班人看保养、外勤看参数、诊断留在原馆。
1. 正常交班：真实签收前外勤拿不到内容；签收后生成受委托范围，
   按一次交件核出条款版本与允许字段层。
2. 外勤读取代理在线查看 + 窄摘要；终端只读摘要时降级。
3. 改变签收状态（撤回）或以终端只读，同一角色的可访问结果相应变化。
4. 隔夜离线：旧条款短窗内薄摘要可读；新版诊断此刻完成并交件；
   联络后在线查验拿到新细参；两类终端都看不到内部字段与诊断。
"""

import json
import os
import shutil
import sys
import tempfile
from datetime import datetime, timedelta

from .lighting import (
    DIAGNOSIS,
    MAINTENANCE,
    OFFLINE_PARAMETER_COPY,
    OFFLINE_THIN_SUMMARY,
    PARAMETERS,
    ROLE_ARCHIVE,
    ROLE_DUTY,
    ROLE_FIELD,
    TERMINAL_ONLINE,
    TERMINAL_SUMMARY_ONLY,
    FieldReadProxy,
    LightingArchive,
    compare_offline_strategies,
)
from .storage import Storage

results = []


def check(name: str, ok: bool, detail: str = ""):
    results.append((name, ok))
    print(f"  [{'✔' if ok else '✘'}] {name}" + (f" —— {detail}" if detail else ""))


def _dump(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)


def run_lighting_demo(root: str | None = None):
    """在隔离目录里跑照明演练，绝不写入真实档案库。

    只接受临时目录（``/tmp`` 下）；未指定时自建一个私有临时目录。
    """
    explicit = root is not None
    if root is None:
        root = tempfile.mkdtemp(prefix="lighting-demo-")
    elif not os.path.isabs(root) or not root.startswith("/tmp"):
        # 防止误把 --root 指到 archive_data 等真实档案库。
        raise SystemExit("照明演练只写入 /tmp 临时目录，拒绝写入真实档案库")
    elif os.path.exists(root):
        shutil.rmtree(root)
    storage = Storage(root)
    t = [datetime(2026, 12, 7, 9, 0, 0)]
    archive = LightingArchive(storage, clock=lambda: t[0])
    proxy = FieldReadProxy(archive, clock=lambda: t[0])

    print("=" * 72)
    print("0. 照明条款两版 + 对照页分层公开")
    print("=" * 72)
    archive.publish_clause(
        "LIGHT", 1,
        maintenance="日常保养：每周清洁一次展柜",
        parameters={"max_duration_min": 30, "max_lux": 50},
        diagnosis="藏品对紫外敏感，强光会加速褪色（诊断：留馆）",
        effective_at=t[0], offline_window_seconds=3600,
    )
    archive.publish_clause(
        "LIGHT", 2,
        maintenance="日常保养：每周清洁一次展柜",
        parameters={"max_duration_min": 20, "max_lux": 40},
        diagnosis="湿度波动导致颜料龟裂，需避光静置（诊断：留馆）",
        effective_at=t[0] + timedelta(hours=3), offline_window_seconds=3600,
    )
    field_page = archive.compare_versions("LIGHT", 1, 2, ROLE_FIELD)
    duty_page = archive.compare_versions("LIGHT", 1, 2, ROLE_DUTY)
    check("外勤对照页只有参数层，无诊断", DIAGNOSIS not in field_page["changes"]
          and PARAMETERS in field_page["changes"])
    check("值班人对照页只有保养层，无参数/诊断", duty_page["changes"].keys() == {MAINTENANCE})
    check("馆外载荷不含诊断文本", "紫外" not in _dump(field_page) and "龟裂" not in _dump(field_page))

    archive.register_terminal("T-FIELD-1", role=ROLE_FIELD, holder="外勤甲",
                              mode=TERMINAL_ONLINE, allows_retention=True)
    archive.register_terminal("T-DUTY-1", role=ROLE_DUTY, holder="值班人",
                              mode=TERMINAL_ONLINE, allows_retention=False)
    archive.register_terminal("T-SUM-1", role=ROLE_FIELD, holder="外勤甲",
                              mode=TERMINAL_SUMMARY_ONLY, allows_retention=False)

    print("=" * 72)
    print("1. 正常交班：真实签收后才生成受委托范围")
    print("=" * 72)
    h = archive.start_handover(
        "LIGHT", 1, frm="档案方", to="外勤甲", task="巡检",
        terminal_id="T-FIELD-1", strategy=OFFLINE_THIN_SUMMARY,
    )
    before = proxy.request_handover(
        h["handover_id"], role=ROLE_FIELD, task="巡检", terminal_id="T-FIELD-1",
        declared={"duration_min": 25, "lux": 45},
    )
    check("签收前外勤只拿到拒绝回执", before["status"] == "rejected"
          and before["receipt"]["code"] == "handover_not_signed")
    signed = archive.sign_handover(h["handover_id"], "外勤甲")
    scope_id = signed["scope"]["scope_id"]
    verify = archive.verify_submission(scope_id)
    check("签收后按一次交件核出条款版本与允许字段层",
          verify["clause_version"] == 1 and verify["allowed_layers"] == [PARAMETERS])
    after = proxy.request_handover(
        h["handover_id"], role=ROLE_FIELD, task="巡检", terminal_id="T-FIELD-1",
        declared={"duration_min": 25, "lux": 45},
    )
    check("外勤在线查看参数页 + 窄摘要", after["status"] == "view"
          and after["layers"] == [PARAMETERS] and after["summary"]["can_enable"] is True)

    print("=" * 72)
    print("2. 可访问结果随签收状态/终端模式变化")
    print("=" * 72)
    archive.set_terminal_mode("T-FIELD-1", TERMINAL_SUMMARY_ONLY)
    degraded = proxy.request_handover(
        h["handover_id"], role=ROLE_FIELD, task="巡检", terminal_id="T-FIELD-1",
        declared={"duration_min": 25, "lux": 45},
    )
    check("保留签收但终端调成只读摘要 -> 外勤只拿摘要", degraded["status"] == "summary"
          and degraded["layers"] == [])
    check("此时签收状态仍为 completed", archive.handover(h["handover_id"])["state"] == "completed")
    archive.set_terminal_mode("T-FIELD-1", TERMINAL_ONLINE)
    archive.revoke_handover(h["handover_id"], by_role=ROLE_ARCHIVE)
    revoked = proxy.request_handover(
        h["handover_id"], role=ROLE_FIELD, task="巡检", terminal_id="T-FIELD-1",
        declared={"duration_min": 25, "lux": 45},
    )
    check("改变真实签收状态（撤回）而角色不变 -> 结果随之变为拒绝", revoked["status"] == "rejected"
          and revoked["receipt"]["code"] == "scope_revoked")

    print("=" * 72)
    print("3. 隔夜只剩一次有效联络")
    print("=" * 72)
    # 重新签收一份旧条款 v1，短时离线窗口 1 小时（模拟夜间仍可读获准摘要）。
    h2 = archive.start_handover(
        "LIGHT", 1, frm="档案方", to="外勤甲", task="巡检",
        terminal_id="T-FIELD-1", strategy=OFFLINE_THIN_SUMMARY,
        offline_window_seconds=3600,
    )
    archive.sign_handover(h2["handover_id"], "外勤甲")
    t[0] = datetime(2026, 12, 7, 9, 30, 0)   # 仍在旧条款短时段内
    offline = proxy.request_handover(
        h2["handover_id"], role=ROLE_FIELD, task="巡检", terminal_id="T-FIELD-1",
        declared={"duration_min": 25, "lux": 45}, online=False,
    )
    check("离线的外勤在旧条款短时段内仍能读获准薄摘要", offline["status"] == "summary"
          and offline["reason"] == "offline_thin_summary")
    # 新版 v2 的内部诊断此刻完成并交件（v2 已到生效时点）。
    t[0] = datetime(2026, 12, 7, 12, 30, 0)
    archive.update_diagnosis("LIGHT", 2, "复核：裂纹与夜间除湿不足相关（诊断：留馆）",
                             by_role=ROLE_ARCHIVE)
    h3 = archive.start_handover(
        "LIGHT", 2, frm="档案方", to="外勤甲", task="巡检",
        terminal_id="T-FIELD-1", strategy=OFFLINE_THIN_SUMMARY,
        offline_window_seconds=3600,
    )
    archive.sign_handover(h3["handover_id"], "外勤甲")
    contact = proxy.request_handover(
        h3["handover_id"], role=ROLE_FIELD, task="巡检", terminal_id="T-FIELD-1",
        declared={"duration_min": 25, "lux": 45}, online=True,
    )
    check("恢复联络后按真实交接与现有角色即时查验，拿到新版细参",
          contact["status"] == "view"
          and contact["payload"][PARAMETERS]["max_duration_min"] == 20)
    # 旧条款短时段已过：离线只能拒绝 -> 必须等联络。
    t[0] = datetime(2026, 12, 7, 10, 35, 0)  # 早于新版签署时刻，用 h2 检查窗口
    expired = proxy.request_handover(
        h2["handover_id"], role=ROLE_FIELD, task="巡检", terminal_id="T-FIELD-1",
        declared={"duration_min": 25, "lux": 45}, online=False,
    )
    check("超旧条款短时窗口后离线只能拿拒绝回执，细参留待联络", expired["status"] == "rejected"
          and expired["receipt"]["code"] == "offline_window_expired")

    print("=" * 72)
    print("4. 两类终端始终看不到未获公开的内部字段")
    print("=" * 72)
    t[0] = datetime(2026, 12, 7, 12, 35, 0)
    seen = [
        proxy.request_handover(h3["handover_id"], role=ROLE_FIELD, task="巡检",
                               terminal_id="T-FIELD-1", declared={"duration_min": 25, "lux": 45}),
        proxy.request_handover(h3["handover_id"], role=ROLE_FIELD, task="巡检",
                               terminal_id="T-SUM-1", declared={"duration_min": 25, "lux": 45}),
    ]
    leaked = []
    for item in seen:
        text = _dump(item)
        if any(frag in text for frag in (DIAGNOSIS, "紫外", "龟裂", "裂纹", "诊断")):
            leaked.append(text)
    check("外勤终端与只读摘要终端均看不到诊断", not leaked)
    # 内部编号也不得出现在对外载荷。
    forbidden = [scope_id, h3["handover_id"], h2["handover_id"]] + [
        s for s in (scope_id, h3["handover_id"]) if s
    ]
    leaked_ids = [t_ for t_ in forbidden if t_ and t_ in _dump(seen)]
    check("对外载荷不含内部 scope/handover 编号", not leaked_ids)

    print("=" * 72)
    print("5. 选定的离线路线代价对比")
    print("=" * 72)
    table = compare_offline_strategies()
    for name, row in table.items():
        print(f"  {name}: 离线范围={row['offline_scope']}；"
              f"参数页离线={row['parameter_offline']}；"
              f"终端副本={row['copies_on_terminal']}")
    check("默认薄摘要路线只留 1 份、参数页不离线；参数页路线多存 1 份",
          table[OFFLINE_THIN_SUMMARY]["copies_on_terminal"] == 1
          and table[OFFLINE_THIN_SUMMARY]["parameter_offline"] is False
          and table[OFFLINE_PARAMETER_COPY]["copies_on_terminal"] == 2
          and table[OFFLINE_PARAMETER_COPY]["parameter_offline"] is True)

    print("\n" + "=" * 72)
    failed = [r for r in results if not r[1]]
    for name, ok in results:
        print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    print(f"\n共 {len(results)} 项，通过 {len(results) - len(failed)} 项，失败 {len(failed)} 项。")
    if failed:
        sys.exit(1)
