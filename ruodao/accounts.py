"""Unified account pool: storage, rotation, cooldown and public views."""

import hashlib
import random
import threading
import time

from . import util
from .errors import UpstreamError

CHANNEL_LABELS = {
    "qoder": "Qoder",
    "codebuddy": "WorkBuddy",
    "zcode": "ZCode",
    "gpt": "GPT / OpenAI 兼容",
}

REALM_LABELS = {
    "cn": "国内版",
    "intl": "国际版",
    "global": "国际版",
    "zai": "Z.AI",
    "bigmodel": "BigModel",
}

_SECRET_MARKERS = ("token", "secret", "apikey", "api_key", "password",
                   "private", "credential")

# 上游风控/封禁的特征词；这些账号重新扫码登录无效，必须和凭证失效区分开。
_BAN_MARKERS = (
    "request illegal", "异常行为", "restricted", "封禁", "被限制",
    "限制使用", "account_restricted",
)


def _looks_banned(reason=""):
    text = str(reason or "").lower()
    return any(marker in text for marker in _BAN_MARKERS)


# 余额低于「保底线 + 该余量」时，取号前会现查一次余额，避免拿旧缓存把号刷穿。
CREDIT_NEAR_FLOOR = 5
CREDIT_RECHECK_SEC = 20
# 余额低于「保底线 + 该余量」时，请求结束后异步刷新余额，缩短脏数据窗口。
CREDIT_LOW_MARGIN = 50
# 刷新登录态失败后的退避：5 分钟起，逐次翻倍，最长 6 小时。
REFRESH_BACKOFF_MIN = 300
REFRESH_BACKOFF_MAX = 6 * 3600


# 免费模型不扣积分：这类请求不该占用「保底额度」，停用的号也可以接。
_FREE_CREDIT_TEXTS = ("x0.00", "x0", "0", "0.0", "0.00", "免费", "free")


def model_is_free(model_info):
    """判断模型是否免费（不消耗积分）。"""
    info = model_info if isinstance(model_info, dict) else {}
    caps = info.get("capabilities")
    if isinstance(caps, dict) and caps.get("free"):
        return True
    credits = str(info.get("credits") or "").strip().lower()
    if credits and credits in _FREE_CREDIT_TEXTS:
        return True
    # 兜底：上游把免费模型直接命名成 xxx-free（如 hy4flash-free）。
    raw = str(info.get("raw_id") or info.get("id") or "").strip().lower()
    return raw.endswith("-free")


