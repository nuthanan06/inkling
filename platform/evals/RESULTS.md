## 2026-12-31: baseline
Commit `6adda70` · Claude Opus 5.5 · 5 runs per case · $2.82

| Case | Right | Steps | Cost | Notes |
|---|---|---|---|---|
| export | 5/5 | 6–9 | $0.85 | Always names export.py line 33 |
| slow | 5/5 | 6–8 | $0.73 | Always names the per-delegate query |
| email | 5/5 | 5–7 | $0.58 | Always works out recipients mod 50 |
| holiday | 5/5 | 4–6 | $0.66 | Always rules out the 2.4.0 release |

5 of 20 runs had one finding sent back by the evidence check. All 5 were
true claims, so the check is a bit too strict.