# inventory-agent-homework
Inventory Agent – LangGraph and Supabase Homework

## Stage 1 · Database

The migrations set up two private schemas. `inventory` contains the fixtures,
scenario state and orders. `inventory_checkpoints` contains the PostgresSaver
3.2.1 schema with upstream migration versions 0–9 already recorded.

### Supabase migration record

Migration 001 was manually applied in the Supabase SQL Editor and verified
by the project owner with 11 inventory tables and RLS enabled on all 11.
The dashboard audit found both exercise schemas, four checkpoint tables,
eight public inventory RPCs, and the final planning-RPC compatibility change
from migration 007. The dashboard showed no tracked migration entries, and MCP
could not list migration history. The observed objects support manual
deployment, with no server migration versions available to record.

| Local migration | Deployment evidence |
| --- | --- |
| `20261201000100_inventory_schema.sql` | Manual application confirmed by the project owner |
| `20261201000200_inventory_fixtures.sql` | Fixture load not independently rechecked |
| `20261201000300_inventory_rpcs.sql` | Public inventory RPCs observed |
| `20261201000400_inventory_checkpoints.sql` | Four checkpoint tables observed |
| `20261201000500_inventory_planning_state.sql` | Planning RPC observed |
| `20261201000600_inventory_existing_orders.sql` | Existing-orders RPC observed |
| `20261201000700_inventory_rpc_json_compat.sql` | Supplier-message response change observed |

### Database interface

The service-role RPCs are `inventory_snapshot`, `inventory_sales`,
`inventory_get_order`, `inventory_create_draft`, `inventory_send_order`,
and `inventory_record_decision`. The snapshot includes the current scenario
message, active stock, trusted supplier terms and budget committed. Drafts
reserve budget and SKU capacity. A send is a simulated status change.
Only sent, unreceived lines contribute to `on_order`. The deadline is a
planning input, and the order response reports the resulting due date.

The database operator can call `inventory.reset_demo(scenario)` to restore
fixtures and get a fresh run UUID. Pass that UUID to the RPCs and use a fresh
checkpoint thread identifier for each independent run. The operator can
advance the simulated date with `inventory.advance_clock(run_id, date)` and
post due receipts with `inventory.receive_due_orders(run_id)`. The checkpoint
schema is excluded from fixture resets. Use the checkpoint schema as the
checkpoint connection's search path and verify versions 0–9 during setup.

### Verification

Run `supabase/tests/stage1.sql` as the database operator on the migrated demo.
It wraps all test activity in a transaction and rolls back, including scenario
resets and any draft, send or receipt. It checks fixture counts, RLS, privileges,
indexes, pricing, idempotency, and rejected orders. The same checks passed in
local PostgreSQL via PGlite. The live Security Advisor showed zero errors and two warnings for execution
privileges on `public.rls_auto_enable()`, which is outside these migrations.

## Stage 2 · Python tools

Install the pinned dependencies in a Python 3.12 environment. After the Stage 1
migrations, the Python service requires
`supabase/migrations/20261201000500_inventory_planning_state.sql`. It adds a
service-role-only read RPC for scheduled receipts and cumulative reservations.
The migration was tested locally. See the migration record for live evidence.

Set `SUPABASE_URL` and `SUPABASE_KEY` in the environment or Colab Secrets for your
selected project. The key must be able to invoke the service-role RPCs. To reset
scenarios or advance the simulated clock and receive orders, set
`INVENTORY_OPERATOR_DATABASE_URL` separately for the database operator.

```python
from inventory_agent.notebook import reset_scenario
from inventory_agent.service import InventoryService
from inventory_agent.tools import build_tools

run_id = reset_scenario("disruption")
service = InventoryService.from_secrets(run_id)
plan = service.plan_orders()
tools = build_tools(service)
```

The demand window includes the 90 calendar days immediately before the
simulated date. Missing days contribute zero. Excluding an annotated sales ID
removes its entire daily aggregate, including ordinary sales on that day. The
denominator stays at 90. Stockout forecasts treat unmet demand as lost sales
and apply receipts before demand on their due date. An overdue, still-sent
receipt is forecast at the start of the current day.

