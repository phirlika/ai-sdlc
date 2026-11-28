# Control Plane: Key Entities

Part of [spec.md](spec.md).

## Key Entities

- **Run**: one journey for a tracker item; state, risk tier, attempts, cost, format version, and
  the stopped run it retries, if any.
- **Job**: a claimable unit of work; priority, claim holder, claim expiry.
- **Intended action**: key, target, content, delivery attempts, status.
- **Approval**: gate, artifact fingerprint, human approver, time, status.
- **Audit entry**: sequence, time, role, event, inputs' fingerprints, chain fingerprint.
- **Spend record**: run, role, model, tokens, cost.
- **Notice**: run, cause, time, tracker comment status.
- **Blocker**: run, cause, time raised, time cleared.
- **Step attempt**: run, step, start time, outcome, reason.
