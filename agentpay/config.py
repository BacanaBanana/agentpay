"""Configuration loading for AgentPay.

Config lives in $AGENTPAY_HOME/config.toml (default ~/.agentpay/config.toml).
Every limit is in *minor units* (pence/cents) internally, but the TOML file
uses normal decimal amounts so it is easy for a human to read and edit.
"""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

DEFAULT_CONFIG = """\
# AgentPay configuration. Amounts are in normal units (e.g. 25.00 = 25 USDC).

# "sandbox" = simulated wallet, no real money, nothing to set up.
# "evm"     = the agent's OWN self-custodial wallet paying USDC on a TESTNET.
#             Create it with `agentpay wallet create`. Never use your main wallet.
backend = "sandbox"
currency = "USDC"

[limits]
per_transaction = 50.00     # largest single payment the agent may request
daily = 100.00              # total the agent may spend per calendar day (UTC)
monthly = 500.00            # total per calendar month (UTC)

[approval]
# Payments at or below this amount, to an allow-listed payee, run without
# asking you. 0 means EVERY payment needs your approval (recommended start).
auto_approve_below = 0.00

[payees]
# If non-empty, the agent may ONLY pay these payees (exact, case-insensitive).
# With the evm backend these are 0x wallet addresses.
allowlist = []
# The agent may never pay these payees.
blocklist = []

[categories]
# If non-empty, the agent may only use these spending categories.
allowed = ["software", "subscriptions", "travel", "office", "food", "other"]

[sandbox]
starting_balance = 250.00

[evm]
# Testnets: Base Sepolia (84532, default) and Ethereum Sepolia (11155111).
# REAL MONEY: Base mainnet (8453) needs allow_mainnet = true, rpc_url
# "https://mainnet.base.org" and token_address
# "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913". All limits are then clamped
# to 1.00 USDC and every payment needs your approval.
allow_mainnet = false
rpc_url = "https://sepolia.base.org"
chain_id = 84532
# Circle's test USDC on Base Sepolia.
token_address = "0x036CbD53842c5426634e7929541eC2318f3dCF7e"
token_decimals = 6
"""


def to_minor(amount: str | float | int | Decimal) -> int:
    """Convert a decimal amount (e.g. "12.50") to minor units (1250)."""
    d = Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return int(d * 100)


def fmt(minor: int, currency: str) -> str:
    symbol = {"GBP": "£", "USD": "$", "EUR": "€"}.get(currency.upper(), "")
    sign = "-" if minor < 0 else ""
    minor = abs(minor)
    body = f"{minor // 100}.{minor % 100:02d}"
    return f"{sign}{symbol}{body}" if symbol else f"{sign}{body} {currency.upper()}"


def home() -> Path:
    return Path(os.environ.get("AGENTPAY_HOME", Path.home() / ".agentpay")).expanduser()


@dataclass
class Config:
    backend: str = "sandbox"
    currency: str = "USDC"
    per_transaction: int = 5000
    daily: int = 10000
    monthly: int = 50000
    auto_approve_below: int = 0
    allowlist: list[str] = field(default_factory=list)
    blocklist: list[str] = field(default_factory=list)
    allowed_categories: list[str] = field(default_factory=list)
    sandbox_starting_balance: int = 25000
    evm_rpc_url: str = "https://sepolia.base.org"
    evm_chain_id: int = 84532
    evm_token_address: str = "0x036CbD53842c5426634e7929541eC2318f3dCF7e"
    evm_token_decimals: int = 6
    allow_mainnet: bool = False
    home: Path = field(default_factory=home)

    @classmethod
    def load(cls, path: Path | None = None) -> "Config":
        h = home()
        path = path or h / "config.toml"
        if not path.exists():
            h.mkdir(parents=True, exist_ok=True)
            path.write_text(DEFAULT_CONFIG)
        raw = tomllib.loads(path.read_text())
        limits = raw.get("limits", {})
        return cls(
            backend=raw.get("backend", "sandbox"),
            currency=raw.get("currency", "USDC").upper(),
            per_transaction=to_minor(limits.get("per_transaction", 50)),
            daily=to_minor(limits.get("daily", 100)),
            monthly=to_minor(limits.get("monthly", 500)),
            auto_approve_below=to_minor(raw.get("approval", {}).get("auto_approve_below", 0)),
            allowlist=[p.lower() for p in raw.get("payees", {}).get("allowlist", [])],
            blocklist=[p.lower() for p in raw.get("payees", {}).get("blocklist", [])],
            allowed_categories=[c.lower() for c in raw.get("categories", {}).get("allowed", [])],
            sandbox_starting_balance=to_minor(raw.get("sandbox", {}).get("starting_balance", 250)),
            evm_rpc_url=raw.get("evm", {}).get("rpc_url", "https://sepolia.base.org"),
            evm_chain_id=int(raw.get("evm", {}).get("chain_id", 84532)),
            evm_token_address=raw.get("evm", {}).get("token_address", "0x036CbD53842c5426634e7929541eC2318f3dCF7e"),
            evm_token_decimals=int(raw.get("evm", {}).get("token_decimals", 6)),
            allow_mainnet=raw.get("evm", {}).get("allow_mainnet", False) is True,
            home=h,
        )