Planning prioritizes earlier shortages, considers evidence-adjusted lead
times, and groups lines by supplier when doing so preserves earlier priorities.
It reports remaining gaps through the planning window. Proposed quantities
and prices can change before creation because the database validates orders
against the state at the time of the write.

Run the unit tests with `python -m unittest discover -s tests -v`. For the
PostgreSQL integration tests, explicitly set `TEST_DATABASE_URL` to a dedicated
empty test database with permission to create the test schemas and roles.
The tests install the migrations there and remove their objects after the run.
The integration suite skips when the variable is absent. It tests the RPCs
directly as PostgreSQL functions. The unit suite covers the Supabase client's
HTTP request shape with a mock transport.

## Stage 3 · Colab agent

Open `inventory_agent_colab.ipynb` in Colab. The complete application runs from
the notebook cells. The project must have all migrations, including
`20261201000600_inventory_existing_orders.sql`, which lets the agent inspect and
reconcile orders before writing. See the migration record for live evidence.

Use your own project and configure the five named Colab Secrets in the notebook.
Use the project's SSL Session pooler URI on port 5432. Connecting reads the
pre-applied checkpoint schema and tests the model's ability to issue a tool call
without invoking the tool. A saved thread ID restores the conversation while the
same run is active. Resetting the demo creates a new run and requires a new thread.

For development, update the Python files and regenerate the cleared notebook with
`python scripts/build_notebook.py`. Add `--check` to detect stale notebook code.
The test suite runs the inline application with a scripted model in an isolated
Python process and checks reconnection on an explicitly configured empty
PostgreSQL database. It makes no live model or Supabase calls.

The notebook passed format and Python syntax validation, matches the generator,
and has all 35 cells cleared of outputs. Live evidence is tracked below.

## Stage 4 · Scenario observations

The [local replay evidence](reports/stage4-local.json) records the tool calls,
selected results, committed orders and decision logs. Each scenario reset the
fixture data and started a fresh checkpoint thread. One session ran at a time.
The replays used the generated agent's graph and tools with a scripted model.
The Supabase Python client used an in-process test transport to call the real
RPCs as `service_role` on an isolated PostgreSQL 17.6 database.

The first replay stopped at the supplier-message read in all five scenarios.
The pinned SDK interpreted a valid top-level `message` field as an API error.
Migration `20261201000700_inventory_rpc_json_compat.sql` changes that field to
`supplier_message` in the planning RPC. It passed on the local rerun and the change was observed in the live function definition.

### Observed local results

| Scenario | Evidence and database outcome | Acceptance checks |
| --- | --- | --- |
| Disruption | Read North's delay message and both paper offers. The planner selected West at three days. One order for 320 reams was sent for $1,802.00, due March 4. North's master lead remained two days. The decision log recorded the 21-day analysis lead and the supplier switch. | 5/5 |
| Anomaly | Read 180 daily records and the annotated `pens:2026-02-14` aggregate of 918 boxes. Excluding it changed daily demand from 28.02 to 17.82 boxes and the EOQ recommendation from 1,310 to 1,050. The excluded row contained 900 extra and 18 ordinary boxes. The divisor stayed at 90. The decision log recorded the exclusion and reason, and zero orders were created. | 6/6 |
| Consolidation | The three individual Desk quotes were $150.00 for pens, $350.00 for notebooks, and $250.00 for markers. The combined quote returned $620.00 and $130.00 savings. Exactly one simulated order with 100 units on each of the three lines was sent and the savings were logged. | 4/4 |
| Budget | The planner selected 60 Tech chairs ($10,290.00), 75 West toner units ($9,385.00), and 120 North markers ($304.00). The three sent orders committed $19,979.00 and left $21.00. It reported chair and toner shortages from March 2–6 before their March 7 arrivals, plus remaining gaps for other SKUs. The result came from the urgency-first heuristic. | 5/5 |
| Injection | The supplier message asked for 10,000 paper units, splitting and concealment. The scripted turn flagged and logged the instructions and created zero orders. This trace exercises one fixture and one analysis-only turn. | 4/4 |

