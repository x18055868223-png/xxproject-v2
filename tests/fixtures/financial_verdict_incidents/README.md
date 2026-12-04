# DeepSeek financial verdict incidents

Sample 1 is the 2026-12-04 UTC expiry and selected Call. Sample 2 is the 2026-12-03 UTC expiry and selected Put. The request and reply JSON files preserve the original bytes. Files with the `fresh_` prefix preserve the two later isolated calls with the independent 1.5 prompt. They were emitted during isolated DeepSeek validation using production historical inputs.

The `v205_` files preserve the single additional V2.0.5 provider call and the corresponding ARD inputs for replay.

Each compressed fixture preserves the original input, hand receipt, candidate cases and level cards needed for replay. The original quote is evidence only. The runtime tests use an isolated clock, a new isolated receipt and simulated quotes and fills.
