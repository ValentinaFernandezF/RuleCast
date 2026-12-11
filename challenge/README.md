# Spherecast Challenge: Starter Kit

This kit belongs to the challenge **"Can Your AI Manage a Supply Chain with All Its Rules?"** (`challenge.pdf`). The brief says what to build. This README explains the data, the basic plan, the terms and the tests.

All companies, products, people and numbers are invented.

## Models and Hosting

Page 5 of the brief says that you may use any models and any hosting stack. For the final test, the rules of this kit apply:

- **Free:** your frameworks, your orchestration, your architecture, your rule format and your solver. You may change or replace the planning program. As the brief says, coding agents may help you write the code, but each team member must be able to explain it.
- **Fixed for the final test:** your system uses only OpenAI models, through the key that we supply in `OPENAI_API_KEY`. We run it from your `Dockerfile` on our computer. It speaks the interface in `INTERFACE.md`.

We tell you at the start which OpenAI models you may use.

## Content

| Path | What it is |
|---|---|
| `challenge.pdf` | The challenge brief |
| `README.md` | This file: data model, basic plan, definitions |
| `INTERFACE.md` | The fixed interface of the final test, the case format and the scoring |
| `data/db.sqlite` | The dataset |
| `planner/planner.py` | The planning program: it calculates the basic plan with the solver CP-SAT |
| `tests/checker.py` | Checks a plan and calculates its cost. The final test uses it. |
| `tests/run_tests.py` | Plays the planner, talks to your system and scores it. The final test uses it. |
| `examples/cases/` | 17 example cases, each with its expected result: cases from all five levels and one long case with 10 turns (`ex-16`) |
| `examples/documents/` | The documents of the level 3 examples (`.eml`, `.pdf`, `.txt` and `.csv`) |
| `service_skeleton/`, `Dockerfile` | A minimal system without AI that speaks the interface |
| `bonus/` | Material for the two bonus tracks |

## Quick Start

You need Python 3.10 or newer. Run these commands in the kit folder.

```
python -m venv .venv
source .venv/bin/activate
pip install -r planner/requirements.txt
```

Calculate the basic plan and check it (about 1 minute):

```
python planner/planner.py --db data/db.sqlite --out plan.json
python tests/checker.py --db data/db.sqlite --plan plan.json
```

Start the skeleton, and run the example cases against it from a second terminal:

```
python service_skeleton/server.py
```

```
python tests/run_tests.py --url http://localhost:8000
```

The skeleton declines each rule, so it gets few points. Your job is to change that.

The same with Docker, with the CPU and memory limits of the final test:

```
docker build -t team .
docker run -p 8000:8000 --cpus=4 --memory=6g team
```

The skeleton needs no API key. When your system needs one, use the full command of the final test in `INTERFACE.md`, section 1. It also sets `OPENAI_API_KEY`.

## Data Model

```mermaid
erDiagram
    Supplier ||--o{ Supplier_Product : offers
    Product ||--o{ Supplier_Product : "is offered as"
    Supplier_Product ||--o{ Purchase_Order : "is ordered in"
    Warehouse ||--o{ Purchase_Order : receives
    Warehouse ||--o{ Stock : holds
    Product ||--o{ Stock : "is stored as"
    Warehouse ||--o{ Retailer : supplies
    Retailer ||--o{ Forecast : "expects sales in"
    Product ||--o{ Forecast : "is forecast in"

    Product { int Id PK
              text SKU
              text Name
              text Category
              int ShelfLifeDays
              real StorageCost
              real ShortageCost }
    Supplier { int Id PK
               text Name
               text Country
               real OrderCost }
    Supplier_Product { int SupplierId PK
                       int ProductId PK
                       real Price
                       int LeadTimeWeeks
                       int MinOrderQuantity }
    Warehouse { int Id PK
                text Name
                int Capacity }
    Retailer { int Id PK
               text Name
               int WarehouseId FK }
    Stock { int ProductId PK
            int WarehouseId PK
            int Quantity }
    Purchase_Order { int Id PK
                     text OrderNumber
                     int SupplierId FK
                     int ProductId FK
                     int WarehouseId FK
                     int Quantity
                     text OrderDate
                     text DeliveryDate
                     text Status }
    Forecast { int ProductId PK
               int RetailerId PK
               int Week PK
               int Quantity }
    Settings { text PlanningStart
               int PlanningWeeks }
```

| Table | What one row means | Rows |
|---|---|---|
| `Product` | A finished product that the company buys and sells. `ShelfLifeDays` is in days, `StorageCost` in euros per unit and week, `ShortageCost` in euros per missing unit. | 30 |
| `Supplier` | A company that sells products to us. `OrderCost` is the fixed cost of one order in euros. | 6 |
| `Supplier_Product` | A supplier can deliver this product. `Price` is in euros per unit, `LeadTimeWeeks` in weeks. A product can have several suppliers. | 45 |
| `Warehouse` | A place that stores products. `Capacity` is in units. | 2 |
| `Retailer` | A customer that sells our products. One warehouse supplies each retailer. | 5 |
| `Stock` | Units of a product in a warehouse at the planning start | 60 |
| `Purchase_Order` | One product in a past or open order. Rows with the same `OrderNumber` belong to one order. The history covers two years. `Status` is `open` when the delivery is still to come. | 612 |
| `Forecast` | Expected sales of a product at a retailer in one week, in units | 1,950 |
| `Settings` | The planning start and the number of planning weeks | 1 |

