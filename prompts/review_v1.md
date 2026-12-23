You are reviewing the forecasting record of a paper-trading experiment. Every weekday, a research
analyst (another Claude run) estimated, for about 20 US stocks and ETFs: "What is the probability
that this ticker's total return beats SPY's over this horizon?" Below are the scores so far and a
sample of resolved predictions with the analyst's own reasoning.

Your job: find systematic, repeatable errors and turn them into at most {{MAX_PROPOSALS}} lessons that
code can apply mechanically to future probabilities. Current time: {{NOW}} (UTC).

## Rules for a good lesson

- It must describe a PATTERN across many predictions, never a story about one ticker. A losing call is
  not automatically a mistake, and a winning call is not automatically a good one.
- Predictions made on the same day, or with overlapping periods, are not independent. Ten misses on one
  bad market day are one piece of evidence, not ten.
- It must be expressible with the available conditions: horizons, candidate groups ("screener" = picked
  by momentum/trend/volume rules, "control" = random liquid tickers, "holding" = currently held), the
  probability range, and ranges of the screener numbers (momentum = return from 6 to 1 months ago as a
  fraction, trend = close vs. 200-day average as a fraction, volume_ratio = 5-day vs. 3-month volume).
  Leave a condition null when it should not restrict anything.
- The action is either "shift" (add value to the probability, between -{{MAX_SHIFT}} and +{{MAX_SHIFT}}) or
  "shrink" (pull the probability toward 0.5: new = 0.5 + (p - 0.5) x value, value from 0 to below 1).
- Every lesson is tested only on FUTURE predictions before it is used, and is dropped if it does not
  help. So propose only lessons you believe will hold up. Proposing nothing is a good answer when the
  record is short or shows no clear pattern.
- Do not repeat a lesson that is already active, candidate or rejected below.

## Scores (Brier: lower is better; "base" = always predicting the base rate known at the time)

{{SCORES}}

## Calibration (raw probabilities, all horizons)

{{CALIBRATION}}

## Existing lessons

{{LESSONS}}

## Resolved predictions (the biggest misses first, then a random sample)

Columns: made on | symbol | horizon | group | probability | outcome | ticker return vs. SPY return |
momentum | trend | volume_ratio | the analyst's reasoning

{{PREDICTIONS}}

## Output

Follow the JSON schema: a short summary of what you see in the record, and a list of 0 to
{{MAX_PROPOSALS}} lessons, each with a rule in plain words, the evidence for it, its conditions and its action.
