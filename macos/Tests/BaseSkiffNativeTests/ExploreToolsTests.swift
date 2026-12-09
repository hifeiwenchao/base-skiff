import XCTest
@testable import BaseSkiffNative

final class ExploreToolsTests: XCTestCase {
  @MainActor func testExploreAndRelatedRowsThroughWorker() async throws {
    guard let python = ProcessInfo.processInfo.environment["BASESKIFF_PYTHON"] else {
      throw XCTSkip("Set BASESKIFF_PYTHON")
    }
    let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: directory) }
    let rpc = RPCClient(workerExecutable: URL(fileURLWithPath: python),
                        arguments: ["-m", "baseskiff.native.worker", "--data-dir", directory.path])
    try rpc.start()
    defer { rpc.stop() }
    let connections = try await rpc.call("list_connections")
    let id = try XCTUnwrap(connections.array?.first?["id"])
    for statement in [
      "CREATE TABLE left_records (id INTEGER PRIMARY KEY, name TEXT)",
      "CREATE TABLE right_records (id INTEGER PRIMARY KEY, name TEXT)",
      "CREATE TABLE child_records (id INTEGER PRIMARY KEY, parent_id INTEGER REFERENCES left_records(id))",
      "CREATE VIEW record_summary AS SELECT name AS record_description FROM left_records",
      "INSERT INTO left_records VALUES (1, 'before')",
      "INSERT INTO right_records VALUES (1, 'after')",
      "INSERT INTO child_records VALUES (3, 1)"
    ] {
      _ = try await rpc.call("execute", params: ["connection_id": id, "query": .string(statement)])
    }
    let diff = try await rpc.call("table_data_diff", params: [
      "left_connection_id": id, "left_table": .string("left_records"),
      "right_connection_id": id, "right_table": .string("right_records"),
      "filters": .userObject(["id": .int(1)])
    ])
    XCTAssertEqual(diff["summary"]?["changed"], .int(1))
    XCTAssertEqual(diff["rows"]?.array?.first?["columns"], .array([.string("name")]))
    let search = try await rpc.call("metadata_search", params: [
      "connection_id": id, "query": .string("record_description"),
      "fields": .array([.string("definition")])
    ])
    XCTAssertEqual(search["rows"]?.array?.first?["name"], .string("record_summary"))
    let links = try await rpc.call("row_links", params: [
      "connection_id": id, "table": .string("child_records"),
      "row": .userObject(["id": .int(3), "parent_id": .int(1)])
    ])
    let link = try XCTUnwrap(links["links"]?.array?.first)
    let linked = try await rpc.call("linked_rows", params: [
      "connection_id": id, "table": try XCTUnwrap(link["table"]),
      "filters": try XCTUnwrap(link["filters"])
    ])
    XCTAssertEqual(linked["rows"]?.array?.first?["name"], .string("before"))
  }
}
