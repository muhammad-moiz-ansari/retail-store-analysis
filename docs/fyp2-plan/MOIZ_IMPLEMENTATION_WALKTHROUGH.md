# Moiz's FYP-2 Work: Code Walkthrough

This guide explains the work assigned to Moiz, what is implemented in this checkout, how the main pieces connect, and what still needs real project data or teammate integration. It is a companion to the shared [implementation plan](RetailPulse_FYP2_Implementation_Plan.md), [progress](PROGRESS.md), and [pending work](PENDING.md); those files remain the source of truth for team status.

## 1. Responsibility at a glance

The agreed allocation gives Moiz the read-only analytics tools, LangGraph orchestration and Query/supporting reasoning, manager dashboard analytics and visualization, and frontend binding/integration. The existing interaction detector is reused; integration, evaluation and UI binding are part of Moiz's work. This does not transfer Saqib's CV/event-ingestion or operational-delivery work, or Ruhab's business-agent policy and acceptance work, to Moiz.

| Part | Current status |
|---|---|
| Person-to-person proximity and interaction detection | Existing implementation reused. It estimates relative proximity in body-height units; it is not calibrated floor distance. |
| Directional footfall helper | Implemented by Moiz; Saqib wired it into event ingestion. A real entrance-line configuration and labelled-clip check remain. |
| Read-only analytics tools | Implemented with trusted scope checks, bounded results and evidence/status metadata. |
| LangGraph Query foundation | Implemented for offline routing and claim grounding. Wider routes, trusted live sources and production evaluation remain partial. |
| Operational adapter | Implemented and tested with fake handlers. Real task execution and delivery are Saqib's work. |
| Dashboard provider and UI | Provider states, fixture preview, configured backend connection and dashboard components are implemented. Real-feed acceptance remains pending. |
| Final integration | Pending real camera/map feeds, approved configuration and team acceptance tests. |

## 2. Interaction and person-to-person proximity

The interaction detector pairs tracked people by role, estimates whether the customer and employee are close, then tracks how long the pair remains together. Its source is [`backend/interaction/engagement.py`](../../backend/interaction/engagement.py).

`body_distance()` divides each person's bounding box into overlapping feet, hips and head bands. It chooses the lowest band visible on both people, measures the image-space gap, and normalizes it by average detected person height. This makes the value a relative body-height measure rather than feet or metres. The implementation uses bounding-box geometry; it does not currently read YOLO pose keypoints. Occlusion and frame-edge checks can cause it to fall back to a higher band or return no measurement.

`EngagementDetector.update()` only compares employee/customer pairs. It uses track IDs to maintain pair state, starts or refreshes an event when the pair is close, and restarts the waiting period when the customer appears to walk past. Pairs must meet the configured duration before they are returned as eligible interaction events. `merge_spans()` joins nearby event spans so brief tracking gaps do not automatically create separate interactions.

**Implemented:** the detector and tests are existing, reused functionality. **Still needed:** connect and validate its confirmed/unverified records against the actual CV-to-event feed and manager dashboard on the team's real clips. Do not describe this as calibrated physical floor distance.

## 3. Footfall crossing helper

[`backend/events/footfall.py`](../../backend/events/footfall.py) contains the directional entrance-crossing helper. It uses a configured line and a tracked person's positions to decide whether a track crossed from one side to the other. Its purpose is to produce separate entry and exit observations rather than an ambiguous net count.

Moiz supplied the helper; Saqib integrated it into event ingestion and added replay-safe event writing. The code can be exercised with controlled examples, but useful store results depend on the correct entrance line, camera configuration and a labelled clip. Earlier runs ingested without the new entry/exit logic should not be compared directly with new counts.

## 4. Read-only analytics tools

The tool layer turns stored event rows into bounded analytics results for trusted manager scope.

- [`backend/agents/tools/registry.py`](../../backend/agents/tools/registry.py) defines the fixed tool names and validates requests against a server-created manager scope.
- [`backend/agents/tools/analytics.py`](../../backend/agents/tools/analytics.py) contains the analytics readers.
- [`backend/agents/tools/store.py`](../../backend/agents/tools/store.py) reads the underlying event data.
- [`backend/agents/tools/common.py`](../../backend/agents/tools/common.py) and [`contextual.py`](../../backend/agents/tools/contextual.py) hold shared selection and context-sensitive reader logic.
- [`backend/agents/contracts.py`](../../backend/agents/contracts.py) defines typed requests, scopes, evidence, metrics and result states.

The core readers cover footfall, zone dwell, interactions, unattended episodes and coverage; the registry also exposes queue and pipeline-health readers. Store/run/camera/zone filters are checked against trusted scope. Tools do not accept arbitrary SQL, choose the caller's identity, or expand the requested time window. Results carry evidence and distinguish missing or incomplete data from an observed zero.

**Why this matters:** the Query graph and dashboard receive a constrained result format with provenance instead of unrestricted database access or invented values.

## 5. LangGraph Query and grounding

The orchestration foundation lives in [`backend/agents/graph.py`](../../backend/agents/graph.py), with request/state contracts in [`graph_contracts.py`](../../backend/agents/graph_contracts.py), routing in [`routing.py`](../../backend/agents/routing.py), and specialist/tool permissions in [`specialists.py`](../../backend/agents/specialists.py).

