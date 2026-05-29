# Bus Charging Scheduler

A Python + Streamlit application for scheduling fast-charge stops for electric buses on the Bengaluru to Kochi corridor. The scheduler reads scenario JSON files, chooses each bus's charging stations, resolves charger contention, and presents the resulting timetable in a simple review UI.

[![Open in Streamlit](https://static.streamlit.io/badges/streamlit_badge_black_white.svg)](https://bus-charging-scheduler-gxy2aoipfkggccvrevanu6.streamlit.app)

**Live app:** https://bus-charging-scheduler-gxy2aoipfkggccvrevanu6.streamlit.app  
**GitHub:** https://github.com/RhythmItaliya/Bus-charging-scheduler

## Problem

Electric buses run in both directions on a fixed 540 km route:

```mermaid
flowchart LR
    BLR[Bengaluru] -->|100 km| A[A]
    A -->|120 km| B[B]
    B -->|100 km| C[C]
    C -->|120 km| D[D]
    D -->|100 km| K[Kochi]
```

Operational rules:

- Every bus starts fully charged with **240 km range**.
- Charging always restores the bus to full and takes exactly **25 minutes**.
- Only stations **A, B, C, D** are scheduling chargers; endpoints are not used for scheduled fast charging.
- Each station has **one charger** in the provided scenarios.
- Buses travel both directions and share the same physical chargers.
- A valid through-trip needs at least two charges because the route is 540 km and the range is 240 km.

The scheduler must decide:

- Which stations each bus should charge at.
- The order in which buses use each station.
- The resulting per-bus timeline: station arrivals, wait time, charge start/end, and final arrival.

It optimizes a weighted objective with three terms:

- **Individual wait:** keep bus queue time low.
- **Operator fairness:** keep each operator's fleet running smoothly.
- **Overall makespan:** keep the full network schedule compact.

## What The App Shows

The Streamlit UI is intentionally small:

- **Input**: selected scenario, bus roster, route, stations, active weights, and raw JSON.
- **Per-Bus Timetable**: one row per charge stop, with wait times highlighted.
- **Per-Station Order**: the queue/order of buses at each station.

No maps, database, authentication, or backend server are used. Everything runs in one Python process, as required by the assignment.

## Architecture

The UI is thin; all scheduling logic lives in the pure-Python `scheduler/` package.

```mermaid
flowchart TD
    JSON[Scenario JSON files] --> Loader[loader.py]
    Loader --> Scenario[Scenario dataclasses]
    Scenario --> Plans[plans.py: feasible charge plans]
    Plans --> Engine[engine.py: greedy scheduler]
    Engine --> Pool[resources.py: ChargerPool reservations]
    Engine --> Objective[objective.py + rules]
    Objective --> Rules[scheduler/rules/*]
    Engine --> Validate[validate.py]
    Validate --> Result[ScheduleResult]
    Result --> Adapters[adapters.py]
    Adapters --> UI[Streamlit app.py]
```

Layering:

- `app.py` is the only Streamlit entry point.
- `frontend/` contains rendering helpers only.
- `scheduler/` has no Streamlit imports and can run headlessly.
- `data/scenarios/` is the "database" for routes, buses, stations, and weights.
- `tests/` verifies physics, plan feasibility, rules, charger exclusivity, e2e schedules, and weight sensitivity.

## Scheduling Approach

The implementation uses deterministic event-driven greedy scheduling:

1. Load and validate a scenario.
2. Sort buses by priority, departure time, then bus id.
3. Enumerate all range-feasible station plans for the bus.
4. Simulate each candidate plan against currently reserved charger slots.
5. Score the candidate with hard and soft rules.
6. Commit the lowest-cost feasible plan.
7. Build per-bus and per-station outputs.
8. Run post-schedule validation.

```mermaid
flowchart TD
    Start[Scenario] --> Sort[Sort buses]
    Sort --> Bus[Next bus]
    Bus --> Enumerate[Enumerate feasible plans]
    Enumerate --> Simulate[Reserve chargers speculatively]
    Simulate --> Score[Score hard + soft rules]
    Score --> Pick[Pick best feasible plan]
    Pick --> Commit[Commit charger reservations]
    Commit --> More{More buses?}
    More -- yes --> Bus
    More -- no --> Validate[Validate final schedule]
    Validate --> Output[Timetables + station order]
```

Why greedy instead of a heavier optimizer:

- The assignment scale is small: 20 buses, 4 stations, 5 scenarios.
- Greedy decisions are easy to explain in an interview.
- New rules plug into a registry without rewriting the engine.
- The code stays dependency-light and easy to deploy on Streamlit Community Cloud.

The tradeoff is that the current solver is locally optimal, not globally optimal. That assumption is documented in `ARCHITECTURE.md`.

## Data Model

Each scenario is a single JSON file under `data/scenarios/`. It includes:

- `world`: speed, charge time, battery range.
- `route`: ordered nodes and segment distances.
- `stations`: charger count per station.
- `weights`: soft-objective weights.
- `buses`: id, operator, origin, destination, departure time, optional range and priority.

Example:

```json
{
  "name": "Scenario 4 - Operator-Heavy",
  "world": {
    "speed_kmph": 60,
    "charge_minutes": 25,
    "battery_range_km": 240
  },
  "weights": {
    "individual": 1.0,
    "operator": 2.0,
    "overall": 1.0
  }
}
```

The engine reads all world values from scenario data. Adding buses, changing segment distances, increasing chargers, changing operators, or adjusting weights should be a data edit, not an engine rewrite.

## Scenarios

| Scenario | Name | Buses | Weights | Purpose |
|---|---|---:|---|---|
| 1 | Even Spacing | 20 | 1 / 1 / 1 | Baseline schedule |
| 2 | Bunched Start | 20 | 1 / 1 / 1 | Early contention |
| 3 | Asymmetric Load | 14 | 1 / 1 / 1 | Uneven direction load |
| 4 | Operator-Heavy | 20 | 1 / 2 / 1 | Operator weight sensitivity |
| 5 | Worst-Case Convergence | 20 | 1 / 1 / 1 | Maximum contention |

## Run Locally

```bash
git clone https://github.com/RhythmItaliya/Bus-charging-scheduler.git
cd Bus-charging-scheduler

python -m venv .venv
source .venv/bin/activate

pip install -r requirements.txt
streamlit run app.py
```

Open `http://localhost:8501`.

## Run Tests

```bash
pytest
```

Current suite: **105 tests**.

Coverage highlights:

- Travel-time arithmetic and HH:MM formatting.
- Feasible charging plan enumeration for both directions.
- Charger exclusivity with one or more chargers.
- Hard rules: range, route order, fixed charge duration.
- Soft rules: individual wait, operator fairness, overall makespan.
- End-to-end scheduling for all five scenarios.
- Deterministic output for repeated runs.
- Scenario 4 schedule changes when operator weight changes.

## Change A Weight

Weights are stored in one obvious place: the scenario JSON.

```json
"weights": {
  "individual": 1.0,
  "operator": 2.0,
  "overall": 1.0
}
```

The UI sidebar exposes the same three values as sliders. Scenario 4 defaults to `operator = 2.0`; lowering or raising that slider visibly changes plan/station ordering.

## Add A Rule

Rules live in `scheduler/rules/` and self-register with `@register`.

```python
from scheduler.rules.registry import Rule, ScheduleContext, register

@register
class ElectricityCostRule(Rule):
    name = "ElectricityCostRule"
    kind = "soft"
    weight_key = "electricity_cost"

    PEAK_START = 1080
    PEAK_END = 1320

    def evaluate(self, ctx: ScheduleContext) -> float:
        weight = ctx.weights.get(self.weight_key)
        penalty = 0.0
        for event in ctx.charge_events:
            if self.PEAK_START <= event["start_min"] < self.PEAK_END:
                penalty += ctx.scenario.world.charge_minutes
        return weight * penalty
```

Then add the weight key to a scenario:

```json
"weights": {
  "individual": 1.0,
  "operator": 1.0,
  "overall": 1.0,
  "electricity_cost": 1.0
}
```

No engine code changes are required. The registry discovers the new rule and the objective scorer includes it generically.

## Project Layout

```text
bus-charging-scheduler/
├── app.py
├── ARCHITECTURE.md
├── README.md
├── requirements.txt
├── pytest.ini
├── data/
│   └── scenarios/
│       ├── scenario_1.json
│       ├── scenario_2.json
│       ├── scenario_3.json
│       ├── scenario_4.json
│       └── scenario_5.json
├── frontend/
│   ├── icons.py
│   ├── sidebar.py
│   ├── styles.py
│   └── tabs.py
├── scheduler/
│   ├── adapters.py
│   ├── config.py
│   ├── engine.py
│   ├── loader.py
│   ├── logger.py
│   ├── model.py
│   ├── objective.py
│   ├── physics.py
│   ├── plans.py
│   ├── resources.py
│   ├── validate.py
│   └── rules/
│       ├── _discover.py
│       ├── hard_rules.py
│       ├── registry.py
│       └── soft_rules.py
└── tests/
    ├── test_charger.py
    ├── test_e2e.py
    ├── test_physics.py
    ├── test_plans.py
    ├── test_rules.py
    └── test_weights.py
```

## Assumptions

- Travel speed is constant at 60 km/h unless a scenario overrides it.
- Charging is always to full and always takes 25 minutes.
- Buses do not use endpoints for scheduled fast charging.
- Time is represented as minutes from midnight; values beyond 24:00 are allowed internally.
- Greedy scheduling is intentionally explainable and extensible, but not globally optimal.
- Ties are deterministic: priority descending, departure ascending, bus id ascending.

See `ARCHITECTURE.md` for deeper design rationale and anticipated future changes.
