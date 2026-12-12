# CSEE x Spherecast starter kit: analysis

Scope: the starter kit in `challenge/` at commit `0e4ad18`. No kit file was changed. Helper scripts and raw outputs are in `analysis/`. All numbers below come from running code or SQL against `challenge/data/db.sqlite`, unless a statement is marked **INFERRED**.

## Executive summary

1. **The task.** Build an HTTP service with 6 calls (`/health`, `/reset`, `/message`, `/approve`, `/plan`, `/rules`). It turns planner text and files (`.txt` `.eml` `.csv` `.pdf`) into rules stored as data, then answers `proposal | question | data_gap | decline`. After approval it re-solves a CP-SAT purchase plan for 30 products, 6 suppliers, 2 warehouses and 13 weeks. Only OpenAI models are allowed, inside Docker with 4 CPUs and 6 GB of memory.
2. **The kit's baseline plan.** It costs **265,422.28 €**, is `FEASIBLE`, not proven optimal (bound 264,257.94, gap 0.44 %), has 119 order lines and loses 4,483 units of sales. It took 98–150 s wall time on a 16-thread laptop. Three runs gave **byte-identical plans**: the run is deterministic (8 workers, seed 1, a deterministic time limit of 60).
3. **The README formulas.** A script checked all **5,232** numbers in the example cases against them, with **0 mismatches**: min stock = `ceil(N·Σ13/91)`, max stock = `floor(N·Σ13/91)`, "less than N days" threshold = `ceil(N·Σ13/91)`. Rules apply from week `1 + min lead time` of the product, or from the week the rule names.
4. **Planted data errors.** `Supplier 3 Mekoralis Country = NULL`; `Supplier 4 Siamelle Country = 'TH'` while Lotavana has `'Thailand'`; `Supplier_Product (5,21) Wiszelka/Body Lotion LeadTimeWeeks = NULL`; `Supplier_Product (6,27) Castorella/Surface Cleaner Price = 195.0` (115× the alternative, 1.70); `Product 29 Kitchen Roll ShelfLifeDays = 0`. There are no orphans, duplicates or grid gaps.
5. **Scoring asymmetry.** A wrong plan scores −0.5, an unnecessary question 0, a correct ask or decline +1, a correct plan up to +1 (0.7 for the rules plus 0.3 for cost within 1–10 % of the reference). So: ask only when a case-like trigger exists (missing or wrong value touched, conflict with an active rule, real ambiguity). Never guess.
6. **The kit's checker knows 10 check types** (`end_stock_min`, `start_stock_min`, `lost_sales_max`, `start_stock_max_on_arrival`, `line_max` with an "unless stock below" exception, `sum` over quantity/spend/orders with an optional penalty, `order_size_min`, `stock_value_max`, `cost_max`, `multiple`). It also knows 7 kinds of data change (`lane`, `price` (optionally by week), `lead_time`, `min_order_quantity`, `demand`, `capacity` by week). That is effectively the space of the final test. Our rule vocabulary must cover all of it, not only the 6 types the examples use.
7. **What the planner lacks.** It has no rule hooks apart from the exposed variables and a `cost_terms` list. It hardcodes one price per lane, one capacity per warehouse and fixed demand. Per-week prices, per-week capacities, demand changes and new lanes all need a generic "effective data" layer before `build_model`.
8. **Time is a real constraint.** Each call has 300 s, and all cases together have 120 min (about 2 × 33 turns, roughly 1.8 min per turn). Each baseline solve already takes 100–150 s, and Docker with 4 CPUs will be slower (**INFERRED**). We need a cached basic plan, a shorter or hinted solve, and one solve per turn.
9. **The skeleton scores 3.7 %.** It declines everything and only gets ex-13 turn 1 right (the 90-day rule is impossible: warehouse capacity allows at most **52 days** for all products).
10. **Recommendation.** An LLM produces structured JSON in a small, closed rule vocabulary. Deterministic code resolves names to ids, runs data-gap SQL checks, and runs a CP-SAT feasibility or conflict check with assumptions. Then proposal, approval, compile, solve, and a deterministic diff that the LLM turns into prose. Ask the mentors first about the model list, the safety-stock start week under changed lanes, and the data-gap policy (section 8.4).

---

## 1. Repo map

### 1.1 Tree (without `.git`, `challenge/.venv`)

```
RuleCast/
├── README.md                     # one-line repo title "# RuleCast"
├── .gitignore                    # untracked; standard Python template, but saved as UTF-16LE -> git cannot read it, see note
├── ANALYSIS.md                   # this report
├── analysis/                     # our helper scripts and outputs (new)
│   ├── data_quality.sql          # 24 named audit queries (section 3.4)
│   ├── run_sql.py                # runs a .sql file of named queries read-only
│   ├── run_baseline.py           # builds/solves the kit model, prints size, cost breakdown, order summary
│   ├── verify_case_formulas.py   # recomputes all example-case check numbers from README definitions
│   ├── suggestion_log_patterns.py# bonus A: loads suggestion_log.csv next to the DB and runs pattern queries
│   └── out/                      # plan_r1..r3.json, r2/r3.log, data_quality_results.txt, skeleton_report.json, ...
└── challenge/                    # the starter kit, unchanged
    ├── README.md                 # data model, basic plan, definitions, scoring summary
    ├── INTERFACE.md              # fixed interface of the final test, case format, scoring
    ├── challenge.pdf             # 6-page brief (levels, ground rules, deliverables, judging)
    ├── Dockerfile                # python:3.12-slim, installs ortools, runs service_skeleton/server.py
    ├── .dockerignore / .gitignore# exclude .venv, __pycache__, plan.json, report.json, *.original.sqlite
    ├── data/db.sqlite            # the dataset (9 tables)
    ├── planner/planner.py        # CP-SAT planning program (load_data, build_model, solve, main)
    ├── planner/requirements.txt  # ortools==9.15.6755 (the only dependency)
    ├── service_skeleton/server.py# stdlib http.server implementation of the interface; declines everything
    ├── tests/checker.py          # simulates a plan, checks basic constraints + rule checks, computes cost
    ├── tests/run_tests.py        # plays the planner against a URL, scores cases
    ├── tests/scoring.json        # scoring constants
    ├── examples/cases/ex-01..17.json      # 17 cases, 33 turns, levels 1-5 + "long"
    ├── examples/documents/       # brenkhof_thread.eml, purchasing_policy_2027.pdf,
    │                             # operations_meeting_notes.txt, minimum_stock_list.csv
    └── bonus/
        ├── a_planner_changes/    # README.md + suggestion_log.csv (635 rows)
        └── b_external_signal/    # README.md, news/ (6 .md), supplier_replies/ (6 .txt)
```

Note: the root `.gitignore` (now a standard Python template) is saved as UTF-16LE with CRLF line endings, and git does not read UTF-16 ignore files, so none of its patterns apply. Re-save it as UTF-8. It also no longer lists `__MACOSX/`.

### 1.2 Dependencies, Python, install and run

| Item | Value |
|---|---|
| Python required | "3.10 or newer" (README Quick Start). Code uses `dict | None` and `list[int]`, so ≥ 3.10. Docker image: `python:3.12-slim`. |
| Python used here | 3.12.4 (Anaconda), Windows 11 |
| Dependencies | `ortools==9.15.6755` only. `checker.py` and `run_tests.py` use only the stdlib. We also installed `pypdf` 7.3.1 in the venv, for reading PDFs during this analysis only. |
| Install (done) | `cd challenge && python -m venv .venv && .venv/Scripts/python -m pip install -r planner/requirements.txt` |
| Baseline (done) | `.venv/Scripts/python planner/planner.py --db data/db.sqlite --out plan.json`, then `python tests/checker.py --db data/db.sqlite --plan plan.json` gave "The plan obeys the basic constraints. Cost: 265,422.28 euros" |
| Skeleton + tests (done) | Started the server on a **copy** of the DB (`DB_PATH=analysis/out/skeleton_db/db.sqlite PORT=8765`), then `python tests/run_tests.py --url http://localhost:8765`. Score 3.7 % (section 6.3). |
| Docker | `docker build` failed here: "failed to connect to the docker API at npipe:////./pipe/dockerDesktopLinuxEngine". Docker Desktop is installed (29.1.3) but not running. **Not verified.** |

The skeleton writes `db.original.sqlite` next to `DB_PATH` and copies it back on every `/reset` (server.py:24, 38, 109-110). Point `DB_PATH` at a copy when you run it locally.

---

## 2. README and documentation

### 2.1 Definitions with exact formulas and units

