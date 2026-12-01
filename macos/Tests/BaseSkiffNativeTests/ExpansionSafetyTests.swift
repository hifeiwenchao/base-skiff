import XCTest

@testable import BaseSkiffNative

final class ExpansionSafetyTests: XCTestCase {
  @MainActor func testGeneratedSQLCreatesIndependentDocumentAndPreservesOtherDrafts() async throws {
    let client = RPCClient(workerExecutable: URL(fileURLWithPath: "/bin/sh"), arguments: [
      "-c", #"while IFS= read -r line; do id=$(printf '%s' "$line" | sed -E 's/.*"id":"([^"]+)".*/\1/'); printf '{"version":1,"id":"%s","result":{}}\n' "$id"; done"#,
    ])
    try client.start()
    defer { client.stop() }
    let store = WorkbenchStore(rpc: client)
    let connection: WireValue = .object(["id": .string("source"), "kind": .string("PostgreSQL")])
    let catalog = WorkTab(connection: connection, database: "dev", object: .null, mode: "catalog", title: "Catalog")
    let console = WorkTab(connection: connection, database: "dev", object: .null, mode: "console", title: "Console")
    console.draft = "SELECT important_user_draft"
    console.sqlSessionID = "active-transaction"
    console.transactionState = "active"
    let other = WorkTab(connection: .object(["id": .string("other"), "kind": .string("MySQL")]), database: "different", object: .null, mode: "console", title: "Other")
    other.draft = "SELECT another_draft"
    store.tabs = [catalog, console, other]
    store.activeID = other.id
    let returned = await store.createSQLDraft(from: catalog, sql: "SELECT generated", name: "Generated")
    let created = try XCTUnwrap(returned)
    XCTAssertEqual(created.connectionID, "source")
    XCTAssertEqual(created.database, "dev")
    XCTAssertEqual(created.draft, "SELECT generated")
    XCTAssertFalse(created.consoleDocumentID.isEmpty)
    XCTAssertNil(created.sqlSessionID)
    XCTAssertEqual(console.draft, "SELECT important_user_draft")
    XCTAssertEqual(console.sqlSessionID, "active-transaction")
    XCTAssertEqual(other.draft, "SELECT another_draft")
  }

  @MainActor func testCachedResultPageRetainsTruncationAndActualPaginationMetadata() {
    let state = SQLToolsState()
    state.acceptPage(.object([
      "columns": .array([.string("id")]),
      "rows": .array([.object(["id": .int(1000)])]),
      "truncated": .bool(true), "has_more": .bool(false), "total": .int(1000),
    ]))
    XCTAssertTrue(state.truncated)
    XCTAssertFalse(state.hasMore)
    XCTAssertEqual(state.cachedTotal, 1000)
    state.acceptPage(.object(["columns": .array([]), "rows": .array([]), "has_more": .bool(true), "truncated": .bool(false)]))
    XCTAssertFalse(state.truncated)
    XCTAssertTrue(state.hasMore)
  }

  @MainActor func testClosingToolsTabReleasesItsScriptCache() async throws {
    let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: directory) }
    let log = directory.appendingPathComponent("requests.jsonl")
    let script = #"while IFS= read -r line; do printf '%s\n' "$line" >> "$1"; id=$(printf '%s' "$line" | sed -E 's/.*"id":"([^"]+)".*/\1/'); printf '{"version":1,"id":"%s","result":null}\n' "$id"; done"#
    let client = RPCClient(workerExecutable: URL(fileURLWithPath: "/bin/sh"), arguments: ["-c", script, "rpc", log.path])
    try client.start()
    defer { client.stop() }
    let store = WorkbenchStore(rpc: client)
    let tab = WorkTab(connection: .object(["id": .string("source"), "kind": .string("SQLite")]), database: "test.sqlite", object: .null, mode: "sql_tools", title: "Tools")
    tab.sqlTools.execution = .object(["script_id": .string("cached-script")])
    store.tabs = [tab]
    store.close(tab)
    await store.flushForTermination()
    let requests = try String(contentsOf: log, encoding: .utf8).split(separator: "\n").map { try JSONDecoder().decode(WireValue.self, from: Data($0.utf8)) }
    XCTAssertTrue(requests.contains { $0["method"] == .string("sql_release_result") && $0["params"]?["script_id"] == .string("cached-script") })
    XCTAssertTrue(store.tabs.isEmpty)
    XCTAssertEqual(tab.sqlTools.execution, .null)
  }

  @MainActor func testShutdownWaitsForConfirmedSubscriptionStop() async throws {
    let client = RPCClient(workerExecutable: URL(fileURLWithPath: "/bin/sh"), arguments: [
      "-c", #"while IFS= read -r line; do id=$(printf '%s' "$line" | sed -E 's/.*"id":"([^"]+)".*/\1/'); printf '{"version":1,"id":"%s","result":{"state":"stopping"}}\n' "$id"; done"#,
    ])
    try client.start()
    defer { client.stop() }
    let store = WorkbenchStore(rpc: client)
    let tab = WorkTab(connection: .object(["id": .string("redis"), "kind": .string("Redis")]), database: "0", object: .null, mode: "redis_live", title: "Live")
    tab.redisLive.sessionID = "subscription"
    store.tabs = [tab]
    let ready = await store.flushForTermination()
    XCTAssertFalse(ready)
    XCTAssertTrue(tab.redisLive.active)
    XCTAssertFalse(store.error.isEmpty)
  }
}
