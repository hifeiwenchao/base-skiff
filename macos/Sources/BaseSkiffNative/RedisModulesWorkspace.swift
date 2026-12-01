import AppKit
import SwiftUI

@MainActor final class RedisModulesState: ObservableObject {
  @Published var module = "json"
  @Published var operation = "get"
  @Published var key = ""
  @Published var path = "$"
  @Published var value = "{}"
  @Published var items = ""
  @Published var capacity = "10000"
  @Published var errorRate = "0.01"
  @Published var query = "*"
  @Published var offset = "0"
  @Published var count = "100"
  @Published var start = "-"
  @Published var end = "+"
  @Published var timestamp = "*"
  @Published var sample = "0"
  @Published var retention = "0"
  @Published var capabilities: WireValue = .null
  @Published var result: WireValue = .null
  var operations: [String] {
    switch module {
    case "json": return ["get", "set", "create"]
    case "bloom", "cuckoo": return ["info", "check", "add", "create"]
    case "search": return ["list", "info", "search"]
    default: return ["info", "range", "add", "create"]
    }
  }
  var writes: Bool { ["set", "add", "create"].contains(operation) }
  func options() throws -> [String: WireValue] {
    func integer(_ value: String, _ name: String, _ minimum: Int64 = 0, _ maximum: Int64 = Int64.max) throws -> WireValue {
      guard let parsed = Int64(value), (minimum...maximum).contains(parsed) else { throw RPCError.remote("\(name): \(minimum)…\(maximum)") }
      return .int(parsed)
    }
    switch module {
    case "json": return ["path": .string(path), "value": .string(value)]
    case "bloom", "cuckoo":
      if operation == "create" {
        guard let rate = Double(errorRate), rate.isFinite, rate > 0, rate < 1 else { throw RPCError.remote("Bloom error rate: 0 < rate < 1") }
        return ["capacity": try integer(capacity, "Capacity", 1, 1_000_000_000), "error_rate": .double(rate)]
      }
      return ["items": .array(items.components(separatedBy: .newlines).map { .string($0) })]
    case "search": return ["query": .string(query), "offset": try integer(offset, "Offset", 0, 10000), "count": try integer(count, "Count", 1, 1000)]
    default:
      if operation == "range" {
        let first: WireValue = start == "-" ? .string("-") : try integer(start, "From")
        let last: WireValue = end == "+" ? .string("+") : try integer(end, "To")
        return ["from": first, "to": last, "count": try integer(count, "Count", 1, 1000)]
      }
      if operation == "create" { return ["retention": try integer(retention, "Retention")] }
      let stamp: WireValue = timestamp == "*" ? .string("*") : try integer(timestamp, "Timestamp")
      return ["timestamp": stamp, "value": .string(sample)]
    }
  }
}