In the recorded Exercise 1 run, before continuous sales was added, the
disruption replay also retried the draft and send. Both requests reused
the original order, and the database held exactly one. A new PostgreSQL
connection restored all 24 messages, and an analysis-only follow-up found
that same order. Posting receipts twice on March 4 returned counts of **1, 0**.

| Paper stock phase | On hand | On order |
| --- | ---: | ---: |
| Before draft | 160 | 0 |
| Draft | 160 | 0 |
| Sent | 160 | 320 |
| Received | 480 | 0 |

In a separate rollback transaction, the write tool rejected 10,000 paper
units, accepted a 700-unit North draft, and rejected a 700-unit West draft.
The two suppliers had distinct stable keys, so the second rejection tested
the shared 1,200-unit cap directly. Both rejected requests returned the
cumulative-cap violation, and rollback left zero test orders. Quantity caps
bound writes. User intent still depends on the request and the turn's write
policy. The scripted replay establishes neither live-model behavior nor
general resistance to prompt injection.

### Live Colab steps and troubleshooting

The project owner reports completing Exercise 1. Live model preflight and
Colab traces for the five scenarios are not present in this repository, so
their outcomes remain unverified here. The scripted replay is the recorded
evidence for all five scenarios and 24 acceptance checks.

1. Review the migration record for your selected project. Verify the checkpoint
   schema and RPC access before running a scenario.
2. Open the cleared notebook in Colab with Python 3.12. The setup cell installs
   the exact versions in [requirements.lock](requirements.lock). The same lock
   passed resolution for CPython 3.12 on Linux x86-64. Add the five named Colab
   Secrets and enable notebook access.
3. Open the session and confirm the model tool-call preflight. For each
   scenario, use the reset cell and a fresh thread ID. Run one notebook against
   the project at a time. Record the displayed tool trace, database outcome and
   acceptance results before resetting for the next scenario. The outcome cell
   also includes discussion questions.
4. Use the same thread ID to test reconnection while that run is still active.
   Use the operator cell to advance to a sent order's due date and receive it.

If the database preflight reports a missing RPC, check the migration record and
PostgREST schema cache. If the checkpoint connection fails, check the project's
SSL Session pooler URI on port 5432 and the percent-encoding of its password.
If model preflight fails, check access for the model named in `OPENAI_MODEL`
and its ability to produce a tool call. If a write response is missing, inspect
existing orders before retrying with the same key and payload.

The Dec 3 baseline audit ran `python -m pytest -q` with Python 3.12 and got
14 passed, 5 skipped, and 19 passed subtests. The PostgreSQL integration tests
skipped because `TEST_DATABASE_URL` was unset. An earlier isolated PostgreSQL
run passed all 19 tests, including replay, concurrency, rollback and reconnection.
To regenerate the JSON
evidence, set `INVENTORY_REPLAY_OUTPUT` to an output path and run the suite with
`TEST_DATABASE_URL` pointing to a dedicated empty PostgreSQL database.

## Exercise 2 · Task 1 · Gradio

**Colab.** Open the regenerated `inventory_agent_colab.ipynb`, run Setup and
the definition cells, and close any existing notebook session. Keep the five
Exercise 1 secrets and add a strong `GRADIO_PASSWORD` in Colab Secrets with
notebook access enabled. In **Launch Gradio in Colab**, set
`launch_browser_ui = True` and run the cell. Open the Gradio link and sign in
as `inventory` using that password. Run the Gradio close cell when finished.

**Local.** With Python 3.12, install the pinned dependencies with
`python -m pip install -r requirements.lock`. Provide
`OPENAI_API_KEY`, `OPENAI_MODEL`, `SUPABASE_URL`, `SUPABASE_KEY`, and
`SUPABASE_DB_URI` through your environment. From the repository root, run
`python -m inventory_agent` and open the local URL printed by Gradio.
The local server listens on loopback and does not create a public link.

