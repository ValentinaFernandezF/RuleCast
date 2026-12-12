# RuleCast decision log

Before we started coding, we read through Spherecast's examples and worked through the starter planner. That took longer than we expected. We wanted to understand the whole flow, from the planner asking for a rule to the system returning an updated purchase plan.

## What we send to OpenAI

The main question with the prompt was how much context to include. We send the planner's message along with the conversation context and active rules, because a follow-up can be an answer to a question, a change to an existing rule or a new request. We also include the catalog, planning calendar and relevant text from attachments so the model can make sense of the names, dates and instructions in the request. The planner engine reads forecasts and prices directly from the database when it builds the plan.

## What OpenAI sends back

We spent time deciding which fields belonged in the JSON. The engine needs to know whether to add, replace or remove a rule. For each new rule, the draft says what it applies to, when it applies, what to measure, how to group it and what limit to enforce. We kept the original units in the draft and handled the conversions in code. Corrections and open questions have their own fields so a follow-up can fill in missing information.

## Terra or Sol

We chose `gpt-6.1-terra` over Sol to keep costs down. The model's job is fairly simple. It reads the request and its context, fills in the JSON and flags anything that needs clarification. The resolver looks up the data and CP-SAT works out what to order. A conversation can take several model calls, so Terra's low cost per call mattered to us.

## The planner engine

The planner engine took us the most time. Before we could add rules, we had to understand how the starter model tracks orders, deliveries and stock across weeks. We kept that model and built a compiler that adds constraints for the applicable rules before CP-SAT starts searching. When a rule changes a planning input, the engine applies that change to the data before building the model.

## Accuracy over speed

We were willing to take longer to return a plan that follows the planner's rules. We ask for clarification when a missing detail would change how a rule applies. Within the challenge's time limits, we give CP-SAT time to improve the plan and run the resulting orders through Spherecast's checker before returning them.
