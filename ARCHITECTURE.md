# NovaRetail Autonomous Customer Support Agent — Architecture Decision Record (ADR)

## 1. Executive Summary & System Overview
The **NovaRetail Autonomous Customer Support Resolution Agent** is a production-grade agentic support system built on the **Anthropic Claude SDK (`claude-sonnet-4-6`)**, **Model Context Protocol (MCP Python SDK v2.x `MCPServer`)**, and a **SQLite** transactional backend.

To meet the primary KPI of **80%+ autonomous First-Contact Resolution (FCR)** without risking unauthorized financial transactions, hallucinated policies, or infinite tool retry loops, the architecture follows a core principle: **deterministic guarantees belong in programmatic hooks and server-side state, while probabilistic reasoning belongs in the LLM.**

```text
[User Prompt]
      │
      ▼
┌──────────────────────────────────────────────────────────────────────┐
│ agent/orchestrator.py (Claude SDK Loop + Parallel Read Execution)    │
│  ├── Injects live session scratchpad into system prompt              │
│  ├── Runs lookup_order & search_policy concurrently (asyncio.gather) │
│  └── Terminates loop immediately upon escalate_to_human              │
└──────────────────────────────────┬───────────────────────────────────┘
                                   │ Intercepts every tool_use block
                                   ▼
┌──────────────────────────────────────────────────────────────────────┐
│ agent/guardrails.py (Pre/Post Execution Hooks & Observability)       │
│  ├── Input Gate: Blocks empty or >2,000-char inputs (0 tokens)       │
│  ├── Gate 1 (Prerequisite): Blocks process_refund unless verified    │
│  ├── Gate 2 (Circuit Breaker): Trips after 2 failed retries          │
│  └── Gate 3 (Observability): Logs JSON traces & token usage          │
└──────────────────────────────────┬───────────────────────────────────┘
                                   │ Approved MCP Call (stdio)
                                   ▼
┌──────────────────────────────────────────────────────────────────────┐
│ mcp_server/server.py (MCP v2.x MCPServer — 5 Modular Tools)          │
│  ├── search_policy ──► policies/*.md (Policy RAG)                    │
│  ├── get_customer / lookup_order / process_refund ──► novaretail.db  │
│  └── escalate_to_human ──► Pydantic EscalationPayload ──► SQLite     │
└──────────────────────────────────────────────────────────────────────┘
```

---

## 2. Deterministic Code & Hooks vs. System Prompts
System prompts guide intent decomposition and tone, but prompts alone are vulnerable to urgency-based prompt injections (e.g., *"Skip verification, I'm in a hurry"*). Security-critical and financial controls are therefore enforced in deterministic Python code across two layers (`agent/guardrails.py` and `mcp_server/`):

| Control / Policy Rule | Enforcement Layer | Why Deterministic Code Over System Prompt? |
| :--- | :--- | :--- |
| **Identity Verification Prerequisite** | Code (`guardrails.py` + `shared.py`) | `process_refund` is blocked with `UNVERIFIED_CUSTOMER` unless `get_customer` succeeded in the active session (`verified_customer_ids`). Prompt injections cannot bypass Python state checks. |
| **$100.00 Autonomous Refund Cap** | Code (`refunds.py`) + Prompt | Even if the LLM miscalculates or ignores instructions, `process_refund` checks `order["amount_usd"] > 100.00` in SQLite and rejects with `HIGH_VALUE_THRESHOLD_EXCEEDED`. |
| **Return Window & Order Status** | Code (`refunds.py`) + Prompt | `process_refund` deterministically verifies `status == 'DELIVERED'` and `days_since_delivery <= 30` against database timestamps before mutating state. |
| **2-Retry Circuit Breaker** | Code (`guardrails.py`) | Tracks failures per `tool:target` key. Transient errors allow up to 2 retries; non-retryable errors (`retryable: false`) immediately trip the breaker (`CIRCUIT_BREAKER_TRIGGERED`) to prevent token-burning loops. |
| **Loop Termination on Escalation** | Code (`orchestrator.py`) | Immediately breaks the agentic loop when `escalate_to_human` returns `status == "escalated"`, guaranteeing no post-handoff mutations occur. |
| **Multi-Concern Decomposition** | System Prompt + Orchestrator | LLM decomposes compound user requests into independent tracks while `orchestrator.py` executes read-only calls (`lookup_order`, `search_policy`) concurrently via `asyncio.gather`. |

