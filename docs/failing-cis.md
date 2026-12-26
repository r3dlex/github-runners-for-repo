# Constantly Failing CIs (`r3dlex` Fleet Observation Log)

Observations through 2026-12-26 00:03 CET across active `r3dlex` repositories (pushed since `2026-12-20`) monitored by the self-hosted runner fleet.

## Summary across active repositories

| Repository | Recent Failures | Status | Primary Cause |
|---|---:|---|---|
| `r3dlex/superman` | 13 / 60 | Constantly failing | Policy/gate verdicts on ticket & spec branches + known infra flakes (`#254`, `#255`) |
| `r3dlex/ai-tool-workspace` | 13 / 60 | Constantly failing | Missing `superman` binary (`127`), missing `scripts/graph-drift-check.sh` (`127`), invalid base64 in DPUA selector |
| `r3dlex/r3dlex-hub` | 1 / 25 | Isolated (recovered) | Missing `jsonschema` package on `51774555673` (`spec/option-b-hub-scaffold`) |
| `r3dlex/personal-workspace` | 1 / 42 | Isolated | `ws-007-vault-ingest-binary-attachments` validation (`38207956912`) |
| `r3dlex/github-runners-for-repo` | 0 / 40 | Green | — |
| `r3dlex/r3dlex-infra-monitor` | 0 / 9 | Green | — |
| `r3dlex/r3dlex-infra-vault` | 0 / 11 | Green | — |
| `r3dlex/gcp-control` | 0 / 32 | Green | — |

---

## 1. `r3dlex/superman` (`ci` — 13/60 recent runs failed)

### Observed failure modes

1. **Pre-install policy & traceability gate (`Protected policy and traceability before dependency installation`)**
   - Fails immediately across all 4 matrix lanes (`bootstrap (ubuntu-24.04)`, `bootstrap (ubuntu-24.04-arm)`, `bootstrap (macos-15)`, `g6-slow`).
   - Observed runs: `51844881719` (`ticket/superman-v0-139`), `51833686052` (`ticket/superman-v0-82`), `51719414757` (`ticket/superman-v0-115`).

2. **Branch gate & mutation verdicts (`Applicable G1–G11 via superman gate ci / nightly`, `G6 slow lane via superman gate ci`)**
   - Ticket/spec branch gate rejections:
     - `51861410437` (`ticket/superman-v0-138`): `bootstrap (ubuntu-24.04-arm)` failed at `G9: refactor commit ... failed: exit 1`.
     - `51842562426`, `51806829086` (`ticket/superman-v0-136`): `bootstrap (macos-15)` failed G1–G11 gate.
     - `51686432626` (`ticket/superman-v0-112`), `51617407946`, `51612652135` (`ticket/superman-v0-114`): `bootstrap (macos-15)` failed G1–G11 gate.
     - `51818397515` (`spec/tool-pins-2026-12-25`): failed across all 4 lanes (`G1–G11` + `g6-slow`).

3. **Fail-closed collector & known infra flakes (`r3dlex/superman#254`, `r3dlex/superman#255`)**
   - **Nightly CFR (`#254`)**: `59.3%` (`16/27` over 30d). The `Overall coverage floor (90% each; 100% target), unified Deno collector` step fails closed whenever the instrumented test run exits non-zero (seen on `51803341517` `spec/tool-pins-2026-12-25` and `51633693870` `ticket/superman-v0-120`). Documented drivers:
     - `dogfoods under 1s` exceeding its `6000 ms` `cpuMs` ceiling under runner fan-out load.
     - `Bun 1.4.5` panic (`Trap instruction`) in `archgate --version` on macOS 27.x Apple Silicon.
     - Historical root-container permission failures (mitigated after uid `1001` non-root container rollout).
   - **`g6-slow` (`#255`)**: `24` failures in 30d — roughly half legitimate mutation-survivor verdicts and half infra transients (`pnpm ETIMEDOUT`, mutant timeouts, Stryker dry-run initial test timeouts/races such as `51759206794` on `main`).

---

## 2. `r3dlex/ai-tool-workspace` (13/60 recent runs failed)

### Observed failure modes

1. **`DPUA validation selector` (8 recent failures across `spec/superman-adoption`, `chore/retire-ai-sdlc`, `chore/probe-self-hosted-runner`, `main`)**
   - Fails in `DPUA trusted selector` with `base64: error: invalid input` (exit `1`), causing `DPUA validation verdict` (`[ "$PRIMARY_CODE" != deterministic-failure ] || exit 1`) to fail.
   - Observed runs: `51795162448`, `51794845844`, `51792930891`, `51791437807`, `51791217206`, `40610219444`, `40607529530`, `40607380714`.

2. **`superman` workflow (`spec/superman-adoption` — 3 recent failures)**
   - Fails in `Run exec superman doctor` across all 3 platforms (`gates (linux-arm64)`, `gates (linux-x64)`, `gates (macos-arm64)`) with `exit code 127` (`superman` executable not found on `PATH`).
   - Observed runs: `51795166037`, `51794847572`, `51792930984`.

3. **`Graph SSOT Drift Check` (`chore/retire-ai-sdlc` — 2 recent failures)**
   - Fails in `Graph SSOT Drift Check (advisory)` with `bash: scripts/graph-drift-check.sh: No such file or directory` (exit `127`).
   - Observed runs: `51791437917`, `51791217167`.

---

## Triage guidance for fleet polling

- **Do not treat as runner/host outages** unless a job fails on runner environment setup, tool provisioning, disk full, or container permissions.
- `superman` `G1–G11` / `G9` / `Protected policy` / mutation-survivor failures are **branch/product gate verdicts**.
- `superman` `cpuMs` ceiling, Stryker dry-run timeouts, and Bun/macOS panics are **known tracked flakes** (`r3dlex/superman#254`, `r3dlex/superman#255`).
- `ai-tool-workspace` `exit 127` (`superman` / `scripts/graph-drift-check.sh`) and `DPUA` `base64: error: invalid input` are **workflow/branch-level defects** in `ai-tool-workspace`. Cleanup PR `r3dlex/ai-tool-workspace#143` removes the DPUA and Graph Drift workflows; the missing `superman` binary remains tracked by adoption ticket 01.
