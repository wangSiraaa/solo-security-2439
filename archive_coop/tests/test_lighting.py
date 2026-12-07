"""照明档案分层公开 / 受委托范围 / 外勤读取代理 / 离线策略的验收测试。

覆盖任务约束：
- 对照页分层公开；诊断不对外。
- 真实签收才生成范围；改变签收状态结果随之变化。
- 读取代理独立复核任务/角色/终端留存/到期。
- 终端只读摘要的降级。
- 摘要与诊断解耦（单改诊断，摘要/回执一致）。
- 两类终端始终看不到内部字段。
- 隔夜离线：旧条款短窗仍可读获准摘要；新版内部诊断此刻完成并交件。
"""

import json
import tempfile
import unittest
from datetime import datetime, timedelta

from ..lighting import (
    DIAGNOSIS,
    MAINTENANCE,
    OFFLINE_PARAMETER_COPY,
    OFFLINE_THIN_SUMMARY,
    PARAMETERS,
    REJECTION_CODES,
    ROLE_ARCHIVE,
    ROLE_DUTY,
    ROLE_FIELD,
    TERMINAL_ONLINE,
    TERMINAL_SUMMARY_ONLY,
    AccessDenied,
    FieldReadProxy,
    LightingArchive,
    compare_offline_strategies,
)
from ..storage import Storage


def _dump(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)


def _all_strings(obj) -> list[str]:
    """递归取出载荷里所有字符串与键，供检查是否泄漏内部编号/诊断文本。"""
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.append(str(k))
            out.extend(_all_strings(v))
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            out.extend(_all_strings(v))
    elif isinstance(obj, str):
        out.append(obj)
    return out


class LightingBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="lighting-")
        self.root = self._tmp.name
        self.storage = Storage(self.root)
        self.t = [datetime(2026, 12, 7, 9, 0, 0)]
        self.archive = LightingArchive(self.storage, clock=lambda: self.t[0])
        self.proxy = FieldReadProxy(self.archive, clock=lambda: self.t[0])

        self.archive.publish_clause(
            "LIGHT",
            1,
            maintenance="日常保养：每周清洁一次",
            parameters={"max_duration_min": 30, "max_lux": 50},
            diagnosis="藏品对紫外敏感，强光会加速褪色",
            effective_at=self.t[0],
            offline_window_seconds=3600,
        )
        self.archive.publish_clause(
            "LIGHT",
            2,
            maintenance="日常保养：每周清洁一次",
            parameters={"max_duration_min": 20, "max_lux": 40},
            diagnosis="湿度波动导致颜料龟裂，需避光静置",
            effective_at=self.t[0] + timedelta(hours=3),
            offline_window_seconds=3600,
        )
        # 具名外勤终端（允许离线留存）与只读摘要终端。
        self.archive.register_terminal(
            "T-FIELD-1", role=ROLE_FIELD, holder="外勤甲",
            mode=TERMINAL_ONLINE, allows_retention=True,
        )
        self.archive.register_terminal(
            "T-DUTY-1", role=ROLE_DUTY, holder="值班人",
            mode=TERMINAL_ONLINE, allows_retention=False,
        )
        self.archive.register_terminal(
            "T-SUMMARY-1", role=ROLE_FIELD, holder="外勤甲",
            mode=TERMINAL_SUMMARY_ONLY, allows_retention=False,
        )

    def tearDown(self):
        self._tmp.cleanup()

    def signed_handover(self, *, version=1, task="巡检", terminal="T-FIELD-1",
                        strategy=OFFLINE_THIN_SUMMARY, expires_at=None,
                        offline_window_seconds=None, to="外勤甲"):
        h = self.archive.start_handover(
            "LIGHT", version, frm="档案方", to=to, task=task,
            terminal_id=terminal, expires_at=expires_at,
            offline_window_seconds=offline_window_seconds, strategy=strategy,
        )
        result = self.archive.sign_handover(h["handover_id"], to)
        return h["handover_id"], result["scope"]


