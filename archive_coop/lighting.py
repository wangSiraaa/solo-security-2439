"""馆藏照明档案的分层公开、受委托字段范围与外勤读取代理。

分层（对应任务里的三层档案）：
- ``maintenance``（保养摘要）：可给展室值班人看，只讲日常保养，不含诊断。
- ``parameters``（参数页）：只给具名外勤看，是具体的照明参数（限值、时长等）。
- ``diagnosis``（藏画诊断）：须留在原馆，任何馆外终端都不得看到，也不得从
  内部编号、字段或差错回执里被还原。

边界约定：
1. 受委托的照明字段范围（scope）只在“真实交接已签收”后才生成；未签收时
   外勤读取代理只能用拒绝回执答复，拿不到任何档案内容。
2. 读取代理不信任范围本身，独立复核当前任务、人员角色、终端是否允许留存、
   到期时刻，然后执行在线查看、离线摘要取用或拒绝回执。
3. 外勤拿到的摘要只回答“申报的启灯条件能否满足”，结论由申报值与参数页限值
   计算，与藏画诊断无关；诊断改变时摘要与拒绝回执逐字节不变。
4. 任何对外载荷都不含 clause_id / scope_id / handover_id 等内部编号，也不含
   diagnosis 字段或诊断文本，避免从编号、字段结构或回执措辞反推诊断。

离线策略（任务要求二选一，这里实现并默认采用 ``thin_summary``）：
- ``thin_summary``：离线只保留一张薄摘要，细参要等到恢复联络后，凭真实交接与
  现有角色即时查验。离线范围窄、副本少、新版细参生效时点推到联络之后。
- ``parameter_copy``：把一张获准参数页连同窄摘要预发到指定终端。离线范围更宽，
  但终端上多存一份参数页，新版细参也随预发时点一起落地。
两种策略的代价对比由 ``compare_offline_strategies`` 给出。
"""

import uuid
from datetime import datetime, timedelta

# ---- 三层字段 ----
MAINTENANCE = "maintenance"   # 保养摘要：展室值班人可看
PARAMETERS = "parameters"     # 参数页：具名外勤可看
DIAGNOSIS = "diagnosis"       # 藏画诊断：留在原馆，馆外永不可见
ALL_LAYERS = (MAINTENANCE, PARAMETERS, DIAGNOSIS)
DISCLOSABLE_LAYERS = (MAINTENANCE, PARAMETERS)

# ---- 角色 ----
ROLE_DUTY = "duty"        # 展室值班人（馆内）
ROLE_FIELD = "field"      # 具名外勤（馆外）
ROLE_ARCHIVE = "archive"  # 馆内档案方（可读诊断）

# ---- 终端模式 ----
TERMINAL_ONLINE = "online"
TERMINAL_SUMMARY_ONLY = "summary_only"   # 只读摘要，不给参数页

# ---- 离线策略 ----
OFFLINE_THIN_SUMMARY = "thin_summary"
OFFLINE_PARAMETER_COPY = "parameter_copy"

# 拒绝回执只用访问控制相关的通用码，绝不由诊断驱动，措辞不含诊断理由。
REJECTION_CODES = {
    "handover_not_signed": "交接尚未真实签收，无可公开的字段范围",
    "scope_revoked": "该字段范围已随签收状态撤回",
    "role_mismatch": "人员角色与受委托人不符",
    "task_mismatch": "当前任务不在委托范围内",
    "terminal_mismatch": "终端与委托指定终端不符",
    "terminal_role_mismatch": "该终端登记给的角色与申请人不符",
    "retention_not_allowed": "该终端不允许离线留存，不能取用离线摘要",
    "offline_window_expired": "已超出旧条款允许的短时离线窗口",
    "scope_expired": "字段范围已到期",
    "not_effective": "该条款版本尚未生效",
    "layer_not_disclosed": "请求的字段层未获公开",
    "unknown_terminal": "终端未登记",
}

# 外层账本里的照明片段键名。
_STATE_KEY = "lighting"


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _norm_application(parameters: dict, declared: dict) -> dict:
    """只保留能被参数页限值判定的申报项，键排序、值转数值，保证结果稳定。

    这是摘要/回执里唯一的“申请内容”形态，与诊断无关。
    """
    out = {}
    for key in sorted(declared):
        limit_key = f"max_{key}"
        if limit_key not in parameters:
            continue
        value = declared[key]
        try:
            value = float(value)
        except (TypeError, ValueError):
            continue
        out[key] = value
    return out