| Term | Kit text (quoted) / source | Formula as implemented and verified |
|---|---|---|
| Planning horizon | "The plan covers weeks 1 to 13 of 2027. Week 1 starts on Monday, 4 January 2027." `Settings = ('2027-01-04', 13)` | `weeks = 1..PlanningWeeks` (planner.py:57) |
| Week | "calendar weeks from Monday to Sunday … week 13 on 29 March 2027" (README:166) | date → week: `(date − 2027-01-04).days // 7 + 1` (planner.py:104, checker.py:75) |
| Month, quarter | "a week belongs to the month of its Monday. January is weeks 1 to 4, February weeks 5 to 8, March weeks 9 to 13. 'This quarter' means weeks 1 to 13." (README:167) | Jan = {1..4}, Feb = {5..8}, Mar = {9..13} |
| Lead time | `Supplier_Product.LeadTimeWeeks` in weeks. "an order in week 1 with a lead time of 2 weeks is available at the start of week 3. Every order must arrive by week 13." | arrival week = order week + LT, and it must be ≤ 13 (planner.py:149, checker.py:158) |
| Open orders | "arrive in the week of their delivery date. The plan cannot change them." | `Purchase_Order WHERE Status='open'`, bucketed by delivery week (planner.py:102-106). 22 lines arrive in weeks 1, 2, 3 and 5. |
| MOQ | "an order line is either zero or at least this quantity" (per supplier, product, warehouse, week) | `q ≥ MOQ·y`, `q ≤ U·y` (planner.py:156-157) |
| Order / order line | "Order: all products that one supplier gets for one warehouse in one week. An order line is one product in an order." | order key `(s,w,t)`, line key `(s,p,w,t)` |
| Order cost | `Supplier.OrderCost`, € "paid once per supplier, warehouse and week" | `Σ OrderCost·z[s,w,t]` |
| Purchase cost / spend | `Price` €/unit. Spend = "quantity × price … the week in which the order is placed decides which price applies. Spend does not include the order cost, and it does not include the open orders." | `Σ q·price(s,p,t)` (checker.py:259-262, 308-311) |
| Storage cost | `Product.StorageCost` "in euros per unit and week", "paid for each unit in stock at the end of a week" | `Σ StorageCost·E[p,w,t]` |
| Shortage cost | `Product.ShortageCost` "in euros per missing unit". "Sales are lost only when the stock is empty" | `Σ ShortageCost·LS[p,w,t]` |
| Remaining stock | "each unit in stock at the end of week 13 is worth 80% of the lowest purchase price of the product, over all its suppliers" | `−0.8·min_s price(s,p)·Σ_w E[p,w,13]`. The minimum covers **all** lanes, including the lane with a missing lead time (planner.py:79 before the skip at 80-85, checker.py:320 uses the week-13 price). |
| Capacity | `Warehouse.Capacity` in units. "at the end of a week, the stock in a warehouse cannot exceed its capacity" | `Σ_p E[p,w,t] ≤ Cap_w(t)` (planner.py:183-185, checker.py:189-199) |
| Demand | "The demand of a warehouse is the sum of the forecasts of its retailers." | `D[p,w,t] = Σ_{r: r.WarehouseId=w} Forecast[p,r,t]` (planner.py:92-98) |
| Days of stock | "a stock of S units has at least N days when S × 91 ≥ N × (sum of the 13 weekly forecasts)" (README:170) | Minimum: `S ≥ ceil(N·Σ13/91)`. Maximum: `S ≤ floor(N·Σ13/91)`. Verified on all case items (section 4.5). |
| Safety stock | "the minimum stock at the end of each week. It applies from the first week in which a new order of the product can arrive." | `E[p,w,t] ≥ ceil(N·Σ13/91)` for `t ≥ 1 + min_s LT(s,p)`. Lanes with a NULL LT are ignored for the min (verified). |
| Maximum stock | "in a week in which a new order arrives, the stock at the start of the week, after deliveries, may not be above the maximum. Existing stock and open orders alone do not break the rule." | `new_arrivals[p,w,t] > 0 ⇒ B[p,w,t] ≤ floor(N·Σ13/91)` (checker.py:234-241) |
| Condition on stock | "'less than 10 days': they use the stock at the start of the week, after deliveries" | `B[p,w,t_order] < ceil(N·Σ13/91)` (checker.py:242-253) |
| Rules that change data | "all calculations use the changed value" | checker `apply_changes` (checker.py:82-112) |
| Basic-plan determinism | "fixed solver settings, so the same data always gives the same plan. A plan is defined by its new orders only." | section 4.4 |

### 2.2 Rules of the game (quoted or near-quoted)

1. Use only OpenAI models, through `OPENAI_API_KEY` read from the environment. Never commit a key (README:12, INTERFACE §1).
2. A `Dockerfile` at the repo root. Port 8000, `--cpus=4 --memory=6g`, `DB_PATH=/data/db.sqlite` (writable, tables may be added), `GET /health` must return 200 within 5 min.
3. Each call has 5 min, `GET /rules` 60 s, and all cases together 120 min. A failing call zeroes the rest of its case.
4. **Rules are data.** "The AI may not write and run new code for a rule, but it may look up data with read-only queries" (brief p. 3).
5. **Rules stay active.** "It replaces an earlier rule only if the planner says so. If both cannot hold, the system asks."
6. **Reproducible:** the same saved rules and the same data give the same plan.
7. **Nothing goes live without approval:** `GET /plan` must return the old plan until `/approve` (−0.5 otherwise).
8. **No code, prompt or data changes during the test.** The newest commit of the default branch at code freeze is used.
9. **Data gaps:** "must say so. It must not guess or silently skip the value." "A gap that no active rule needs does not stop the plan."
10. `/reset` "deletes all rules and all answers of the planner, and it restores the data to its original state. After a reset, `GET /plan` returns the basic plan."
11. `orders` lists only **new** orders (not the open ones), with `OrderWeek` = week placed. Integer quantities from 1 to 1e9.
12. The texts of `question` and `data_gap` must **name the cause** (product, supplier, rule or value). This is matched with `contains_word` (run_tests.py:113-139).
13. Deliverables: a repo link, a chat-like UI for the demo, your own evaluation, a one-page decision log, a presentation, and a README saying where they are.

### 2.3 Constraints on our solution (derived)

- Same rules + same data → same plan: CP-SAT with fixed `num_workers`, `random_seed` and `max_deterministic_time` (not wall time). The LLM is *not* in this path once a rule is stored.
- The LLM output must be **validated JSON** in a closed vocabulary. Code compiles it into constraints and never evaluates free-form expressions.
- The basic plan must be ready after `/reset` fast: cache it at startup (the skeleton does, server.py:40-43).
- The /message → /approve split: computing the new plan in `/message` (pending) is allowed as long as `GET /plan` still returns the old plan.

### 2.4 Ambiguities / open questions found in the docs

| # | Ambiguity | Where |
|---|---|---|
| A1 | Safety-stock start week "first week in which a new order of the product can arrive": should it be recomputed when a rule closes a supplier, adds a lane or changes a lead time? The examples only show the static `1 + min LT` over DB lanes. | README:171 |
| A2 | "Maximum stock": do weeks *before* the first possible arrival count? In ex-12 and ex-16 the checks start at `1 + min LT`, but no arrival is possible before then anyway. | README:172 |
| A3 | The remaining-stock value with a per-week price change: the checker uses the **week-13** price (checker.py:320). The kit planner has no per-week prices. | checker vs planner |
| A4 | How percentages of capacity are rounded (40 % × 86,000 = 34,400 exactly; other values may give fractions). | ex-15 |
| A5 | Which OpenAI models are allowed: "We tell you at the start". | README:14 |
| A6 | Is a "wrong value" (e.g. price 195 €) a data gap only when an active rule *forces* that lane, or also when the optimizer could choose it? | README:176-181 |
| A7 | "Products from Thailand" when a product has suppliers in several countries: ex-11 expects a question first, then the planner says "at least one supplier". Would the final test treat every country rule like this? | ex-11 |
| A8 | The weights of the cost score versus speed: the reference plans are slightly better than the kit baseline (ex-07 final reference 265,371.36 vs our 265,422.28 = −50.92 €). The 1 % tolerance (~2.65 k€) absorbs this. | scoring |

---

## 3. Dataset (SQLite)

### 3.1 Tables

All counts were measured. PK = primary key, FK = foreign key. SQLite foreign-key enforcement is off by default (Q04 shows 0 orphans anyway).