class TestLayeredDisclosure(LightingBase):
    def test_field_comparison_page_only_parameters(self):
        page = self.archive.compare_versions("LIGHT", 1, 2, ROLE_FIELD)
        self.assertNotIn(DIAGNOSIS, page["layers"])
        self.assertNotIn(DIAGNOSIS, page["changes"])
        self.assertIn(PARAMETERS, page["changes"])
        self.assertNotIn("藏品对紫外敏感", _dump(page))

    def test_duty_comparison_page_only_maintenance(self):
        page = self.archive.compare_versions("LIGHT", 1, 2, ROLE_DUTY)
        self.assertEqual(page["layers"], [MAINTENANCE])
        self.assertIn(MAINTENANCE, page["changes"])
        self.assertNotIn(PARAMETERS, page["changes"])
        self.assertNotIn(DIAGNOSIS, page["changes"])

    def test_archive_can_read_diagnosis_but_field_cannot(self):
        self.assertIn("紫外", _dump(self.archive.read_diagnosis("LIGHT", 1, ROLE_ARCHIVE)))
        with self.assertRaises(AccessDenied):
            self.archive.read_diagnosis("LIGHT", 1, ROLE_FIELD)
        with self.assertRaises(AccessDenied):
            self.archive.read_diagnosis("LIGHT", 1, ROLE_DUTY)


class TestScopeOnlyAfterRealReceipt(LightingBase):
    def test_rejection_before_receipt_and_view_after(self):
        hid = self.archive.start_handover(
            "LIGHT", 1, frm="档案方", to="外勤甲", task="巡检",
            terminal_id="T-FIELD-1",
        )["handover_id"]
        before = self.proxy.request_handover(
            hid, role=ROLE_FIELD, task="巡检", terminal_id="T-FIELD-1",
            declared={"duration_min": 25, "lux": 45},
        )
        self.assertEqual(before["status"], "rejected")
        self.assertEqual(before["receipt"]["code"], "handover_not_signed")

        self.archive.sign_handover(hid, "外勤甲")
        after = self.proxy.request_handover(
            hid, role=ROLE_FIELD, task="巡检", terminal_id="T-FIELD-1",
            declared={"duration_min": 25, "lux": 45},
        )
        self.assertEqual(after["status"], "view")
        self.assertIn(PARAMETERS, after["layers"])

    def test_revoke_changes_result_without_role_change(self):
        hid, _ = self.signed_handover()
        params = dict(role=ROLE_FIELD, task="巡检", terminal_id="T-FIELD-1",
                      declared={"duration_min": 25, "lux": 45})
        ok = self.proxy.request_handover(hid, **params)
        self.assertEqual(ok["status"], "view")
        self.archive.revoke_handover(hid, by_role=ROLE_ARCHIVE)
        gone = self.proxy.request_handover(hid, **params)
        self.assertEqual(gone["status"], "rejected")
        self.assertEqual(gone["receipt"]["code"], "scope_revoked")

    def test_terminal_to_summary_only_keeps_receipt_but_degrades(self):
        # 保留签收不变，仅把该角色终端调成只读摘要。
        hid, _ = self.signed_handover()
        params = dict(role=ROLE_FIELD, task="巡检", terminal_id="T-FIELD-1",
                      declared={"duration_min": 25, "lux": 45})
        full = self.proxy.request_handover(hid, **params)
        self.assertEqual(full["status"], "view")
        self.assertEqual(self.archive.handover(hid)["state"], "completed")
        self.archive.set_terminal_mode("T-FIELD-1", TERMINAL_SUMMARY_ONLY)
        degraded = self.proxy.request_handover(hid, **params)
        self.assertEqual(degraded["status"], "summary")
        self.assertNotIn(PARAMETERS, degraded["layers"])
        self.assertEqual(self.archive.handover(hid)["state"], "completed")


