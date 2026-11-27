"""
Backtesting harness for Squawk Box.

Replays historical headlines through the production filters, a signal source
(rules-based or recorded LLM signals) and the production risk gates
(SignalManager) on simulated time, then simulates fills bar by bar with fees and
slippage. See docs/BACKTESTING.md.

    python -m backtest --headlines FILE --prices-source csv --prices DIR
"""