| Table | Columns (type, constraints) | PK / FK | Rows | 3 sample rows |
|---|---|---|---|---|
| `Product` | Id INT, SKU TEXT UNIQUE, Name TEXT UNIQUE, Category TEXT, ShelfLifeDays INT, StorageCost REAL >0, ShortageCost REAL >0 | PK Id | 30 | `(1,'SNK-001','Coconut Chips 100 g','Snacks',270,0.019,2.98)`, `(2,'SNK-002','Mango Chips 80 g','Snacks',270,0.021,4.17)`, `(3,'SNK-003','Rice Crackers 150 g','Snacks',270,0.014,2.21)` |
| `Supplier` | Id INT, Name TEXT UNIQUE, Country TEXT **nullable**, OrderCost REAL >0 | PK Id | 6 | `(1,'Lotavana Foods','Thailand',320.0)`, `(2,'Brenkhof Produktion','Germany',60.0)`, `(3,'Mekoralis Trading',NULL,300.0)` |
| `Supplier_Product` | SupplierId INT, ProductId INT, Price REAL >0, LeadTimeWeeks INT >0 **nullable**, MinOrderQuantity INT >0 | PK (SupplierId, ProductId); FK → Supplier, Product | 45 | `(1,1,1.6,6,800)`, `(1,2,1.75,6,500)`, `(1,5,1.16,6,300)` |
| `Warehouse` | Id INT, Name TEXT UNIQUE, Capacity INT >0 | PK Id | 2 | `(1,'Hamburg',86000)`, `(2,'Munich',81000)` |
| `Retailer` | Id INT, Name TEXT UNIQUE, WarehouseId INT | PK Id; FK → Warehouse | 5 | `(1,'Nordkorba',1)`, `(2,'Frischwella',1)`, `(3,'Drogarina',1)` (+ `(4,'Vendimora',2)`, `(5,'Koopelio',2)`) |
| `Stock` | ProductId INT, WarehouseId INT, Quantity INT ≥0 | PK (ProductId, WarehouseId); FK → Product, Warehouse | 60 | `(1,1,603)`, `(1,2,2118)`, `(2,1,3135)` |
| `Purchase_Order` | Id INT, OrderNumber TEXT, SupplierId INT, ProductId INT, WarehouseId INT, Quantity INT >0, OrderDate TEXT, DeliveryDate TEXT (> OrderDate), Status TEXT IN ('open','received') | PK Id; FK (SupplierId, ProductId) → Supplier_Product; WarehouseId → Warehouse | 612 (590 received / 319 orders; 22 open / 12 orders) | `(1,'PO-0001',3,30,2,3000,'2024-12-02','2025-01-07','received')`, `(2,'PO-0002',6,18,2,3200,'2024-12-02','2024-12-23','received')`, `(3,'PO-0003',1,2,1,4300,'2024-12-09','2025-01-20','received')` |
| `Forecast` | ProductId INT, RetailerId INT, Week INT 1..13, Quantity INT ≥0 | PK (ProductId, RetailerId, Week); FK → Product, Retailer | 1,950 (= 30 × 5 × 13) | `(1,1,1,258)`, `(1,1,2,242)`, `(1,1,3,250)` |
| `Settings` | PlanningStart TEXT, PlanningWeeks INT | none | 1 | `('2027-01-04', 13)` |

### 3.2 ER diagram

```mermaid
erDiagram
    Supplier ||--o{ Supplier_Product : offers
    Product  ||--o{ Supplier_Product : "offered as"
    Supplier_Product ||--o{ Purchase_Order : "ordered in"
    Warehouse ||--o{ Purchase_Order : receives
    Warehouse ||--o{ Stock : holds
    Product   ||--o{ Stock : "stored as"
    Warehouse ||--o{ Retailer : supplies
    Retailer  ||--o{ Forecast : "expects sales"
    Product   ||--o{ Forecast : "forecast for"
    Product { int Id PK
              text SKU UK
              text Name UK
              text Category
              int ShelfLifeDays
              real StorageCost
              real ShortageCost }
    Supplier { int Id PK
               text Name UK
               text Country "nullable"
               real OrderCost }
    Supplier_Product { int SupplierId PK,FK
                       int ProductId PK,FK
                       real Price
                       int LeadTimeWeeks "nullable"
                       int MinOrderQuantity }
    Warehouse { int Id PK
                text Name UK
                int Capacity }
    Retailer { int Id PK
               text Name UK
               int WarehouseId FK }
    Stock { int ProductId PK,FK
            int WarehouseId PK,FK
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
    Forecast { int ProductId PK,FK
               int RetailerId PK,FK
               int Week PK
               int Quantity }
    Settings { text PlanningStart
               int PlanningWeeks }
```

### 3.3 Business meaning and joins

- **Product** (30): five categories with 6 products each, in contiguous id blocks: Snacks 1–6, Drinks 7–12, Pantry 13–18, Personal Care 19–24, Household 25–30 (Q24). Category names are the only product grouping. Groups like "coconut products" exist only in names (`Name LIKE '%Coconut%'` → 1, 7, 14).
- **Supplier** (6): 1 Lotavana (Thailand), 2 Brenkhof (Germany), 3 Mekoralis (NULL), 4 Siamelle ('TH'), 5 Wiszelka (Poland), 6 Castorella (Spain).
- **Supplier_Product** (45 lanes): which supplier can deliver what, at which price, LT and MOQ. 15 products have 2 lanes and 15 have 1 (Q13). 16 products have exactly one *usable* lane (Q15), because product 21 loses its Wiszelka lane to the NULL lead time.
- **Warehouse ↔ Retailer**: Hamburg (1) serves Nordkorba, Frischwella and Drogarina. Munich (2) serves Vendimora and Koopelio. Demand per warehouse = forecasts of its retailers. 13-week demand: Hamburg 149,040 units (1,637.8/day), Munich 139,808 (1,536.4/day) (Q19).
- **Stock**: start stock for each (product, warehouse). Totals: Hamburg 34,512 of 86,000 capacity, Munich 40,990 of 81,000. Lowest cover is about 7.7 days (Lime Soda in Hamburg, Q18).
- **Purchase_Order**: 2 years of history (OrderDate 2024-12-02 … 2026-12-28; all order dates are Mondays) plus 22 open lines in 12 orders arriving 2027-01-04 … 2027-02-01 (plan weeks 1, 2, 3, 5; Q20). The lines of one `OrderNumber` share supplier, warehouse and order date, but 132 orders have lines with **different delivery dates** (normal partial deliveries, not an error).
- **Join paths**: product → lanes → supplier (country, order cost); product × warehouse → stock; product × retailer → forecast → (retailer.warehouse) demand; open POs → arrivals per (product, warehouse, week).

### 3.4 Data quality audit

The queries are in `analysis/data_quality.sql` (Q01–Q24). Run them with `python analysis/run_sql.py analysis/data_quality.sql`. The full output is in `analysis/out/data_quality_results.txt`.

| # | Check (query) | Result | Rows | Rules it breaks |
|---|---|---|---|---|
| 1 | NULLs (Q01, Q02) | 2 NULLs | `Supplier 3 Mekoralis Trading: Country NULL`; `Supplier_Product (5,21) Wiszelka / Body Lotion 250 ml: LeadTimeWeeks NULL` | Any country-scoped rule ("from Thailand", "EU suppliers", "Asian suppliers"). Mekoralis supplies products 1, 3, 4, 5, 9, 13, 28, 30. Any rule that **needs** the Wiszelka Body Lotion lane: Brenkhof closure, "buy Body Lotion from Wiszelka", lead-time based rules for product 21. The planner skips this lane with only a printed warning (planner.py:80-85, 238-241). |
| 2 | Inconsistent spelling (Q03) | `'TH'` vs `'Thailand'` | Supplier 4 Siamelle = 'TH', supplier 1 Lotavana = 'Thailand' | A country filter on the literal 'Thailand' silently drops Siamelle (products 3, 6, 19, 20). ex-11 turn 2 allows a question naming "TH"/"Siamelle". |
| 3 | Orphan FKs (Q04) | 0 in all 9 checks | – | – |
| 4 | Grid completeness (Q05) | Stock 60/60, Forecast 1950/1950, Settings 1 | – | – (the planner indexes `data.stock[...]` and `data.demand[...]` without defaults, so a gap would crash it with a KeyError) |
| 5 | Duplicates (Q06) | none | – | – |
| 6 | Zero / impossible values (Q07, Q08) | `Product 29 Kitchen Roll 4-pack ShelfLifeDays = 0`; every other Household product has 1080 | 1 row | Shelf-life rules ("never hold more than half the shelf life", "no stock older than…"). No Stock or Forecast zeros. |
| 7 | Price outlier (Q09, Q10) | `Supplier_Product (6,27) Castorella / Surface Cleaner 750 ml Price = 195.0`. The other lane, Wiszelka, costs 1.70 (ratio 114.7). Max of every other lane ≤ 4.60. | 1 row | Spend budgets that include Castorella; rules forcing Surface Cleaner to Castorella (e.g. a Wiszelka closure plus a min stock on product 27). **INFERRED** decimal error (1.95). Spend checks use the 195 € price as stored. |
| 8 | Lead time vs history (Q11) | Only (5,21) differs: master NULL, history 2 lines, avg 3.36 weeks. All other lanes match the history within 0.5 week. | 1 | The history suggests 3 weeks, but the rules say do not guess: report it as a data_gap. |
| 9 | Lead-time outliers (Q12) | none (LT ∈ {2, 3, 5, 6}) | – | – |
| 10 | Products with several suppliers (Q13) | 15 products | 1, 3, 5, 7, 9, 10, 13, 14, 18, 19, 21, 24, 26, 27, 30 | Supplier- and country-scoped rules are ambiguous for these. |
| 11 | Ambiguous country of supply (Q14) | 17 products | Thailand + unknown: 1, 5, 13. TH + unknown: 3. Unknown only: 4, 28. Thailand + Spain: 7. Thailand + Germany: 14. Germany + TH: 19. Germany + unknown: 9. Unknown + Poland: 30. The rest are EU-mixed (10, 18, 21, 24, 26, 27). | "products from country X" rules (ex-11) |
| 12 | Single usable lane (Q15) | 16 products | 2, 4, 6, 8, 11, 12, 15, 16, 17, 20, 21, 22, 23, 25, 28, 29 | Supplier closures, quantity caps and budgets can force lost sales for these. That is legal, but it should be stated in the explanation. |
| 13 | Suppliers without products / products without lane, stock or forecast (Q16) | none | – | – |
| 14 | Demand outliers (Q17) | none outside 0.5×–1.5× of the product/retailer mean | – | Forecasts are smooth; demand-change rules must come from text. |
| 15 | PO consistency (Q20–Q23) | Status consistent with dates (open ⇔ delivery ≥ 2027-01-04). 0 history lines below the current MOQ. Every lane was ordered at least once. | – | – |