struct RedisModulesWorkspace: View {
  @ObservedObject var store: WorkbenchStore
  @ObservedObject var tab: WorkTab
  @ObservedObject var state: RedisModulesState
  init(store: WorkbenchStore, tab: WorkTab) { self.store = store; self.tab = tab; state = tab.redisModules }
  var body: some View {
    VStack(alignment: .leading, spacing: 14) {
      HStack {
        Text("Redis Modules · DB" + tab.database).font(.headline)
        Spacer()
        Button(store.t("检测模块能力", "Detect module capabilities")) {
          Task { if let result = await store.operation(tab, method: "redis_module_capabilities", params: tab.base) { state.capabilities = result } }
        }.disabled(tab.busy)
        if tab.busy { ProgressView().controlSize(.small) }
      }
      HStack {
        Picker(store.t("模块", "Module"), selection: $state.module) {
          Text("JSON").tag("json"); Text("Bloom").tag("bloom"); Text("Cuckoo").tag("cuckoo"); Text("Search").tag("search"); Text("TimeSeries").tag("timeseries")
        }.frame(width: 220)
        Picker(store.t("操作", "Operation"), selection: $state.operation) { ForEach(state.operations, id: \.self) { Text($0).tag($0) } }.frame(width: 180)
        Spacer()
      }.onChange(of: state.module) { _, _ in state.operation = state.operations[0] }
      if let module = state.capabilities["modules"]?[state.module] {
        Text(module["available"] == .bool(true) ? store.t("模块可用", "Module available") : module["available"] == .bool(false) ? store.t("模块不可用", "Module unavailable") : store.t("能力未知（可能权限不足）", "Capabilities unknown (possibly restricted permissions)")).font(.caption).foregroundStyle(Color.muted)
        if module["errors"] != .object([:]) { Text(pretty(module["errors"] ?? .null)).font(.caption).foregroundStyle(.orange).textSelection(.enabled) }
      }
      if state.operation != "list" { entry(store.t("键 / 索引", "Key / index"), $state.key) }
      fieldsEditor
      HStack {
        Button(state.writes ? store.t("确认写入…", "Apply change…") : store.t("读取", "Read")) { execute() }.buttonStyle(SkiffButtonStyle(primary: true)).disabled(tab.busy || state.writes && tab.readOnly)
        Text(store.t("输入不触发查询。仅显式创建操作会创建新键。", "Typing never queries. New keys require an explicit create operation.")).font(.caption).foregroundStyle(Color.muted)
        Spacer()
      }
      Divider()
      if state.module == "timeseries", state.operation == "range" {
        let points = values(state.result["rows"]).compactMap { row -> (Double, Double)? in
          guard let stamp = Double(text(row["timestamp"])), let value = Double(text(row["value"])), stamp.isFinite, value.isFinite else { return nil }; return (stamp, value)
        }
        TimeSeriesPlot(points: points).frame(height: 150)
        NativeGrid(columns: ["timestamp", "value"], rows: values(state.result["rows"]).map { fields($0) })
      } else if state.module == "search", state.operation == "search" {
        Text(store.t("匹配总数", "Total matches") + ": " + text(state.result["total"], "—")).font(.caption)
        NativeGrid(columns: ["id", "fields"], rows: values(state.result["rows"]).map { fields($0) })
      }
      ScrollView([.horizontal, .vertical]) {
        Text(pretty(state.result)).font(.system(size: 11, design: .monospaced)).textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
      }.frame(maxHeight: .infinity)
    }.padding(18)
  }
  @ViewBuilder var fieldsEditor: some View {
    if state.module == "json" {
      entry("JSON Path", $state.path)
      if state.writes { TextEditor(text: $state.value).font(.system(size: 12, design: .monospaced)).frame(height: 130).border(Color.gray.opacity(0.3)) }
    } else if ["bloom", "cuckoo"].contains(state.module) {
      if state.operation == "create" { HStack { entry(store.t("容量", "Capacity"), $state.capacity); if state.module == "bloom" { entry(store.t("误判率", "Error rate"), $state.errorRate) } } }
      if ["check", "add"].contains(state.operation) { Text(store.t("成员（每行一个，保留空格）", "Items (one per line; spaces preserved)")); TextEditor(text: $state.items).frame(height: 90).border(Color.gray.opacity(0.3)) }
    } else if state.module == "search", state.operation == "search" {
      entry(store.t("搜索表达式", "Search expression"), $state.query)
      HStack { entry("Offset", $state.offset); entry("Count", $state.count) }
    } else if state.module == "timeseries" {
      if state.operation == "range" { HStack { entry("From (ms)", $state.start); entry("To (ms)", $state.end); entry("Count", $state.count) } }
      if state.operation == "add" { HStack { entry("Timestamp (ms / *)", $state.timestamp); entry(store.t("值", "Value"), $state.sample) } }
      if state.operation == "create" { entry(store.t("保留时间（毫秒，0 永久）", "Retention (ms; 0 forever)"), $state.retention) }
    }
  }
  func entry(_ name: String, _ binding: Binding<String>) -> some View { HStack { Text(name).font(.caption); TextField(name, text: binding).textFieldStyle(.roundedBorder) } }
  func execute() {
    do {
      let options = try state.options()
      guard !state.writes || !tab.readOnly else { return }
      if state.writes {
        let alert = NSAlert(); alert.messageText = store.t("执行模块写入？", "Apply module change?"); alert.informativeText = "\(state.module) · \(state.operation) · \(state.key)"
        alert.addButton(withTitle: store.t("执行", "Apply")); alert.addButton(withTitle: store.t("取消", "Cancel"))
        guard alert.runModal() == .alertFirstButtonReturn else { return }
      }
      let params = tab.base.merging(["module": .string(state.module), "operation": .string(state.operation), "key": .string(state.key), "options": .object(options)]) { _, new in new }
      Task { if let result = await store.operation(tab, method: "redis_module_execute", params: params) { state.result = result } }
    } catch { store.report(error) }
  }
}

struct TimeSeriesPlot: View {
  let points: [(Double, Double)]
  var body: some View {
    Canvas { context, size in
      guard points.count > 1, let firstX = points.map({ $0.0 }).min(), let lastX = points.map({ $0.0 }).max(), let low = points.map({ $0.1 }).min(), let high = points.map({ $0.1 }).max() else { return }
      let xSpan = lastX - firstX, ySpan = high - low
      var path = Path()
      for (index, point) in points.enumerated() {
        let position = CGPoint(x: xSpan == 0 ? size.width / 2 : (point.0 - firstX) / xSpan * size.width, y: ySpan == 0 ? size.height / 2 : size.height - (point.1 - low) / ySpan * size.height)
        if index == 0 { path.move(to: position) } else { path.addLine(to: position) }
      }
      context.stroke(path, with: .color(.accentColor), lineWidth: 1.5)
    }.background(Color.sidebar.opacity(0.4)).accessibilityLabel("TimeSeries sample chart")
  }
}
