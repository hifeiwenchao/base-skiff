import XCTest

@testable import BaseSkiffNative

final class RPCClientTests: XCTestCase {
  @MainActor func testRealProcessConcurrentRoutingAndRemoteError() async throws {
    let client = RPCClient(
      workerExecutable: URL(fileURLWithPath: "/bin/sh"),
      arguments: [
        "-c",
        #"while IFS= read -r line; do id=$(printf '%s' "$line" | sed -E 's/.*"id":"([^"]+)".*/\1/'); case "$line" in *'"method":"fail"'*) printf '{"version":1,"id":"%s","error":{"message":"deliberate failure"}}\n' "$id";; *) printf '{"version":1,"id":"%s","result":{"ok":true}}\n' "$id";; esac; done"#,
      ])
    try client.start()
    defer { client.stop() }
    async let first = client.call("one")
    async let second = client.call("two")
    let values = try await [first, second]
    XCTAssertEqual(values, [.object(["ok": .bool(true)]), .object(["ok": .bool(true)])])
    do {
      _ = try await client.call("fail")
      XCTFail("Expected remote failure")
    } catch { XCTAssertTrue(error.localizedDescription.contains("deliberate failure")) }
  }

  @MainActor func testWorkerExitFailsPendingRequest() async throws {
    let client = RPCClient(
      workerExecutable: URL(fileURLWithPath: "/bin/sh"), arguments: ["-c", "read line; exit 3"])
    try client.start()
    defer { client.stop() }
    do {
      _ = try await client.call("one")
      XCTFail("Expected EOF error")
    } catch { XCTAssertTrue(error.localizedDescription.contains("worker")) }
  }

  @MainActor func testWorkbenchClearsWorkerStateAndReconnectsWithoutReplayingWrites() async throws {
    let script = #"""
      while IFS= read -r line; do
        id=$(printf '%s' "$line" | sed -E 's/.*"id":"([^"]+)".*/\1/')
        case "$line" in
          *'"method":"hello"'*) result='{"version":1}' ;;
          *'"method":"list_connections"'*) result='[]' ;;
          *'"method":"write_that_loses_worker"'*) exit 3 ;;
          *) result='"read-response"' ;;
        esac
        printf '{"version":1,"id":"%s","result":%s}\n' "$id" "$result"
      done
      """#
    let client = RPCClient(
      workerExecutable: URL(fileURLWithPath: "/bin/sh"), arguments: ["-c", script])
    defer { client.stop() }
    let suite = UUID().uuidString
    let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
    defer { defaults.removePersistentDomain(forName: suite) }
    let store = WorkbenchStore(rpc: client, defaults: defaults)
    await store.start()
    XCTAssertTrue(store.connected)
    let tab = WorkTab(connection: .null, database: "", object: .null, mode: "console", title: "Test")
    store.tabs = [tab]
    tab.draft = "SELECT 1"
    tab.inserts = [["id": .int(1)]]
    tab.sqlSessionID = "old-sql"
    tab.transactionState = "active"
    tab.redisLive.sessionID = "old-redis"
    tab.redisLive.channels = "events"
    tab.sqlTools.execution = .object(["script_id": .string("old-result")])
    tab.sqlTools.hasMore = true
    tab.redisOperations.plan = .object(["plan_id": .string("old-plan")])

    let write = await store.operation(tab, method: "write_that_loses_worker", params: [:])
    XCTAssertNil(write)
    XCTAssertFalse(store.connected)
    XCTAssertFalse(tab.busy)
    XCTAssertNil(tab.sqlSessionID)
    XCTAssertEqual(tab.transactionState, "lost")
    XCTAssertNil(tab.redisLive.sessionID)
    XCTAssertNil(tab.redisLive.lastSessionID)
    XCTAssertNil(tab.sqlTools.execution["script_id"])
    XCTAssertFalse(tab.sqlTools.hasMore)
    XCTAssertNil(tab.redisOperations.plan["plan_id"])
    XCTAssertEqual(tab.draft, "SELECT 1")
    XCTAssertEqual(tab.inserts, [["id": .int(1)]])
    XCTAssertEqual(tab.redisLive.channels, "events")
    do {
      _ = try await client.call("read")
      XCTFail("Background requests must not implicitly reconnect")
    } catch { XCTAssertFalse(client.isRunning) }
    await store.start()
    XCTAssertTrue(store.connected)
    XCTAssertEqual(store.tabs.map(\.id), [tab.id])
    XCTAssertEqual(tab.draft, "SELECT 1")
    let read = try await client.call("read")
    XCTAssertEqual(read, .string("read-response"))
  }
}

extension RPCClientTests {
  @MainActor func testMismatchedProtocolFailsRequest() async throws {
    let client = RPCClient(
      workerExecutable: URL(fileURLWithPath: "/bin/sh"),
      arguments: [
        "-c", #"read line; printf '{"version":2,"id":"one","result":null}\n'; read line"#,
      ])
    try client.start()
    defer { client.stop() }
    do {
      _ = try await client.call("one", requestID: "one")
      XCTFail("Expected version error")
    } catch { XCTAssertTrue(error.localizedDescription.contains("Incompatible")) }
  }

  @MainActor func testHungRequestTimesOutWithoutRetry() async throws {
    let client = RPCClient(
      workerExecutable: URL(fileURLWithPath: "/bin/sh"),
      arguments: ["-c", "while read line; do :; done"])
    try client.start()
    defer { client.stop() }
    do {
      _ = try await client.call("one", timeout: 0.05)
      XCTFail("Expected timeout")
    } catch { XCTAssertTrue(error.localizedDescription.contains("timed out")) }
  }
}

extension RPCClientTests {
  @MainActor func testLateEphemeralDataDirectoryIsPassedExplicitly() async throws {
    let old = ProcessInfo.processInfo.environment["BASESKIFF_DATA_DIR"]
    _ = ProcessInfo.processInfo.environment
    let value = "/tmp/baseskiff-native-late-" + UUID().uuidString
    setenv("BASESKIFF_DATA_DIR", value, 1)
    defer {
      if let old { setenv("BASESKIFF_DATA_DIR", old, 1) } else { unsetenv("BASESKIFF_DATA_DIR") }
    }
    let script =
      #"while IFS= read -r line; do id=$(printf '%s' "$line" | sed -E 's/.*"id":"([^"]+)".*/\1/'); printf '{"version":1,"id":"%s","result":"%s"}\n' "$id" "$1"; done"#
    let client = RPCClient(
      workerExecutable: URL(fileURLWithPath: "/bin/sh"), arguments: ["-c", script])
    try client.start()
    defer { client.stop() }
    let result = try await client.call("location")
    XCTAssertEqual(result, .string(value))
  }
}