class TestProxyIndependentChecks(LightingBase):
    def test_task_and_role_and_terminal_mismatch(self):
        hid, _ = self.signed_handover()
        base = dict(declared={"duration_min": 25, "lux": 45}, task="巡检",
                    role=ROLE_FIELD, terminal_id="T-FIELD-1")
        self.assertEqual(
            self.proxy.request_handover(hid, **{**base, "task": "别的事"})["receipt"]["code"],
            "task_mismatch",
        )
        self.assertEqual(
            self.proxy.request_handover(hid, **{**base, "role": ROLE_DUTY})["receipt"]["code"],
            "role_mismatch",
        )
        self.assertEqual(
            self.proxy.request_handover(hid, **{**base, "terminal_id": "T-DUTY-1"})["receipt"]["code"],
            "terminal_role_mismatch",
        )
        self.assertEqual(
            self.proxy.request_handover(hid, **{**base, "terminal_id": "T-SUMMARY-1"})["receipt"]["code"],
            "terminal_mismatch",
        )

    def test_expiry_checked_independently(self):
        expiry = self.t[0] + timedelta(minutes=30)
        hid, _ = self.signed_handover(expires_at=expiry)
        self.assertEqual(self.proxy.request_handover(
            hid, role=ROLE_FIELD, task="巡检", terminal_id="T-FIELD-1",
            declared={"duration_min": 25, "lux": 45})["status"], "view")
        self.t[0] = expiry + timedelta(minutes=1)
        out = self.proxy.request_handover(
            hid, role=ROLE_FIELD, task="巡检", terminal_id="T-FIELD-1",
            declared={"duration_min": 25, "lux": 45})
        self.assertEqual(out["status"], "rejected")
        self.assertEqual(out["receipt"]["code"], "scope_expired")

    def test_new_version_not_yet_effective_is_not_disclosed(self):
        # v2 生效时点在未来：即使签收也看不到 v2 参数。
        hid, _ = self.signed_handover(version=2)
        out = self.proxy.request_handover(
            hid, role=ROLE_FIELD, task="巡检", terminal_id="T-FIELD-1",
            declared={"duration_min": 25, "lux": 45})
        self.assertEqual(out["status"], "rejected")
        self.assertEqual(out["receipt"]["code"], "not_effective")

    def test_diagnosis_never_requestable_as_layer(self):
        hid, _ = self.signed_handover()
        for layers in ([DIAGNOSIS], [PARAMETERS, DIAGNOSIS], [MAINTENANCE]):
            out = self.proxy.request_handover(
                hid, role=ROLE_FIELD, task="巡检", terminal_id="T-FIELD-1",
                declared={"duration_min": 25, "lux": 45}, requested_layers=layers)
            self.assertEqual(out["status"], "rejected")
            self.assertEqual(out["receipt"]["code"], "layer_not_disclosed")

    def test_duty_terminal_does_not_get_parameters(self):
        # 值班人只有保养层；其终端登记的也是 duty，申请参数层应被拒。
        self.archive.register_terminal(
            "T-DUTY-2", role=ROLE_DUTY, holder="值班人", mode=TERMINAL_ONLINE)
        h = self.archive.start_handover(
            "LIGHT", 1, frm="档案方", to="值班人", task="值班",
            terminal_id="T-DUTY-2", recipient_role=ROLE_DUTY,
        )
        self.archive.sign_handover(h["handover_id"], "值班人")
        out = self.proxy.request_handover(
            h["handover_id"], role=ROLE_DUTY, task="值班", terminal_id="T-DUTY-2",
            declared={}, requested_layers=[PARAMETERS])
        self.assertEqual(out["receipt"]["code"], "layer_not_disclosed")
        ok = self.proxy.request_handover(
            h["handover_id"], role=ROLE_DUTY, task="值班", terminal_id="T-DUTY-2",
            declared={})
        self.assertEqual(ok["status"], "view")
        self.assertEqual(ok["layers"], [MAINTENANCE])