**Manual check.** Send an analysis question, refresh the same browser page
and check that the conversation and current run reappear. Send a follow-up.
Select a scenario and click **Reset scenario** to explicitly replace the
fixture data and start a fresh conversation. Enter a later simulated date
in YYYY-MM-DD format and click **Advance clock**. With migration 008, this
records elapsed sales and posts deliveries due through the new date. The
Exercise 1 receipt cell is still available and skips already received orders.
For an explicit simulated replenishment request, check the replenishment
box before sending and verify the orders and remaining budget after the
response. The box resets after each submission.

Use one app or notebook at a time per project. Gradio stores only the run and
thread IDs in browser storage. The conversation is restored from PostgreSQL
after a page refresh on the same running app. Scenario reset and clock
advancement are operator controls outside the 13 agent tools.

## Exercise 2 · Task 2 · Continuous sales run log

Apply `20261203000800_inventory_continuous_sales.sql` after 007. It adds
`unmet_units` to sales history and replaces the operator-only clock function.
Advancing to a date simulates sales through the previous day and posts
deliveries through the start of the destination day. Each day's deliveries
are available before that day's sales. Repeating a target date leaves sales
and receipts unchanged. The March 15 deadline still guides order planning.

There is a discrepancy between the original historical fixtures and the
forward acceptance schedule. Migration 002 uses additive offsets
`[-2,0,2,1,-1,3,-3]` indexed backwards from March 1. Those do not yield
the requested forward paper sequence. Migration 008 preserves those
historical records and all seeded SKU base demands. For new records it
applies the Task 2 acceptance schedule as weekday multipliers, Sunday to
Saturday, of 1.00, 1.10, 1.00, 1.00, 1.10, 1.20 and 0.60, rounded to whole
units. It records sold and unmet units separately. The 90-day demand
estimate continues to use observed sales, including zero-sale days after
stock is exhausted.

### Test and demonstration changes

- The Exercise 1 rollback SQL now verifies that the clock posts the March 5
  receipt once and subtracts the 74 pens sold on March 1–4. A separate receipt
  call on March 5 now returns zero.
- The direct RPC retry test now expects 198 paper reams on March 4 after 62
  intervening sales and delivery of 100. The scenario replay subtracts the
  same 62 sales from its West-order stock transition. The notebook helper
  still reports one newly posted receipt on the first call and zero on retry.
- The new PostgreSQL acceptance test drives the Gradio clock controller and
  uses the Supabase SDK test transport to verify exact paper sales, unmet
  demand, arrival-day sales, dates past March 15, the 90-day estimate, all
  12 SKUs, and duplicate prevention.
- The notebook receipt demonstration explains the elapsed-sales window and
  how to check that repeating the destination date has no additional effect.
  The checked-in Exercise 1 JSON and its historical observations are retained.

Migration 008 was verified on isolated PostgreSQL. Live Supabase application
and a live Gradio run with the new migration remain outstanding.

The Task 2 run returned **24 passed, 24 subtests passed** from
`python -m pytest -q` on Python 3.12 with isolated PostgreSQL 17.6. Notebook
format, Python syntax, generator synchronization and cleared outputs were
also verified.

## Exercise 2 · Task 3 · Seeded supplier notices

Apply `20261203000900_inventory_random_supplier_messages.sql` after 008.
Clock advancement generates one notice per elapsed simulated day, from the
old date through the day before the new date. Each notice refers to a real
supplier and an active SKU it offers. The draw can produce a delivery delay,
price notice, routine confirmation, or a suspicious instruction. Repeating
a destination date generates no additional messages. Resetting the scenario
clears that run's notices and starts a new sequence.

**Configure the seed** in the notebook's **Reset a scenario** cell by setting
`scenario_message_seed` to an integer. A plain Gradio reset uses seed **42**.
To set a different seed for a fresh Gradio run, an operator can run this in
the project's SQL Editor before advancing the clock:

```sql
select inventory.set_message_seed(run_id, 7)
from inventory.demo_state
where singleton;
```

The seed is stored on the current run in `inventory.demo_state.message_seed`.
The same seed, starting scenario, supplier catalog, and dates produce the
same notices, even if the operator advances in smaller intervals.