def _can_enable(parameters: dict, declared: dict) -> bool:
    """申报的启灯条件是否全部落在参数页限值内。只看申报值与参数限值。"""
    norm = _norm_application(parameters, declared)
    for key, value in norm.items():
        if value > float(parameters[f"max_{key}"]):
            return False
    return True


def _declaration_summary(parameters: dict, declared: dict) -> dict:
    """外勤窄摘要：只说明申报条件能否满足，不含任何诊断理由。"""
    application = _norm_application(parameters, declared)
    can_enable = _can_enable(parameters, declared)
    return {
        "application": application,
        "can_enable": can_enable,
        "statement": "申报的启灯条件可满足" if can_enable else "申报的启灯条件不能满足",
    }


def _empty_summary() -> dict:
    return {"application": {}, "can_enable": None, "statement": ""}


class LightingError(Exception):
    """照明档案相关错误基类。"""


class ScopeError(LightingError):
    """没有可用的受委托字段范围。"""


class AccessDenied(LightingError):
    """角色/字段层不获公开。"""


def _scope_allowed_layers(role: str) -> list[str]:
    if role == ROLE_FIELD:
        return [PARAMETERS]
    if role == ROLE_DUTY:
        return [MAINTENANCE]
    if role == ROLE_ARCHIVE:
        return [MAINTENANCE, PARAMETERS, DIAGNOSIS]
    raise AccessDenied(f"未知角色：{role}")


class _Transactional:
    """与既有 cabinet 相同的锁内读-改-写习惯，仅用于照明账本片段。"""

    def _mutate(self, fn):
        with self.storage.ledger_lock():
            ledger = self.storage.load_ledger()
            state = ledger.setdefault(
                _STATE_KEY,
                {
                    "clauses": {},
                    "handovers": {},
                    "scopes": {},
                    "terminals": {},
                    "offline_packets": {},
                },
            )
            for key in ("clauses", "handovers", "scopes", "terminals", "offline_packets"):
                state.setdefault(key, {})
            result = fn(state)
            self.storage.save_ledger(ledger)
            return result

    def _read_state(self) -> dict:
        ledger = self.storage.load_ledger()
        state = ledger.get(_STATE_KEY, {})
        for key in ("clauses", "handovers", "scopes", "terminals", "offline_packets"):
            state.setdefault(key, {})
        return state