class TestSummaryDiagnosisDecoupling(LightingBase):
    def test_same_application_same_summary_after_diagnosis_change(self):
        hid, _ = self.signed_handover()
        declared = {"duration_min": 25, "lux": 45}
        before = self.proxy.request_handover(
            hid, role=ROLE_FIELD, task="巡检", terminal_id="T-FIELD-1",
            declared=declared)
        self.archive.update_diagnosis(
            "LIGHT", 1, "藏品出现细微裂纹，疑似温湿度与光照共同作用", by_role=ROLE_ARCHIVE)
        after = self.proxy.request_handover(
            hid, role=ROLE_FIELD, task="巡检", terminal_id="T-FIELD-1",
            declared=declared)
        self.assertEqual(_dump(before["summary"]), _dump(after["summary"]))
        self.assertEqual(before["status"], after["status"])
        # 拒绝回执也不因诊断改变。
        rej_before = self.proxy.request_handover(
            hid, role=ROLE_FIELD, task="巡检", terminal_id="T-FIELD-1",
            declared={"duration_min": 25, "lux": 45}, requested_layers=[DIAGNOSIS])
        self.archive.update_diagnosis(
            "LIGHT", 1, "又一次不同的诊断", by_role=ROLE_ARCHIVE)
        rej_after = self.proxy.request_handover(
            hid, role=ROLE_FIELD, task="巡检", terminal_id="T-FIELD-1",
            declared={"duration_min": 25, "lux": 45}, requested_layers=[DIAGNOSIS])
        self.assertEqual(_dump(rej_before), _dump(rej_after))

    def test_summary_only_says_whether_conditions_can_be_met(self):
        hid, _ = self.signed_handover()
        ok = self.proxy.request_handover(
            hid, role=ROLE_FIELD, task="巡检", terminal_id="T-FIELD-1",
            declared={"duration_min": 25, "lux": 45})
        self.assertTrue(ok["summary"]["can_enable"])
        bad = self.proxy.request_handover(
            hid, role=ROLE_FIELD, task="巡检", terminal_id="T-FIELD-1",
            declared={"duration_min": 45, "lux": 45})
        self.assertFalse(bad["summary"]["can_enable"])
        self.assertNotIn("紫外", _dump(bad["summary"]))


class TestNoInternalLeak(LightingBase):
    def test_no_internal_ids_or_diagnosis_in_any_public_payload(self):
        hid, scope = self.signed_handover()
        declared = {"duration_min": 25, "lux": 45}
        payloads = []
        for online in (True, False):
            payloads.append(self.proxy.request_handover(
                hid, role=ROLE_FIELD, task="巡检", terminal_id="T-FIELD-1",
                declared=declared, online=online))
        payloads.append(self.proxy.request(
            scope["scope_id"], role=ROLE_FIELD, task="巡检",
            terminal_id="T-FIELD-1", declared=declared))
        payloads.append(self.proxy.request_handover(
            hid, role=ROLE_FIELD, task="wrong", terminal_id="T-FIELD-1",
            declared=declared))  # 拒绝回执
        payloads.append(self.archive.compare_versions("LIGHT", 1, 2, ROLE_FIELD))
        payloads.append(self.archive.compare_versions("LIGHT", 1, 2, ROLE_DUTY))

        forbidden = [hid, scope["scope_id"], "LSC_", "LHT_"]
        diag_fragments = ["紫外", "龟裂", "裂纹", DIAGNOSIS]
        for p in payloads:
            text = _dump(p)
            for token in forbidden:
                self.assertNotIn(token, text, f"泄露内部编号 {token!r} in {text}")
            for token in diag_fragments:
                self.assertNotIn(token, text, f"泄露诊断 {token!r} in {text}")

    def test_rejection_codes_are_access_only_and_diagnosis_independent(self):
        hid, _ = self.signed_handover()
        declared = {"duration_min": 25, "lux": 45}
        # 任何拒绝码的说明都不含诊断词。
        for code, text in REJECTION_CODES.items():
            for frag in ("紫外", "龟裂", "诊断"):
                self.assertNotIn(frag, text, f"拒绝码 {code} 措辞含诊断线索")
        # 同一角色下，单改诊断不会改变拒绝回执。
        first = self.proxy.request_handover(
            hid, role=ROLE_FIELD, task="wrong", terminal_id="T-FIELD-1", declared=declared)
        self.archive.update_diagnosis("LIGHT", 1, "完全不同的诊断", by_role=ROLE_ARCHIVE)
        second = self.proxy.request_handover(
            hid, role=ROLE_FIELD, task="wrong", terminal_id="T-FIELD-1", declared=declared)
        self.assertEqual(_dump(first), _dump(second))