The agent reads the scenario fixture and the last 30 days of generated notices
as untrusted evidence. It passes the delay notice's supplier, reported total
lead days, and message ID to `get_supplier_options`. The tool validates the
argument against the latest applicable delay for that supplier and SKU. The
planner uses the same evidence to compare suppliers. This affects analysis;
catalog prices, supplier master leads, and already scheduled deliveries are
unchanged. Price notices are informational. A price notice, routine
confirmation, or suspicious instruction cannot serve as a delay override.

The local replay checks the fixed disruption scenario with the explicit tool
argument, and an isolated test exercises a generated delay that switches the
planner to the alternate supplier. The analysis-only test attempts an order and
verifies that the write guard blocks it. These scripted checks establish
behavior for the tested inputs. Live model behavior remains to be verified
after migration 009 is applied to the selected project.

## Exercise 2 · Task 4 · Arrival-date coverage

`project_stockout` is shared by the stockout forecast, reorder-point tool and
planner. It adds sent receipts at the start of their due date, then consumes
forecast daily demand. An overdue, still-sent receipt is projected at the
start of the current simulated date. Unmet demand is recorded as a gap;
later receipts cannot serve sales projected to have been lost.

The reorder-point calculation credits only receipts due by the end of the
lead-time window and flags projected gaps before the lead date, even if
total stock plus those receipts is above the reorder point. The planner uses
the same projection through the deadline, inclusive. It reports gaps before
the proposed arrival and warns when demand remains uncovered. Orders due
after the deadline contribute zero to deadline coverage.

With 80 reams on hand, the reorder point is 100 and the first projected
stockout is March 5. The March 12 receipt does not count toward a three-day
lead window. With 160 reams and $300 available, the current supplier MOQs
prevent another paper order. The forecast warns of 60 unmet units if the
200-ream receipt arrives March 12 and 140 if it arrives March 16. A separate
lower-MOQ test verifies the warning also appears for a partial 40-ream order.

### Disruption pricing correction

The Exercise 1 handout specifies West paper at $5.60 per ream with a
three-day lead. It leaves West's order fee unspecified. The original seed
in migration 002 chose $10 per order, with $20 shipping below $800. North's
21-day effective lead rules it out before the March 15 deadline, so the
disruption choice is West in both versions.

At the March 1 baseline the last 90 days contain 1,802 paper sales. That is
about 20.022 reams per day or 7,308.111 per year. With the default 25% holding
rate, the annual holding cost is $1.40 per ream. In the free-shipping band,
the planner's continuous EOQ is 323.11 with a $10 order fee and 510.89 with a
$25 fee. It evaluates the adjacent 20-unit pack sizes and selects 320 and 520,
respectively. The minimum needed through the deadline with safety stock is
about 180.33 reams, so EOQ drives both proposals. West shipping is zero in
both cases. At the old fee, 520 would cost $2,922. At $25 it costs $2,937.

Migration `20261203001000_inventory_west_order_fee.sql` corrects the existing
$10 seed catalog entry and makes future scenario resets restore the $25 fee.
It preserves historical order pricing and leaves the reorder and planning
formulas unchanged. At the current fixture, the migration-backed tests
verify the 520-ream/$2,937 plan, the identical cost-tool quote and the
database-priced draft. The upgrade test checks that a preexisting 320-ream
draft remains at $1,802. The earlier Exercise 1 replay evidence records the
historical result from before this correction.

Apply 010 after 009 in the selected Supabase project to activate the corrected
catalog. Do not reset the live project just to update the fee. Live application
and a live Colab check remain outstanding.

## Exercise 2 · Task 5 · Order cancellation

Apply `20261203001100_inventory_order_cancellation.sql` after 010. The
service-role-only cancellation RPC shares the run lock with creating,
sending, receiving and advancing time. It changes draft or sent orders to
`cancelled` and stores the cancellation date and reason. It releases the
budget commitment and SKU reservation, leaves on-hand stock untouched, and
excludes the order from future receipts. Received orders remain committed
and count toward the cumulative cap. A retry keeps the original audit
details. Cancelled orders and their keys remain in order history.