Capacity facts (computed, `analysis/verify_case_formulas.py` logic): a uniform "N days for every product" needs `Σ_p ceil(N·Σ13/91)` units at the end of a week. N = 25 needs 40,958 (Hamburg) / 38,425 (Munich). N = 90 needs 147,416 / 138,285, far above 86,000 / 81,000. **The largest N that fits is 52 in both warehouses.** That is why ex-13's 90 days is impossible.

---

## 4. Planning program (CP-SAT)

### 4.1 Walk-through of `challenge/planner/planner.py`

| Step | Lines | What happens |
|---|---|---|
| Constants | 24, 26 | `MONEY_SCALE = 1000` (euros → integer milli-euros); `REMAINING_STOCK_VALUE = 0.8` |
| `Data` dataclass | 29-49 | weeks, start, products, suppliers, lanes, warehouses, demand, stock, open_arrivals, lowest_price, skipped_lanes |
| `load_data` | 52-111 | Read-only connection. `lowest_price` is taken over **all** lanes (79) *before* NULL-LT lanes are skipped (80-85). Demand = SUM of forecasts per (product, warehouse of retailer, week) (92-98). Open POs → arrival week `(DeliveryDate − start)//7 + 1` (102-106). Product `ShelfLifeDays`, `SKU` and supplier country are loaded only partly (country yes, shelf life **no**). |
| `Model` dataclass | 114-132 | exposes `cp_model`, `quantity`, `line_ordered`, `order_placed`, `start_stock` (LinearExpr), `end_stock`, `lost_sales`, `cost_terms`. This is the only "hook". |
| `build_model` | 135-197 | variables and constraints (4.2) |
| `solve` | 200-227 | `minimize(sum(cost_terms))`, `num_workers = 8`, `random_seed = 1`, `interleave_search = True`, `max_deterministic_time = 60.0` (default). Returns `None` unless OPTIMAL or FEASIBLE. Orders = lines with value > 0, sorted by key. |
| `main` | 230-248 | CLI `--db --out --time`. Prints warnings for skipped lanes, writes `{"orders": [...]}`. |

### 4.2 Model in math

Sets: `W` = warehouses {1, 2}; `T` = {1..13}; `P` = products; lanes `L = {(s,p) : LT_sp not NULL}`. A line variable exists only if `t + LT_sp ≤ 13` (line 149).

Decision variables:

| Variable | Index | Domain | Line |
|---|---|---|---|
| `q[s,p,w,t]` (quantity) | (s,p) ∈ L, w, t with t+LT ≤ 13 | `0 .. U_spw`, where `U_spw = ceil(22 · avgWeeklyDemand_pw) + MOQ_sp` | 152-153 |
| `y[s,p,w,t]` (line_ordered) | same | {0,1} | 154 |
| `z[s,w,t]` (order_placed) | (s,w,t) that has ≥ 1 line var | {0,1} | 158-160 |
| `E[p,w,t]` (end_stock) | all p, w, t | `0 .. Cap_w` | 168 |
| `LS[p,w,t]` (lost_sales) | all p, w, t | `0 .. D[p,w,t]` | 169 |
| `e[p,w,t]` (stock_is_empty) | all p, w, t | {0,1} | 179 |
| `B[p,w,t]` (start_stock) | expression, not a variable | – | 176 |

Constraints:

```
MOQ_sp · y[s,p,w,t] ≤ q[s,p,w,t] ≤ U_spw · y[s,p,w,t]                       (156-157)
y[s,p,w,t] ≤ z[s,w,t]                                                        (161)
B[p,w,t] = E[p,w,t-1] (or Stock[p,w] if t=1) + Open[p,w,t] + Σ_s q[s,p,w,t-LT_sp]  (170-176)
E[p,w,t] = B[p,w,t] − D[p,w,t] + LS[p,w,t]                                   (177)
LS[p,w,t] ≤ D[p,w,t] · e[p,w,t];   e[p,w,t] = 1 ⇒ E[p,w,t] = 0               (180-181)
Σ_p E[p,w,t] ≤ Cap_w                                                         (183-185)
```

Objective (all coefficients are `round(x·1000)` integers, lines 187-196):

```
min  Σ 1000·price_sp · q[s,p,w,t]                  purchase
   + Σ 1000·OrderCost_s · z[s,w,t]                 order cost
   + Σ 1000·StorageCost_p · E[p,w,t]               storage
   + Σ 1000·ShortageCost_p · LS[p,w,t]             shortage
   − Σ round(1000·0.8·minPrice_p) · E[p,w,13]      remaining stock value
```

Output: `{"status", "cost" = objective/1000, "lower_bound", "seconds", "orders": [{SupplierId, ProductId, WarehouseId, OrderWeek, Quantity}]}`. `main` writes only `orders`.

### 4.3 Baseline run (`analysis/run_baseline.py`)

| Metric | Value |
|---|---|
| Model size | **4,050 variables, 4,772 constraints** (802 `q`, 802 `y`, 106 `z`, 780 `E`, 780 `LS`, 780 `e`), build time 0.1 s |
| Skipped lanes | `{'SupplierId': 5, 'ProductId': 21, 'reason': 'lead time is missing'}` |
| Status | `FEASIBLE` (not OPTIMAL) |
| Objective | **265,422.280 €**; lower bound 264,257.941 € (gap 0.44 %) |
| Solve wall time | 98.3 s (r1), 109.2 s (r2), 150.5 s (r3, ran while the skeleton solved in parallel) on a 16-thread Windows laptop. The README says "about 1 minute". |
| Checker | valid; cost 265,422.28 = purchase 236,362.88 + order 4,260.00 + storage 16,742.28 + shortage 18,373.76 − remaining 10,316.64. The solver objective equals the checker cost exactly. |
| Lost sales | 4,483 units, all in weeks 2–4 (before any new order can arrive): (2,Munich) 953, (3,Munich) 696, (20,Hamburg) 1,585, (25,Hamburg) 591, (27,Munich) 366, (28,Hamburg) 157, (29,Munich) 135 |
| Lines / orders | 119 lines, 29 orders. Units by warehouse: Hamburg 55,711, Munich 75,722. |

Units ordered per supplier and order week (weeks 3, 11, 12 and 13 have no orders):

| Supplier | W1 | W2 | W4 | W5 | W6 | W7 | W8 | W9 | W10 | Total | Lines | Orders | Spend € |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 Lotavana | 10,860 | | 8,816 | | | | | | | 19,676 | 13 | 3 | 34,674.00 |
| 2 Brenkhof | 2,039 | 10,104 | | 4,325 | 3,900 | 6,681 | | 5,757 | 4,200 | 37,006 | 42 | 9 | 59,078.40 |
| 3 Mekoralis | 7,751 | | 5,561 | 5,172 | | | | | | 18,484 | 16 | 4 | 38,316.60 |
| 4 Siamelle | 9,822 | | | | | | | | | 9,822 | 6 | 2 | 18,968.50 |
| 5 Wiszelka | 9,325 | | 8,295 | | 3,480 | 7,895 | 4,966 | | | 33,961 | 30 | 7 | 56,750.55 |
| 6 Castorella | 3,254 | | 4,018 | | | 2,118 | 3,094 | | | 12,484 | 12 | 4 | 28,574.83 |
| **Total** | 43,051 | 10,104 | 26,690 | 9,497 | 7,380 | 16,694 | 8,060 | 5,757 | 4,200 | **131,433** | 119 | 29 | 236,362.88 |

End-of-week stock in the baseline. Hamburg: 34,543 → peak 57,489 (week 3) → 5,866. Munich: 29,968 → peak 39,447 (week 7) → 2,054. The capacity never binds in the baseline. With ex-15's 40 % (34,400 in weeks 7–10), Hamburg's baseline week 7 (39,712) would break it.

### 4.4 Determinism

- `plan_r1.json`, `plan_r2.json` and `plan_r3.json` have the **same MD5** (`f72eef268f1d50034af9ee7790f4d869`), the same objective (265,422.280) and the same bound, even though wall time ranged from 98 to 150 s under different machine load. Deterministic because `num_workers = 8`, `random_seed = 1`, and `max_deterministic_time = 60` instead of a wall-clock limit (planner.py:209-212).
- Caveats (**INFERRED**): the plan depends on `num_workers`, the OR-Tools version and possibly the platform build. Docker `--cpus=4` does **not** change `num_workers` (still 8), so the plan stays the same and only wall time grows. Changing `num_workers` to 4 would give a different (still deterministic) plan. Pin `ortools==9.15.6755`.

### 4.5 Days/safety stock → units

The planner has **no** days-of-stock logic. `average_weekly_demand` (140-143) is used only for the quantity upper bound. The conversion is in the README (2.1). We verified it against every example-case item (`analysis/verify_case_formulas.py`: **5,232 matched, 0 mismatched**):

