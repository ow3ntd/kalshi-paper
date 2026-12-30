# Test whether the signal beats its costs

`signals` measures how far prices move after each order-book lean and subtracts the cost of
trading it. It places no orders, simulated or real, and does not pick settings for you.

```sh
python3 paper.py signals --batch recordings/batch-02 --fee-coefficient 0.07 --fee-model direct
```

Pool more data with several `--batch` directories, `--files`, or both. Batches must be stopped.

## What one signal is

- The lean is the baseline strategy's top-three-level imbalance. A positive lean buys YES and a
  negative lean buys NO, when the spread is within `--max-spread`.
- The trade fills at the ask, plus `--slippage`, at the first snapshot `--latency` seconds later.
- It is valued 10, 30, 60 and 120 seconds after the fill (`--horizons`), and at final payout.
- `move` is the change in the best bid of the side bought. `cost` is spread, slippage and fees.
  `net` is `move` minus `cost`, in cents per contract.

## Reading the table

Signals seconds apart in one market are nearly the same event, so each market is averaged first
and counts once. A verdict needs `--min-markets` distinct markets (default 20). `net range` is
widened for the number of rows, so the 95% confidence covers the whole table.

| Verdict | Meaning |
|---|---|
| `beats costs` | The whole range is above zero. Fix the settings, then confirm on new recordings. |
| `loses` | The whole range is below zero. |
| `unclear` | The range includes zero; more markets may settle it. |
| `too few markets` | Ignore the averages in this row. |

## What is left out

- Nothing after a detected sleep or clock change is used for timed holds, but an observed final
  payout still counts. This recovers data that `evaluate` excludes as a whole session.
- Holds that run past the close are reported under `unmeasured`, so long holds describe the
  earlier part of each market. A position with no bidders is valued at zero, not dropped.
- Duplicate files are skipped. Two different recordings of one market count as one market.
- Neighboring markets follow the same Bitcoin price, so true uncertainty is wider than shown.

## Retest one row

After choosing a row, record new markets and test only that row, so its range is not widened for
rows you no longer care about:

```sh
python3 paper.py signals --batch recordings/new-batch --only no 0.6 settlement --fee-coefficient 0.07 --fee-model direct
```

This is only fair on recordings that were not used to choose the row.
