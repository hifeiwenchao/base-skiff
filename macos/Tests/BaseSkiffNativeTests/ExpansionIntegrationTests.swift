import XCTest
@testable import BaseSkiffNative

final class ExpansionIntegrationTests: XCTestCase {
  @MainActor func testCatalogScriptCacheAndMigrationsThroughWorker() async throws {
    guard let python = ProcessInfo.processInfo.environment["BASESKIFF_PYTHON"] else { throw XCTSkip("Set BASESKIFF_PYTHON") }
    let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: directory) }
    let rpc = RPCClient(workerExecutable: URL(fileURLWithPath: python), arguments: ["-m", "baseskiff.native.worker", "--data-dir", directory.path])
    try rpc.start(); defer { rpc.stop() }
    let connections = try await rpc.call("list_connections")
    let connection = try XCTUnwrap(connections.array?.first)
    let id = try XCTUnwrap(connection["id"])
    let catalog = try await rpc.call("catalog_objects", params: ["connection_id": id])
    XCTAssertFalse(BaseSkiffNative.values(catalog["rows"]).isEmpty)
    let snapshot = try await rpc.call("schema_snapshot", params: ["connection_id": id])
    let comparison = try await rpc.call("compare_schema_snapshots", params: ["left": snapshot, "right": snapshot])
    XCTAssertEqual(BaseSkiffNative.values(comparison["changes"]).count, 0)
    let graph = try await rpc.call("schema_relationships", params: ["connection_id": id])
    XCTAssertFalse(BaseSkiffNative.values(graph["edges"]).isEmpty)
    let run = try await rpc.call("sql_run_script", params: ["connection_id": id, "script": .string("SELECT 41 AS value; SELECT 42 AS value;")])
    XCTAssertEqual(number(run["completed"]), 2)
    let script = try XCTUnwrap(run["script_id"])
    let page = try await rpc.call("sql_result_page", params: ["script_id": script, "index": .int(1)])
    XCTAssertEqual(BaseSkiffNative.values(page["rows"]).first?["value"], .int(42))
    _ = try await rpc.call("sql_release_result", params: ["script_id": script])
    let project = directory.appendingPathComponent("migration-project").path
    _ = try await rpc.call("migration_create_project", params: ["directory": .string(project), "name": .string("native-test"), "engine": .string("SQLite")])
    _ = try await rpc.call("migration_write", params: ["directory": .string(project), "name": .string("create_table"), "sql": .string("CREATE TABLE native_migration_test(id INTEGER PRIMARY KEY);")])
    let applied = try await rpc.call("migration_apply", params: ["connection_id": id, "directory": .string(project)])
    XCTAssertNotEqual(applied["state"], .string("failed"))
    let query = try await rpc.call("execute", params: ["connection_id": id, "query": .string("SELECT COUNT(*) AS count FROM native_migration_test")])
    XCTAssertEqual(BaseSkiffNative.values(query["rows"]).first?["count"], .int(0))
  }
}
