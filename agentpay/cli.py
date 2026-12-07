"""Owner's command line. Only a human at their own terminal should run this."""
from __future__ import annotations

import argparse
import getpass
import json
import sys

from .backends import BackendError, EvmBackend, create_wallet, wallet_address
from .config import Config, to_minor
from .engine import Engine, PaymentError


def _print(obj) -> None:
    print(json.dumps(obj, indent=2, default=str))


def _show_pending(p: dict) -> None:
    print(f"\n  {p['id']}  {p['amount_fmt']}  ->  {p['payee']}")
    print(f"  category:    {p['category']}")
    print(f"  description: {p['description']}")
    print(f"  agent says:  {p['reason']}")
    print(f"  requested:   {p['created_at']}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="agentpay", description="Owner controls for the AgentPay agent wallet")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="balance, budget left and backend")
    sub.add_parser("policy", help="show spending rules")
    sub.add_parser("pending", help="payments waiting for your approval")
    a = sub.add_parser("approve", help="approve and send a pending payment")
    a.add_argument("id")
    a.add_argument("-y", "--yes", action="store_true", help="skip the confirmation prompt")
    d = sub.add_parser("deny", help="deny a pending payment")
    d.add_argument("id")
    d.add_argument("--note", default="")
    l = sub.add_parser("list", help="recent payments")
    l.add_argument("--status")
    l.add_argument("-n", type=int, default=20)
    lg = sub.add_parser("log", help="audit log")
    lg.add_argument("-n", type=int, default=50)
    lg.add_argument("--verify", action="store_true", help="check the audit log has not been altered")
    sub.add_parser("freeze", help="kill switch: block all payments")
    sub.add_parser("unfreeze", help="turn the kill switch off")
    t = sub.add_parser("topup", help="(sandbox only) add simulated funds")
    t.add_argument("amount")
    w = sub.add_parser("wallet", help="the agent's own self-custodial wallet")
    w.add_argument("action", choices=["create", "address", "balance"])
    w.add_argument("--no-password", action="store_true", help="store the key unencrypted (testnet only)")
    args = ap.parse_args(argv)

    cfg = Config.load()

    if args.cmd == "wallet":
        if args.action == "create":
            pw = None
            if not args.no_password:
                pw = getpass.getpass("Password to encrypt the agent wallet: ")
                if pw != getpass.getpass("Repeat password: "):
                    print("passwords differ", file=sys.stderr)
                    return 1
            addr = create_wallet(cfg, pw)
            print(f"Agent wallet created: {addr}")
            print("Fund it from MetaMask with a SMALL amount of test USDC plus a little test ETH for gas.")
            print("Never import this key into MetaMask and never put your MetaMask seed phrase here.")
            return 0
        addr = wallet_address(cfg)
        if not addr:
            print("no agent wallet yet: run `agentpay wallet create`", file=sys.stderr)
            return 1
        if args.action == "address":
            print(addr)
            return 0
        b = EvmBackend(cfg, None)
        _print({"address": addr, "usdc": b.balance() / 100, "gas_eth": b.gas_balance_wei() / 1e18})
        return 0

    eng = Engine(cfg)
    try:
        if args.cmd == "status":
            _print(eng.budget())
        elif args.cmd == "policy":
            _print(eng.policy())
        elif args.cmd == "pending":
            rows = eng.store.payments("pending_approval", 100)
            if not rows:
                print("Nothing waiting for approval.")
            for p in rows:
                _show_pending({**p, "amount_fmt": eng.money(p["amount"])})
        elif args.cmd == "approve":
            p = eng.store.payment(args.id)
            if not p:
                raise PaymentError(f"no payment {args.id}")
            _show_pending({**p, "amount_fmt": eng.money(p["amount"])})
            if getattr(eng.backend, "mainnet", False):
                print("\n  !!! REAL MONEY on " + eng.backend.describe()["network"] + ". This cannot be undone. !!!")
                if input("\nType 'send real money' to confirm: ").strip().lower() != "send real money":
                    print("Not sent.")
                    return 1
            elif not args.yes and input("\nSend this payment? Type 'yes' to confirm: ").strip().lower() != "yes":
                print("Not sent.")
                return 1
            _print(eng.approve(args.id))
        elif args.cmd == "deny":
            _print(eng.deny(args.id, args.note))
        elif args.cmd == "list":
            _print(eng.list_payments(args.status, args.n))
        elif args.cmd == "log":
            if args.verify:
                ok, msg = eng.store.verify_audit()
                print(msg)
                return 0 if ok else 2
            for r in eng.store.audit_rows(args.n):
                print(f"{r['seq']:>5} {r['ts']} {r['actor']:<6} {r['event']:<26} {r['payment_id'] or '':<17} {r['data']}")
        elif args.cmd == "freeze":
            eng.set_frozen(True)
            print("Kill switch ON: all payments are blocked.")
        elif args.cmd == "unfreeze":
            eng.set_frozen(False)
            print("Kill switch off.")
        elif args.cmd == "topup":
            if eng.backend.name != "sandbox":
                print("topup only works for the sandbox; fund the real agent wallet from MetaMask", file=sys.stderr)
                return 1
            new = eng.backend.top_up(to_minor(args.amount))
            eng.store.audit("human", "sandbox_topup", None, amount=to_minor(args.amount))
            print(f"Sandbox balance: {eng.money(new)}")
    except (PaymentError, BackendError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
