import XCTest

@testable import BaseSkiffNative

final class CSVTransferTests: XCTestCase {
  private let options: WireValue = .object([
    "encoding": .string("utf-8"), "delimiter": .string(","), "null_value": .string("\\N"),
  ])
  private var preview: CSVImportPreview {
    CSVImportPreview(
      source: "/tmp/source.csv", options: options,
      result: .object([
        "columns": .array([.string("name"), .string("name")]),
        "rows": .array([.array([.string("first"), .string("second")])]),
        "stat": .array([
          .int(123),
          .object(["$type": .string("integer"), "value": .string("1700000000123456789")]),
        ]),
      ]))
  }
  func testImportRejectsChangedSourceAndEachParsingOption() {
    XCTAssertThrowsError(
      try preview.importParameters(
        source: "/tmp/other.csv", options: options, mapping: [0: "target"],
        allowedColumns: ["target"]))
    for (key, value) in [("encoding", "utf-16"), ("delimiter", ";"), ("null_value", "NULL")] {
      var modified = options.object!
      modified[key] = .string(value)
      XCTAssertThrowsError(
        try preview.importParameters(
          source: preview.source, options: .object(modified), mapping: [0: "target"],
          allowedColumns: ["target"]))
    }
  }
  func testDuplicateHeadersRemainSeparateAndImportUsesSourceIndex() throws {
    XCTAssertEqual(preview.displayColumns, ["1 · name", "2 · name"])
    XCTAssertEqual(preview.displayRows[0]["1 · name"], .string("first"))
    XCTAssertEqual(preview.displayRows[0]["2 · name"], .string("second"))
    let params = try preview.importParameters(
      source: preview.source, options: options, mapping: [0: "", 1: "target"],
      allowedColumns: ["target"])
    XCTAssertEqual(
      params["mapping"],
      .object(["$type": .string("map"), "value": .array([.array([.int(1), .string("target")])])]))
    XCTAssertEqual(
      params["expected_stat"],
      .array([
        .int(123), .object(["$type": .string("integer"), "value": .string("1700000000123456789")]),
      ]))
    XCTAssertEqual(params["options"], options)
    XCTAssertThrowsError(
      try preview.importParameters(
        source: preview.source, options: options, mapping: [0: "target", 1: "target"],
        allowedColumns: ["target"]))
    XCTAssertThrowsError(
      try preview.importParameters(
        source: preview.source, options: options, mapping: [2: "target"], allowedColumns: ["target"]
      ))
  }
  func testDisplayedGB18030UsesSelectedEncoding() throws {
    let data = try displayedCSVData(
      columns: ["v"], rows: [["v": .string("中文")]], encoding: "gb18030", delimiter: ",",
      nullValue: "\\N")
    XCTAssertEqual(
      data, Data([0x22, 0x76, 0x22, 13, 10, 0x22, 0xD6, 0xD0, 0xCE, 0xC4, 0x22, 13, 10]))
  }
  func testDisplayedCSVPreservesQuotesNewlinesNULLAndBOM() throws {
    let rows: [[String: WireValue]] = [["a": .string("x\"y\nz"), "b": .null]]
    let data = try displayedCSVData(
      columns: ["a", "b"], rows: rows, encoding: "utf-8-sig", delimiter: ";", nullValue: "<NULL>")
    XCTAssertEqual(data.prefix(3), Data([0xEF, 0xBB, 0xBF]))
    XCTAssertEqual(
      String(data: data.dropFirst(3), encoding: .utf8),
      "\"a\";\"b\"\r\n\"x\"\"y\nz\";\"<NULL>\"\r\n")
    let utf16 = try displayedCSVData(
      columns: ["a"], rows: [], encoding: "utf-16", delimiter: ",", nullValue: "")
    XCTAssertEqual(String(data: utf16, encoding: .utf16), "\"a\"\r\n")
  }
  func testQuoteAndNewlineDelimitersAreRejected() {
    for delimiter in ["", "::", "\"", "\r", "\n", "e\u{301}"] {
      XCTAssertThrowsError(try validateCSVDelimiter(delimiter))
    }
    XCTAssertNoThrow(try validateCSVDelimiter("\t"))
  }