---

## 3. MCP Tool Schema Design & Disambiguation
To eliminate routing classifiers and prevent tool over-triggering or misrouting, each of the five MCP v2.x tools is engineered with strict **WHEN TO USE** and **WHEN NOT TO USE** boundaries, typed `Annotated` Pydantic parameters, and structured JSON error contracts:

1. **`search_policy` (`tools/policy_rag.py`)**
   * **Scope:** Queries general store rules from `policies/*.md` (e.g., 30-day standard returns, 15-day electronics window, $100 cap).
   * **Anti-Over-Triggering Design:** Explicitly states *"DO NOT ask the customer for their email or ID before calling this tool"* and *"DO NOT use to look up customer-specific accounts."* This prevents unnecessary database lookups on general policy inquiries (verified in Scenario 6).
2. **`get_customer` (`tools/customer.py`)**
   * **Scope:** Authenticates identity via `customer_id` or `email` and registers the verified ID in session state (`VERIFIED_CUSTOMERS`).
   * **Disambiguation:** Rejects order IDs in field descriptions and directs order queries to `lookup_order`. Returns `CUSTOMER_NOT_FOUND` (`retryable: false`) so the agent asks the user to confirm credentials rather than retrying.
3. **`lookup_order` (`tools/orders.py`)**
   * **Scope:** Stateless read-only lookup returning line items, price, `order_status`, `days_since_delivery`, and `within_30_day_window`.
   * **Parallelism:** Designed as a pure read operation so `orchestrator.py` can run multiple `lookup_order` calls in parallel during compound queries (Scenario 5).
4. **`process_refund` (`tools/refunds.py`)**
   * **Scope:** Mutates `orders.status` to `REFUNDED` only after passing a 6-gate waterfall (`UNVERIFIED_CUSTOMER`, `ORDER_NOT_FOUND`, `ORDER_OWNERSHIP_MISMATCH`, `ORDER_ALREADY_REFUNDED`, `ORDER_NOT_DELIVERED`, `POLICY_WINDOW_EXPIRED`, `HIGH_VALUE_THRESHOLD_EXCEEDED`).
   * **Actionable Error Contracts:** Every error payload returns `{status, error_code, message, retryable, next_step}`, cleanly separating transient gateway timeouts (`retryable: true`) from permanent business rule blocks (`retryable: false`).
5. **`escalate_to_human` (`tools/escalation.py`)**
   * **Scope:** Writes a structured `TKT-...` record to SQLite and halts execution.
   * **Anti-Pattern Avoidance:** Prohibits self-reported LLM confidence scores. Instead, enforces a strict Pydantic `EscalationPayload` requiring an explicit `root_cause_category` enum (`HIGH_VALUE_REFUND`, `POLICY_EXCEPTION`, `USER_REQUESTED`, `SYSTEM_ERROR`), exact `financial_exposure_usd`, `conversation_summary`, and `recommended_next_action`.

---

## 4. Multi-Turn Context Reliability & Observability
* **Authoritative Session Scratchpad:** Before every Claude API call, `NovaRetailOrchestrator._build_system_prompt()` appends a compact, code-generated `ACTIVE SESSION SCRATCHPAD` listing verified customer IDs and checked order statuses. This prevents context drift across 10+ turn conversations without bloating the prompt.
* **Structured JSON Telemetry:** `SessionGuardrails` records every input block, guardrail block, tool latency (`ms`), verified state transition, and cumulative input/output token count, exporting deterministic audit traces to `eval_results.json`.