def _fmt_credits(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return str(value)
    return str(int(value)) if value.is_integer() else ("%g" % round(value, 2))


class AccountManager(object):
    def __init__(self, store, channels, log=None, config=None):
        self.store = store
        self.channels = channels
        self.log = log or (lambda *a, **k: None)
        self.config = config
        self.lock = threading.RLock()
        self._rr = {}
        self._affinity = {}
        self._cooldown = {}
        self._strikes = {}
        self._last_used = {}
        self._last_balance_refresh = {}
        self._refresh_backoff = {}
        self._balance_pending = set()
        self._oauth = {}

    # -- basic CRUD -------------------------------------------------------
    def add(self, channel, data, name="", realm="", account_id=None):
        data = dict(data or {})
        uid = str(data.get("uid") or data.get("id") or "")
        existing = self.store.find_account(channel, uid) if uid else None
        now = time.time()
        if existing:
            merged = dict(existing.get("data") or {})
            for key, value in data.items():
                if value not in (None, ""):
                    merged[key] = value
            existing["data"] = merged
            existing["name"] = name or existing.get("name") or merged.get("nickname") or uid or channel
            existing["realm"] = realm or existing.get("realm") or ""
            existing["enabled"] = True
            merged_data = existing.setdefault("data", {})
            merged_data.pop("auto_disabled", None)
            merged_data.pop("auto_disabled_reason", None)
            merged_data.pop("auto_disabled_at", None)
            self.store.save_account(existing)
            self.log("INFO", "更新账号 %s/%s" % (channel, existing["name"]))
            return existing
        acc = {
            "id": account_id or util.new_id("acc_"),
            "channel": channel,
            "name": name or data.get("nickname") or data.get("name") or uid or channel,
            "realm": realm or data.get("realm") or "",
            "enabled": True,
            "data": data,
            "created_at": now,
            "updated_at": now,
        }
        self.store.save_account(acc)
        self.log("INFO", "添加账号 %s/%s" % (channel, acc["name"]))
        return acc

    def _auto_disable(self, account, reason=""):
        """凭证失效时自动停用账号，避免界面显示成可用但实际不可用。"""
        if not account or not account.get("enabled"):
            return False
        data = account.setdefault("data", {})
        account["enabled"] = False
        data["auto_disabled"] = True
        data["auto_disabled_reason"] = str(reason or "凭证失效，需要重新登录")[:200]
        data["auto_disabled_at"] = time.time()
        self.store.save_account(account)
        self.log("WARN", "账号 %s 已自动置为不可用：%s"
                 % (account.get("name"), data["auto_disabled_reason"]))
        return True

    def _reenable_if_auto(self, account):
        """凭证恢复后重新启用被自动停用的账号。"""
        if not account or account.get("enabled"):
            return False
        data = account.setdefault("data", {})
        if not data.get("auto_disabled"):
            return False
        account["enabled"] = True
        data.pop("auto_disabled", None)
        data.pop("auto_disabled_reason", None)
        data.pop("auto_disabled_at", None)
        self.store.save_account(account)
        self.log("INFO", "账号 %s 凭证已恢复，重新启用" % account.get("name"))
        return True

    def _migrate_legacy_flags(self, account):
        """把旧版误判成「需重新登录」的风控账号纠正过来。"""
        if not account:
            return account
        data = account.get("data") or {}
        reason = " ".join(str(data.get(k) or "") for k in (
            "auth_error", "auto_disabled_reason", "restricted_reason"))
        if (data.get("needs_login") or data.get("auto_disabled")) and _looks_banned(reason):
            account["enabled"] = False
            data["restricted"] = True
            data["restricted_reason"] = (
                "账号存在异常行为，已被封禁；重新登录无效，请在官方客户端申诉")
            data["restricted_at"] = account.get("updated_at") or time.time()
            for key in ("needs_login", "auth_error", "auto_disabled",
                        "auto_disabled_reason", "auto_disabled_at"):
                data.pop(key, None)
            self.store.save_account(account)
            self.log("WARN", "纠正历史误判：%s 实际已被上游封禁" % account.get("name"))
        if data.get("needs_login") and account.get("enabled"):
            self._auto_disable(account, "凭证失效，需要重新登录")
        return account

    def get(self, account_id):
        return self._migrate_legacy_flags(self.store.get_account(account_id))

    def list(self, channel=None):
        return [self._migrate_legacy_flags(a)
                for a in self.store.list_accounts(channel)]

    def delete(self, account_id):
        acc = self.store.get_account(account_id)
        if not acc:
            return False
        self.store.delete_account(account_id)
        with self.lock:
            self._cooldown.pop(account_id, None)
            self._strikes.pop(account_id, None)
            for key in list(self._affinity):
                if self._affinity[key].get("account_id") == account_id:
                    self._affinity.pop(key, None)
        self.log("INFO", "删除账号 %s/%s" % (acc["channel"], acc["name"]))
        return True

    def save(self, account):
        self.store.save_account(account)

    def update_fields(self, account_id, data_patch=None, name=None, enabled=None):
        acc = self.store.get_account(account_id)
        if not acc:
            raise UpstreamError("账号不存在", status=404)
        if data_patch:
            acc["data"].update(data_patch)
        if name is not None:
            acc["name"] = str(name)
        if enabled is not None:
            acc["enabled"] = bool(enabled)
        self.store.save_account(acc)
        return acc

    # -- credentials ------------------------------------------------------
    def credential(self, account):
        return str(account.get("data", {}).get("access_token")
                   or account.get("data", {}).get("api_key") or "")

    def has_credential(self, account):
        return bool(self.credential(account))

    # -- credits / floor --------------------------------------------------
    def credit_floor(self):
        """每个号至少保留多少积分不消耗；0 表示关闭保底。"""
        try:
            floor = int((self.config.get("guard_credit_floor", 1)
                         if self.config else 1) or 0)
        except Exception:
            floor = 1
        return max(0, floor)

    def rotation_mode(self):
        mode = str((self.config.get("guard_rotation", "balanced")
                    if self.config else "balanced") or "balanced").strip().lower()
        return mode if mode in ("balanced", "round_robin") else "balanced"

    @staticmethod
    def remaining_credits(account):
        """剩余积分；不限量或还没查询过余额时返回 None。"""
        credits = (account or {}).get("data", {}).get("credits")
        if not isinstance(credits, dict) or credits.get("unlimited"):
            return None
        value = credits.get("remain")
        if value is None or isinstance(value, bool):
            return None
        try:
            return max(0.0, float(value))
        except (TypeError, ValueError):
            return None

    def credit_blocked(self, account):
        """余额已到保底线：不再参与轮换，留 1 分给签到/保活。"""
        floor = self.credit_floor()
        if floor <= 0:
            return False
        remain = self.remaining_credits(account)
        return remain is not None and remain <= floor

    def _refresh_if_near_floor(self, account):
        """余额快到保底时现查一次，避免用缓存里的旧余额把号刷穿。"""
        floor = self.credit_floor()
        if floor <= 0:
            return account
        remain = self.remaining_credits(account)
        if remain is None or remain > floor + CREDIT_NEAR_FLOOR:
            return account
        now = time.time()
        key = account.get("id") or ""
        if now - self._last_balance_refresh.get(key, 0) < CREDIT_RECHECK_SEC:
            return account
        self._last_balance_refresh[key] = now
        try:
            self.refresh_balance(account, force=True)
        except Exception:
            pass
        return account

    def _watch_low_balance(self, account):
        """余额不高时异步刷新，缩短「本地余额」和「上游真实余额」的差距。"""
        floor = self.credit_floor()
        if floor <= 0:
            return
        remain = self.remaining_credits(account)
        if remain is None or remain > floor + CREDIT_LOW_MARGIN:
            return
        account_id = account.get("id") or ""
        if time.time() - self._last_balance_refresh.get(account_id, 0) < 20:
            return
        with self.lock:
            if account_id in self._balance_pending:
                return
            self._balance_pending.add(account_id)

        def worker():
            try:
                fresh = self.store.get_account(account_id)
                if fresh:
                    self.refresh_balance(fresh, force=True)
            except Exception:
                pass
            finally:
                with self.lock:
                    self._balance_pending.discard(account_id)

        threading.Thread(target=worker, daemon=True).start()

    # -- refresh backoff --------------------------------------------------
    def _refresh_waiting(self, account_id):
        item = self._refresh_backoff.get(account_id)
        if not item:
            return 0
        remain = item[0] - time.time()
        if remain <= 0:
            self._refresh_backoff.pop(account_id, None)
            return 0
        return remain

    def _note_refresh_failure(self, account, wait_hint=0):
        account_id = account.get("id") or ""
        with self.lock:
            strikes = min(7, (self._refresh_backoff.get(account_id) or (0, 0))[1] + 1)
            wait = max(int(wait_hint or 0),
                       min(REFRESH_BACKOFF_MAX, REFRESH_BACKOFF_MIN * (2 ** (strikes - 1))))
            self._refresh_backoff[account_id] = (time.time() + wait, strikes)
        self.log("WARN", "刷新 %s 失败，%d 秒内不再重试（连续 %d 次）"
                 % (account.get("name"), wait, strikes))
        return wait

    def refresh_account(self, account, force=False):
        channel = self.channels.get(account.get("channel"))
        if not channel:
            return False
        data = account.get("data") or {}
        exp = util.normalize_epoch(data.get("expires_at"))
        if not force and exp and exp > time.time() + 600:
            return False
        waiting = self._refresh_waiting(account.get("id") or "")
        if waiting and not force:
            # 刚被上游限流/异常过，继续刷只会把风控打分拉满。
            return False
        try:
            changed = channel.refresh_account(account)
        except UpstreamError as exc:
            self.log("WARN", "刷新 %s 失败: %s" % (account.get("name"), exc.message))
            if exc.status in (401, 403):
                account["data"]["auth_error"] = exc.message
                account["data"]["needs_login"] = True
                self._auto_disable(account, exc.message or "凭证失效，需要重新登录")
                self.store.save_account(account)
            else:
                self._note_refresh_failure(account, getattr(exc, "wait", 0))
            return False
        except Exception as exc:
            self.log("WARN", "刷新 %s 异常: %s" % (account.get("name"), exc))
            self._note_refresh_failure(account)
            return False
        with self.lock:
            self._refresh_backoff.pop(account.get("id") or "", None)
        if changed:
            account["data"].pop("needs_login", None)
            account["data"].pop("auth_error", None)
            self._reenable_if_auto(account)
            self.store.save_account(account)
        return changed

    def ensure_ready(self, account, model_info=None):
        data = account.get("data") or {}
        exp = util.normalize_epoch(data.get("expires_at"))
        if exp and exp <= time.time() + 300:
            self.refresh_account(account, force=True)
        if data.get("restricted"):
            raise UpstreamError("账号 %s 已被上游风控限制使用：%s"
                                % (account.get("name"), data.get("restricted_reason") or ""),
                                status=403, code="account_restricted", retryable=False)
        if data.get("needs_login"):
            raise UpstreamError("账号 %s 需要重新登录" % account.get("name"),
                                status=401, code="auth_expired")
        if not self.has_credential(account):
            raise UpstreamError("账号 %s 没有可用凭证" % account.get("name"),
                                status=401, code="no_credential")
        if self.credit_blocked(account) and not model_is_free(model_info):
            raise UpstreamError(
                "账号 %s 已到保底积分（保留 %s 分），不再消耗"
                % (account.get("name"), _fmt_credits(self.credit_floor())),
                status=503, code="credit_floor", retryable=False)
        return account

    # -- rotation ---------------------------------------------------------
    def _affinity_key(self, channel, key):
        if not key:
            return ""
        blob = ("%s:%s" % (channel, key)).encode("utf-8")
        return hashlib.sha256(blob).hexdigest()

    def bind_affinity(self, channel, key, account_id, ttl=6 * 3600):
        if not key:
            return
        k = self._affinity_key(channel, key)
        with self.lock:
            self._affinity[k] = {"account_id": account_id, "at": time.time(),
                                 "ttl": ttl}

    def _affinity_hit(self, channel, key):
        if not key:
            return None
        k = self._affinity_key(channel, key)
        with self.lock:
            item = self._affinity.get(k)
            if not item:
                return None
            if time.time() - item["at"] > item["ttl"]:
                self._affinity.pop(k, None)
                return None
            return item["account_id"]

    def _is_cooling(self, account_id):
        item = self._cooldown.get(account_id)
        if not item:
            return 0
        remain = item[0] - time.time()
        if remain <= 0:
            self._cooldown.pop(account_id, None)
            return 0
        return remain

    def cooldown_remaining(self, account_id):
        with self.lock:
            return int(self._is_cooling(str(account_id or "")))

    def mark_error(self, account, error, cooldown=None):
        if not account:
            return
        status = getattr(error, "status", 502) if error else 502
        code = str(getattr(error, "code", "") or "")
        account_id = account["id"]
        if code == "credit_exhausted":
            # 上游明确说没额度了：直接把本地余额归零，退出轮换等签到/充值恢复。
            data = account.setdefault("data", {})
            credits = data.get("credits")
            if not isinstance(credits, dict):
                credits = {}
                data["credits"] = credits
            credits["remain"] = 0
            credits["updated_at"] = time.time()
            data["credit_exhausted"] = True
            data["credit_exhausted_at"] = time.time()
            with self.lock:
                self._cooldown[account_id] = (
                    time.time() + 3600, "额度不足")
            self.store.save_account(account)
            self.log("WARN", "账号 %s 额度不足，已退出轮换：%s"
                     % (account.get("name"), getattr(error, "message", "")))
            return
        if status == 429:
            with self.lock:
                strikes = min(4, self._strikes.get(account_id, 0) + 1)
                self._strikes[account_id] = strikes
            if cooldown is None:
                cooldown = min(600, max(30, int(getattr(error, "wait", 60))))
            cooldown = min(1800, int(cooldown) * (2 ** (strikes - 1)))
        elif cooldown is None:
            if status == 401:
                cooldown = 0
            elif status >= 500:
                cooldown = 15
            else:
                cooldown = 5
        if cooldown > 0:
            with self.lock:
                self._cooldown[account_id] = (time.time() + cooldown,
                                              str(getattr(error, "message", error) or "")[:200])
        if getattr(error, "code", "") == "account_restricted":
            # 上游风控封号：重登无效，不能标成 needs_login 误导用户反复扫码。
            data = account["data"]
            account["enabled"] = False
            data["restricted"] = True
            data["restricted_reason"] = str(getattr(error, "message", error) or "")[:500]
            data["restricted_at"] = time.time()
            for key in ("needs_login", "auth_error", "auto_disabled",
                        "auto_disabled_reason", "auto_disabled_at"):
                data.pop(key, None)
            self.store.save_account(account)
        elif status in (401, 403):
            account["data"]["needs_login"] = True
            account["data"]["auth_error"] = str(getattr(error, "message", error) or "")[:300]
            self._auto_disable(account, getattr(error, "message", "") or "凭证失效，需要重新登录")
            self.store.save_account(account)

    def mark_ok(self, account, model="", usage=None, charge=True):
        if not account:
            return
        now = time.time()
        with self.lock:
            self._cooldown.pop(account["id"], None)
            self._strikes.pop(account["id"], None)
            self._last_used[account["id"]] = now
            if model:
                by_model = account["data"].setdefault("usage_models", {})
                by_model[model] = int(by_model.get(model) or 0) + 1
        data = account.setdefault("data", {})
        data["last_used_at"] = now
        if usage:
            data["last_usage"] = usage
        try:
            # 余额可能已被异步刷新线程改写，保存前先把最新余额合并回来，
            # 避免用旧余额覆盖掉刚查到的新值（保底判断依赖它）。
            fresh = self.store.get_account(account["id"])
            fresh_data = (fresh or {}).get("data") or {}
            if fresh_data.get("credits") is not None:
                data["credits"] = fresh_data["credits"]
                if fresh_data.get("credits_updated_at"):
                    data["credits_updated_at"] = fresh_data["credits_updated_at"]
            # 持久化最后使用时间：重启后仍按「最久没用」轮换，不会总从第一个号开始。
            self.store.save_account(account)
        except Exception:
            pass
        if charge:
            # 免费模型不扣分，没必要为了核对余额反复打上游接口（容易触发风控）。
            self._watch_low_balance(account)
        elif self.credit_blocked(account):
            # 保底号跑免费模型理论上不动余额；仍隔 10 分钟核对一次，
            # 万一上游把「免费」改成收费，也能及时发现、把它请出轮换。
            account_id = account.get("id") or ""
            if time.time() - self._last_balance_refresh.get(account_id, 0) > 600:
                self._watch_low_balance(account)

    def _last_used_of(self, account):
        account_id = account.get("id") or ""
        stamp = self._last_used.get(account_id)
        if stamp:
            return stamp
        try:
            return float((account.get("data") or {}).get("last_used_at") or 0)
        except (TypeError, ValueError):
            return 0.0

    def free_usable(self, account):
        """凭证还有效，就允许免费模型使用（停用 / 保底都放行）。"""
        if not account or not self.has_credential(account):
            return False
        data = account.get("data") or {}
        if data.get("restricted") or data.get("needs_login") or data.get("auto_disabled"):
            return False
        return True

    def pick(self, channel, model="", exclude=None, affinity_key="",
             model_info=None):
        exclude = set(exclude or [])
        free = model_is_free(model_info)
        accounts = []
        for acc in self.list(channel):
            if acc["id"] in exclude:
                continue
            # 免费模型不耗分，停用/保底的号也能接；耗分模型只走启用中的号。
            if acc["enabled"] or (free and self.free_usable(acc)):
                accounts.append(acc)
        if not accounts:
            all_accounts = self.list(channel)
            blocked = [a for a in all_accounts
                       if (a.get("data") or {}).get("restricted")]
            if blocked and len(blocked) == len(all_accounts):
                raise UpstreamError(
                    "渠道 %s 的账号已被封禁（重新登录无效），请换号或在官方客户端申诉"
                    % CHANNEL_LABELS.get(channel, channel),
                    status=403, code="account_restricted", retryable=False)
            auto = [a for a in all_accounts
                    if (a.get("data") or {}).get("auto_disabled")]
            if auto:
                raise UpstreamError(
                    "渠道 %s 的账号因凭证失效已自动停用，请重新登录或启用"
                    % CHANNEL_LABELS.get(channel, channel), status=503)
            raise UpstreamError("渠道 %s 没有可用账号，请先在面板添加"
                                % CHANNEL_LABELS.get(channel, channel), status=503)
        channel_obj = self.channels.get(channel)
        ready = []
        reserved = []
        for acc in accounts:
            if not self.has_credential(acc):
                continue
            data = acc.get("data") or {}
            if data.get("needs_login") or data.get("restricted"):
                continue
            if self._is_cooling(acc["id"]):
                continue
            if channel_obj and model_info is not None:
                try:
                    if not channel_obj.supports_model(acc, model_info):
                        continue
                except Exception:
                    pass
            if free:
                # 免费模型不扣分，保底余额原样留着，也不需要现查余额。
                ready.append(acc)
                continue
            self._refresh_if_near_floor(acc)
            if self.credit_blocked(acc):
                reserved.append(acc)
                continue
            ready.append(acc)
        if not ready:
            if reserved:
                # 保底不是「最后再用」，而是彻底不碰：留住的积分用来保活和签到。
                names = "、".join(str(a.get("name") or a.get("id")) for a in reserved[:5])
                raise UpstreamError(
                    "渠道 %s 的账号都已到保底积分（每号保留 %s 分，不再消耗）：%s。"
                    "请添加新账号，或调低「每号保留积分」"
                    % (CHANNEL_LABELS.get(channel, channel),
                       _fmt_credits(self.credit_floor()), names),
                    status=503, code="credit_floor", retryable=False)
            cooling = [(self._is_cooling(a["id"]), a) for a in accounts]
            cooling = [x for x in cooling if x[0] > 0]
            if cooling:
                wait = int(min(x[0] for x in cooling)) + 1
                raise UpstreamError("该渠道账号都在冷却中，请 %d 秒后重试" % wait,
                                    status=429, code="cooling", retryable=True)
            blocked = [a for a in accounts
                       if (a.get("data") or {}).get("restricted")]
            if blocked and len(blocked) == len(accounts):
                raise UpstreamError(
                    "渠道 %s 的账号已被封禁（重新登录无效），请换号或在官方客户端申诉"
                    % CHANNEL_LABELS.get(channel, channel),
                    status=403, code="account_restricted", retryable=False)
            raise UpstreamError("渠道 %s 的账号缺少凭证或需要重新登录"
                                % CHANNEL_LABELS.get(channel, channel), status=503)

        hit = self._affinity_hit(channel, affinity_key)
        if hit:
            for acc in ready:
                if acc["id"] == hit:
                    return acc
        if self.rotation_mode() == "round_robin":
            with self.lock:
                idx = self._rr.get(channel, 0)
                self._rr[channel] = (idx + 1) % max(1, len(ready))
            return ready[idx % len(ready)]
        # balanced：最久没用的先上，把请求摊到所有号上；完全没用过时随机，
        # 避免每次重启都从同一个账号开始、被上游看出固定节奏。
        return min(ready, key=lambda a: (self._last_used_of(a), random.random()))

    # -- status / views ---------------------------------------------------
    def status_of(self, account):
        data = account.get("data") or {}
        banned_reason = _looks_banned(data.get("restricted_reason")
                                      or data.get("auto_disabled_reason")
                                      or data.get("auth_error"))
        if data.get("restricted") or banned_reason:
            return "restricted", "已被封禁"
        if not account.get("enabled"):
            if data.get("auto_disabled"):
                return "expired", "凭证失效·需重新登录"
            return "disabled", ("已停用·仅免费模型" if self.free_usable(account) else "已停用")
        if data.get("needs_login"):
            return "expired", "需重新登录"
        if not self.has_credential(account):
            return "expired", "无凭证"
        exp = util.normalize_epoch(data.get("expires_at"))
        can_refresh = bool(data.get("refresh_token") or data.get("personal_token"))
        if exp and exp <= time.time() and not can_refresh:
            return "expired", "已过期"
        if self.credit_blocked(account):
            return "reserve", "保底 %s 分·仅免费模型" % _fmt_credits(self.credit_floor())
        remain = self._is_cooling(account["id"])
        if remain:
            return "cooling", "冷却 %d 秒" % int(remain)
        if exp and exp <= time.time() + 300:
            return "warn", "即将过期"
        return "ready", "可用"

    def _masked_data(self, account):
        data = account.get("data") or {}
        out = {}
        for key, value in data.items():
            low = key.lower()
            if any(marker in low for marker in _SECRET_MARKERS):
                continue
            if isinstance(value, (str, int, float, bool)) or value is None:
                out[key] = value
            elif isinstance(value, list):
                out[key] = value[:20]
            elif isinstance(value, dict):
                if key in ("credits", "last_checkin", "last_usage"):
                    out[key] = value
                elif key in ("usage_models",):
                    out[key] = value
                else:
                    out[key] = {k: v for k, v in value.items()
                                if not any(m in str(k).lower() for m in _SECRET_MARKERS)}
        return out

    def public(self, account):
        channel = self.channels.get(account.get("channel"))
        status, status_label = self.status_of(account)
        data = self._masked_data(account)
        raw = account.get("data") or {}
        view = {
            "id": account["id"],
            "channel": account["channel"],
            "channel_label": CHANNEL_LABELS.get(account["channel"],
                                                account["channel"]),
            "name": account.get("name") or "",
            "realm": account.get("realm") or "",
            "realm_label": REALM_LABELS.get(account.get("realm"), account.get("realm") or ""),
            "enabled": bool(account.get("enabled")),
            "status": status,
            "status_label": status_label,
            "created_at": account.get("created_at"),
            "updated_at": account.get("updated_at"),
            "source": raw.get("source") or "",
            "plan": raw.get("plan") or "",
            "uid": raw.get("uid") or raw.get("id") or "",
            "nickname": raw.get("nickname") or "",
            "org_name": raw.get("organization_name") or raw.get("org_name") or "",
            "expires_at": util.normalize_epoch(raw.get("expires_at")),
            "access_token": util.mask_secret(raw.get("access_token")
                                             or raw.get("api_key") or ""),
            "has_refresh_token": bool(raw.get("refresh_token")),
            "credits": raw.get("credits"),
            "last_checkin": raw.get("last_checkin"),
            "last_checkin_message": raw.get("last_checkin_message") or "",
            "data": data,
            "checkin_supported": bool(channel and channel.supports_checkin),
            "recheck_needed": bool(raw.get("needs_login") and not raw.get("restricted")),
            "restricted": bool(raw.get("restricted")),
            "restricted_reason": str(raw.get("restricted_reason") or ""),
            "credit_floor": self.credit_floor(),
            "credit_remaining": self.remaining_credits(account),
            "credit_reserve": self.credit_blocked(account),
            "free_usable": self.free_usable(account),
            "last_used_at": self._last_used_of(account),
        }
        if channel:
            try:
                view.update(channel.account_public_extra(account) or {})
            except Exception:
                pass
        return view

    def public_list(self, channel=None):
        return [self.public(a) for a in self.list(channel)]

    def checkin_eligible(self, account):
        if not account.get("enabled"):
            return False
        channel = self.channels.get(account.get("channel"))
        if not channel or not channel.supports_checkin:
            return False
        if not self.has_credential(account):
            return False
        data = account.get("data") or {}
        if data.get("needs_login") or data.get("restricted"):
            return False
        return True

    # -- balances ---------------------------------------------------------
    def refresh_balance(self, account, force=False):
        channel = self.channels.get(account.get("channel"))
        if not channel:
            return None
        last = self._last_balance_refresh.get(account["id"], 0)
        if not force and time.time() - last < 30:
            return None
        try:
            result = channel.fetch_account_usage(account)
        except Exception as exc:
            self.log("WARN", "刷新余额 %s 失败: %s" % (account.get("name"), exc))
            return None
        self._last_balance_refresh[account["id"]] = time.time()
        if result:
            data = account.get("data") or {}
            if result.get("credits") is not None:
                data["credits"] = result["credits"]
            if result.get("plan"):
                data["plan"] = result["plan"]
            data["credits_updated_at"] = time.time()
            remain = self.remaining_credits(account)
            if remain is not None and not self.credit_blocked(account):
                # 余额回来了（签到 / 充值），解除额度不足标记。
                data.pop("credit_exhausted", None)
                data.pop("credit_exhausted_at", None)
                if remain > 0:
                    with self.lock:
                        self._cooldown.pop(account["id"], None)
            self.store.save_account(account)
        return result

    def refresh_all_balances(self, force=False):
        for account in self.list():
            if not account.get("enabled"):
                continue
            try:
                self.refresh_balance(account, force=force)
            except Exception:
                continue

    def summary(self):
        accounts = self.list()
        out = {"total": len(accounts), "enabled": 0, "ready": 0,
               "cooling": 0, "expired": 0, "reserve": 0, "channels": {}}
        for acc in accounts:
            view = self.public(acc)
            if view["enabled"]:
                out["enabled"] += 1
            if view["status"] == "ready":
                out["ready"] += 1
            elif view["status"] == "cooling":
                out["cooling"] += 1
            elif view["status"] == "expired":
                out["expired"] += 1
            elif view["status"] == "reserve":
                out["reserve"] += 1
            ch = view["channel"]
            slot = out["channels"].setdefault(ch, {
                "label": CHANNEL_LABELS.get(ch, ch), "total": 0, "ready": 0,
                "accounts": 0})
            slot["total"] += 1
            if view["status"] == "ready":
                slot["ready"] += 1
        return out

    # -- oauth state ------------------------------------------------------
    def remember_oauth(self, channel, state, payload):
        with self.lock:
            self._oauth[state] = {"channel": channel, "at": time.time(),
                                  "payload": payload}

    def take_oauth(self, state):
        with self.lock:
            return self._oauth.get(state)

    def forget_oauth(self, state):
        with self.lock:
            self._oauth.pop(state, None)

    def login_state(self, state):
        with self.lock:
            item = self._oauth.get(state)
            if not item:
                return None
            if time.time() - item["at"] > 900:
                self._oauth.pop(state, None)
                return None
            return item
