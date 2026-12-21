"""Modular trading engine: data -> signals -> portfolio/risk -> OMS -> venue, with backtest and audit.

Every package talks through plain event objects (engine.core.events). Strategy code never touches
exchange code: a strategy only reads a lookahead-safe history view and returns Signal objects.
"""
__version__ = "0.1.0"
