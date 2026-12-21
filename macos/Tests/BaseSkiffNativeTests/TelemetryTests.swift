import XCTest

@testable import BaseSkiffNative

final class TelemetryTests: XCTestCase {
  @MainActor func testFeedbackPreviewRemovalAndUncertainReceiptWithRealWorker() async throws {
    guard let python = ProcessInfo.processInfo.environment["BASESKIFF_PYTHON"] else {
      throw XCTSkip("Set BASESKIFF_PYTHON")
    }
    let data = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try FileManager.default.createDirectory(at: data, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: data) }
    let script = #"""
      import json, sys
      from pathlib import Path
      from PIL import Image
      from baseskiff import telemetry_http
      from baseskiff.native.worker import main
      root = Path(sys.argv[1])
      Image.new("RGB", (20, 14), "olive").save(root / "example.png")
      sent = []
      def server(endpoint, body, **kwargs):
          assert endpoint == "feedback/submit"
          data = json.loads(body)
          assert set(data) == {"app_id", "content", "request_id", "category"}
          sent.append(body)
          if len(sent) == 1:
              return 200, b"missing", None
          assert sent[0] == body
          return 200, b'{"code":0,"data":{"feedback_id":"9fd139e6-a1b4-4921-967c-576db6767e55"}}', None
      telemetry_http.post_json = server
      main(["--data-dir", str(root)])
      """#
    let client = RPCClient(workerExecutable: URL(fileURLWithPath: python),
                           arguments: ["-c", script, data.path])
    defer { client.stop() }
    let methods = try await client.hello()["methods"]
    XCTAssertEqual(methods?.array?.contains(.string("feedback_submit")), true)
    let draft = FeedbackComposer()
    draft.content = "Test feedback"
    await draft.add(data.appendingPathComponent("example.png"), using: client, language: "en")
    XCTAssertEqual(draft.images.count, 1)
    XCTAssertFalse(draft.canSend)
    draft.confirmed = true
    XCTAssertTrue(draft.canSend)
    draft.remove(try XCTUnwrap(draft.images.first))
    XCTAssertFalse(draft.confirmed)
    await draft.send(using: client, language: "en")
    XCTAssertTrue(draft.locked)
    XCTAssertTrue(draft.canSend)
    XCTAssertTrue(draft.receipt.isEmpty)
    await draft.send(using: client, language: "en")
    XCTAssertEqual(draft.receipt, "9fd139e6-a1b4-4921-967c-576db6767e55")
    XCTAssertFalse(draft.canSend)
    XCTAssertFalse(FileManager.default.fileExists(atPath: data.appendingPathComponent("telemetry.sqlite").path))
  }

  @MainActor func testNativeConsentAndFaultMarkersUseTheSharedWorkerStore() async throws {
    guard let python = ProcessInfo.processInfo.environment["BASESKIFF_PYTHON"] else {
      throw XCTSkip("Set BASESKIFF_PYTHON")
    }
    let data = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try FileManager.default.createDirectory(at: data, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: data) }
    let client = RPCClient(
      workerExecutable: URL(fileURLWithPath: python),
      arguments: ["-m", "baseskiff.native.worker", "--data-dir", data.path])
    defer { client.stop() }
    let suite = UUID().uuidString
    let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
    defer { defaults.removePersistentDomain(forName: suite) }
    let store = WorkbenchStore(rpc: client, defaults: defaults)
    await store.start()
    XCTAssertTrue(store.telemetryAvailable)
    let original = try await store.privacySettings()
    XCTAssertFalse(original.startup)
    XCTAssertFalse(original.crashes)
    XCTAssertFalse(FileManager.default.fileExists(atPath: data.appendingPathComponent("telemetry.sqlite").path))
    try await store.savePrivacy(PrivacySettings(startup: false, crashes: true))
    let saved = try await store.privacySettings()
    XCTAssertFalse(saved.startup)
    XCTAssertTrue(saved.crashes)
    NativeFaults.recordWorkerLoss()
    let paths = FileManager.default.subpaths(atPath: data.path) ?? []
    let marker = try XCTUnwrap(paths.first { $0.hasSuffix(".worker") })
    let file = data.appendingPathComponent(marker)
    XCTAssertTrue(try Data(contentsOf: file).isEmpty)
    try await store.savePrivacy(PrivacySettings(startup: true, crashes: false))
    let changed = try await store.privacySettings()
    XCTAssertTrue(changed.startup)
    XCTAssertFalse(changed.crashes)
    XCTAssertFalse(FileManager.default.fileExists(atPath: file.path))
    try await store.savePrivacy(PrivacySettings())
  }

  @MainActor func testOnlyFirstSuccessfulConnectionCountsAsALaunch() async throws {
    let script = #"""
      import json, sys
      launches = []
      for line in sys.stdin:
          item = json.loads(line)
          method = item["method"]
          if method == "exit":
              sys.exit(3)
          if method == "telemetry_start":
              launches.append(item["params"]["launch"])
          result = {
              "hello": {"version": 1, "methods": ["telemetry_start", "telemetry_settings", "telemetry_configure"]},
              "list_connections": [],
              "telemetry_start": {"startup": False, "crashes": False},
              "launches": launches,
          }.get(method)
          print(json.dumps({"id": item["id"], "version": 1, "result": result}), flush=True)
      """#
    guard let python = ProcessInfo.processInfo.environment["BASESKIFF_PYTHON"] else {
      throw XCTSkip("Set BASESKIFF_PYTHON")
    }
    let client = RPCClient(workerExecutable: URL(fileURLWithPath: python), arguments: ["-c", script])
    defer { client.stop() }
    let suite = UUID().uuidString
    let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
    defer { defaults.removePersistentDomain(forName: suite) }
    let store = WorkbenchStore(rpc: client, defaults: defaults)
    await store.start()
    await store.start()
    let first = try await client.call("launches")
    XCTAssertEqual(first, .array([.bool(true)]))
    _ = try? await client.call("exit")
    XCTAssertFalse(store.connected)
    await store.start()
    let second = try await client.call("launches")
    XCTAssertEqual(second, .array([.bool(false)]))
  }
}
