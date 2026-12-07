import os
import sqlite3

import pytest

from agentpay.backends import BackendError, EvmBackend, create_wallet
from agentpay.config import Config
from agentpay.engine import Engine, PaymentError


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTPAY_HOME", str(tmp_path))
    return tmp_path


@pytest.fixture
def eng(home):
    return Engine(Config.load())


def req(e, amount="10", payee="Acme Ltd", **kw):
    return e.request_payment(payee, amount, kw.pop("description", "test item"), kw.pop("reason", "owner asked"), **kw)


def test_default_requires_approval_and_agent_cannot_bypass(eng):
    p = req(eng)
    assert p["status"] == "pending_approval"
    assert eng.backend.balance() == 25000  # nothing moved yet
    done = eng.approve(p["id"])
    assert done["status"] == "executed"
    assert eng.backend.balance() == 24000


def test_mcp_has_no_approve_tool():
    import agentpay.mcp_server as m
    names = {n for n in dir(m) if not n.startswith("_")}
    assert "approve" not in names and "approve_payment" not in names


def test_per_transaction_limit(eng):
    assert req(eng, "50.01")["status"] == "rejected"
    assert req(eng, "50.00")["status"] == "pending_approval"


def test_daily_limit_counts_pending(eng):
    for _ in range(2):
        assert req(eng, "50")["status"] == "pending_approval"
    p = req(eng, "0.01")
    assert p["status"] == "rejected" and "daily limit" in p["detail"]


def test_cancelled_frees_budget(eng):
    a, b = req(eng, "50"), req(eng, "50")
    eng.cancel(a["id"])
    assert req(eng, "50")["status"] == "pending_approval"


def test_balance_check(eng):
    eng.backend.store.put("sandbox_balance", "500")
    assert "balance" in req(eng, "10")["detail"]


def test_kill_switch_blocks_request_and_approval(eng):
    p = req(eng)
    eng.set_frozen(True)
    assert req(eng)["status"] == "rejected"
    with pytest.raises(PaymentError):
        eng.approve(p["id"])
    eng.set_frozen(False)


def test_allowlist_and_blocklist(home):
    (home / "config.toml").write_text('[payees]\nallowlist=["Good Co"]\nblocklist=["evil"]\n')
    e = Engine(Config.load())
    assert req(e, payee="good co")["status"] == "pending_approval"
    assert "allowlist" in req(e, payee="Other")["detail"]


def test_auto_approve_only_small_and_allowlisted(home):
    (home / "config.toml").write_text('[approval]\nauto_approve_below=5\n[payees]\nallowlist=["Coffee"]\n')
    e = Engine(Config.load())
    assert req(e, "4.50", payee="Coffee")["status"] == "executed"
    assert req(e, "5.50", payee="Coffee")["status"] == "pending_approval"


def test_idempotency(eng):
    a = req(eng, idempotency_key="k1")
    b = req(eng, idempotency_key="k1")
    assert a["id"] == b["id"] and len(eng.list_payments()) == 1


def test_bad_amount_and_category(eng):
    with pytest.raises(PaymentError):
        req(eng, "lots")
    assert req(eng, category="gambling")["status"] == "rejected"


def test_deny(eng):
    p = req(eng)
    assert eng.deny(p["id"], "no thanks")["status"] == "denied"
    with pytest.raises(PaymentError):
        eng.approve(p["id"])


def test_audit_log_is_tamper_evident(eng):
    p = req(eng)
    eng.approve(p["id"])
    ok, _ = eng.store.verify_audit()
    assert ok
    db = sqlite3.connect(eng.cfg.home / "agentpay.db")
    db.execute("UPDATE audit SET data=replace(data,'1000','1') WHERE event='payment_requested'")
    db.commit()
    ok, msg = eng.store.verify_audit()
    assert not ok, msg


# ----------------------------------------------------------------- EVM backend

ADDR = "0x52908400098527886E0F7030069857D2E4169EE7"


def evm_cfg(home):
    (home / "config.toml").write_text('backend="evm"\ncurrency="USDC"\n')
    return Config.load()


def test_evm_refuses_mainnet_without_opt_in(home):
    cfg = evm_cfg(home)
    cfg.evm_chain_id = 8453  # Base mainnet
    with pytest.raises(BackendError):
        EvmBackend(cfg, None)
    cfg.evm_chain_id = 1  # Ethereum mainnet is never allowed
    cfg.allow_mainnet = True
    with pytest.raises(BackendError):
        EvmBackend(cfg, None)


MAINNET_TOML = (
    'backend="evm"\ncurrency="USDC"\n[limits]\nper_transaction=500\ndaily=1000\nmonthly=5000\n'
    '[approval]\nauto_approve_below=50\n[payees]\nallowlist=["%s"]\n'
    '[evm]\nallow_mainnet=true\nchain_id=8453\nrpc_url="https://mainnet.base.org"\n'
    'token_address="0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"\n'
)


