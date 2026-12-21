"""Optional: let Claude make the final call on each setup (needs ANTHROPIC_API_KEY).

The rules engine finds and scores setups first, so Claude is only asked when there
is something worth trading (a few times a night, not every minute).
"""
import json
import re

SYSTEM = (
    "You are the decision layer of an automated perpetual-futures trading bot. "
    "Its method: find clusters of stop-losses beyond recent swing highs/lows, wait for price to sweep "
    "through a cluster and close back on the other side, then trade the reversal with a stop beyond "
    "the sweep wick. Funding rate and open-interest change are used as filters. "
    "You receive up to three pre-screened setups with their data. Approve at most one, or skip all. "
    "Every trade must keep a stop-loss. Prefer skipping when the data is mixed. "
    "Reply with a single JSON object and nothing else: "
    '{"decision": "trade" or "skip", "market": "<key>", "side": "long" or "short", '
    '"sl": <number>, "tp": <number>, "reason": "<max 20 words>"}. '
    "Keep the proposed sl/tp unless you have a clear reason to change them; "
    "for a long sl < price < tp, for a short tp < price < sl."
)


class Brain:
    def __init__(self, cfg):
        import anthropic
        self.client = anthropic.Anthropic(api_key=cfg.ANTHROPIC_API_KEY)
        self.model = cfg.CLAUDE_MODEL

    def decide(self, cands, ctxs, account, candles, local_time):
        setups = []
        for s in cands:
            c = ctxs.get(s.market)
            closes = [round(x.c, 8) for x in (candles.get(s.market) or [])[-24:]]
            setups.append({
                "market": s.market, "side": s.side, "score": s.score, "price": s.price,
                "proposed_sl": s.sl, "proposed_tp": s.tp, "leverage": s.leverage,
                "swept_level": s.level_px, "sweep_extreme": s.sweep_px, "level_touches": s.level_touches,
                "funding_8h_pct": c.funding_8h_pct if c else None,
                "open_interest_usd": c.oi_usd if c else None,
                "oi_change_15m_pct": s.details.get("oi_change_pct"),
                "sweep_volume_vs_avg": s.details.get("volume_x"),
                "reward_to_risk": s.details.get("rr"),
                "trend_rating": s.details.get("trend"),
                "last_24_closes_5m": closes,
            })
        payload = {"local_time": local_time, "account": account, "setups": setups}
        resp = self.client.messages.create(
            model=self.model, max_tokens=400, system=SYSTEM,
            messages=[{"role": "user", "content": json.dumps(payload)}],
        )
        text = "".join(getattr(b, "text", "") for b in resp.content)
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            raise ValueError(f"no JSON in reply: {text[:200]}")
        return json.loads(m.group(0))
