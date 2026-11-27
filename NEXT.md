# VeriQoS follow-up

- Re-run CTRL-01 on the Ubuntu gateway for ten minutes with controlled idle traffic. Exact commands and pass criteria: [docs/CTRL01_LIVE_TEST.md](docs/CTRL01_LIVE_TEST.md); `tools/ctrl01_live_check.py` scores the run. The previous mixed-traffic smoke run started at 17.1 Mbit/s down, reached 1.8, and ended at 2.18. Upload stayed at 5.7. A 7.9 Mbit/s download burst preceded the first drop. The offline replay and the mixed-traffic run answer different questions.
- Run repeated real A/B sessions using a separate workload client and independent latency measurements. Verify Windows hotspot joining, per-client RTT, and increasing nft priority counters with matching traffic during the same maintenance window.
- Build a labeled metadata dataset from known call, voice/game, TCP and QUIC download, streaming, and background sessions. Split training and evaluation by session and report false call detections. The live classifier currently uses rules. Its scores are heuristic and a synthetic periodic UDP download can receive a video-call label.
- Inspect packet capture completeness before recording training sessions. Sparse two-second windows and packets without a matching NAT entry can be omitted.
- Keep gateway deployment separate from CI and development pushes. The repo consolidation uses offline tests and read-only gateway inspection. Privileged setup and experiments require an agreed maintenance window.

The sanitized numeric CTRL-01 replay fixture stays in Git because the regression test needs it. Raw traffic metadata, local measurements and receipts, SQLite history, and gateway configuration stay in the operator’s restricted archive. Historical source provenance and any unavailable legacy branches are recorded in the team workflow.
