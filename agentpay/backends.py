"""Payment backends: where money actually moves.

* SandboxBackend - a simulated wallet. No network, no real money.
* EvmBackend     - the agent's own self-custodial wallet sending an ERC-20
                   stablecoin (USDC) on an EVM TESTNET. Mainnets are refused.

Backends only move money. Every rule (limits, approval, allow-lists) is
enforced by the engine before a backend is ever called.
"""
from __future__ import annotations

import json
import os
import stat
import time
import urllib.request
from pathlib import Path

from .config import Config
from .store import Store


class BackendError(Exception):
    pass


class SandboxBackend:
    name = "sandbox"

    def __init__(self, cfg: Config, store: Store):
        self.cfg, self.store = cfg, store
        if store.get("sandbox_balance") is None:
            store.put("sandbox_balance", str(cfg.sandbox_starting_balance))

    def describe(self) -> dict:
        return {"backend": "sandbox", "network": "simulated", "real_money": False}

    def validate_payee(self, payee: str) -> str:
        payee = payee.strip()
        if not payee or len(payee) > 120:
            raise BackendError("payee must be a non-empty name of at most 120 characters")
        return payee

    def balance(self) -> int:
        return int(self.store.get("sandbox_balance", "0"))

    def top_up(self, minor: int) -> int:
        new = self.balance() + minor
        self.store.put("sandbox_balance", str(new))
        return new

    def pay(self, payment: dict) -> tuple[str, str]:
        bal = self.balance()
        if payment["amount"] > bal:
            raise BackendError("insufficient sandbox balance")
        self.store.put("sandbox_balance", str(bal - payment["amount"]))
        return f"sandbox_tx_{payment['id']}", "simulated payment completed"


# --------------------------------------------------------------------------
# EVM (self-custodial agent wallet)
# --------------------------------------------------------------------------

TESTNETS = {
    84532: ("Base Sepolia", "https://sepolia.basescan.org/tx/"),
    11155111: ("Ethereum Sepolia", "https://sepolia.etherscan.io/tx/"),
}

# Real-money networks. Only usable with `allow_mainnet = true` in config, and
# then every limit is clamped to MAINNET_HARD_CAP, which can only be raised by
# editing this file. That way a config edit alone can never unlock big spends.
MAINNETS = {
    8453: ("Base (REAL MONEY)", "https://basescan.org/tx/"),
}
MAINNET_TOKENS = {8453: "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"}  # Circle USDC on Base
MAINNET_HARD_CAP = 100  # minor units: 1.00 USDC per payment, per day and per month
NETWORKS = {**TESTNETS, **MAINNETS}

ERC20_TRANSFER = "a9059cbb"
ERC20_BALANCE_OF = "70a08231"


def wallet_path(cfg: Config) -> Path:
    return cfg.home / "agent_wallet.json"


def create_wallet(cfg: Config, password: str | None) -> str:
    """Generate a brand-new wallet that belongs to the agent only."""
    from eth_account import Account

    path = wallet_path(cfg)
    if path.exists():
        raise BackendError(f"a wallet already exists at {path}; refusing to overwrite it")
    acct = Account.create()
    if password:
        blob = {"encrypted": True, "keystore": Account.encrypt(acct.key, password)}
    else:
        blob = {"encrypted": False, "private_key": acct.key.hex()}
    blob["address"] = acct.address
    cfg.home.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, stat.S_IRUSR | stat.S_IWUSR)
    with os.fdopen(fd, "w") as f:
        json.dump(blob, f)
    return acct.address


def load_wallet(cfg: Config):
    from eth_account import Account

    path = wallet_path(cfg)
    if not path.exists():
        raise BackendError("no agent wallet yet; the human must run `agentpay wallet create`")
    blob = json.loads(path.read_text())
    if blob.get("encrypted"):
        pw = os.environ.get("AGENTPAY_WALLET_PASSWORD")
        if not pw:
            raise BackendError("wallet is encrypted; set AGENTPAY_WALLET_PASSWORD for the payment process")
        return Account.from_key(Account.decrypt(blob["keystore"], pw))
    return Account.from_key(blob["private_key"])


def wallet_address(cfg: Config) -> str | None:
    path = wallet_path(cfg)
    return json.loads(path.read_text())["address"] if path.exists() else None