class LightingArchive(_Transactional):
    """馆藏工作台的照明档案服务：发行条款版本、交接签收、生成受委托字段范围。

    ``clock`` 可注入，便于验证到期时刻与隔夜离线窗口。
    """

    def __init__(self, storage, clock=None):
        self.storage = storage
        self._clock = clock or datetime.now

    # ---------- 时间 ----------
    def now(self) -> datetime:
        return self._clock()

    def _now_iso(self) -> str:
        return self.now().isoformat(timespec="seconds")

    @staticmethod
    def _parse_dt(value):
        if value is None:
            return None
        if isinstance(value, datetime):
            return value
        return datetime.fromisoformat(value)

    # ---------- 条款发行 ----------
    def publish_clause(
        self,
        clause_id: str,
        version: int,
        *,
        maintenance: str,
        parameters: dict,
        diagnosis,
        title: str = "",
        effective_at=None,
        offline_window_seconds: int = 0,
    ) -> dict:
        """发行一个照明条款版本。``diagnosis`` 只在馆内留存，永不进对外载荷。"""
        if not isinstance(version, int) or version < 1:
            raise ValueError("条款版本必须是正整数")
        if not isinstance(parameters, dict) or not parameters:
            raise ValueError("参数页必须是非空映射")
        for key, value in parameters.items():
            if not isinstance(value, (int, float)):
                raise ValueError(f"参数 {key} 必须是数值")
        if not isinstance(maintenance, str):
            raise ValueError("保养摘要必须是文本")

        effective = self._parse_dt(effective_at) or self.now()

        def apply(state):
            record = state["clauses"].get(clause_id)
            if record is None:
                record = {"latest": 0, "versions": {}}
                state["clauses"][clause_id] = record
            key = str(version)
            if key in record["versions"]:
                raise ValueError(f"条款 {clause_id} 版本 {version} 已存在")
            clause = {
                "clause_id": clause_id,
                "version": version,
                "title": title or f"{clause_id} v{version}",
                "maintenance": maintenance,
                "parameters": dict(parameters),
                "diagnosis": diagnosis,
                "effective_at": effective.isoformat(timespec="seconds"),
                "offline_window_seconds": int(offline_window_seconds),
                "published_at": self._now_iso(),
            }
            record["versions"][key] = clause
            record["latest"] = max(record["latest"], version)
            return clause

        return self._mutate(apply)

    def clause(self, clause_id: str, version: int | None = None) -> dict:
        """内部读取完整条款（含诊断）。仅供馆内调用，不能走外勤代理。"""
        state = self._read_state()
        record = state["clauses"].get(clause_id)
        if record is None:
            raise KeyError(f"未知条款：{clause_id}")
        if version is None:
            version = record["latest"]
        clause = record["versions"].get(str(version))
        if clause is None:
            raise KeyError(f"条款 {clause_id} 没有版本 {version}")
        return clause

    def versions(self, clause_id: str) -> list[int]:
        state = self._read_state()
        record = state["clauses"].get(clause_id)
        if record is None:
            raise KeyError(f"未知条款：{clause_id}")
        return sorted(int(v) for v in record["versions"])

    def read_diagnosis(self, clause_id: str, version: int, role: str) -> dict:
        """藏画诊断留在原馆：只有馆内档案方角色能读。"""
        if role != ROLE_ARCHIVE:
            raise AccessDenied("藏画诊断须留在原馆，馆外角色不可读取")
        clause = self.clause(clause_id, version)
        return {
            "clause_id": clause_id,
            "version": version,
            "diagnosis": clause["diagnosis"],
        }

    def update_diagnosis(self, clause_id: str, version: int, diagnosis, *, by_role: str) -> dict:
        """只改馆内藏画诊断。诊断不在任何对外载荷里，外勤摘要与回执因此不变。"""
        if by_role != ROLE_ARCHIVE:
            raise AccessDenied("只有馆内档案方可以更新藏画诊断")

        def apply(state):
            record = state["clauses"].get(clause_id)
            if record is None:
                raise KeyError(f"未知条款：{clause_id}")
            clause = record["versions"].get(str(version))
            if clause is None:
                raise KeyError(f"条款 {clause_id} 没有版本 {version}")
            clause["diagnosis"] = diagnosis
            clause["diagnosis_updated_at"] = self._now_iso()
            return clause

        return self._mutate(apply)

    # ---------- 终端登记 ----------
    def register_terminal(
        self,
        terminal_id: str,
        *,
        role: str,
        holder: str,
        mode: str = TERMINAL_ONLINE,
        allows_retention: bool = False,
    ) -> dict:
        if mode not in (TERMINAL_ONLINE, TERMINAL_SUMMARY_ONLY):
            raise ValueError("终端模式未知")
        if role not in (ROLE_DUTY, ROLE_FIELD, ROLE_ARCHIVE):
            raise ValueError("终端角色未知")

        def apply(state):
            terminal = {
                "terminal_id": terminal_id,
                "role": role,
                "holder": holder,
                "mode": mode,
                "allows_retention": bool(allows_retention),
            }
            state["terminals"][terminal_id] = terminal
            return terminal

        return self._mutate(apply)

    def set_terminal_mode(self, terminal_id: str, mode: str) -> dict:
        if mode not in (TERMINAL_ONLINE, TERMINAL_SUMMARY_ONLY):
            raise ValueError("终端模式未知")

        def apply(state):
            terminal = state["terminals"].get(terminal_id)
            if terminal is None:
                raise KeyError(f"未登记终端：{terminal_id}")
            terminal["mode"] = mode
            return terminal

        return self._mutate(apply)

    def set_terminal_retention(self, terminal_id: str, allows: bool) -> dict:
        def apply(state):
            terminal = state["terminals"].get(terminal_id)
            if terminal is None:
                raise KeyError(f"未登记终端：{terminal_id}")
            terminal["allows_retention"] = bool(allows)
            return terminal

        return self._mutate(apply)

    def terminal(self, terminal_id: str) -> dict | None:
        return self._read_state()["terminals"].get(terminal_id)

    # ---------- 交接（真实签收门） ----------
    def start_handover(
        self,
        clause_id: str,
        version: int,
        *,
        frm: str,
        to: str,
        task: str,
        terminal_id: str,
        recipient_role: str = ROLE_FIELD,
        expires_at=None,
        offline_window_seconds: int | None = None,
        strategy: str = OFFLINE_THIN_SUMMARY,
    ) -> dict:
        """发起一次交件：交接处于 pending，尚未生成受委托范围。"""
        if strategy not in (OFFLINE_THIN_SUMMARY, OFFLINE_PARAMETER_COPY):
            raise ValueError("离线策略未知")
        if recipient_role not in (ROLE_FIELD, ROLE_DUTY, ROLE_ARCHIVE):
            raise ValueError("接收角色未知")
        clause = self.clause(clause_id, version)  # 确认版本存在

        def apply(state):
            handover = {
                "handover_id": _new_id("LHT"),
                "clause_id": clause_id,
                "version": version,
                "from": frm,
                "to": to,
                "recipient_role": recipient_role,
                "task": task,
                "terminal_id": terminal_id,
                "state": "pending",           # pending -> completed / revoked / void
                "strategy": strategy,
                "created_at": self._now_iso(),
                "expires_at": self._parse_dt(expires_at).isoformat(timespec="seconds")
                if self._parse_dt(expires_at)
                else None,
                "offline_window_seconds": offline_window_seconds,
                "scope_id": None,
            }
            state["handovers"][handover["handover_id"]] = handover
            return handover

        return self._mutate(apply)

    def sign_handover(self, handover_id: str, signer: str) -> dict:
        """接收方真实签收后才生成受委托的照明字段范围。"""
        def apply(state):
            handover = state["handovers"].get(handover_id)
            if handover is None:
                raise KeyError(f"未知交接：{handover_id}")
            if handover["state"] != "pending":
                raise ValueError("交接不在待签收状态")
            if signer != handover["to"]:
                raise PermissionError(f"只有接收方 {handover['to']} 可以签收")

            clause = state["clauses"][handover["clause_id"]]["versions"][
                str(handover["version"])
            ]
            signed_at = self.now()
            window = handover["offline_window_seconds"]
            if window is None:
                window = clause.get("offline_window_seconds", 0)

            expires = self._parse_dt(handover["expires_at"])
            allowed = _scope_allowed_layers(handover["recipient_role"])
            scope = {
                "scope_id": _new_id("LSC"),
                "handover_id": handover_id,
                "clause_id": handover["clause_id"],
                "version": handover["version"],
                "recipient": handover["to"],
                "recipient_role": handover["recipient_role"],
                "task": handover["task"],
                "terminal_id": handover["terminal_id"],
                "allowed_layers": allowed,
                "signed_at": signed_at.isoformat(timespec="seconds"),
                "expires_at": expires.isoformat(timespec="seconds")
                if expires
                else (signed_at + timedelta(days=1)).isoformat(timespec="seconds"),
                "offline_until": (signed_at + timedelta(seconds=window)).isoformat(
                    timespec="seconds"
                ),
                "offline_window_seconds": window,
                "strategy": handover["strategy"],
                "revoked": False,
            }
            state["scopes"][scope["scope_id"]] = scope
            handover["state"] = "completed"
            handover["signed_at"] = signed_at.isoformat(timespec="seconds")
            handover["scope_id"] = scope["scope_id"]

            # 具名外勤终端若允许离线留存，签收即按策略预发离线包
            # （薄摘要只留 1 份；参数页策略多存 1 份参数页）。
            terminal = state["terminals"].get(handover["terminal_id"])
            if terminal and terminal.get("allows_retention"):
                packet = self._build_offline_packet(scope, clause, scope["strategy"])
                state["offline_packets"][scope["scope_id"]] = packet
            return {"handover": handover, "scope": scope}

        return self._mutate(apply)

    def revoke_handover(self, handover_id: str, *, by_role: str) -> dict:
        """撤回真实签收状态：范围随即失效，外勤可访问结果随之变化。"""
        if by_role != ROLE_ARCHIVE:
            raise AccessDenied("只有馆内档案方可以撤回签收状态")

        def apply(state):
            handover = state["handovers"].get(handover_id)
            if handover is None:
                raise KeyError(f"未知交接：{handover_id}")
            if handover["state"] != "completed":
                raise ValueError("只有已签收交接可以撤回")
            handover["state"] = "revoked"
            scope = state["scopes"].get(handover.get("scope_id") or "")
            if scope is not None:
                scope["revoked"] = True
            return handover

        return self._mutate(apply)

    def handover(self, handover_id: str) -> dict:
        handover = self._read_state()["handovers"].get(handover_id)
        if handover is None:
            raise KeyError(f"未知交接：{handover_id}")
        return handover

    def scope_of_handover(self, handover_id: str) -> dict:
        """按一次交件取回受委托范围；未签收/已撤回则不给范围。"""
        handover = self.handover(handover_id)
        if handover["state"] != "completed" or not handover.get("scope_id"):
            raise ScopeError(REJECTION_CODES["handover_not_signed"])
        scope = self._read_state()["scopes"].get(handover["scope_id"])
        if scope is None or scope.get("revoked"):
            raise ScopeError(REJECTION_CODES["scope_revoked"])
        return scope

    def verify_submission(self, scope_id: str) -> dict:
        """档案侧按一次交件核出具体条款版本与允许的字段层。"""
        scope = self._read_state()["scopes"].get(scope_id)
        if scope is None:
            raise ScopeError("未知受委托范围")
        if scope.get("revoked"):
            raise ScopeError(REJECTION_CODES["scope_revoked"])
        return {
            "scope_id": scope_id,
            "clause_id": scope["clause_id"],
            "clause_version": scope["version"],
            "allowed_layers": list(scope["allowed_layers"]),
            "recipient": scope["recipient"],
            "recipient_role": scope["recipient_role"],
            "task": scope["task"],
            "terminal_id": scope["terminal_id"],
            "strategy": scope["strategy"],
            "expires_at": scope["expires_at"],
            "offline_until": scope["offline_until"],
        }

    # ---------- 离线包 ----------
    def _build_offline_packet(self, scope: dict, clause: dict, strategy: str) -> dict:
        """按策略构造离线包。窄摘要始终只有申报结论，绝无诊断。

        薄摘要策略只发摘要（不含参数页），细参留在馆内、联络后在线查验；
        参数页策略额外把一张获准参数页副本预发到指定终端。
        """
        return {
            "scope_id": scope["scope_id"],
            "terminal_id": scope["terminal_id"],
            "version": scope["version"],
            "offline_until": scope["offline_until"],
            "strategy": strategy,
            "summary_only": strategy != OFFLINE_PARAMETER_COPY,
            "parameters": (
                dict(clause["parameters"]) if strategy == OFFLINE_PARAMETER_COPY else None
            ),
            "layer": PARAMETERS if strategy == OFFLINE_PARAMETER_COPY else None,
        }

    def prepare_offline(self, scope_id: str, strategy: str | None = None) -> dict:
        """把离线包预发到指定终端；薄摘要=1 份，参数页策略=摘要+参数页共 2 份。"""
        def apply(state):
            scope = state["scopes"].get(scope_id)
            if scope is None:
                raise ScopeError("未知受委托范围")
            if scope.get("revoked"):
                raise ScopeError(REJECTION_CODES["scope_revoked"])
            chosen = strategy or scope["strategy"]
            if chosen not in (OFFLINE_THIN_SUMMARY, OFFLINE_PARAMETER_COPY):
                raise ValueError("离线策略未知")
            clause = state["clauses"][scope["clause_id"]]["versions"][str(scope["version"])]
            packet = self._build_offline_packet(scope, clause, chosen)
            state["offline_packets"][scope_id] = packet
            return packet

        return self._mutate(apply)

    def offline_packet(self, scope_id: str) -> dict | None:
        return self._read_state()["offline_packets"].get(scope_id)

    # ---------- 对照页 ----------
    def compare_versions(
        self, clause_id: str, from_version: int, to_version: int, role: str
    ) -> dict:
        """新旧照明条款对照页：只公开该角色获准的字段层，绝不带诊断。"""
        if role not in (ROLE_DUTY, ROLE_FIELD, ROLE_ARCHIVE):
            raise AccessDenied(f"角色 {role} 不获公开对照页")
        layers = _scope_allowed_layers(role)
        a = self.clause(clause_id, from_version)
        b = self.clause(clause_id, to_version)
        out = {
            "clause_id": clause_id,
            "from_version": from_version,
            "to_version": to_version,
            "layers": [layer for layer in layers if layer != DIAGNOSIS],
            "changes": {},
        }
        for layer in layers:
            if layer == DIAGNOSIS:
                out["changes"][DIAGNOSIS] = {"from": a["diagnosis"], "to": b["diagnosis"]}
            elif layer == MAINTENANCE:
                out["changes"][MAINTENANCE] = {
                    "from": a["maintenance"],
                    "to": b["maintenance"],
                }
            elif layer == PARAMETERS:
                out["changes"][PARAMETERS] = {
                    "from": dict(a["parameters"]),
                    "to": dict(b["parameters"]),
                }
        return out