class TestOvernightOffline(LightingBase):
    """隔夜只剩一次有效联络；离线旧条款短窗内仍可读获准摘要；新版诊断此刻完成交件。"""

    def _overnight_setup(self, strategy):
        # 09:00 签收旧条款 v1，离线窗口 1 小时。
        hid, scope = self.signed_handover(strategy=strategy, offline_window_seconds=3600)
        # 20:00 夜间，旧条款短时窗口尚未过期（这里把窗口放大到覆盖隔夜，模拟“短时段”）。
        return hid, scope

    def test_thin_summary_offline_only_summary(self):
        hid, scope = self._overnight_setup(OFFLINE_THIN_SUMMARY)
        # 仍在旧条款允许的短时段内（把时钟设到窗口内）。
        self.t[0] = datetime(2026, 12, 7, 9, 30, 0)
        out = self.proxy.request_handover(
            hid, role=ROLE_FIELD, task="巡检", terminal_id="T-FIELD-1",
            declared={"duration_min": 25, "lux": 45}, online=False)
        self.assertEqual(out["status"], "summary")
        self.assertEqual(out["layers"], [])
        self.assertTrue(out["summary"]["can_enable"])

    def test_thin_summary_detail_needs_contact_after_window(self):
        hid, scope = self._overnight_setup(OFFLINE_THIN_SUMMARY)
        # 超出离线窗口：即使终端允许留存，离线细参也取不到 -> 必须恢复联络。
        self.t[0] = datetime(2026, 12, 7, 10, 5, 0)
        out = self.proxy.request_handover(
            hid, role=ROLE_FIELD, task="巡检", terminal_id="T-FIELD-1",
            declared={"duration_min": 25, "lux": 45}, online=False)
        self.assertEqual(out["status"], "rejected")
        self.assertEqual(out["receipt"]["code"], "offline_window_expired")
        # 联络恢复后（在线）凭真实交接与现有角色即时查验，拿到细参。
        online = self.proxy.request_handover(
            hid, role=ROLE_FIELD, task="巡检", terminal_id="T-FIELD-1",
            declared={"duration_min": 25, "lux": 45}, online=True)
        self.assertEqual(online["status"], "view")
        self.assertIn(PARAMETERS, online["layers"])

    def test_thin_summary_offline_does_not_expose_new_version_parameters(self):
        # 新版 v2 的诊断此刻完成并交件；但离线薄摘要策略不落地 v2 细参。
        hid1, _ = self.signed_handover(version=1)
        self.t[0] = self.t[0] + timedelta(hours=3)   # v2 生效
        hid2, scope2 = self.signed_handover(version=2, strategy=OFFLINE_THIN_SUMMARY,
                                             offline_window_seconds=3600)
        out = self.proxy.request_handover(
            hid2, role=ROLE_FIELD, task="巡检", terminal_id="T-FIELD-1",
            declared={"duration_min": 25, "lux": 45}, online=False)
        self.assertEqual(out["status"], "summary")
        self.assertEqual(out["layers"], [])
        # 联络后在线查验拿到的是 v2 细参。
        online = self.proxy.request_handover(
            hid2, role=ROLE_FIELD, task="巡检", terminal_id="T-FIELD-1",
            declared={"duration_min": 25, "lux": 45}, online=True)
        self.assertEqual(online["payload"][PARAMETERS]["max_duration_min"], 20)

    def test_parameter_copy_offline_brings_approved_page(self):
        hid, scope = self._overnight_setup(OFFLINE_PARAMETER_COPY)
        self.t[0] = datetime(2026, 12, 7, 9, 30, 0)
        out = self.proxy.request_handover(
            hid, role=ROLE_FIELD, task="巡检", terminal_id="T-FIELD-1",
            declared={"duration_min": 25, "lux": 45}, online=False)
        self.assertEqual(out["status"], "view")
        self.assertEqual(out["layers"], [PARAMETERS])
        self.assertEqual(out["payload"][PARAMETERS]["max_duration_min"], 30)
        # 参数页策略在新版生效时会随预发时点落地，但绝不带诊断。
        self.assertNotIn("紫外", _dump(out))

    def test_both_strategies_hide_diagnosis_from_terminals(self):
        # 专用终端 + 值班终端，两种策略、在线/离线，均看不到诊断。
        hid, scope = self.signed_handover(strategy=OFFLINE_PARAMETER_COPY)
        self.t[0] = datetime(2026, 12, 7, 9, 30, 0)
        declared = {"duration_min": 25, "lux": 45}
        seen = []
        seen.append(self.proxy.request_handover(
            hid, role=ROLE_FIELD, task="巡检", terminal_id="T-FIELD-1",
            declared=declared, online=True))
        seen.append(self.proxy.request_handover(
            hid, role=ROLE_FIELD, task="巡检", terminal_id="T-FIELD-1",
            declared=declared, online=False))
        seen.append(self.proxy.request_handover(
            hid, role=ROLE_FIELD, task="巡检", terminal_id="T-SUMMARY-1",
            declared=declared))
        for item in seen:
            text = _dump(item)
            self.assertNotIn(DIAGNOSIS, text)
            self.assertNotIn("紫外", text)
            self.assertNotIn("龟裂", text)

    def test_strategy_comparison_documents_costs(self):
        table = compare_offline_strategies()
        thin = table[OFFLINE_THIN_SUMMARY]
        wide = table[OFFLINE_PARAMETER_COPY]
        self.assertEqual(thin["copies_on_terminal"], 1)
        self.assertEqual(wide["copies_on_terminal"], 2)
        self.assertFalse(thin["parameter_offline"])
        self.assertTrue(wide["parameter_offline"])