  func testTransferTemplateAppliesOnlyToTheSameOrderedHeadersAndOptions() {
    let mapping = [0: "", 1: "target"]
    let preset = CSVTransferPreset(options: options, headers: preview.headers, mapping: mapping)
    XCTAssertEqual(
      CSVTransferPreset(payload: preset.payload)?.mapping(for: preview, allowedColumns: ["target"]),
      mapping)
    XCTAssertEqual(preset.mapping(for: preview, allowedColumns: []), [0: "", 1: ""])
    let changedPreview = CSVImportPreview(
      source: preview.source, options: options, result: .object(["columns": .array([.string("name")])]))
    XCTAssertNil(preset.mapping(for: changedPreview, allowedColumns: ["target"]))
  }

  @MainActor func testLatin1AndConsoleTransferPresetScope() throws {
    let bytes = try displayedCSVData(
      columns: ["v"], rows: [["v": .string("é")]], encoding: "latin-1", delimiter: ",",
      nullValue: "")
    XCTAssertEqual(bytes, Data([34, 118, 34, 13, 10, 34, 0xe9, 34, 13, 10]))
    let tab = WorkTab(
      connection: .object(["id": .string("connection"), "kind": .string("SQLite")]),
      database: "db", object: .string("customers"), mode: "console", title: "Console")
    XCTAssertEqual(transferPresetScope(tab)["table"], .string(""))
  }

  @MainActor func testDisplayedExportsAndTransferPresetThroughWorker() async throws {
    guard let python = ProcessInfo.processInfo.environment["BASESKIFF_PYTHON"] else {
      throw XCTSkip("Set BASESKIFF_PYTHON")
    }
    let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: directory) }
    let rpc = RPCClient(workerExecutable: URL(fileURLWithPath: python), arguments: [
      "-m", "baseskiff.native.worker", "--data-dir", directory.path,
    ])
    defer { rpc.stop() }
    let scope: [String: WireValue] = [
      "connection_id": .string("connection"), "database": .string("db"), "table": .string("table"),
    ]
    let preset = CSVTransferPreset(options: options, headers: preview.headers, mapping: [1: "target"])
    _ = try await rpc.call("save_transfer_preset", params: scope.merging([
      "name": .string("Template"), "preset": preset.payload,
    ]) { _, new in new })
    let presets = try await rpc.call("transfer_presets", params: scope)
    XCTAssertEqual(presets["Template"], preset.payload)

    for format in ["ndjson", "xlsx"] {
      let source = directory.appendingPathComponent("input-" + format + ".jsonl")
      let destination = directory.appendingPathComponent("rows." + format)
      try writeDisplayedResultFile(
        source, columns: ["data", "missing"],
        rows: [["data": .string("中文\nline"), "missing": .null]])
      let written = try await rpc.call("export_displayed_file", params: [
        "source": .string(source.path), "destination": .string(destination.path),
        "format": .string(format),
      ])
      XCTAssertEqual(written, .int(1))
      let bytes = try Data(contentsOf: destination)
      if format == "xlsx" {
        XCTAssertEqual(bytes.prefix(2), Data([0x50, 0x4b]))
      } else {
        let row = try JSONDecoder().decode(WireValue.self, from: bytes)
        XCTAssertEqual(row["data"], .string("中文\nline"))
        XCTAssertEqual(row["missing"], .null)
      }
    }

    let source = directory.appendingPathComponent("wire.jsonl")
    let large = String(repeating: "x", count: 17 * 1024 * 1024)
    try writeDisplayedResultFile(
      source, columns: ["$type", "data"], rows: [["$type": .string("user field"), "data": .string(large)]])
    let destination = directory.appendingPathComponent("large.ndjson")
    let written = try await rpc.call("export_displayed_file", params: [
      "source": .string(source.path), "destination": .string(destination.path),
      "format": .string("ndjson"),
    ])
    XCTAssertEqual(written, .int(1))
    let exported = try JSONSerialization.jsonObject(with: Data(contentsOf: destination)) as? [String: String]
    XCTAssertEqual(exported?["$type"], "user field")
    XCTAssertTrue(exported?["data"] == large)
  }
}
