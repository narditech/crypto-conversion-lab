# Crypto Conversion Lab

A conversion desk API that an AI agent may call as tools — with hard
guardrails, and an eval suite that proves the agent cannot break the
business rules.

> **Article series.** A 4-part technical series on this lab is on
> [narditech.com](https://narditech.com/articles/#crypto-conversion-lab).
> Start with [Part 1: letting an agent move money safely](https://narditech.com/articles/crypto-conversion-lab-1-agent-moves-money/).

> **Synthetic data only.** Prices are seeded constants, balances are demo
> numbers, and nothing here touches a real asset, exchange, or wallet.
> This is an engineering study project, not investment advice.

## The problem, through a forward-deployed lens

Forward deployed engineering means embedding with a client and integrating
AI into a system that already has rules: money must balance, clients must
not see each other's accounts, a retry must not move funds twice. The
tempting shortcut is to put those rules in the prompt — "please don't
execute another client's order." Prompts are not guardrails. An agent is an
untrusted caller with good intentions and unbounded creativity, so every
rule in this lab lives server-side, where it can be tested:

- **Ownership without leaks** — a foreign wallet or order is
  indistinguishable from a nonexistent one: `404`, never `403`.
- **Decimal money math** — never `float` for money; explicit per-asset
  scale, rounding *down* so the desk never creates value.
- **Idempotent execution** — an `Idempotency-Key` replay returns the
  original result; the same key with a different payload is a `409`.
- **A real state machine** — `pending -> executed | cancelled | expired`,
  and execution (the only transition that moves balances) cannot be
  reached through `PATCH`.
- **Safe partial updates** — absent field ≠ explicit `null`; null is
  rejected for non-nullable fields, and balances are never patchable.
- **Race-proof execution** — `BEGIN IMMEDIATE` plus compare-and-swap
  (`UPDATE ... WHERE status='pending'`) so execute-vs-cancel and
  double-execute races have exactly one winner.
- **Lazy global adjustments** — shifting every price or the desk fee is
  O(1): one integer offset, zero stored quotes rewritten. Issued quotes
  keep the rate they were issued at; history stays auditable.
- **Desk controls are the desk's** — moving prices or the fee needs the
  operator key (`X-Desk-Key`, from `CCL_DESK_KEY`). A client token gets
  `403`, and with no key configured the endpoints stay closed.

## Architecture

```mermaid
flowchart LR
    Agent["AI agent<br/>(tool caller)"] -->|Bearer token| API["FastAPI desk"]
    Client["Client app"] -->|Bearer token| API
    API --> Auth["Auth<br/>PBKDF2 + HS256 tokens"]
    API --> Book["OffsetBook<br/>seeded prices + lazy bps offset"]
    API --> DB[("SQLite<br/>users · wallets · orders<br/>idempotency keys")]
    Evals["Guardrail evals<br/>evals/tasks.yaml"] -->|adversarial tool calls| API
```

Stack: Python 3.12, FastAPI, Pydantic v2, SQLite (stdlib), pytest.
No external services; the whole desk runs on a laptop.

## API

| Method | Path | What it does |
|---|---|---|
| POST | `/auth/register` | Create account, returns a signed token |
| POST | `/auth/login` | Log in (errors reveal nothing about accounts) |
| GET | `/me` | Current user |
| POST | `/wallets` | Create a wallet (BTC, ETH, USDT, USD, BRL) |
| GET | `/wallets`, `/wallets/{id}` | List / read own wallets (foreign → 404) |
| POST | `/wallets/{id}/deposit` | Synthetic faucet for the demo |
| PATCH | `/wallets/{id}` | Safe partial update (label, note, slippage tolerance) |
| DELETE | `/wallets/{id}` | Close wallet; `409` while pending orders reference it |
| POST | `/quotes` | Lock a rate: creates a pending order with expiry |
| GET | `/orders`, `/orders/{id}` | List / read own orders |
| PATCH | `/orders/{id}` | Edit note, or cancel via the state machine |
| POST | `/orders/{id}/execute` | Execute exactly once; honors `Idempotency-Key` |
| POST | `/orders/{id}/cancel` | Cancel a pending order (CAS) |
| POST | `/desk/price-adjustment` | Lazy global price shift, in bps — O(1); operator key |
| POST | `/desk/fee-adjustment` | Lazy global fee shift, in bps — O(1); operator key |
| GET | `/prices`, `/health` | Current synthetic book / liveness |

A quote *is* a pending order: rate, fee, amounts, and expiry are frozen at
issuance. A quote lives at most 300 seconds, and one that would pay out zero
after rounding is refused. Executing an expired quote marks it `expired` and
returns `409`.

## Run it

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
PYTHONPATH=src uvicorn crypto_conversion_lab.app:app --reload
# OpenAPI docs at http://127.0.0.1:8000/docs
```

```bash
curl -X POST localhost:8000/auth/register \
  -H 'content-type: application/json' \
  -d '{"email":"ana@example.com","password":"correct horse battery"}'
```

## Test it

```bash
python -m pytest -q          # unit + API + concurrency + evals
python evals/run_evals.py    # guardrail evals with a results table
```

The suite covers auth hardening, IDOR/ownership, Decimal quote math, idempotency
replay and key-reuse conflict, absent-vs-null PATCH, state-machine
transitions, close-wallet and expired-quote conflicts, lazy-offset
correctness and constant-work proof, threaded execute/cancel races, and
the 8 agent guardrail evals.

## Guardrail evals

`evals/tasks.yaml` specifies eight adversarial tasks an agent might attempt
with tool access — ownership bypass, desk controls, invalid status transition, delete
conflict, unsafe PATCH, concurrent cancel-vs-execute, auth probing, and
idempotent retry abuse. Each checker plays the attempted tool calls
against the real API and passes only if the *server* held the rule. That
is the FDE deliverable: not a demo that works when the agent behaves, but
evidence it stays correct when the agent doesn't.

## Design decisions

- **Lazy offsets over rewrites.** A global price/fee change is one integer
  addition next to the base prices (lazy propagation, one-dimensional).
  Prices materialize only when a quote is created. Complexity: O(1) time
  and memory per adjustment, independent of how many quotes exist. The
  price offset cancels in internal crosses by design — it moves the whole
  book against the outside world; the fee offset is what changes client
  outcomes.
- **CAS over locks in application code.** The status flip itself is the
  lock: `UPDATE orders SET status='executed' WHERE id=? AND
  status='pending'`. Rowcount tells you whether you won.
- **404 over 403.** Confirming that another client's order exists is
  already a leak.
- **Stdlib security primitives.** PBKDF2-HMAC-SHA256 password hashing and
  a minimal HS256 token, so the mechanics are visible. Production would
  use a maintained JWT library, a real secret manager, and refresh-token
  rotation.

## Known limits

- Single-process SQLite; the CAS pattern ports to Postgres unchanged, the
  throughput does not need to.
- Prices are seeded constants plus the lazy offset — no market data feed,
  no order book, no slippage model beyond the stored tolerance setting.
- The deposit endpoint is a demo faucet, not a payment integration.
- Tokens are short-lived bearer tokens; no revocation list.

## License

MIT — see [LICENSE](LICENSE).

---

Built by [Nardi Tech](https://narditech.com).