class TestOfflineRejectionRetention(LightingBase):
    def test_no_retention_terminal_cannot_take_offline(self):
        hid, _ = self.signed_handover()
        # T-SUMMARY-1 不允许留存且是摘要终端，但用同一外勤名的 T-FIELD-1 关掉留存。
        self.archive.set_terminal_retention("T-FIELD-1", False)
        out = self.proxy.request_handover(
            hid, role=ROLE_FIELD, task="巡检", terminal_id="T-FIELD-1",
            declared={"duration_min": 25, "lux": 45}, online=False)
        self.assertEqual(out["status"], "rejected")
        self.assertEqual(out["receipt"]["code"], "retention_not_allowed")

    def test_revocation_also_blocks_prefetched_offline_packet(self):
        # 参数页策略签收即预发参数页到终端；撤回后离线也不能再取用。
        hid, scope = self.signed_handover(strategy=OFFLINE_PARAMETER_COPY,
                                          offline_window_seconds=3600)
        self.t[0] = datetime(2026, 12, 7, 9, 30, 0)
        args = dict(role=ROLE_FIELD, task="巡检", terminal_id="T-FIELD-1",
                    declared={"duration_min": 25, "lux": 45}, online=False)
        served = self.proxy.request_handover(hid, **args)
        self.assertEqual(served["status"], "view")
        self.assertIn(PARAMETERS, served["layers"])
        self.archive.revoke_handover(hid, by_role=ROLE_ARCHIVE)
        blocked = self.proxy.request_handover(hid, **args)
        self.assertEqual(blocked["status"], "rejected")
        self.assertEqual(blocked["receipt"]["code"], "scope_revoked")
        self.assertNotIn(PARAMETERS, blocked.get("layers", []))


if __name__ == "__main__":
    unittest.main()
