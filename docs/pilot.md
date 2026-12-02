# Pilot design

## Workflow to validate

Start with the sales operations team at one manufacturer. Observe how they turn customer emails into ERP orders. Track the work from the first inbox touch to the saved draft and identify which decisions require customer contact. Confirm whether the customer PO is unique per account and how the team distinguishes a repeat, a split order and an amendment. Identify the source of truth for SKUs, customer aliases, unit conversions, allocation and attachments.

## Deployment sequence

1. Replay a labelled sample of real messages. Include Polish and English text, original messages and threads, corrections, attachments, aliases and multiple lines. Where permitted, replay with a read-only ERP snapshot and compare suggestions against independently checked expected fields.
2. Run in shadow mode with one inbox. Use the existing team workflow as the observed baseline. Record the model proposal and which rules would have fired. Keep the candidate draft in a separate ledger.
3. Give one operator the review queue. Compare the source and proposed draft on the same screen. Record the edits and the reason. Enable writes to the customer's ERP draft endpoint after agreement on the outcome criteria and its handling of retry and conflict.
4. Evaluate narrowly scoped template automation on one customer profile. Keep amendments and ambiguous cases in operator review. Expand scope after auditing draft quality and measuring handling time.

## Rules and measurements

| Measure | How to collect it |
| --- | --- |
| Exact draft quality | Compare the full set of customer, PO, SKU, quantity and unit values against reviewed truth. Tabulate false proposals and omissions by cohort. |
| Operator effort | Pair manual and assisted cases by complexity. Report active handling time and field edits per order. Track exceptions separately. |
| Routing and coverage | Report template, model, and manual shares, followed by approved, closed and rejected outcomes. Publish counts with denominators. |
| Write integrity | Reuse the same customer-and-PO idempotency key on retry. Inspect duplicate and uncertain write outcomes against ERP before a second write. |
| Operational health | Track latency, failure causes, queue age and cases waiting for customer confirmation. |

The pilot should agree on tolerated error rates and exit criteria with the operator and ERP owner. For an external ERP, define the request-to-acknowledgment contract and persist retry state with a transactional outbox. Test timeout after an accepted write and concurrent imports. The local demo uses one SQLite transaction for both intake and its ledger, which makes the local failure behavior directly reproducible.

Keep the manual path available throughout. To halt external writes during a pilot, disable draft delivery while keeping intake and review available. Reconcile any uncertain deliveries using the ERP lookup for the original idempotency key before resuming.
