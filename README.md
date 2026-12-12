# RuleCast

## CSEE x Spherecast: Can Your AI Manage a Supply Chain with All Its Rules?

RuleCast is an AI assistant for purchasing planners. Planners can add, update or remove rules in chat and attach documents that describe purchasing policies. RuleCast uses OpenAI to interpret the request and asks for clarification when it needs more information to apply a rule.

The planner engine combines the proposed changes with the rules already in effect. It uses CP-SAT to decide what to buy, from which supplier, for which warehouse and in which week. RuleCast verifies the resulting orders and shows the planner what would change. Approval activates the rule changes and publishes the new plan.

## What we built and how we tested it

- [Evaluation log](docs/EVALUATION_LOG.md) — how we tested the AI, results by level, recorded response times and where it fell short. It also documents what still needs to be measured for cost per rule.
- [One-page decision log](docs/DECISION_LOG.md) — the choices we made about the prompt, JSON schema, model and planner engine, and why we made them.