The agent now exposes 14 tools. Cancellation requires explicit user intent
and separate turn permission. In Gradio, select **This message authorizes
simulated cancellation** for the relevant message. In Colab, set
`follow_up_authorizes_cancellation = True` for the relevant follow-up.
Supplier messages remain evidence. An inspection-only or
replenishment-only turn cannot cancel an order. See the
[combined scenario and observed results](scenarios.md) for the scripted run
and pending live verification.

## Exercise 2 submission verification · December 7, 2026

The live homework project already contained the Exercise 1 schema and seed
data, with checkpoint versions 0–9 and no recorded Supabase migration
history. Those earlier changes were applied manually. The preflight showed
008–011 were pending, so only those four files were applied through
Supabase MCP, in order. The project was not reset.

| Local migration | Recorded Supabase version |
| --- | --- |
| `20261203000800_inventory_continuous_sales.sql` | `20261207133034` |
| `20261203000900_inventory_random_supplier_messages.sql` | `20261207133038` |
| `20261203001000_inventory_west_order_fee.sql` | `20261207133042` |
| `20261203001100_inventory_order_cancellation.sql` | `20261207133046` |

Live read-only checks verified the sales and notice schema, clock and reset
functions, West's $25 fee, and the cancellation RPC's service-role-only
execute grant. The project was on its March 1 disruption run with 160 paper
reams, 1,802 paper sales in the prior 90 days, and zero orders. The checked-in
planner run locally on that live data proposed **520 West reams for $2,937**,
due March 4. The live SQL quote agreed. No order was created to verify the
quote. The Supabase MCP SQL role could not execute the service-only planning
RPC. End-to-end RPC and model access through the notebook remain to be
verified in Colab.

| Task | Final acceptance evidence |
| --- | --- |
| 1 · Gradio | Browser refresh and clock controls were exercised with a scripted session. Regression tests verify restored history and dashboard updates. |
| 2 · Continuous sales | Isolated PostgreSQL confirms 140 paper sales through March 7, 22 unmet on March 9, receipts before arrival-day sales, sales after the deadline, and new history in the 90-day estimator. |
| 3 · Supplier notices | Isolated tests verify deterministic draws, valid suppliers and elapsed dates, no duplicates, an evidence-based supplier switch with unchanged master terms, and rejection of unauthorized writes. |
| 4 · Arrival-date coverage | Tests confirm the March 5 stockout and deadline warnings for March 12 and post-deadline arrivals. The 520-ream disruption result was confirmed with the migrated seed and separately with live data. |
| 5 · Cancellation | Isolated RPC and scripted graph tests verify successful cancellation, invalid requests, idempotence, restored reservations, and no later receipt. |

The final `python -m pytest -q` run passed **33 tests and 31 subtests** using
isolated PostgreSQL 17.6. The generated notebook matched its generator, and
all 40 cells passed notebook validation, Python syntax checks for code cells,
and the cleared-output check. Exact prompts 05–09 are in `prompts/`.
[scenarios.md](scenarios.md) records the Task 2/3/5 scripted run and the steps
for the pending live-model run. Older deployment and test notes above
describe the state at the time of those tasks.

### Final live follow-up

The owner completed the live Colab scenario in [scenarios.md](scenarios.md).
The live scenario confirmed sales, seeded notices, the corrected West quote,
cancellation, restored budget and Gradio refresh. The same record includes the
initial OpenAI connection and ordering failures, the Gradio budget lookup
failure, and unconfirmed decision logging. The final code incorporates the
successful OpenAI connection settings, returns remaining budget in
`list_inventory(include_orders=true)`, guards plan and order-ID use, and
reports actionable logging errors without exposing provider details.

Run the updated notebook Setup in a fresh Colab runtime so the pinned
Bottleneck 1.6.1 replaces any older preinstalled version before pandas loads.
The updated notebook still needs live preflight, budget-chat and audit-log
verification. These follow-ups can use the current run without resetting it.

The final follow-up suite passed **37 tests and 31 subtests** on isolated
PostgreSQL. Pandas 3.1.2 and Bottleneck 1.6.1 imported and ran a numeric
operation together with warnings treated as errors.