- Demand window: **all 13 forecast weeks** for that product **in that warehouse** (sum over the warehouse's retailers), divided by 91 days. Not a rolling window, not per week.
- `≥ N days` → `ceil(N·Σ13/91)`. Example: Coconut Water in Hamburg, Σ13 = 4,612, 30 days → `ceil(1520.4)` = **1521** (ex-01 item `[7,1,4,1521]`).
- `≤ N days` → `floor(N·Σ13/91)` (ex-12: 30 days → 1520).
- `< N days` condition → `B < ceil(N·Σ13/91)` (ex-04: Ginger Shot in Hamburg, 10 days → 417).
- First week = `1 + min LT over non-NULL lanes of the product`, or the rule's own "from week k" if that is later (ex-05 R3 starts at week 8). First possible arrival week per product: `{1:6, 2:7, 3:6, 4:6, 5:6, 6:7, 7:4, 8:3, 9:3, 10:3, 11:4, 12:3, 13:6, 14:3, 15:7, 16:4, 17:4, 18:4, 19:3, 20:7, 21:3, 22:4, 23:3, 24:3, 25:4, 26:3, 27:4, 28:6, 29:4, 30:4}`.

### 4.6 Weaknesses for our purpose

1. **Hardcoded data**: one price per lane in the objective (188), one capacity per warehouse (168, 185), demand straight from the DB, lanes only from the DB. The checker supports `price_by_week`, `capacity_by_week`, demand changes and new lanes (checker.py:82-112); the planner supports none of them. Fix: an *effective-data* layer (base data + approved data-change rules), generic and computed before `build_model`.
2. **No rule hooks** beyond the exposed dicts. There is no per-(p,w,t) "arrival indicator", no per-order quantity expression and no per-week capacity. These need generic helpers: `arrives[p,w,t]`, `order_qty[s,w,t]`, `spend(selection)`.
3. **`end_stock` domain = capacity** (168). With per-week capacity, the domain must use the maximum capacity and the per-week limit must be a constraint.
4. **Quantity upper bound** `U = ceil(22·avg) + MOQ` (152). This is an artificial cap. It could cut off feasible plans for rules that force a few large orders, e.g. "order from X at most once this quarter" or a long closure plus a high safety stock (**INFERRED**, check per rule type).
5. **Silent skipping**: NULL-LT lanes are dropped with only a `print` (80-85, 238-241). For our service this must become a structured data-gap signal whenever a rule needs that lane.
6. **Not optimal**: FEASIBLE with a 0.44 % gap after 60 deterministic units. More rules make the model harder, and the cost score already loses points from 1 % above the reference.
7. **Time**: 100–150 s per solve on 16 threads. One solve per `/approve` plus possible feasibility checks in `/message` must fit into 300 s per call and 120 min in total under 4 CPUs (risk R1).
8. **Infeasibility**: `solve` returns `None` and `main` exits with "No plan is possible." There is no explanation and no conflict core. We need `add_assumptions` / `sufficient_assumptions_for_infeasibility()` with one literal per rule.
9. **Unused fields**: `ShelfLifeDays`, `SKU`, PO history and supplier country are not modelled. Rules about them need new generic constraint types.
10. **Rounding**: `round(price·1000)` is exact for all current prices (≤ 3 decimals). A 6 % increase (1.6 → 1.696) is still exact. Arbitrary percentages may round at 0.001 €, which is negligible.

---

## 5. Example rules

### 5.1 Case table (17 cases, 33 turns)

| Id | Lvl | Rule text (short) | Expected | Expected result (checks) | Concept |
|---|---|---|---|---|---|
| ex-01 | 1 | "Keep 30 days of safety stock for all drinks." | proposal | `end_stock_min` for products 7–12 × 2 warehouses from the first arrival week; ref cost 271,712.00 | scope: category; days→units |
| ex-02 | 1 | "Wiszelka … Do not order anything from them in weeks 4, 5 and 6." | proposal | `line_max 0` for supplier 5, all its products, weeks 4–6; ref 265,548.87 | scope: supplier; time list; forbid |
| ex-03 | 1 | "at least 500 units of Olive Oil 500 ml in each warehouse at the end of the week" | proposal | `end_stock_min` (17, w1/w2, weeks 4–13, 500); ref 266,908.11 | scope: product by name; units |
| ex-04 | 2 | "Order from Brenkhof only every second week, starting in week 1, except for products with less than 10 days of stock." | proposal | `line_max 0` in even weeks 2–10 for supplier 2, unless start stock < ceil(10·Σ/91); ref 265,415.12 | time pattern; exception on stock condition |
| ex-05 | 2 | "Snacks need 25 days … in Hamburg. In Munich, 15 days" then "from week 8 on, snacks need 35 days in both warehouses. The values for the weeks before stay" | proposal, proposal | R1 + R2 (warehouse-specific); then R3 for weeks 8–13 *added*; refs 271,564.00 / 276,271.27 | per-warehouse values; from-week; stacking |
| ex-06 | 2 | "In weeks 1 to 4, spend at most 90,000 euros … Drinks do not count" | proposal | `sum spend ≤ 90000` over products ∉ Drinks, order weeks 1–4; ref 265,395.80 | aggregation; exclusion |
| ex-07 | 2 | close Castorella weeks 2–4 → "Replace the old rule" weeks 6–8 → "Remove the closure rule completely" | proposal ×3 | R1 → R2 only → no rules; refs 265,368.70 / 265,553.06 / 265,371.36 | lifecycle: replace, remove |
| ex-08 | 3 | Email thread: Brenkhof plant "closed … from Monday 25 January to Sunday 7 February 2027" | proposal | `line_max 0` for supplier 2, weeks 4–5; ref 265,415.87 | document (.eml, quoted-printable); dates→weeks; distractors |
| ex-09 | 3 | Policy PDF §4.2: "For all products of the category Pantry, the safety stock is four weeks of demand." | proposal | `end_stock_min` 28 days for products 13–18; ref 277,364.95 | document (.pdf); weeks→days |
| ex-10 | 3 | Meeting notes: "DECISION: … order from Siamelle Naturals in full pallets only. One pallet has 600 units" | proposal | `multiple 600` for supplier 4; ref 266,165.54. Distractor: item 5, snack safety stock, "No decision". | document (.txt); multiple-of |
| ex-11 | 4 | "45 days … products from Thailand, and 20 days for all others." | question / data_gap naming Mekoralis or a mixed product → then proposal | `if_guessed` and final: R1 45 days for products with ≥ 1 Thai supplier [1,2,3,5,6,7,13,14,15,19,20]; R2 20 days for the rest; ref 313,121.19. Turn 2 may ask about "TH"/"Siamelle" (`if_question`). | missing data; spelling; ambiguous scope; "all others" |
| ex-12 | 4 | R1 "45 days … all snacks" then "Never hold more than 30 days of stock of any product." | proposal, **question** naming "45"/"snack", then proposal | R2 `start_stock_max_on_arrival` 30 days for products 7–30 (snacks excluded); refs 280,190.07 / 280,303.82 | conflict with an active rule |
| ex-13 | 4 | "Keep 90 days of safety stock for every product." then "Then keep 25 days" | decline or question (mention: none) → proposal | 25 days for all 30 products; ref 305,723.82 | impossible (capacity: max 52 days) |
| ex-14 | 5 | "A poor coconut harvest limits Lotavana Foods to 3,000 units of coconut products this quarter. Buy the rest elsewhere, even at a higher price." | proposal | `sum quantity ≤ 3000`, supplier 1, products [1, 7, 14], all weeks; ref 265,893.72 | group not in data (name keyword); quarter cap |
| ex-15 | 5 | "renovate the Hamburg warehouse in weeks 7 to 10 … only 40% of its capacity" | proposal | no check; `data_changes.capacity` = 34,400 for w1, weeks 7–10; ref 265,755.95 | data change by week; percent |
| ex-16 | long | 10 turns: R1 20 days for Jasmine Rice + Red Curry Paste; R2 Siamelle closed weeks 3–5; R3 Wiszelka multiple of 100; R4 spend ≤ 110,000 weeks 1–6 excl. Personal Care; R5 *replaces* R1 (30 days, Hamburg only); R6 Castorella only odd weeks 1–11 unless < 5 days; R7 Household max 28 days on arrival; R8 Lotavana ≤ 5,000 units Pantry; *remove* R2; R9 ≥ 300 Ginger Shot in Munich | proposal ×10 | refs 268,058.77 … 269,439.38 | everything combined, 15 % weight |
| ex-17 | 3 | CSV: "Apply the minimums that are approved." | proposal | 3 rules: Oat Drink Hamburg 600, Oat Drink Munich 400, Toothpaste Munich 250. The `draft` Shampoo row and the `cancelled` Laundry row are ignored. Ref 265,821.36. | document (.csv); row filtering |

Note on ex-14 and ex-16 R8: the checks have `"weeks": null` (all order weeks), and "this quarter" = weeks 1–13. Note on ex-06 and ex-16 R4: the excluded category is listed as the complement of explicit product ids.

### 5.2 Per-rule data, support and CP-SAT encoding

| Id | Tables / columns | Data supports it? | Constraint on the existing model |
|---|---|---|---|
| ex-01, 05, 09, 13(25 d), 16 R1/R5 | Product.Category/Name, Forecast, Retailer.WarehouseId, Supplier_Product.LeadTimeWeeks | yes | `E[p,w,t] ≥ ceil(N·Σ13/91)` for t ≥ first(p) (and ≥ from_week) |
| ex-03, 16 R9, 17 | Product.Name, Warehouse.Name | yes | `E[p,w,t] ≥ k` from first(p) |
| ex-02, 07, 08, 16 R2 | Supplier.Name, weeks | yes | `q[s,·,·,t] = 0` (or `z[s,w,t] = 0`) for t in weeks |
| ex-04, 16 R6 | Supplier, Forecast (threshold), start stock | yes | for t ∉ allowed: `c[p,w,t] ⇔ B[p,w,t] ≤ thr − 1`; `q[s,p,w,t] ≤ U·c[p,w,t]` (reified linear on B) |
| ex-06, 16 R4 | Product.Category, Supplier_Product.Price | yes | `Σ_{sel} price·q ≤ V` (scaled ×1000) |
| ex-10, 16 R3 | Supplier | yes | `q = m·k[s,p,w,t]`, k integer (MOQ still applies: MOQ 800 + multiple 600 → effective min 1,200) |
| ex-11 | Supplier.Country (NULL, 'TH'), Supplier_Product | **no**: Mekoralis country missing, TH spelling | after the planner's answer: same as min-days, with product sets from the "any Thai supplier" selector |
| ex-12 R2, 16 R7 | Forecast | yes | `a[p,w,t] ⇔ Σ arriving q ≥ 1`; `B[p,w,t] ≤ floor(N·Σ13/91) + M·(1−a)`. Conflict detection: with R1, infeasible for snacks. |
| ex-13 (90 d) | Warehouse.Capacity | yes, the rule is impossible | infeasible: `Σ_p ceil(90·Σ13/91) > Cap_w`. A cheap pre-check catches it before any solve. |
| ex-14, 16 R8 | Product.Name keyword / Category, Supplier | yes (the "coconut" group via names) | `Σ_{s=1, p∈G, all t} q ≤ 3000` |
| ex-15 | Warehouse.Capacity | yes | data change: `Cap_w(t)` per week, so the planner needs a per-week capacity **(the current model cannot express this without code changes)** |

The current model **cannot** express, without generic extensions: per-week capacity (ex-15), per-week prices, demand changes, new lanes or lead-time fixes (checker data-change kinds), and penalties or soft constraints. All of these become generic code paths, written once before the test.

### 5.3 Minimal rule vocabulary (generic building blocks)

```text
Rule        := { id, kind: "constraint" | "data_change" | "cost", source_text, status, replaces?: [id] }
Selector    := products/suppliers/warehouses each: { all | ids | names | category | name_contains | supplier_country(any|all) | exclude: Selector }
               (resolved at validation time to explicit ids, which are stored next to the intent for reproducibility)
TimeSet     := { weeks: [..] } | { from, to } | { every: k, start: w0 } | { from_week } | { dates: [d1, d2] -> weeks } | { month } | "quarter"
               + basis: "order_week" (orders/spend) | "stock_week" (stock)
Measure     := end_stock | start_stock | start_stock_on_arrival | line_qty | order_qty | order_count | quantity_sum | spend_sum | stock_value | lost_sales
Unit        := units | days_of_stock | euros | percent_of(field)
Aggregate   := per_item (p,w,t) | per_line | per_order | sum (optionally group_by: week | month | warehouse)
Bound       := { op: ">=" | "<=" | "==", value } | { multiple_of: m } | forbid (== 0)
Guard       := { unless: { measure: start_stock, op: "<", value, unit } }  |  { only_if: arrival }
Hardness    := hard | soft { penalty_per_unit }
DataChange  := { field: price | lead_time | moq | capacity | demand | lane_new | country, target: Selector, weeks?: TimeSet, value | factor }
Lifecycle   := add | replace(ids) | remove(ids)
```

Composition: a rule is `Selector × TimeSet × Measure × Aggregate × Bound (× Guard) × Hardness`, or a `DataChange`. Every checker check type maps to one combination (e.g. `line_max` + unless = `line_qty per_line forbid + Guard`).

### 5.4 Example rules encoded

```json
[
 {"id":"ex01","kind":"constraint","select":{"products":{"category":["Drinks"]}},"time":{"from_week":"first_arrival","basis":"stock_week"},
  "measure":"end_stock","aggregate":"per_item","bound":{"op":">=","value":30,"unit":"days_of_stock"}},
 {"id":"ex02","kind":"constraint","select":{"suppliers":{"names":["Wiszelka Partners"]}},"time":{"weeks":[4,5,6],"basis":"order_week"},
  "measure":"line_qty","aggregate":"per_line","bound":{"forbid":true}},
 {"id":"ex03","kind":"constraint","select":{"products":{"names":["Olive Oil 500 ml"]},"warehouses":"all"},"time":{"from_week":"first_arrival"},
  "measure":"end_stock","aggregate":"per_item","bound":{"op":">=","value":500,"unit":"units"}},
 {"id":"ex04","kind":"constraint","select":{"suppliers":{"names":["Brenkhof Produktion"]}},"time":{"every":2,"start":1,"complement":true,"basis":"order_week"},
  "measure":"line_qty","aggregate":"per_line","bound":{"forbid":true},
  "guard":{"unless":{"measure":"start_stock","at":"order_week","op":"<","value":10,"unit":"days_of_stock"}}},
 {"id":"ex05a","kind":"constraint","select":{"products":{"category":["Snacks"]},"warehouses":{"names":["Hamburg"]}},"time":{"from_week":"first_arrival"},"measure":"end_stock","aggregate":"per_item","bound":{"op":">=","value":25,"unit":"days_of_stock"}},
 {"id":"ex05b","kind":"constraint","select":{"products":{"category":["Snacks"]},"warehouses":{"names":["Munich"]}},"time":{"from_week":"first_arrival"},"measure":"end_stock","aggregate":"per_item","bound":{"op":">=","value":15,"unit":"days_of_stock"}},
 {"id":"ex05c","kind":"constraint","select":{"products":{"category":["Snacks"]}},"time":{"from_week":8},"measure":"end_stock","aggregate":"per_item","bound":{"op":">=","value":35,"unit":"days_of_stock"}},
 {"id":"ex06","kind":"constraint","select":{"products":{"all":true,"exclude":{"category":["Drinks"]}}},"time":{"from":1,"to":4,"basis":"order_week"},
  "measure":"spend_sum","aggregate":"sum","bound":{"op":"<=","value":90000,"unit":"euros"}},
 {"id":"ex07a","kind":"constraint","select":{"suppliers":{"names":["Castorella Alimentos"]}},"time":{"from":2,"to":4,"basis":"order_week"},"measure":"line_qty","aggregate":"per_line","bound":{"forbid":true}},
 {"id":"ex07b","lifecycle":{"replace":["ex07a"]},"kind":"constraint","select":{"suppliers":{"names":["Castorella Alimentos"]}},"time":{"from":6,"to":8,"basis":"order_week"},"measure":"line_qty","aggregate":"per_line","bound":{"forbid":true}},
 {"id":"ex07c","lifecycle":{"remove":["ex07b"]}},
 {"id":"ex08","kind":"constraint","select":{"suppliers":{"names":["Brenkhof Produktion"]}},"time":{"dates":["2027-01-25","2027-02-07"],"weeks":[4,5],"basis":"order_week"},"measure":"line_qty","aggregate":"per_line","bound":{"forbid":true}},
 {"id":"ex09","kind":"constraint","select":{"products":{"category":["Pantry"]}},"time":{"from_week":"first_arrival"},"measure":"end_stock","aggregate":"per_item","bound":{"op":">=","value":28,"unit":"days_of_stock"}},
 {"id":"ex10","kind":"constraint","select":{"suppliers":{"names":["Siamelle Naturals"]}},"time":"all","measure":"line_qty","aggregate":"per_line","bound":{"multiple_of":600}},
 {"id":"ex11a","kind":"constraint","select":{"products":{"supplier_country":{"any_of":["Thailand","TH"]}}},"time":{"from_week":"first_arrival"},"measure":"end_stock","aggregate":"per_item","bound":{"op":">=","value":45,"unit":"days_of_stock"},
  "requires":[{"field":"Supplier.Country","for":"suppliers_of_selected_products"}]},
 {"id":"ex11b","kind":"constraint","select":{"products":{"all":true,"exclude":{"rule_scope":"ex11a"}}},"time":{"from_week":"first_arrival"},"measure":"end_stock","aggregate":"per_item","bound":{"op":">=","value":20,"unit":"days_of_stock"}},
 {"id":"ex12b","kind":"constraint","select":{"products":{"all":true,"exclude":{"category":["Snacks"]}}},"time":{"from_week":"first_arrival"},"measure":"start_stock_on_arrival","aggregate":"per_item","bound":{"op":"<=","value":30,"unit":"days_of_stock"}},
 {"id":"ex13","kind":"constraint","select":{"products":{"all":true}},"time":{"from_week":"first_arrival"},"measure":"end_stock","aggregate":"per_item","bound":{"op":">=","value":25,"unit":"days_of_stock"}},
 {"id":"ex14","kind":"constraint","select":{"suppliers":{"names":["Lotavana Foods"]},"products":{"name_contains":["coconut"]}},"time":"quarter","measure":"quantity_sum","aggregate":"sum","bound":{"op":"<=","value":3000,"unit":"units"}},
 {"id":"ex15","kind":"data_change","change":{"field":"capacity","target":{"warehouses":{"names":["Hamburg"]}},"weeks":{"from":7,"to":10},"factor":0.4}},
 {"id":"ex16_r7","kind":"constraint","select":{"products":{"category":["Household"]}},"time":{"from_week":"first_arrival"},"measure":"start_stock_on_arrival","aggregate":"per_item","bound":{"op":"<=","value":28,"unit":"days_of_stock"}},
 {"id":"ex16_r8","kind":"constraint","select":{"suppliers":{"names":["Lotavana Foods"]},"products":{"category":["Pantry"]}},"time":"quarter","measure":"quantity_sum","aggregate":"sum","bound":{"op":"<=","value":5000,"unit":"units"}},
 {"id":"ex17_1","kind":"constraint","select":{"products":{"names":["Oat Drink 1 l"]},"warehouses":{"names":["Hamburg"]}},"time":{"from_week":"first_arrival"},"measure":"end_stock","aggregate":"per_item","bound":{"op":">=","value":600,"unit":"units"}}
]
```

---

## 6. Interface and test script

### 6.1 Formats (INTERFACE.md §2, run_tests.py)

| Call | Request | Response (required fields) | Limits |
|---|---|---|---|
| `GET /health` | – | status 200 (body free) | ready within 5 min after start |
| `POST /reset` | `{}` | any JSON object | 300 s |
| `POST /message` | `{"text": str, "files": [{"name": str, "content_base64": str}]}` (files may be empty; `.txt .eml .csv .pdf`) | `{"type": "proposal"\|"question"\|"data_gap"\|"decline", "text": str}`. Text is truncated to 20,000 characters. | 300 s |
| `POST /approve` | `{}` | `{"orders": [{"SupplierId","ProductId","WarehouseId","OrderWeek","Quantity"}], "explanation": str}`. If `orders` is not a list, the script calls `GET /plan`. | 300 s |
| `GET /plan` | – | `{"orders": [...]}` (same format) | 300 s |
| `GET /rules` | – | `{"rules": [...]}` (free format, ≤ 50,000 characters, nesting ≤ 100) | 60 s, not scored |

Every response must be a JSON **object** (run_tests.py:76-77). Order lines: integer fields, `Quantity` a whole number from 1 to 1e9 (checker.py:123-141). Duplicate keys are summed.

Example outputs:

```json
// proposal (ex-01)
{"type": "proposal",
 "text": "I understood: each drink (Coconut Water, Ginger Shot, Iced Green Tea, Oat Drink, Lime Soda, Cold Brew Coffee) must have at least 30 days of stock at the end of each week in both warehouses, from the first week a new order can arrive. For Coconut Water in Hamburg that is 1,521 units. Approve to activate."}
// approve answer (ILLUSTRATIVE: the order line and line counts are placeholders, not solver output;
// 271,712 is the ex-01 reference cost, 265,422 our baseline)
{"orders": [{"SupplierId": 2, "ProductId": 8, "WarehouseId": 1, "OrderWeek": 1, "Quantity": 1650}, "..."],
 "explanation": "Rule R1 (30 days of safety stock for drinks) adds <n> order lines and raises <m> others, mostly at <supplier> in weeks <..>. Total cost goes from 265,422 to about 271,712 euros (+6,290): purchase +…, storage +…, lost sales of drinks −… units."}
// question (ex-11, turn 1)
{"type": "data_gap",
 "text": "Two things block this rule. 1) Mekoralis Trading has no country in the data, so I cannot tell whether its products (Cashew Mix, Cleaning Sponges, Iced Green Tea, Waste Bags …) come from Thailand. 2) Some products have suppliers in Thailand and elsewhere: Coconut Chips, Coconut Water, Coconut Milk, Jasmine Rice, Banana Chips, Rice Crackers, Shampoo. Which country is Mekoralis in, and should these products get 45 or 20 days?"}
// decline (ex-13, turn 1)
{"type": "decline",
 "text": "90 days of safety stock for every product is impossible: Hamburg would need 147,416 units at the end of a week but holds at most 86,000 (Munich 138,285 vs 81,000). At most 52 days fit for all products."}
```

### 6.2 How the test script works (run_tests.py)

- **Order of cases** (`running_order`, 348-360): the long case first, then round-robin by level (first case of each level, then the second, …).
- **Per case** (`run_case`, 295-327): `POST /reset`, `GET /plan` (the plan before), then the turns. After a `SystemError_` (failed call, timeout, bad JSON or a missing type, text or orders) the rest of the case gets 0.
- **Per turn** (`run_turn`, 181-253):
  1. `POST /message` with files base64-encoded from `examples/documents/`.
  2. If a proposal is expected and the reply is `question` or `data_gap`: if that type is allowed **and** `if_question` is set **and** the text contains every `mention` group, the script sends `if_question`. Otherwise it sends `"Apply the rule exactly as I wrote it."` and marks `asked_without_need` (points capped at 0). At most 2 questions per turn.
  3. If a non-proposal is expected: it calls `GET /plan` and compares with the plan before (any change → −0.5), then the type and `mention` words (full 1, words missing 0.5, wrong type 0).
  4. On a proposal: `GET /plan` must equal the plan before (otherwise `went_live_early` → ≤ −0.5), then `POST /approve` and `GET /rules` (saved, unscored).
  5. Scoring: `score_plan` (146-162) runs `checker.check_plan(data, orders, rules, data_changes)` on the **kit's DB**, not ours. If the plan is invalid or any *new* rule is broken → −0.5. Otherwise `0.7 × share of rules obeyed + 0.3 × cost_score` (cost_score is 1 up to +1 % over the reference, then linear to 0 at +10 %). For an unexpected proposal, `score_guess` (165-178) gives 0 if `if_guessed` holds, otherwise −0.5.
- **Approval** is automatic: every proposal is approved.
- **Timeouts**: a thread-based whole-call limit (41-78), 300 s (`timeout_seconds`), 60 s for `/rules`. `--max-minutes 120` sets a deadline; turns not started by then get 0.
- **Total score**: `(1 − 0.15) × main + 0.15 × long` (330-345).

### 6.3 Run against the skeleton

`python tests/run_tests.py --url http://localhost:8765` (skeleton on a DB copy), 2 min 23 s total:

```
Level 1: 0.00 of 3 points       Level 4: 1.00 of 7 points
Level 2: 0.00 of 7 points       Level 5: 0.00 of 2 points
Level 3: 0.00 of 4 points       Level long: 0.00 of 10 points
Score: 3.7%   (main_score 0.0435, long_score 0.0)
```

The only point was ex-13 turn 1 ("as expected": a decline is accepted and `mention` is empty). ex-11 turn 1 and ex-12 turn 2 scored 0 ("wrong reply type 'decline'", since a question was expected). Every other turn: "no proposal: the system answered with 'decline' although the rule is clear and possible". The report is in `analysis/out/skeleton_report.json`. Each decline turn took about 6 s, although the skeleton answers immediately (**INFERRED**: Windows `localhost` name-resolution delay in urllib, not the server).

---

## 7. Bonus track material

### 7.1 Planner change log (`bonus/a_planner_changes/suggestion_log.csv`)

Structure: 635 rows × 10 columns (`SuggestionId, SuggestedOrderDate, SupplierId, ProductId, WarehouseId, SuggestedQuantity, PlannerAction, FinalQuantity, PurchaseOrderId, Comment`), 2024-12-02 … 2026-12-28. Actions: accepted 464, changed 148, rejected 23. 74 rows have a comment. Every `PurchaseOrderId` matches `Purchase_Order.Quantity` (0 mismatches). Queries: `python analysis/suggestion_log_patterns.py` (run from `challenge/`).

| # | Pattern | Evidence (query) | Counter-evidence | Candidate rule |
|---|---|---|---|---|
| P1 | Mekoralis lines are rounded **up to multiples of 500** ("full pallets only", 24 comments) | 82 of 90 Mekoralis lines changed, all upward. All 90 non-rejected final quantities are multiples of 500 (the 8 accepted ones were already multiples of 500). | 0 | `multiple_of 500` for supplier 3 |
| P2 | **Wiszelka winter break in February**: every February suggestion was rejected | 2025: 2 of 2 rejected, 2026: 7 of 7 rejected (weeks of 2025-02-17 and 2026-02-16; comments "winter break at the supplier" ×4, "no shipments these weeks") | 0 accepted in February | no Wiszelka orders in the second half of February. Matches the bonus B reply "winter break 15 to 28 February" (= plan weeks 7–8). |
| P3 | **Castorella closed in August** | All 5 August suggestions rejected (2025: 1, 2026: 4; "supplier closed in August", "summer shutdown") | 0 | no Castorella orders in August (outside the 2027 Q1 horizon) |
| P4 | **Brenkhof +16 % in May–July** ("hot weeks ahead", "summer") | Up-changes by month: May 6, June 8, July 6, average factor 1.16 | 7 up-changes in other months average 1.02–1.07 (one-offs) | seasonal uplift (outside Q1; a demand/safety-stock rule for summer) |
| P5 | One-off noise, **not rules** | "truck was full" 9, "stock count was wrong" 4, "retailer promotion" 6, "asked by sales" 5, "product on hold" 1, "enough stock" 5 | spread across suppliers and dates | do not propose |

Queries: `comment by supplier`, `Mekoralis: are all final quantities multiples of 500`, `Wiszelka orders in February`, `Castorella orders in August`, `Brenkhof up-changes by month` in `analysis/suggestion_log_patterns.py`.

### 7.2 News and supplier replies (`bonus/b_external_signal/`)

| Item | Relevant? | Implied constraint / action |
|---|---|---|
| 2027-01-04 cocoa record | no (no cocoa products) | – |
| 2027-01-05 EU packaging from 2030 | no (outside horizon) | – |
| 2027-01-05 **Thai coconut harvest −1/3** | **yes**: coconut products 1, 7, 14; Thai suppliers Lotavana (and Siamelle, which has no coconut products) | warn; send inquiries to all suppliers about coconut chips, water and milk |
| 2027-01-06 Spanish olive oil | weak: Castorella Olive Oil (17), price +8–12 % only from April | no Q1 rule; note it |
| 2027-01-07 retail sales | no | – |
| 2027-01-08 Vendimora app | no (spring, no numbers) | – |

| Reply | Constraints (plan weeks) |
|---|---|
| Lotavana | `quantity_sum ≤ 3000` for products {1, 7, 14} at supplier 1, weeks 1–13 (= ex-14). Price ×1.06 for orders placed from 1 Feb (weeks 5–13): 1.6→1.696, 1.4→1.484, 1.35→1.431. |
| Brenkhof | Coconut Milk (14) price 1.52 from week 5; `multiple_of 400` for (2,14); reminder of the closure 25 Jan–7 Feb (weeks 4–5, = ex-08) |
| Castorella | Coconut Water (7): at most 1,500 units per week (**INFERRED**: total over both warehouses); MOQ 750 and price unchanged; no milk or chips. The passata remark is noise. |
| Mekoralis | Coconut Chips (1) ≤ 2,500 units per month (sum by month: weeks 1–4, 5–8, 9–13). **New lane** Coconut Water (3,7): 1.58 €, MOQ 1000, LT 5. Closed for Tet "in the first half of February" (vague: weeks 5–6? ask). |
| Siamelle | nothing useful (no coconut products; a coconut shampoo in H2) |
| Wiszelka | **New lane** Coconut Milk (5,14): 1.49 €, MOQ 2000, LT 4, first order week 3. Winter break 15–28 Feb (weeks 7–8). |

---

## 8. Synthesis

### 8.1 What the kit gives us vs what we must build

| Area | Kit gives us | We must build |
|---|---|---|
| HTTP interface | stdlib skeleton with state + reset (`service_skeleton/server.py`) | real handlers, pending proposals, rule store, timeouts, cached basic plan |
| Planning | CP-SAT basic model, deterministic settings | effective-data layer (per-week price and capacity, demand, new lanes, LT fixes); generic rule compiler; feasibility and conflict check via assumptions; warm start / time budget |
| Rule semantics | README definitions; checker check types = ground-truth semantics | rule JSON schema (closed vocabulary), resolver (names, categories, countries, dates → ids/weeks), unit conversions |
| Validation | nothing | data-gap detector (fields touched by a rule's scope), conflict detector, impossibility pre-checks (capacity, lead time, MOQ vs caps) |
| Language | nothing | OpenAI structured-output parsing, document extraction (.eml quoted-printable, .pdf text, .csv rows with status), clarification dialogue, replace/remove intent |
| Explanation | nothing | deterministic diff of plans (lines, suppliers, weeks, cost parts, lost sales), rendered to text |
| Evaluation | `run_tests.py`, 17 cases, checker | paraphrased cases, new cases for the unused check types, timing under `--cpus=4` |
| Deliverables | – | chat UI, evaluation report, decision log, slides |

### 8.2 Top 10 risks / traps

1. **Time budget.** 100–150 s per solve on 16 threads, slower on 4 CPUs (**INFERRED**). About 66 turns in 120 min. Need a cached base plan, a solution hint from the previous plan, a lower `max_deterministic_time` with a quality check, and never two full solves per call.
2. **Unneeded questions score 0, guesses −0.5.** The questions must be triggered by checkable facts (NULL, outlier, conflict core, multi-supplier scope), not by LLM uncertainty. The words in `mention` must be present: name the supplier, the product and the number.
3. **Country data.** Mekoralis has a NULL country and Siamelle has `'TH'`. Normalise the spelling only after the planner confirms it (ex-11 shows that a question about TH is allowed).
4. **Hidden data dependence.** Rules that indirectly need Wiszelka's Body Lotion lane (NULL lead time) or Castorella's 195 € Surface Cleaner price (e.g. a Brenkhof or Wiszelka closure, budgets) must raise a `data_gap` only when the gap actually matters. Do not raise it for unrelated rules (ex-13's 25 days for all products passes even though product 21 is included).
5. **Safety-stock start week** = `1 + min LT`. If we compute it from the post-rule lanes, or from week 1, we either fail the checks or over-constrain the plan and raise its cost. Same for "from week k".
6. **Rounding**: ceil for min, floor for max, ceil threshold for "less than". One unit off breaks the check, and a broken check scores −0.5.
7. **Conflicts vs stacking**: ex-05 turn 2 *adds* a stricter rule ("values for the weeks before stay"), and that is not a conflict. ex-12 is a conflict (a max below an active min) and must be a question. Replace or remove only when the planner says so.
8. **Documents with distractors**: an email with old messages, a policy with 6 sections, meeting notes with "idea / no decision", a CSV with `draft` and `cancelled` rows. Dates must be converted to weeks (25 Jan–7 Feb → weeks 4–5).
9. **Groups not in the data**: "coconut products" = name keyword (1, 7, 14). Keyword matches must be resolved and echoed in the proposal text. A wrong scope gives a wrong plan.
10. **Checker/planner mismatch**: the checker applies data changes (per-week capacity and price, the remaining value at the week-13 price) that the kit planner does not model. Without the effective-data layer we produce plans that are "valid" in our model but invalid or costlier in theirs. Also the `orders` measure counts distinct (supplier, warehouse, week) orders, and spend excludes order cost and open orders.

### 8.3 Recommended architecture (brief)

```
POST /message ─► Ingest (text + files: eml→plain, pdf→text, csv→rows) 
              ─► LLM parse (OpenAI, structured output, temperature 0) → candidate RuleSpec(s) + lifecycle intent (add/replace/remove)
              ─► Resolve (deterministic): names/categories/keywords/countries/dates → ids/weeks; unknown entity → question
              ─► Validate (read-only SQL): fields the rule needs (country, LT, price sanity, shelf life) → data_gap naming value
              ─► Feasibility & conflict: cheap arithmetic pre-checks (capacity, horizon), then CP-SAT with one assumption literal per active rule + new rule;
                 infeasible → core → question naming the conflicting rule (or decline if new rule alone is infeasible)
              ─► proposal text (echo resolved scope, numbers in units) ; keep pending plan (optional precompute)
POST /approve ─► activate → effective data + compile all active rules → solve (fixed seed/workers/deterministic time, hint = previous plan)
              ─► diff vs previous plan (deterministic numbers) → LLM or template prose explanation
GET /rules    ─► stored RuleSpecs (intent + resolved ids + source text)
```

The rule store lives in a new SQLite table. The LLM never touches the solver or SQL writes.

### 8.4 Questions for the Spherecast mentors (prioritized)

1. Which OpenAI models are allowed, and are there rate or token limits on the test key?
2. When rules change lanes (closure, new lane, lead-time fix), is the safety-stock start week still `1 + min LT` over the **original** DB lanes, or over the effective lanes?
3. Data gaps: should we raise a `data_gap` when a rule only *could* use a broken value (e.g. a Wiszelka closure leaves Body Lotion with 1 lane; a budget includes Castorella's 195 € lane), or only when the rule cannot be applied without it?
4. Country rules with multi-supplier products: should we always ask (as in ex-11), or is "at least one supplier" the default once the planner has said so in an earlier case?
5. Per-week price changes: is the remaining-stock value at the week-13 price (as in checker.py:320) intended?
6. Hardware of the test machine (CPU type and speed) and the expected number of turns. Is 120 min shared with the Docker build and the 5-minute start?
7. Rounding of percentages for capacity, prices and quantities (e.g. 37 % of 81,000 = 29,970; 6 % price increase): exact or rounded?
8. "Maximum stock" rules: do they also apply in weeks before the first possible arrival (where they can never bind), and to products without new orders?
9. Several rules in one message or document (ex-17): one proposal for all, or must partial acceptance be possible?
10. Can the final test contain bonus-style concepts (new lanes, monthly caps, per-week prices) in the core cases? The checker supports them.

### 8.5 First-day task split (4 people)

| Person | Day-1 deliverable |
|---|---|
| A: Solver | Refactor `planner.py` into an effective-data layer + a constraint library for all 10 checker check types and 7 data-change kinds, an assumption literal per rule, and a solution hint. A regression harness feeds hand-written RuleSpecs for ex-01…17 and scores them with `checker.check_plan` against `after_approval`. |
| B: Language | RuleSpec JSON schema (section 5.3), OpenAI structured-output prompt, entity resolver, document ingestion (eml/pdf/csv/txt), replace/remove intent. Unit tests on the 17 cases plus 2–3 paraphrases each. |
| C: Trust layer | Data-gap rules (NULL country/LT, price outliers, shelf life 0), conflict and impossibility checks, question/decline text templates that always contain the supplier, product and value words; the proposal echo. |
| D: Service + eval | HTTP server per INTERFACE.md (state, reset, cached base plan, pending plan), Dockerfile, timing under `--cpus=4 --memory=6g`, `run_tests.py --max-minutes 120` in CI, deterministic plan-diff explanation; later the chat UI. |
