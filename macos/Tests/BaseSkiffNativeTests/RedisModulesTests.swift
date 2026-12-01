import XCTest
@testable import BaseSkiffNative

final class RedisModulesTests: XCTestCase {
  @MainActor func testTypedOptionsAndExplicitOperations() throws {
    let state = RedisModulesState()
    XCTAssertEqual(state.operations, ["get", "set", "create"])
    XCTAssertFalse(state.writes)
    state.module = "timeseries"; state.operation = "range"
    let options = try state.options()
    XCTAssertEqual(options["from"], .string("-"))
    XCTAssertEqual(options["to"], .string("+"))
    XCTAssertEqual(options["count"], .int(100))
    state.count = "1001"
    XCTAssertThrowsError(try state.options())
    state.module = "bloom"; state.operation = "create"; state.errorRate = "NaN"
    XCTAssertThrowsError(try state.options())
    state.errorRate = "0.01"
    XCTAssertEqual(try state.options()["capacity"], .int(10000))
    XCTAssertTrue(state.writes)
  }
  @MainActor func testManualSessionCannotExportUsingDifferentConnection() {
    let tab = WorkTab(connection: .object(["kind": .string("SQLite"), "id": .string("c")]), database: "", object: .null, mode: "console", title: "Console")
    tab.sqlSessionID = "manual"; tab.lastExecutedQuery = "SELECT 1"
    XCTAssertThrowsError(try fullCSVExportParameters(tab: tab, destination: "/tmp/x.csv", encoding: "utf-8", delimiter: ",", nullValue: ""))
  }
  @MainActor func testMembersKeepWhitespace() throws {
    let state = RedisModulesState()
    state.module = "bloom"; state.operation = "check"; state.items = " a \nb"
    XCTAssertEqual(try state.options()["items"], .array([.string(" a "), .string("b")]))
  }
}