class EvmBackend:
    name = "evm"

    def __init__(self, cfg: Config, store: Store, rpc=None):
        self.mainnet = cfg.evm_chain_id in MAINNETS
        if self.mainnet:
            if not cfg.allow_mainnet:
                raise BackendError(
                    f"chain {cfg.evm_chain_id} is a REAL-MONEY network; set allow_mainnet = true under [evm] to opt in"
                )
            if cfg.evm_token_address.lower() != MAINNET_TOKENS[cfg.evm_chain_id].lower():
                raise BackendError("on mainnet the token must be the official USDC contract")
            cfg.per_transaction = min(cfg.per_transaction, MAINNET_HARD_CAP)
            cfg.daily = min(cfg.daily, MAINNET_HARD_CAP)
            cfg.monthly = min(cfg.monthly, MAINNET_HARD_CAP)
            cfg.auto_approve_below = 0  # every real-money payment needs the owner
        elif cfg.evm_chain_id not in TESTNETS:
            raise BackendError(
                f"chain {cfg.evm_chain_id} is not allowed; allowed: "
                + ", ".join(f"{k} ({v[0]})" for k, v in NETWORKS.items())
            )
        self.cfg, self.store = cfg, store
        self._rpc = rpc or self._http_rpc
        self._chain_checked = False

    # ---- JSON-RPC ----
    def _http_rpc(self, method: str, params: list):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        req = urllib.request.Request(self.cfg.evm_rpc_url, body, {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            out = json.loads(r.read())
        if "error" in out:
            raise BackendError(f"RPC {method} failed: {out['error']}")
        return out["result"]

    def _check_chain(self):
        if not self._chain_checked:
            actual = int(self._rpc("eth_chainId", []), 16)
            if actual != self.cfg.evm_chain_id:
                raise BackendError(f"RPC is on chain {actual}, expected {self.cfg.evm_chain_id}")
            self._chain_checked = True

    def _units(self, minor: int) -> int:
        return minor * 10 ** (self.cfg.evm_token_decimals - 2)

    # ---- backend interface ----
    def describe(self) -> dict:
        net, _ = NETWORKS[self.cfg.evm_chain_id]
        return {
            "backend": "evm",
            "network": net,
            "chain_id": self.cfg.evm_chain_id,
            "token": self.cfg.evm_token_address,
            "agent_wallet": wallet_address(self.cfg),
            "real_money": self.mainnet,
        }

    def validate_payee(self, payee: str) -> str:
        from eth_utils import is_address, to_checksum_address

        payee = payee.strip()
        if not is_address(payee):
            raise BackendError("payee must be a 0x wallet address for the evm backend")
        if payee != payee.lower() and payee != to_checksum_address(payee):
            raise BackendError("payee address has a bad checksum; it may have been mistyped")
        addr = to_checksum_address(payee)
        if int(addr, 16) == 0:
            raise BackendError("refusing to pay the zero address")
        if addr.lower() == self.cfg.evm_token_address.lower():
            raise BackendError("refusing to send tokens to the token contract itself")
        return addr

    def balance(self) -> int:
        addr = wallet_address(self.cfg)
        if not addr:
            raise BackendError("no agent wallet yet; the human must run `agentpay wallet create`")
        self._check_chain()
        data = "0x" + ERC20_BALANCE_OF + addr[2:].lower().rjust(64, "0")
        raw = int(self._rpc("eth_call", [{"to": self.cfg.evm_token_address, "data": data}, "latest"]), 16)
        return raw // 10 ** (self.cfg.evm_token_decimals - 2)

    def gas_balance_wei(self) -> int:
        return int(self._rpc("eth_getBalance", [wallet_address(self.cfg), "latest"]), 16)

    def pay(self, payment: dict) -> tuple[str, str]:
        acct = load_wallet(self.cfg)
        self._check_chain()
        to = self.validate_payee(payment["payee"])
        data = (
            "0x" + ERC20_TRANSFER
            + to[2:].lower().rjust(64, "0")
            + hex(self._units(payment["amount"]))[2:].rjust(64, "0")
        )
        nonce = int(self._rpc("eth_getTransactionCount", [acct.address, "pending"]), 16)
        base = int(self._rpc("eth_getBlockByNumber", ["latest", False])["baseFeePerGas"], 16)
        tip = int(self._rpc("eth_maxPriorityFeePerGas", []), 16)
        gas = int(self._rpc("eth_estimateGas", [{"from": acct.address, "to": self.cfg.evm_token_address, "data": data}]), 16)
        tx = {
            "type": 2,
            "chainId": self.cfg.evm_chain_id,
            "nonce": nonce,
            "to": self.cfg.evm_token_address,
            "value": 0,
            "data": data,
            "gas": int(gas * 1.2),
            "maxPriorityFeePerGas": tip,
            "maxFeePerGas": base * 2 + tip,
        }
        signed = acct.sign_transaction(tx)
        raw = getattr(signed, "raw_transaction", None) or signed.rawTransaction
        tx_hash = self._rpc("eth_sendRawTransaction", ["0x" + raw.hex().removeprefix("0x")])
        explorer = NETWORKS[self.cfg.evm_chain_id][1] + tx_hash
        for _ in range(30):
            receipt = self._rpc("eth_getTransactionReceipt", [tx_hash])
            if receipt:
                if int(receipt["status"], 16) != 1:
                    raise BackendError(f"transaction reverted: {explorer}")
                return tx_hash, f"confirmed on-chain: {explorer}"
            time.sleep(2)
        return tx_hash, f"submitted, not yet confirmed: {explorer}"


def make_backend(cfg: Config, store: Store):
    if cfg.backend == "sandbox":
        return SandboxBackend(cfg, store)
    if cfg.backend == "evm":
        return EvmBackend(cfg, store)
    raise BackendError(f"unknown backend {cfg.backend!r}")
