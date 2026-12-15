# The operator's gate override

A job whose builder did sound work can still fail the Watt gate for a reason on the network's side: a
Watt bug that killed its builds, a guard that could not finish inside the job's deadline. Such a
failure must not cost the miner, nor the client. The gate override is the subnet owner's tool for
that one case: it records the job as a pass, judged and paid by the judge's own points, and -- when
the owner asks -- hands the builder's last version to the client, clearly flagged as not passed by
the final gate.

It is rare, owner-only, one job at a time, and published.

## What it does and does not skip

An override skips the **mutation guard**, and nothing else. Before anything is judged or delivered,
the builder's last version is **built and its tests run on today's Watt release** (never on the
release the job ran on, which may hold the very fault being overridden). A version whose build or
tests fail, or whose checks report any error other than the missing guard record, is refused: the
override changes nothing.

The judge is the validators' normal judge (`rate` mode, the configured version, the platform's
review bundle of the version), as for any delivery. No guard is claimed anywhere: Watt's report of
the version says its guard was not recorded, and the published record says the guard was skipped.

## The flow

```
operator ──override JOB──▶ validator ──verify──▶ platform: fork the kept version onto today's
                              │                    Watt, build, test, report (no guard); export
                              │◀── verified: digest, commit, release, workspace
                              │
                              ├── the review queue: the normal judge on the platform's bundle
                              │◀── vote (score 0-3, value v)
                              │
                              ├── record: the job's gate/timeout failures void, a pass whose
                              │   points are v (published with the override's facts)
                              │
                              └─(--deliver)─▶ platform: deliver the verified version, flagged;
                                               price as the operator said (--charge)
```

1. **The command.** `cadmind-einstein-operator --token-file T override JOB --reason "WHY"
   [--deliver [--charge none|meter]]` calls `POST /v1/operator/override {job, reason, deliver,
   charge}` with the operator token, like every other operator command. The reason is required.
   The answer is the override's record (its state); the work goes on in the background, and the same
   command asked again answers where it stands (idempotent).
2. **Refusals, at once.** No reason; `--charge meter` without `--deliver`; a job with a passing
   outcome in the record (`409 already_passed`); a job with no gate or timeout failure of a client
   round its builder accepted (`404`); a validator with no judge (`--votes off`: `409`).
3. **Verify** (the platform's side, `POST /api/engine/einstein/jobs/{job}/override {action:
   "verify"}`, the validator's queue key). The platform forks the version it kept for the job onto
   today's Watt release and runs `watt build`, `watt test` and `watt report` (without `--mutate`)
   there. It answers `verifying` while they run, then `verified` with the version's digest, the
   commit it was handed over at, the Watt release it was verified on and the tests run -- or
   `refused` with why (the override then ends `refused`, nothing recorded for anyone).
4. **Judge.** The verified version is queued for the normal vote (`votes.Reviewer`). The platform
   makes its review bundle from the verified export.
5. **Record.** With the vote in, in one mutation:
   - every gate failure of the job is voided (as `void --kind gate` does), and the builder's
     timeout failure of it too, each with `void: "operator override: <reason>"`, out of its miner's
     record, weight and failure counts;
   - a pass is added for the builder: `kind: "pass"`, `stage: "override"`, with
     `override: {reason, score, value, judge, digest, commit, release, deliver, at_ms}`.
   A pass recorded so is worth the judge's value `v` (`{0: 0, 1: 0.3, 2: 0.65, 3: 1.0}`) in rating
   and weight points, size 1 -- a weak design earns less, a sound one is paid fully. Once its client
   gives a verdict (a download, stars, a quality refund: only possible after a delivery) that verdict
   decides its points, as on any delivery.
6. **Deliver** (`--deliver` only; `{action: "deliver", charge}`). The platform marks the job
   delivered with the verified version, flagged everywhere its client sees it: "not passed by the
   final gate (operator override: <reason>)". `--charge none` (the default) takes nothing; `--charge
   meter` takes what the job's own meters had taken before they were refunded, once. Without
   `--deliver` the job stays failed for its client.

## States (the validator's record)

`verify` → `judging` → (`deliver` →) `done`; or `refused` (verification refused, or the vote could
not be made), or `deliver-refused` (the pass is recorded; the platform refused the delivery, e.g. the
price was not covered). A record in `done` without `deliver` takes a later `--deliver` (state
`deliver` again), and one in `deliver-refused` takes another `--deliver` at the price asked then. A
record is never removed; asking again at another price for a delivered job is refused.

## Transparency

Everything an override does is in the hourly report, which other validators and miners read and
recompute:

- the builder's pass row carries `override` (the reason and the judge's facts) and `stage:
  "override"`; its points recompute from that row alone (`scoring.recompute`);
- the voided failure rows carry `void: "operator override: <reason>"`;
- the vote itself is in the report's votes, signed as every vote is;
- the validator's log has an `override` job event at each step.

## What it never does

- It never fabricates a guard record or a report: the delivered report is Watt's own, saying that
  no guard was recorded.
- It never runs on a job that already passed, nor twice: the second ask answers the first record.
- It never charges silently: the price is the operator's explicit `--charge`, `none` by default.
