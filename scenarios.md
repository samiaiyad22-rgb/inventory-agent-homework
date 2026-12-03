# Exercise 2 · Task 5 combined scenario

## Observed scripted run

The combined scenario ran through the LangGraph agent, the existing tools,
the Supabase SDK test transport, and the real RPCs on isolated PostgreSQL
17.6. A scripted model selected the calls. The live Supabase project and a
live Colab model were outside this run.

| Step | Observed result |
| --- | --- |
| Reset disruption with seed 4 on March 1 | The planner proposed 520 West paper reams for $2,937. The draft was sent with a March 4 due date. |
| Advance the clock to March 2 | March 1 recorded 20 paper sales and zero unmet units. On hand fell from 160 to 140, with 520 units still on order. |
| Read the generated notice | `notice:2026-03-01` reported a 23-day total lead time for West paper. The supplier-options tool verified that report and showed the unchanged three-day master lead. |
| Try cancellation without explicit permission | The graph rejected the tool call and the order remained sent. Enabling replenishment did not grant cancellation permission. |
| Ask the agent to cancel if the delay misses March 15 | The authorized scripted turn read the notice and the order, passed the evidence to the supplier-options tool, cancelled the sent order on March 2 and logged its reason. |
| Inspect the dashboard and reservations | Remaining budget returned to $20,000. Paper on hand stayed at 140 and on-order units fell to zero. The cancelled order retained its original $2,937 total and due date for audit. A 700-ream North draft exceeded the cap before cancellation and was accepted afterward in a rollback check. |
| Retry cancellation and advance to March 5 | The retry returned the original cancellation date and reason. No receipt posted on March 4. On-hand paper was 78 on March 5 after ordinary sales. |

Separate RPC checks rejected a stale run, an unknown order, blank and
oversized reasons, cancellation after receipt, sending a cancelled order,
and reusing its original key to create a draft. An eligible draft was
cancelled successfully. The complete local run returned **33 passed and
31 subtests passed** with `python -m pytest -q`.

## Live-model run pending

Apply migration 011 after 010 and open the regenerated Colab notebook or
Gradio interface. Use a fresh **disruption** demo run and set the seed to
`4` before advancing the clock. The reset is an explicit operator action
that replaces that run's demo data. Use one app or notebook against the
project during the run.

1. Enable replenishment for the turn and ask, “Replenish paper before March
   15 using the supplier evidence. Create and send the simulated order.”
   Record the actual supplier, quantity, status, total, and due date.
2. Advance from March 1 to March 2. Confirm the March 1 sales and read the
   generated West notice. Use the sales-history tool to read March 1 sales.
3. Enable cancellation for this turn only, leaving replenishment off. Ask,
   “Cancel the existing simulated West paper order if its reported delay
   makes delivery miss March 15. Verify the notice and log the reason.”
4. Compare the returned order status, budget, remaining stock and audit
   entry with the prior snapshot. Advance past the original due date to
   check that no receipt is posted. Record actual tool calls, results and
   any failure or deviation from the scripted run.
