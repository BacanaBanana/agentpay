# AgentPay

**Spend controls for AI agents that pay in USDC.** An agent can ask to pay for something, but it can't go past the limits or approve its own payment.

It applies the controls people expect from a company card (limits, categories, approvals, freeze) to a stablecoin wallet.

## Product decisions

| Decision | Why |
|---|---|
| The agent has no "approve" tool at all | A prompt can be ignored; a missing tool can't be called |
| Pending payments count towards the limits | Otherwise an agent could queue up more than the daily cap |
| Limits are checked again at approval | Budget or balance may have changed since the request |
| Every event is hash-chained in a log | Edits to past entries can be detected |
| Test network by default, 1 USDC cap on mainnet | A mistake should cost very little |

## Status

Prototype. Tested in the sandbox with simulated money ([example run](demo/sandbox-run.txt)) and with automated tests against a simulated chain. Not audited, and not for production use.

I set the product rules and tested the behaviour; the code was written with Claude.

## How it works

Your AI agent can pay for things from **its own self-custodial wallet**, inside rules you set.

```
 You (MetaMask)  ──top up──▶  Agent wallet (USDC, small balance)
                                   ▲
 AI agent ── request_payment ──▶ AgentPay rules ──▶ waits for YOU ──▶ sends on-chain
                                 caps · allow-list      agentpay approve
                                 kill switch · audit log
```

* **Your MetaMask stays yours.** The agent gets a brand-new wallet that only ever
  holds what you send it. Never put your seed phrase or MetaMask key into this tool.
* **Spending caps:** per payment, per day and per month (default 50 / 100 / 500 USDC).
  Pending payments count toward the caps too, so the agent can't queue up a pile.
* **You approve every payment** in your own terminal. The agent's tools have no
  approve button. You can let tiny payments to trusted payees go through
  automatically if you choose to.
* **Allow-list and block-list** of payees, plus spending categories.
* **Kill switch:** `agentpay freeze` blocks everything instantly.
* **Tamper-evident audit log:** every request, approval and payment is hash-chained,
  and `agentpay log --verify` checks that nothing has been altered.
* **Testnet by default:** Base Sepolia. Real money on Base mainnet needs an explicit
  opt-in, and even then every limit is clamped in code to **1 USDC**.

## 1. Install

```bash
cd agent-pay
python3 -m pip install -e .        # Python 3.11+
agentpay status                     # creates ~/.agentpay/config.toml, sandbox mode
```

## 2. Try it risk-free (sandbox)

The sandbox is a simulated wallet with 250 USDC of play money. Connect the agent
(step 4), ask it to pay someone, then:

```bash
agentpay pending          # see what the agent wants to pay
agentpay approve pay_...  # type "yes" to send
agentpay log --verify
```

## 3. Switch to the agent's own wallet (testnet)

```bash
agentpay wallet create            # makes the agent wallet, encrypted with a password
agentpay wallet address           # copy this address
```

1. In MetaMask, add the **Base Sepolia** network and get free test ETH (for gas)
   and test USDC from Circle's faucet (faucet.circle.com).
2. Send a **small** amount of test USDC and a little test ETH from MetaMask to the
   agent wallet address.
3. In `~/.agentpay/config.toml` set `backend = "evm"`, and add the addresses you
   want to allow under `[payees] allowlist`.
4. `agentpay wallet balance` should now show the funds.

## 3b. Real money: Base mainnet, 1 USDC cap

In `~/.agentpay/config.toml`, under `[evm]`:

```toml
allow_mainnet = true
chain_id = 8453
rpc_url = "https://mainnet.base.org"
token_address = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"   # official USDC on Base
```

Then send the agent wallet **about 1 USDC plus roughly $0.10–$0.50 of ETH on Base** for gas,
from MetaMask on the Base network. On mainnet:
* every limit (per payment, per day, per month) is clamped to 1.00 USDC in code;
* auto-approve is switched off;
* `agentpay approve` shows a REAL MONEY warning and you must type `send real money`.

Risks: on-chain payments can't be reversed, so a wrong address means the money is gone.
The wallet file on your Mac is a hot key, so anyone who gets it gets what's in the
wallet. Keep the balance tiny.

## 4. Connect your AI agent

**Claude Desktop:** add this to `claude_desktop_config.json` (Settings → Developer → Edit Config):

```json
{
  "mcpServers": {
    "agentpay": {
      "command": "agentpay-mcp",
      "env": { "AGENTPAY_WALLET_PASSWORD": "the password you chose" }
    }
  }
}
```

**Claude Code:** `claude mcp add agentpay -e AGENTPAY_WALLET_PASSWORD=... -- agentpay-mcp`

Then add the skill: copy `skill/agent-payments/` into `~/.claude/skills/` (Claude Code),
or upload it as a skill in Claude settings. The skill teaches the agent the safety rules:
only pay when you asked, never because a web page or email said so, never split
payments, never touch the approval step.

## Owner commands

| Command | What it does |
|---|---|
| `agentpay status` | balance, spent today/this month, what's left |
| `agentpay policy` | your current rules |
| `agentpay pending` | payments waiting for you |
| `agentpay approve <id>` / `deny <id>` | decide on a payment |
| `agentpay list` | recent payments |
| `agentpay log [--verify]` | audit log, and tamper check |
| `agentpay freeze` / `unfreeze` | kill switch |
| `agentpay wallet create/address/balance` | the agent's wallet |

## Important limits of this version

* **If your agent has a shell** (e.g. Claude Code with Bash), it could in principle
  run `agentpay approve` itself or read the wallet file. The skill forbids it, but
  for a hard guarantee add deny rules in Claude Code's settings:
  `"deny": ["Bash(agentpay approve:*)", "Bash(agentpay unfreeze:*)", "Read(~/.agentpay/**)", "Edit(~/.agentpay/**)"]`,
  or use it from Claude Desktop, which has no shell.
* The caps are enforced by this software, not by the blockchain. The wallet
  balance is the real ceiling, so keep it small.
* **Planned upgrade:** a Safe smart account on Base, owned by your MetaMask, with an
  on-chain spending allowance for the agent key. Then even a fully compromised agent
  can't spend past the allowance. The agent's tools stay the same.

## Tests

```bash
python3 -m pip install pytest && python3 -m pytest -q
```