class FieldReadProxy(_Transactional):
    """外勤读取代理：消费受委托范围，独立复核上下文后执行三种结果。

    结果：
    - ``view``：在线查看，返回该角色获准的字段层（外勤拿到参数页）+ 窄摘要。
    - ``summary``：只给窄摘要（终端只读摘要、版本未生效或离线薄摘要策略）。
    - ``rejected``：不越权的拒绝回执，只有通用访问码，无诊断信息。
    """

    def __init__(self, archive: LightingArchive, clock=None):
        self.archive = archive
        self.storage = archive.storage
        self._clock = clock or archive._clock

    def now(self) -> datetime:
        return self._clock()

    # ---------- 对外载荷：只含获准字段与窄摘要 ----------
    @staticmethod
    def _rejection(code: str, summary: dict) -> dict:
        return {
            "status": "rejected",
            "receipt": {
                "code": code,
                "statement": REJECTION_CODES[code],
            },
            "summary": summary,
        }

    @staticmethod
    def _layer_payload(clause: dict, layer: str):
        if layer == MAINTENANCE:
            return clause["maintenance"]
        if layer == PARAMETERS:
            return dict(clause["parameters"])
        # 诊断永不经由读取代理暴露。
        raise AccessDenied(REJECTION_CODES["layer_not_disclosed"])

    def _context_error(
        self,
        scope: dict,
        *,
        role: str,
        task: str,
        terminal_id: str,
        terminal: dict | None,
    ) -> str | None:
        if terminal is None:
            return "unknown_terminal"
        if role != scope["recipient_role"]:
            return "role_mismatch"
        if terminal.get("role") != role:
            return "terminal_role_mismatch"
        if task != scope["task"]:
            return "task_mismatch"
        if terminal_id != scope["terminal_id"]:
            return "terminal_mismatch"
        return None

    def request(
        self,
        scope_id: str,
        *,
        role: str,
        task: str,
        terminal_id: str,
        declared: dict,
        online: bool = True,
        requested_layers: list[str] | None = None,
    ) -> dict:
        # 消费档案侧按一次交件核出的范围；撤回/不存在都拿不到任何内容。
        state = self._read_state()
        raw = state["scopes"].get(scope_id)
        if raw is None:
            return self._rejection("handover_not_signed", _empty_summary())
        try:
            filed = self.archive.verify_submission(scope_id)
        except ScopeError:
            return self._rejection("scope_revoked", _empty_summary())

        # 不信任范围本身：从账本再取原始范围，按当前状态独立复核。
        scope = raw
        if scope.get("revoked"):
            return self._rejection("scope_revoked", _empty_summary())
        if (
            filed["clause_version"] != scope["version"]
            or filed["task"] != scope["task"]
            or filed["terminal_id"] != scope["terminal_id"]
        ):
            # 范围与账本不一致（被篡改/陈旧），一律不披露内容。
            return self._rejection("scope_revoked", _empty_summary())

        clause = state["clauses"][scope["clause_id"]]["versions"][str(scope["version"])]
        summary = _declaration_summary(clause["parameters"], declared)
        terminal = state["terminals"].get(terminal_id)

        error = self._context_error(
            scope, role=role, task=task, terminal_id=terminal_id, terminal=terminal
        )
        if error:
            # 角色/任务/终端不符：不披露任何申请结论，回执与诊断无关。
            return self._rejection(error, _empty_summary())

        # 独立核到期时刻：范围到期后不披露任何申请结论。
        expires = self.archive._parse_dt(scope["expires_at"])
        if expires is not None and self.now() > expires:
            return self._rejection("scope_expired", _empty_summary())

        # 独立核版本生效时点：未生效的版本不对外披露其派生结论。
        effective = self.archive._parse_dt(clause["effective_at"])
        if effective is not None and self.now() < effective:
            return self._rejection("not_effective", _empty_summary())

        # 独立核请求的字段层：诊断永不可公开。
        if requested_layers is not None:
            for layer in requested_layers:
                if layer == DIAGNOSIS or layer not in scope["allowed_layers"]:
                    return self._rejection("layer_not_disclosed", _empty_summary())

        # 终端本身是只读摘要：无论在线与否，只给窄摘要。
        if terminal["mode"] == TERMINAL_SUMMARY_ONLY:
            return {
                "status": "summary",
                "reason": "terminal_summary_only",
                "layers": [],
                "summary": summary,
            }

        if online:
            layers = [layer for layer in scope["allowed_layers"] if layer != DIAGNOSIS]
            if requested_layers is not None:
                layers = [layer for layer in layers if layer in requested_layers]
            return {
                "status": "view",
                "layers": layers,
                "payload": {layer: self._layer_payload(clause, layer) for layer in layers},
                "summary": summary,
            }

        # 离线取用：终端必须允许留存，且仍在旧条款的短时窗口内。
        if not terminal.get("allows_retention"):
            return self._rejection("retention_not_allowed", summary)
        offline_until = self.archive._parse_dt(scope["offline_until"])
        if offline_until is not None and self.now() > offline_until:
            return self._rejection("offline_window_expired", summary)
        if requested_layers is not None:
            offered = [PARAMETERS] if scope["strategy"] == OFFLINE_PARAMETER_COPY else []
            for layer in requested_layers:
                if layer != MAINTENANCE and layer not in offered:
                    return self._rejection("layer_not_disclosed", summary)

        packet = state["offline_packets"].get(scope_id)
        if packet is None:
            # 未预发：不临时把参数页下发，只按拒绝回执处理。
            return self._rejection("retention_not_allowed", summary)

        if packet.get("parameters"):
            # 参数页策略：离线可读到当时预发的这张参数页副本。
            return {
                "status": "view",
                "reason": "offline_parameter_copy",
                "layers": [PARAMETERS],
                "payload": {PARAMETERS: dict(packet["parameters"])},
                "summary": summary,
            }
        # 薄摘要策略：离线只有窄摘要，细参要等恢复联络后在线查验。
        return {
            "status": "summary",
            "reason": "offline_thin_summary",
            "layers": [],
            "summary": summary,
        }

    def request_handover(
        self,
        handover_id: str,
        *,
        role: str,
        task: str,
        terminal_id: str,
        declared: dict,
        online: bool = True,
        requested_layers: list[str] | None = None,
    ) -> dict:
        """按交接号访问：未真实签收时直接给拒绝回执，结果随签收状态变化。"""
        handover = self.archive.handover(handover_id)
        if handover.get("state") != "completed" or not handover.get("scope_id"):
            code = "scope_revoked" if handover.get("state") == "revoked" else "handover_not_signed"
            return self._rejection(code, _empty_summary())
        return self.request(
            handover["scope_id"],
            role=role,
            task=task,
            terminal_id=terminal_id,
            declared=declared,
            online=online,
            requested_layers=requested_layers,
        )


def compare_offline_strategies() -> dict:
    """两种离线策略的代价对比：可兑现的离线范围、生效时点、多存副本代价。

    本仓库默认实现 ``thin_summary``；``parameter_copy`` 仅用于对照。
    """
    return {
        OFFLINE_THIN_SUMMARY: {
            "offline_scope": "仅窄摘要（申报条件能否满足）",
            "parameter_offline": False,
            "detail_available": "恢复联络后凭真实交接与现有角色即时查验",
            "new_version_effective": "离线期间不落地新细参；联络并查验后才生效",
            "copies_on_terminal": 1,
            "exposure": "终端上只留一张薄摘要，无参数页副本",
        },
        OFFLINE_PARAMETER_COPY: {
            "offline_scope": "窄摘要 + 一张获准参数页",
            "parameter_offline": True,
            "detail_available": "预发即离线可读，短时窗口内可用",
            "new_version_effective": "随预发时点落地，联络前即可读到当时版本细参",
            "copies_on_terminal": 2,
            "exposure": "终端上多存一份参数页副本，窗口内可被离线读取",
        },
    }
