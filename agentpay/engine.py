"""The policy engine. Every payment goes through here, whoever asks for it.

Flow:  agent -> request_payment -> policy checks -> pending_approval
       human -> `agentpay approve <id>` -> re-check -> backend.pay -> executed

The agent can request, inspect and cancel its own payments. It can NEVER
approve one: approval only exists in the human CLI, not in the MCP tools.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timezone

from .backends import BackendError, make_backend
from .config import Config, fmt, to_minor
from .store import Store, now


class PaymentError(Exception):
    pass


def _day_start() -> str:
    d = datetime.now(timezone.utc)
    return d.replace(hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")


def _month_start() -> str:
    d = datetime.now(timezone.utc)
    return d.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")


class Engine:
    def __init__(self, cfg: Config | None = None, backend=None):
        self.cfg = cfg or Config.load()
        self.store = Store(self.cfg.home / "agentpay.db")
        self.backend = backend or make_backend(self.cfg, self.store)

    # ------------------------------------------------------------------ info
    def frozen(self) -> bool:
        return self.store.get("frozen") == "1"

    def money(self, minor: int) -> str:
        return fmt(minor, self.cfg.currency)

    def budget(self) -> dict:
        day = self.store.spent_since(_day_start(), self.cfg.currency)
        month = self.store.spent_since(_month_start(), self.cfg.currency)
        try:
            bal = self.money(self.backend.balance())
        except BackendError as e:
            bal = f"unavailable ({e})"
        return {
            "frozen": self.frozen(),
            "wallet_balance": bal,
            "spent_today": self.money(day),
            "left_today": self.money(max(0, self.cfg.daily - day)),
            "spent_this_month": self.money(month),
            "left_this_month": self.money(max(0, self.cfg.monthly - month)),
            **self.backend.describe(),
        }

    def policy(self) -> dict:
        c = self.cfg
        return {
            "currency": c.currency,
            "max_per_payment": self.money(c.per_transaction),
            "daily_limit": self.money(c.daily),
            "monthly_limit": self.money(c.monthly),
            "auto_approve_up_to": self.money(c.auto_approve_below) if c.auto_approve_below else "never (every payment needs human approval)",
            "payee_allowlist": c.allowlist or "none (any payee, still needs approval)",
            "payee_blocklist": c.blocklist,
            "allowed_categories": c.allowed_categories or "any",
        }

    def view(self, p: dict) -> dict:
        out = {k: p[k] for k in ("id", "status", "payee", "category", "description", "created_at")}
        out["amount"] = self.money(p["amount"])
        if p["status_detail"]:
            out["detail"] = p["status_detail"]
        if p["backend_ref"]:
            out["reference"] = p["backend_ref"]
        return out

    # --------------------------------------------------------------- checks
    def _check(self, payee: str, amount: int, category: str, exclude_id: str | None = None) -> str | None:
        """Return a rejection reason, or None if the payment is within policy."""
        c = self.cfg
        if self.frozen():
            return "payments are frozen by the owner (kill switch is on)"
        if amount <= 0:
            return "amount must be positive"
        if c.allowed_categories and category not in c.allowed_categories:
            return f"category {category!r} is not allowed; allowed: {', '.join(c.allowed_categories)}"
        if payee.lower() in c.blocklist:
            return "payee is on the blocklist"
        if c.allowlist and payee.lower() not in c.allowlist:
            return "payee is not on the allowlist; the owner must add it to config.toml first"
        if amount > c.per_transaction:
            return f"{self.money(amount)} is over the per-payment limit of {self.money(c.per_transaction)}"
        # When re-checking at approval time, the payment itself is already counted.
        already = 0
        if exclude_id:
            p = self.store.payment(exclude_id)
            already = p["amount"] if p and p["created_at"] >= _day_start() else 0
        day = self.store.spent_since(_day_start(), c.currency) - already
        if day + amount > c.daily:
            return f"would exceed the daily limit ({self.money(day)} of {self.money(c.daily)} already used or pending)"
        if exclude_id:
            p = self.store.payment(exclude_id)
            already = p["amount"] if p and p["created_at"] >= _month_start() else 0
        month = self.store.spent_since(_month_start(), c.currency) - already
        if month + amount > c.monthly:
            return f"would exceed the monthly limit ({self.money(month)} of {self.money(c.monthly)} already used or pending)"
        try:
            bal = self.backend.balance()
            if amount > bal:
                return f"wallet balance {self.money(bal)} is too low; the owner needs to top it up"
        except BackendError as e:
            return f"could not read wallet balance: {e}"
        return None

    # ---------------------------------------------------------- agent side
    def request_payment(
        self,
        payee: str,
        amount: str,
        description: str,
        reason: str,
        category: str = "other",
        idempotency_key: str | None = None,
    ) -> dict:
        if idempotency_key:
            existing = self.store.by_idempotency(idempotency_key)
            if existing:
                return {**self.view(existing), "note": "duplicate request; returning the existing payment"}
        try:
            minor = to_minor(amount)
        except Exception:
            raise PaymentError(f"could not read amount {amount!r}; use a number like 12.50")
        try:
            payee = self.backend.validate_payee(payee)
        except BackendError as e:
            raise PaymentError(str(e))
        category = (category or "other").strip().lower()
        description, reason = description.strip()[:500], reason.strip()[:1000]
        if not description or not reason:
            raise PaymentError("description and reason are both required")

        with self.store.lock:
            pid = "pay_" + secrets.token_hex(6)
            ts = now()
            rejection = self._check(payee, minor, category)
            auto = (
                rejection is None
                and self.cfg.auto_approve_below > 0
                and minor <= self.cfg.auto_approve_below
                and bool(self.cfg.allowlist)
            )
            status = "rejected" if rejection else ("approved" if auto else "pending_approval")
            self.store.insert_payment({
                "id": pid, "created_at": ts, "updated_at": ts, "payee": payee, "amount": minor,
                "currency": self.cfg.currency, "category": category, "description": description,
                "reason": reason, "status": status, "status_detail": rejection or "",
                "backend": self.backend.name, "idempotency_key": idempotency_key,
            })
            self.store.audit("agent", "payment_requested", pid, payee=payee, amount=minor,
                             currency=self.cfg.currency, category=category, description=description,
                             reason=reason, outcome=status, rejection=rejection)
        if auto:
            self.store.audit("system", "auto_approved", pid, limit=self.cfg.auto_approve_below)
            return self._execute(pid)
        p = self.store.payment(pid)
        out = self.view(p)
        if status == "pending_approval":
            out["next_step"] = (
                f"Waiting for the owner. Ask them to review and run: agentpay approve {pid}  "
                "(or agentpay deny). Do not retry or split this payment."
            )
        return out

    def get_payment(self, pid: str) -> dict:
        p = self.store.payment(pid)
        if not p:
            raise PaymentError(f"no payment {pid}")
        return self.view(p)

    def list_payments(self, status: str | None = None, limit: int = 20) -> list[dict]:
        return [self.view(p) for p in self.store.payments(status, min(limit, 100))]

    def cancel(self, pid: str, actor: str = "agent") -> dict:
        with self.store.lock:
            p = self.store.payment(pid)
            if not p:
                raise PaymentError(f"no payment {pid}")
            if p["status"] != "pending_approval":
                raise PaymentError(f"only pending payments can be cancelled (this one is {p['status']})")
            self.store.update_payment(pid, status="cancelled", status_detail=f"cancelled by {actor}")
            self.store.audit(actor, "payment_cancelled", pid)
        return self.get_payment(pid)

    # ---------------------------------------------------------- human side
    def approve(self, pid: str) -> dict:
        with self.store.lock:
            p = self.store.payment(pid)
            if not p:
                raise PaymentError(f"no payment {pid}")
            if p["status"] != "pending_approval":
                raise PaymentError(f"payment is {p['status']}, not pending approval")
            rejection = self._check(p["payee"], p["amount"], p["category"], exclude_id=pid)
            if rejection:
                self.store.update_payment(pid, status="rejected", status_detail=f"at approval: {rejection}")
                self.store.audit("human", "approval_blocked_by_policy", pid, rejection=rejection)
                raise PaymentError(f"cannot approve: {rejection}")
            self.store.update_payment(pid, status="approved")
            self.store.audit("human", "payment_approved", pid)
        return self._execute(pid)

    def deny(self, pid: str, note: str = "") -> dict:
        with self.store.lock:
            p = self.store.payment(pid)
            if not p or p["status"] != "pending_approval":
                raise PaymentError("only pending payments can be denied")
            self.store.update_payment(pid, status="denied", status_detail=note or "denied by owner")
            self.store.audit("human", "payment_denied", pid, note=note)
        return self.get_payment(pid)

    def set_frozen(self, on: bool) -> None:
        self.store.put("frozen", "1" if on else "0")
        self.store.audit("human", "kill_switch_on" if on else "kill_switch_off")

    # -------------------------------------------------------------- execute
    def _execute(self, pid: str) -> dict:
        p = self.store.payment(pid)
        assert p["status"] == "approved"
        try:
            ref, detail = self.backend.pay(p)
        except Exception as e:  # noqa: BLE001 - any failure must be recorded
            self.store.update_payment(pid, status="failed", status_detail=str(e)[:500])
            self.store.audit("system", "payment_failed", pid, error=str(e)[:500])
            return self.get_payment(pid)
        self.store.update_payment(pid, status="executed", backend_ref=ref, status_detail=detail)
        self.store.audit("system", "payment_executed", pid, reference=ref, detail=detail)
        return self.get_payment(pid)
