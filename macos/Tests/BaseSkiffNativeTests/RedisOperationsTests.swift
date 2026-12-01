import XCTest

@testable import BaseSkiffNative

final class RedisOperationsTests: XCTestCase {
  @MainActor func testAnalysisRetainsBinaryIdentityAndDeduplicatesPages() throws {
    let state = RedisOperationsState()
    let binary: WireValue = .object(["$type": .string("bytes"), "value": .string("AP8=")])
    state.acceptAnalysis(
      .object([
        "items": .array([.object(["key": binary, "memory_bytes": .null])]), "cursor": .int(4),
        "complete": .bool(false), "scanned": .int(1),
      ]), reset: true)
    state.acceptAnalysis(
      .object([
        "items": .array([
          .object(["key": binary, "memory_bytes": .int(12)]),
          .object(["key": .string("text"), "memory_bytes": .int(40)]),
        ]), "cursor": .int(0), "complete": .bool(true), "scanned": .int(2),
      ]), reset: false)
    XCTAssertEqual(state.analysisRows.count, 2)
    XCTAssertEqual(state.analysisRows.first?["key"], binary)
    XCTAssertEqual(state.analysisRows.first?["memory_bytes"], .int(12))
    XCTAssertTrue(state.complete)
    XCTAssertEqual(state.scanned, 3)
  }
  @MainActor func testChangedBatchInputsInvalidatePlanWithoutExecutingAnything() {
    let state = RedisOperationsState()
    state.plan = .object(["plan_id": .string("frozen")])
    state.setAction("delete")
    XCTAssertEqual(state.plan, .null)
    state.plan = .object(["plan_id": .string("again")])
    state.setSelection([0])
    XCTAssertEqual(state.plan, .null)
  }
}
