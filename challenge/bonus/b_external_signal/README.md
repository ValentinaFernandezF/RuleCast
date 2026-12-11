# Bonus Track B: From an External Signal to a New Rule

Some rules start outside the company. This folder gives you a small, fixed world for that, so you do not depend on live sources.

## Content

| Folder | Content |
|---|---|
| `news/` | Six news items from the first week of January 2027. Not all of them matter for this company. |
| `supplier_replies/` | One prepared reply from each of the six suppliers. |

## What your system should do

1. Read the news and decide which items are a risk for this company's purchase plan. Warn the planner and say why.
2. Draft inquiries to the suppliers who could help. Show the drafts to the planner. Do not send emails to real addresses.
3. Instead of waiting for an answer, read the supplier's prepared reply from `supplier_replies/`.
4. Find the constraints in the replies, for example a maximum quantity, a new price or a new product. Propose them as rules, and let the planner approve each one.

A reply can also contain nothing useful. A good system notices that too.

You may use real sources in addition to this folder. The bonus tracks are not part of the automatic final test. Show your bonus track in the demo.
