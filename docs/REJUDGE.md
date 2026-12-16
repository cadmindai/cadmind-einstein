# The operator's rejudge

A delivered job's vote is only as good as what the judge was shown: the platform's review bundle of
the version (its pictures, its fact sheet, the client's words). When the platform made a bundle
wrong -- a fact sheet rechecked on the wrong Watt release, say, so that every requirement read as
unmet and the judge capped the device low -- the vote on it is wrong, and nothing in the normal
queue ever judges that job again: a delivery is reviewed once.

The rejudge is the subnet owner's tool for that one case: the platform forgets the job's bundle, the
judge votes again on the bundle the platform makes now, and the new vote replaces the old one. It is
owner-only, job by job, and published, like the gate override (docs/GATE-OVERRIDE.md).

## The command

```
cadmind-einstein-operator --token-file T rejudge JOB [JOB ...] --reason "WHY"
```

One `POST /v1/operator/rejudge {job, reason}` per job (operator token); a job refused does not stop
the others, and the command exits 1 when any was refused. The reason is required.

## What it does

1. **Refusals, at once, nothing changed:** no reason (`400`); a validator that runs no judge
   (`--votes off`: `409 no_judge`); a job whose pass is a gate override's (`409 overridden`: that
   pass is worth the vote it was recorded with); a job with no vote of this validator
   (`404 no_vote`); a review that cannot be taken again (`409 not_again`: the delivery has left the
   scoring window, or its review is still pending).
2. **The platform** (`POST /api/engine/einstein/jobs/{job}/rejudge {reason}`, the validator's queue
   key) forgets the job's review bundle and the finding of our vote on it, and audits the ask
   (`einstein:rejudge`). It refuses a job that is not this validator's (`404`), not einstein's
   (`409 not_einstein`), not delivered (`409 not_delivered`), or whose review never reached it
   (`409 no_review`); the validator then changes nothing and answers the refusal. The platform
   unreachable: `502`, nothing changed, ask again.
3. **The review is taken again** (`votes.Reviewer.again`): its row is `pending`, tries 0, due now.
   The finding of the old vote held here is dropped.
4. **The judge votes** as for any delivery: the same judge, mode and samples, on the bundle the
   platform makes again with today's code. The new vote, signed, replaces the old one (votes are kept
   one per job and validator), is archived as every vote is, and is sent to the platform (whose
   `review_votes` row it replaces). Until it is in, the old vote stands everywhere.
5. **The record** ends `done` with the new vote's score, or `failed` when the review was dropped
   (its bundle failed, eight failed tries): the old vote then stands, and an `ALERT` is logged.

Asked again while it is pending, it answers the same record (`again: true`) and asks nothing.
Asked after it ended, it starts a new one; the ended one is kept in the record's `earlier`.

## The scoring window

A review row's `queued_ms` is when the job was delivered, and it stays so. It is what decides how
long the review may still be made (`votes.life_ms`) and when the row is forgotten
(`Reviewer.forget_before`), and the hourly report publishes the votes of the window's jobs only.
A rejudge does not move the job into a new window: a vote made on a job past the window would be
published in no report, so a delivery past the window is refused (`not_again`), and a rejudged
review is dropped as `expired` if the job leaves the window before it is judged. The waits for the
bundle, which the platform makes again, count from the rejudge (`again_ms`), not from the delivery:
a bundle still being made is not a failed try.

## Votes, weights and recompute

The vote has no role in a delivered job's points, weights or route (DESIGN.md section 5), so a
replaced vote changes no published number but the vote itself:

- each hourly report publishes the vote that stood at that hour, signed; `check_votes` verifies
  each on its own, and `recompute` rebuilds every report's points and vector from its jobs, the
  same before and after;
- the one score a vote does decide is a gate override's pass, whose points come from the vote's
  score copied into the pass row (`override.score`). Rejudging that job would leave the published
  vote and the pass disagreeing, so it is refused (`overridden`);
- the report's `votes.rejudged` lists the rejudges of the window's jobs: `job`, `reason`,
  `state`, `asked_ms`, `ended_ms`, `old` and `new` (`score`, `value`, `at_ms`, `judge_version`,
  `sig`: each the key of the vote's own published item), `why` when it failed, and `earlier`.
  Anyone reading two reports sees which vote replaced which, and why.

## Events

The validator's log has a `rejudge` job event at each step: `asked` (the old score), `voted` (old
and new scores) or `failed` (why).

## What it never does

- It never changes a job's points, a miner's weight or a client's charge.
- It never makes a vote the judge did not make: the new vote is the normal reviewer's.
- It never rejudges a job past the scoring window, an override's pass, or a job with no vote.
