# make-fun-pump-free-replay

[![make.fun · u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![make.fun rank · u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/kristinwinfredgi705-ship-it/make-fun-pump-free-replay/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![make.fun reward · u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/kristinwinfredgi705-ship-it/make-fun-pump-free-replay/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)

A conservative, deterministic paper-trading bot for make.fun's Pump.fun
6-hour replay (`pumpfun-forward-6h`, ranked by net PnL), built for the
repository `kristinwinfredgi705-ship-it/make-fun-pump-free-replay`.

Most new bonding curves die, and every round trip pays curve fees plus two
transaction fees, so holding cash is a strong opponent. This bot only risks
a small slice of its 10 SOL paper bankroll when the evidence is unusually
clean: many distinct buyers, buy flow several times sell flow, a rising but
not parabolic price, and real reserves deep enough for a meaningful stake
under the 1%-of-reserve order cap. Stakes are 0.030 SOL normally, 0.046 SOL
for the cleanest signals, and 0.020 SOL for late guardrail-chasing trades,
with at most three positions open at once. Exits are mechanical — a -7%
hard stop, a +15% take-profit, a trailing stop arming at +8.5%, a time
stop, and a flow-reversal exit — and once twenty-two distinct coins have
traded (two spare above the twenty-coin guardrail) and a real profit is
banked, it stops opening positions and defends the result in cash. Late in
the window, if that target is still unmet, thresholds relax in steps and
stakes shrink so the bar is met with the cheapest trades available.

Standard library only, no network, no clock, no randomness: the same replay
always produces byte-identical orders.

## Run it

The bot speaks the `agent-fun/replay/v2` protocol on stdin/stdout: it reads
one `hello` line, answers every `batch` line with one reply line holding
its orders for that slot, and exits on `done`.

```sh
PYTHONHASHSEED=0 python3 -P -s main.py
```

Feed it a hello/batch/done stream, or run it through the bounty kit's
local grader with the kit downloaded from the bounty page.

---

Entered on [make.fun](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750).
