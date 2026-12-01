import XCTest

@testable import BaseSkiffNative

final class RedisLiveTests: XCTestCase {
  @MainActor func testMessagesKeepBinaryIdentityAndBoundRetainedRows() {
    let state = RedisLiveState()
    state.maximumMessages = 2
    state.sessionID = "session"
    let bytes: WireValue = .object(["$type": .string("bytes"), "value": .string("AP8=")])
    state.acceptPoll(.object([
      "session_id": .string("session"), "state": .string("subscribed"), "dropped": .int(3),
      "messages": .array((0..<4).map { .object(["data": bytes, "received_at_ms": .int(Int64($0))]) }),
    ]), session: "session")
    XCTAssertEqual(state.messages.count, 2)
    XCTAssertEqual(state.messages.first?["data"], bytes)
    XCTAssertEqual(state.localDropped, 2)
    XCTAssertEqual(state.serverDropped, 3)
    XCTAssertTrue(state.active)
  }

  @MainActor func testLatePollCannotUpdateAnotherSubscription() {
    let state = RedisLiveState()
    state.sessionID = "new"
    state.acceptPoll(.object(["state": .string("stopped"), "messages": .array([.string("old")])]), session: "old")
    XCTAssertEqual(state.sessionID, "new")
    XCTAssertTrue(state.messages.isEmpty)
  }

  @MainActor func testMessageRetentionAlsoHonorsByteBudget() {
    let state = RedisLiveState()
    state.sessionID = "session"
    state.maximumMessageBytes = 1024
    state.acceptPoll(.object(["messages": .array([.object(["data": .string(String(repeating: "a", count: 2048))])])]), session: "session")
    XCTAssertTrue(state.messages.isEmpty)
    XCTAssertEqual(state.localDropped, 1)
  }

  @MainActor func testStreamArgumentsAreTypedAndRequireExplicitTargets() throws {
    let state = RedisLiveState()
    state.streamOperation = "claim"
    state.group = "orders"
    state.consumer = "worker"
    state.messageIDs = "1-0, 2-0"
    state.minimumIdle = "60000"
    let args = try state.streamArguments()
    XCTAssertEqual(args["group"], .string("orders"))
    XCTAssertEqual(args["ids"], .array([.string("1-0"), .string("2-0")]))
    XCTAssertEqual(args["min_idle_ms"], .int(60000))
    XCTAssertTrue(state.streamWrites)
    state.messageIDs = ""
    XCTAssertThrowsError(try state.streamArguments())
    state.streamOperation = "range"
    state.count = "1001"
    XCTAssertThrowsError(try state.streamArguments())
  }
}
