# Database tool expansion implementation plan

> Execution: inline with parallel isolated file ownership; continue all approved stages, independently reviewed.

Goal: implement approved Redis operations/topology/streams/modules and SQL transaction/catalog/migration/language/relationship/result capabilities without losing current behavior.
Architecture: reusable Python services exposed by explicit native RPC; SwiftUI/AppKit and Qt entrances share typed payloads. Long operations are cancellable and retain origin scope.
Spec: ../specs/2026-12-01-database-tools-expansion-design.md (user approved by “开始开发”).
Constraints: background-only tests, Qt offscreen, never run native GUI; local timestamp builds after changes; commit/push origin/main; no secrets in source.

## Review focus
- Wrong DB, stale preview and binary identities must never redirect mutation.
- Cancellation and partial operation results must not imply rollback.
- Sampling must disclose scope, bounds and permission errors.
- Manual transactions must retain one real connection, rollback on disposal and never reconnect transparently.
- UI controls must reflect backend capabilities, not just exist.

## Phase 1: Redis operations
- [ ] Tests RED for INFO/replication/Slowlog, bounded SCAN/MEMORY usage, missing ACL commands, cancel and binary identity.
- [ ] Implement baseskiff/redis_operations.py; DatabaseService.redis_overview, analyze_redis_keys, preview_redis_batch, apply_redis_batch, export_redis_keys, compensate_redis_batch; explicit RPC methods.
- [ ] Native RedisOperationsWorkspace and tree entry; Qt RedisOperationsDialog and tree entry. Scope captured connection+DB; preview before writes; independent task IDs and detailed partial results.
- [ ] Test fake and real Redis, Qt offscreen, Swift state/protocol; full regression + independent review; background build, push main.

## Phase 2: Topology
- [ ] Cluster/Sentinel connection metadata, snapshot credentials, routing with redirects and per-master scan; explicit unreachable SSH topology.
- [ ] Both UIs topology/status+mode forms, multi-node integration, background build and push.

## Phase 3: Pub/Sub and Stream
- [ ] Dedicated bounded session registry and incremental polling/events with cancel/cleanup, no ordinary read queue blocking.
- [ ] Native/Qt publish/subscribe/message buffer and Stream group/pending/ack/claim/trim tools; integration and build.

## Phase 4: Modules
- [ ] Capability registry and JSON, Bloom/Cuckoo, Search, TimeSeries drivers/typed views; missing module and ACL paths.
- [ ] Both UI tools, modules integration, bounded pagination; build/push.

## Phase 5: SQL sessions/results
- [ ] Real SQL session registry with Begin/Commit/Rollback/savepoints, snapshot connection and dedicated serial execution, explicit unknown commit state.
- [ ] Parameter binding, scripts/multi-results, bounded cursor/disk pagination without re-execution; native/Qt controls; tests + build.

## Phase 6: Catalog and migrations
- [ ] Typed catalog adapters for four engines (views/functions/procedures/triggers/sequences), SQL definitions/dependencies, read-only and DDL preview.
- [ ] Structure snapshots/diff and explicit mapping; migration files/checksums/target ledger+mutex; partial result workflow; tests + build.

## Phase 7: Language/relationships/analysis
- [ ] Choose supported dialect AST parser after compatibility experiment; preserve execution for unsupported syntax; diagnostic/refactor previews.
- [ ] ER/dependency graph from actual metadata with export/layout, actual plan analysis explicit execution consent and comparisons.
- [ ] Result templates and per-result export; native/Qt parity audit + regression/build; pushmain.

Ledger:
- 2026-12-01: user approved design. Existing clean linked worktree reused (same baseline as main); all code commits integrate main as requested. No GUI launches permitted.

## Delivery ledger — 2026-12-01

All seven stages now have shared services and desktop entrances. Detailed capability and validation matrix: [TOOLS_EXPANSION](../../TOOLS_EXPANSION.md). The unchecked original stage checkboxes above include real-server/GUI acceptance; they are intentionally not marked complete by unit tests alone.

- Redis overview/Slowlog/analysis/batches, explicit frozen previews and guarded compensation implemented in both frontends. Lost acknowledgements remain unknown and stop subsequent writes.
- Cluster/Sentinel settings, routing, separate Sentinel credentials and per-primary scan implemented. Topology or node failures stop sidebar scan with an explicit incomplete message; analysis retains diagnostics. Multi-node SSH is explicitly unsupported.
- Pub/Sub bounded sessions and Stream group/message operations implemented; explicit acknowledgement and shutdown protection.
- JSON, Bloom/Cuckoo, Search and TimeSeries bounded module operations implemented with capability probes and two frontend entrances.
- Manual SQL sessions, savepoints, parameters, scripts, disk-backed cached pages and exports implemented. Manual transaction full-export on a separate connection is rejected.
- Catalog/definitions/references, snapshots/diff and migration project/checksum/ledger implemented. Complex changes stay manual; DDL transaction limitations are explicit.
- AST diagnosis/format/refactor previews, actual FK ER data, persisted native ER layout, actual PG/MySQL analysis, plan comparison, and export templates implemented.
- Independent review fixed draft overwrites, truncation display, subscription quit handling, unknown batch outcomes, Cluster scan completeness and MySQL plan metric comparisons.
- Outstanding acceptance and conservative capability limits remain documented, not presented as full parity with mature database tools.