At a high level, a manager question is validated, routed to an allowed specialist, and answered by calling only tools assigned to that route. The graph applies limits to tool calls and result size. It then checks each numeric claim against the exact tool result, scope, time window, unit and evidence. Claims that do not match are rejected or reported as grounding issues rather than being presented as verified facts.

The graph can be exercised offline with injectable development specialists. Queue and camera-health questions have grounded reader paths. Optional provider routing, durable traces and shared request budgeting have code/configuration support, but production deployment and evaluation are not complete. Alert investigation and next-day staffing features are only partially integrated with trusted live sources; current demonstration inputs must not be presented as a real forecast or roster plan.

## 6. Operational adapter boundary

[`backend/agents/operational.py`](../../backend/agents/operational.py) defines a typed boundary for an operational action. Moiz's adapter is isolated from read-only Query tools and was verified with fake handlers. This lets the analytics/graph side agree on the request and response shape without claiming that a real employee task was dispatched.

Saqib owns the real event producer/handler, employee selection, task persistence, idempotency, voice/delivery and deployment. Ruhab owns business-policy decisions about when a task should be proposed. A fake adapter test proves the interface behavior only; it is not production dispatch acceptance.

## 7. Dashboard provider and UI binding

The frontend provider contract and implementations live under [`frontend/src/lib/analytics-provider/`](../../frontend/src/lib/analytics-provider/). [`DashboardAnalytics.tsx`](../../frontend/src/components/dashboard/DashboardAnalytics.tsx) binds provider state into the manager dashboard; supporting components include `FootfallChart.tsx`, `RecentInteractions.tsx`, `StoreMap.tsx` and `AskRetailPulse.tsx` in the same directory.

The dashboard has two deliberate source modes:

1. **Configured backend:** a server-side provider calls authenticated backend routes using trusted server context and the existing manager session.
2. **Synthetic preview:** an explicitly selected fixture provider demonstrates ready, empty, partial, stale and unavailable states.

The controller/provider boundary validates response shape, scope, metric values and evidence. The page can show source, time window, freshness and limitations; refresh/cancellation avoids allowing an old request to overwrite a newer selection. Backend failures remain unavailable/error states rather than silently switching to synthetic data.

The backend adapter is in [`backend/agents/dashboard.py`](../../backend/agents/dashboard.py) and [`dashboard_api.py`](../../backend/agents/dashboard_api.py). The Next.js server proxy/session code supplies the authenticated request path. It connects the manager UI to the existing backend without letting browser inputs select arbitrary store scope.

The dashboard also has UI for Ask answers, recent interaction rows, map/heat layers and dispatch outcomes. A component rendering a payload does not prove its source is live or accepted: verified camera feeds, registered map geometry, real configuration and end-to-end testing are still required.

## 8. Supporting reasoning and dashboard additions

The branch includes scoped anomaly and next-day staffing calculations, retained Ask summaries, optional provider routing, and PostgreSQL-backed trace/budget support. Some related API and UI additions were contributed by teammates. For Moiz's ownership, the remaining work is to bind these capabilities to trusted alert/forecast/roster sources, register appropriate graph routes, review the evidence/limits, and evaluate the responses. A recorded staffing approval does not create or alter a work schedule.

## 9. End-to-end data flow

```text
Camera/CV event rows (Saqib's feed)
        |
        v
Scoped read-only analytics tools (Moiz)
        |                         \
        v                          v
Grounded Query graph (Moiz)     Dashboard backend adapter (Moiz)
        |                          |
        +------------+-------------+
                     v
       Manager dashboard / map / Ask UI
                     |
       Real feed, map, policy and acceptance
         require Saqib/Ruhab integration
```

The map path adds registered camera-to-map observations before the map/heat components can show real spatial data. Occupancy has exactly four live categories: Customer, Employee, Customer–employee both, and No one. Invalid or missing observation is separate quality metadata and must not be interpreted as “No one.”

## 10. What remains in Moiz's scope

1. Adopt and validate real camera/event configuration and trusted store/run/camera/zone context once supplied.
2. Bind registered map observations and the four occupancy categories to the dashboard using the agreed map and window rules.
3. Complete real-data integration for interactions, Ask, recent records and dashboard analytics; expose incomplete data honestly.
4. Bind alert investigation and staffing reasoning to authoritative sources and register/evaluate the relevant Query routes.
5. Verify deployed identity, provider, trace and shared-budget configuration where those optional features are enabled.
6. Join the team's real-footage acceptance run and record results in the shared testing/acceptance documents. The documented fixture/offline checks are not a substitute for this step.

Saqib's CV/event feed, real camera/map registration and operational service, and Ruhab's business-agent thresholds and acceptance review are dependencies. The current status is tracked in [PENDING.md](PENDING.md); do not duplicate or override that list here.

## 11. Suggested order for a code walkthrough

For a step-by-step explanation, follow this order:

1. `backend/interaction/engagement.py` — how a pair becomes a confirmed interaction.
2. `backend/agents/contracts.py` and `backend/agents/tools/registry.py` — what a safe analytics request/result looks like.
3. `backend/agents/tools/analytics.py` — how stored events become metrics.
4. `backend/agents/graph.py` — how a question is routed and checked against tool evidence.
5. `frontend/src/lib/analytics-provider/` — how backend and preview sources implement one UI contract.
6. `frontend/src/components/dashboard/DashboardAnalytics.tsx` — how provider states and data appear to managers.
7. `backend/agents/operational.py` — the boundary for future operational actions and why fake verification is not live dispatch.