def test_mainnet_opt_in_clamps_everything_to_one_usdc(home):
    (home / "config.toml").write_text(MAINNET_TOML % ADDR)
    cfg = Config.load()
    create_wallet(cfg, password=None)
    chain = FakeChain(chain_id=8453)
    e = Engine(cfg, backend=EvmBackend(cfg, None, rpc=chain))
    e.backend.store = e.store
    assert e.budget()["real_money"] is True
    assert e.request_payment(ADDR, "1.01", "x", "y")["status"] == "rejected"
    p = e.request_payment(ADDR, "0.50", "x", "y")
    assert p["status"] == "pending_approval"  # auto-approve is forced off
    assert e.request_payment(ADDR, "0.51", "x", "y")["status"] == "rejected"  # daily cap 1.00
    done = e.approve(p["id"])
    assert done["status"] == "executed" and "https://basescan.org/tx/" in done["detail"]


def test_mainnet_wrong_token_refused(home):
    (home / "config.toml").write_text((MAINNET_TOML % ADDR).replace("0x8335", "0x1111"))
    with pytest.raises(BackendError):
        EvmBackend(Config.load(), None)


def test_evm_payee_validation(home):
    b = EvmBackend(evm_cfg(home), None, rpc=lambda m, p: None)
    assert b.validate_payee(ADDR.lower()) == ADDR
    with pytest.raises(BackendError):
        b.validate_payee("Acme Ltd")
    with pytest.raises(BackendError):
        b.validate_payee(ADDR[:-1] + "e")  # bad checksum
    with pytest.raises(BackendError):
        b.validate_payee("0x" + "0" * 40)


class FakeChain:
    def __init__(self, chain_id=84532, balance_units=100 * 10**6):
        self.chain_id, self.balance_units, self.sent = chain_id, balance_units, []

    def __call__(self, method, params):
        if method == "eth_chainId":
            return hex(self.chain_id)
        if method == "eth_call":
            return hex(self.balance_units)
        if method == "eth_getTransactionCount":
            return "0x0"
        if method == "eth_getBlockByNumber":
            return {"baseFeePerGas": hex(10**7)}
        if method == "eth_maxPriorityFeePerGas":
            return hex(10**6)
        if method == "eth_estimateGas":
            return hex(50000)
        if method == "eth_sendRawTransaction":
            self.sent.append(params[0])
            return "0x" + "ab" * 32
        if method == "eth_getTransactionReceipt":
            return {"status": "0x1"}
        raise AssertionError(method)


def test_evm_end_to_end_signs_correct_transfer(home):
    from eth_account import Account
    from eth_account.typed_transactions import TypedTransaction

    cfg = evm_cfg(home)
    agent_addr = create_wallet(cfg, password=None)
    assert oct(os.stat(home / "agent_wallet.json").st_mode)[-3:] == "600"
    chain = FakeChain()
    e = Engine(cfg, backend=EvmBackend(cfg, None, rpc=chain))
    e.backend.store = e.store
    p = e.request_payment(ADDR, "12.34", "API credits", "owner asked for credits", "software")
    assert p["status"] == "pending_approval"
    done = e.approve(p["id"])
    assert done["status"] == "executed" and "basescan" in done["detail"]

    raw = bytes.fromhex(chain.sent[0][2:])
    assert Account.recover_transaction(raw) == agent_addr
    from hexbytes import HexBytes
    tx = TypedTransaction.from_bytes(HexBytes(raw)).as_dict()
    assert tx["chainId"] == 84532
    h = lambda v: (v.hex() if isinstance(v, bytes) else v).lower().removeprefix("0x")
    assert h(tx["to"]) == cfg.evm_token_address.lower()[2:]
    data = h(tx["data"])
    assert data.startswith("a9059cbb")
    assert data[8 + 24:72].lower() == ADDR[2:].lower()
    assert int(data[72:], 16) == 12_340_000  # 12.34 USDC, 6 decimals


def test_evm_refuses_rpc_on_wrong_chain(home):
    cfg = evm_cfg(home)
    create_wallet(cfg, password=None)
    e = Engine(cfg, backend=EvmBackend(cfg, None, rpc=FakeChain(chain_id=8453)))
    p = e.request_payment(ADDR, "1", "x", "y")
    assert p["status"] == "rejected"


def test_wallet_never_overwritten(home):
    cfg = evm_cfg(home)
    create_wallet(cfg, password=None)
    with pytest.raises(BackendError):
        create_wallet(cfg, password=None)


def test_encrypted_wallet(home, monkeypatch):
    from agentpay.backends import load_wallet
    cfg = evm_cfg(home)
    addr = create_wallet(cfg, password="pw")
    with pytest.raises(BackendError):
        load_wallet(cfg)
    monkeypatch.setenv("AGENTPAY_WALLET_PASSWORD", "pw")
    assert load_wallet(cfg).address == addr
