# Fair-value model

Prices each 15-minute Bitcoin market from Bitcoin's own price, then checks whether that beats the
order book. It places no orders.

```sh
python3 paper.py spot --batch recordings/long-01 --out recordings/spot-long-01.json
python3 paper.py fairvalue --batch recordings/long-01 --spot recordings/spot-long-01.json --fee-coefficient 0.07 --fee-model direct
```

`spot` downloads public Coinbase BTC-USD trades for the hours your recordings cover and keeps the
last price of each second. It needs no account. Prices can be fetched after recording ends, so the
recorder itself is unchanged.

## The model

- The market pays YES if the average of the last 60 one-second BRTI prices is at least the strike.
  The strike is the same average taken just before the market opened.
- BRTI is not free, so Coinbase stands in. The strike shows how far apart the two were at the open,
  and that difference is applied for the rest of the market. The report states how far the stand-in
  missed each official settlement average.
- Volatility comes from the previous 30 minutes (`--window`). The final average is treated as
  normal around the current price, with no drift. Inside the last minute, the part of the average
  that has already happened is held fixed.
- A price counts as known only `--spot-delay` seconds (default 1) after its second has finished.

## Reading the report

1. **Squared error** compares the model and the order book's midpoint with the actual payout. This is
   the more sensitive check. If the market is better, the model adds nothing on its own.
2. **Buying the side the model likes** takes every snapshot where the model's price exceeds the ask,
   slippage and entry fee by at least `edge`, then measures results as in the
   [signal test](signals.md). Settlement rows swing by whole dollars, so they need many markets.

Verdicts use the same rules as the signal test. Do not tune the window, delay or edges on a set of
recordings and then quote its results; confirm on new recordings.
