# Control Plane: Run Lifecycle

Part of [spec.md](spec.md). It is binding for FR-003.

## Run lifecycle

A run is in exactly one state: `received`, `clarifying`, `triaging`, `planning`,
`awaiting_plan_approval`, `test_authoring`, `coding`, `verifying`, `push_check`,
`awaiting_change_approval`, `merged`, `releasing`, `released`, `rolled_back`, `shadow_complete`,
`parked`, `stopped`. `stopped` and `parked` MUST record a reason.

| From | Allowed next states |
|---|---|
| received | clarifying, triaging |
| clarifying | triaging |
| triaging | planning |
| planning | awaiting_plan_approval, test_authoring, shadow_complete |
| awaiting_plan_approval | planning (rejected), shadow_complete |
| test_authoring | coding |
| coding | planning, verifying, push_check |
| verifying | coding, push_check |
| push_check | awaiting_change_approval |
| awaiting_change_approval | coding, merged |
| merged | releasing |
| releasing | released, rolled_back |
| parked | the state it left |

Every state in the first column may also go to `stopped`, and every one except `parked` and a
final `merged` may go to `parked`. Without release enabled, `merged` is final. `released`,
`rolled_back`, `shadow_complete` and `stopped` are final.
