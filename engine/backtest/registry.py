"""Every experiment is saved with fingerprints of its data, code and settings, so a better result can be checked:
same data and code with different settings = a real comparison; different data = not comparable.

    python -m engine.backtest.registry        list saved experiments
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import subprocess
import time
from typing import Dict, List, Optional, Tuple

from ..config import ROOT

EXP_DIR = os.path.join(ROOT, "experiments")
SECRET_KEYS = ("telegram_token", "telegram_chat", "token", "secret", "key")


def dataset_hash(bars: Dict[str, list], funding: Optional[Dict[str, List[Tuple[int, float]]]] = None) -> str:
    h = hashlib.sha256()
    for sym in sorted(bars):
        h.update(sym.encode())
        for b in bars[sym]:
            h.update(f"{b.t},{b.o!r},{b.h!r},{b.l!r},{b.c!r},{b.v!r};".encode())
    for sym in sorted(funding or {}):
        h.update(("F" + sym).encode())
        for t, r in funding[sym]:
            h.update(f"{t},{r!r};".encode())
    return h.hexdigest()


def code_hash(root: str = os.path.join(ROOT, "engine")) -> str:
    h = hashlib.sha256()
    for d, _, files in sorted(os.walk(root)):
        for name in sorted(files):
            if name.endswith(".py"):
                p = os.path.join(d, name)
                h.update(os.path.relpath(p, root).encode())
                with open(p, "rb") as f:
                    h.update(f.read())
    return h.hexdigest()


def git_state() -> dict:
    try:
        commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, timeout=5).stdout.strip()
        dirty = bool(subprocess.run(["git", "status", "--porcelain", "engine"], cwd=ROOT, capture_output=True, text=True,
                                    timeout=5).stdout.strip())
        return {"commit": commit, "dirty": dirty}
    except Exception:
        return {"commit": "", "dirty": None}


def _clean(d):
    if isinstance(d, dict):
        return {k: ("***" if any(s in k.lower() for s in SECRET_KEYS) else _clean(v)) for k, v in d.items()}
    if isinstance(d, list):
        return [_clean(x) for x in d]
    return d


def record(name: str, cfg, bars: Dict[str, list], funding, results: dict, extra: Optional[dict] = None,
           directory: str = EXP_DIR) -> str:
    os.makedirs(directory, exist_ok=True)
    dh = dataset_hash(bars, funding)
    entry = {
        "name": name,
        "utc": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()),
        "git": git_state(),
        "code_hash": code_hash(),
        "data": {"hash": dh, "markets": {s: {"bars": len(bs), "from": bs[0].t, "to": bs[-1].t}
                                         for s, bs in bars.items() if bs}},
        "config": _clean(dataclasses.asdict(cfg)),
        "results": results,
        "extra": extra or {},
    }
    path = os.path.join(directory, f"{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{name}-{dh[:8]}.json")
    with open(path, "w") as f:
        json.dump(entry, f, indent=1, default=str)
    return path


def main() -> None:
    if not os.path.isdir(EXP_DIR):
        print("no experiments yet")
        return
    print(f"{'experiment':48} {'data':9} {'code':9} {'return':>8} {'Sharpe':>7} {'maxDD':>6}")
    for name in sorted(os.listdir(EXP_DIR)):
        with open(os.path.join(EXP_DIR, name)) as f:
            e = json.load(f)
        r = e.get("results", {})
        print(f"{name[:48]:48} {e['data']['hash'][:8]:9} {e['code_hash'][:8]:9} {100 * r.get('return', 0):+7.1f}% "
              f"{r.get('sharpe', 0):7.2f} {100 * r.get('max_dd', 0):5.1f}%")


if __name__ == "__main__":
    main()
