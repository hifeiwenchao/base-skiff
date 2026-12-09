import XCTest
@testable import BaseSkiffNative

final class CommandPaletteTests: XCTestCase {
  func testSearchMatchesAllTermsAcrossNameAndScope() {
    XCTAssertTrue(PaletteEntry.matches("CAFÉ mysql", in: ["cafe_orders", "MySQL development"]))
    XCTAssertFalse(PaletteEntry.matches("orders production", in: ["orders", "SQLite local"]))
  }

  func testFavoriteArgumentsDistinguishEmptyTextNullAndOmittedDefaults() {
    let input: [String: FavoriteArgument] = [
      "name": .init(mode: "value", value: ""),
      "threshold": .init(mode: "default", value: "12"),
      "optional": .init(mode: "null", value: ""),
    ]
    XCTAssertEqual(FavoriteArgument.payload(input), ["name": .string(""), "optional": .null])
  }

  @MainActor func testFavoriteRunAndHistoryThroughWorker() async throws {
    guard let python = ProcessInfo.processInfo.environment["BASESKIFF_PYTHON"] else {
      throw XCTSkip("Set BASESKIFF_PYTHON")
    }
    let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: directory) }
    let rpc = RPCClient(workerExecutable: URL(fileURLWithPath: python), arguments: [
      "-m", "baseskiff.native.worker", "--data-dir", directory.path,
    ])
    try rpc.start()
    defer { rpc.stop() }
    let connections = try await rpc.call("list_connections")
    let connectionID = try XCTUnwrap(connections.array?.first?["id"])
    let saved = try await rpc.call("sql_favorites_save", params: [
      "name": .string("Palette integration"),
      "sql": .string("SELECT :label AS label, :threshold AS threshold, :optional IS NULL AS optional"),
      "tags": .array([.string("test")]),
      "parameters": .array([
        .object(["name": .string("label"), "type": .string("text")]),
        .object(["name": .string("threshold"), "type": .string("integer"), "default": .string("12")]),
        .object(["name": .string("optional"), "type": .string("null")]),
      ]),
    ])
    let favoriteID = try XCTUnwrap(saved["id"])
    let run = try await rpc.call("sql_favorites_run", params: [
      "connection_id": connectionID,
      "favorite_id": favoriteID,
      "arguments": .userObject(FavoriteArgument.payload([
        "label": .init(mode: "value", value: ""),
        "threshold": .init(mode: "default", value: ""),
        "optional": .init(mode: "null", value: ""),
      ])),
    ])
    let row = try XCTUnwrap(run["rows"]?.array?.first)
    XCTAssertEqual(row["label"], .string(""))
    XCTAssertEqual(row["threshold"], .int(12))
    XCTAssertEqual(row["optional"], .int(1))
    let history = try await rpc.call("sql_favorites_history", params: ["favorite_id": favoriteID])
    XCTAssertEqual(history.array?.first?["success"], .bool(true))
    XCTAssertNil(history.array?.first?["arguments"])
    _ = try await rpc.call("sql_favorites_delete", params: ["favorite_id": favoriteID])
    let favorites = try await rpc.call("sql_favorites_list")
    XCTAssertEqual(favorites.array, [])
  }
}