The plan covers weeks 1 to 13 of 2027. Week 1 starts on Monday, 4 January 2027.

The database has no table for rules. How you store rules is your decision, and you may add tables.

## How the Basic Plan Works

The planning program decides what to order, from which supplier, for which warehouse, in which week and how much. It minimizes the total cost:

**Total cost = purchase cost + order cost + storage cost + shortage cost − value of the remaining stock**

- **Delivery:** an order in week 1 with a lead time of 2 weeks is available at the start of week 3. Every order must arrive by week 13.
- **Open orders:** they arrive in the week of their delivery date. The plan cannot change them.
- **Minimum order quantity:** for each supplier, product, warehouse and week, an order line is either zero or at least this quantity.
- **Order cost:** it is paid once per supplier, warehouse and week, for any number of products.
- **Storage cost:** it is paid for each unit in stock at the end of a week.
- **Shortage cost:** stock must be sold when there is demand. Sales are lost only when the stock is empty, and each missing unit costs this amount.
- **Remaining stock:** each unit in stock at the end of week 13 is worth 80% of the lowest purchase price of the product, over all its suppliers.
- **Capacity:** at the end of a week, the stock in a warehouse cannot exceed its capacity.

The demand of a warehouse is the sum of the forecasts of its retailers.

The planning program uses fixed solver settings, so the same data always gives the same plan. A plan is defined by its new orders only. The checker calculates stock, lost sales and cost from them.

## Definitions for Rules

The checker uses these definitions when it tests your plan.

- **Order:** all products that one supplier gets for one warehouse in one week. An **order line** is one product in an order.
- **Weeks:** calendar weeks from Monday to Sunday. Week 1 starts on 4 January 2027, week 13 on 29 March 2027.
- **Months and quarter:** a week belongs to the month of its Monday. January is weeks 1 to 4, February weeks 5 to 8, March weeks 9 to 13. "This quarter" means weeks 1 to 13.
- **When an order counts:** a rule about orders, quantities or spending counts each order in the week in which it is placed, not in the week of its delivery.
- **Spend:** the purchase cost of the new order lines: quantity × price. The database has one price for each supplier and product. When a rule changes a price, spend uses the changed price. When a rule changes a price only for some weeks, the week in which the order is placed decides which price applies. Spend does not include the order cost, and it does not include the open orders.
- **Days of stock:** the stock divided by the average daily forecast of that product in that warehouse over all 13 weeks. Exactly: a stock of S units has at least N days when S × 91 ≥ N × (sum of the 13 weekly forecasts).
- **Safety stock:** the minimum stock at the end of each week. It applies from the first week in which a new order of the product can arrive.
- **Maximum stock:** in a week in which a new order arrives, the stock at the start of the week, after deliveries, may not be above the maximum. Existing stock and open orders alone do not break the rule.
- **Conditions on stock**, such as "less than 10 days": they use the stock at the start of the week, after deliveries.
- **Rules that change data:** when a rule changes a value, such as a price, a lead time or a capacity, all calculations use the changed value.

## Imperfect Data

Like real company data, the dataset has gaps and errors. We do not list them: finding them is part of the challenge.

- When a rule depends on a missing or wrong value, your system must say so. It must not guess or silently skip the value.
- A gap that no active rule needs does not stop the plan. For example, the planning program skips a supplier and product pair without a lead time and prints a warning.

## Tests and Scoring

`INTERFACE.md` describes the interface, the format of the case files and the scoring. In short:

- A test case is a short conversation. The test script sends the planner's messages, approves each proposal and checks the plan that your system returns.
- The checker tests the basic constraints, the checks of each active rule and the cost. Different plans can be equally good, so it never compares plans line by line.
- The example cases have the format and the difficulty of the final test, including a long case with 10 turns. The final test has about twice as many cases with other rules, other documents and other difficulties.
- If a call fails or takes too long, the turn and the rest of its case get 0 points (a problem with `GET /rules` is only noted). The final test also has a time limit for all cases together: `python tests/run_tests.py --max-minutes 120` runs the examples with it.
- The final test also words its rules differently. To test another wording of an example rule, copy its case file and change `say`: the checks and the reference cost stay valid as long as the meaning is the same.

## What You Hand In

One link to your Git repository. Nothing else.

- If the repository is private, give read access to the account that we name at the start.
- At the code freeze, we clone the repository. We test the newest commit of its default branch at that time.
- The repository has a `Dockerfile` at its root that starts your system (see `INTERFACE.md`).
- Your system also has a simple way for a planner to talk to it, such as a chat. The final test uses only the interface, but the jury looks at this in your demo.
- Put the other deliverables of the brief into the repository too: your own evaluation, your decision log and your presentation. Say in the README of your repository where they are.
- Do not put an API key into the repository.

## Final Test

- We run your system on our computer from your `Dockerfile`, with our OpenAI API key in `OPENAI_API_KEY`. Use only OpenAI models.
- The data is the same `db.sqlite`. The rules are new.
- No code changes during the test. This applies to you and to your AI: the AI saves each rule as data, and code that you wrote before the test applies it.

## Bonus Tracks

| Folder | Track |
|---|---|
| `bonus/a_planner_changes/` | A: find the rules that nobody wrote down, from a log of past suggestions and what the planners did with them |
| `bonus/b_external_signal/` | B: from a news item to supplier inquiries, prepared supplier replies and new rules |

Each folder has its own README. The bonus tracks are not part of the automatic final test. They count in the jury's criteria.
