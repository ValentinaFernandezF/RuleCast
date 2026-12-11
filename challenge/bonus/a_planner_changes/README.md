# Bonus Track A: Find the Rules Nobody Wrote Down

Planners often do not state a rule. They only change or reject the software's suggestions, week after week. `suggestion_log.csv` is the log of two years of suggestions and what the planners did with them.

## The log

One row is one suggested order line.

| Column | Meaning |
|---|---|
| `SuggestionId` | Number of the suggestion |
| `SuggestedOrderDate` | The Monday of the week in which the software suggested to place the order |
| `SupplierId`, `ProductId`, `WarehouseId` | As in `db.sqlite` |
| `SuggestedQuantity` | Units that the software suggested |
| `PlannerAction` | `accepted`, `changed` or `rejected` |
| `FinalQuantity` | Units that the planner ordered. Empty for a rejected suggestion. |
| `PurchaseOrderId` | The row in `Purchase_Order` that came from this suggestion. Empty for a rejected suggestion. |
| `Comment` | A note of the planner. Most rows have none. |

## What your system should do

1. Find patterns in the changes, for example "planners never order more than 5,000 units of one product for the warehouse in Munich in one week".
2. Propose each pattern as a new rule, with the evidence: how many rows support it, and how many speak against it.
3. Let the planner approve or reject each proposal. Never activate a rule that the system found by itself without approval.

Not every change is a pattern. Some changes are one-time decisions, and a good system does not turn them into rules.

The bonus tracks are not part of the automatic final test. Show your bonus track in the demo.
