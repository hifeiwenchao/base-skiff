import AppKit
import SwiftUI

struct ExploreTools: View {
  @ObservedObject var store: WorkbenchStore
  let connectionID: String
  @Environment(\.dismiss) private var dismiss
  @State private var mode: String
  @State private var left: String
  @State private var right: String
  @State private var target = ""
  @State private var filterColumn = ""
  @State private var filterValue = ""
  @State private var filterNull = false
  @State private var limit = 1000
  @State private var query = ""
  @State private var searchFields: Set<String> = ["name", "column", "type", "definition"]
  @State private var result: WireValue = .null
  @State private var status = ""
  @State private var busy = false

  init(store: WorkbenchStore, connectionID: String, table: String = "", initialMode: String = "diff") {
    self.store = store
    self.connectionID = connectionID
    _mode = State(initialValue: initialMode)
    _left = State(initialValue: table)
    _right = State(initialValue: table)
  }

  var targets: [WireValue] {
    let kind = store.connections.first { text($0["id"]) == connectionID }?["kind"]
    return store.connections.filter { $0["kind"] == kind }
  }

  var body: some View {
    VStack(alignment: .leading, spacing: 12) {
      HStack {
        Picker("", selection: $mode) {
          Text(store.t("数据对账", "Data comparison")).tag("diff")
          Text(store.t("元数据搜索", "Metadata search")).tag("search")
        }.pickerStyle(.segmented).labelsHidden().frame(width: 320).disabled(busy)
        Spacer()
        Button(store.t("关闭", "Close")) { dismiss() }.keyboardShortcut(.cancelAction)
      }
      Group {
        if mode == "diff" { compareForm } else { searchForm }
      }.disabled(busy)
      HStack {
        if busy { ProgressView().controlSize(.small) }
        Text(status).foregroundStyle(Color.muted).textSelection(.enabled)
        Spacer()
      }
      ScrollView {
        Text(result == .null ? "" : pretty(result["rows"] ?? .null))
          .font(.system(size: 12, design: .monospaced)).textSelection(.enabled)
          .frame(maxWidth: .infinity, alignment: .leading)
      }
      .frame(maxHeight: .infinity)
    }
    .padding(20).frame(width: 760, height: 540)
    .onChange(of: mode) { _, _ in result = .null; status = "" }
  }

  var compareForm: some View {
    VStack(alignment: .leading, spacing: 9) {
      TextField(store.t("源表", "Source table"), text: $left).textFieldStyle(.roundedBorder)
      HStack {
        Picker(store.t("目标连接", "Target connection"), selection: $target) {
          Text(store.t("选择连接", "Choose a connection")).tag("")
          ForEach(targets, id: \.selfID) { c in Text(text(c["name"])).tag(c.selfID) }
        }
        TextField(store.t("目标表", "Target table"), text: $right).textFieldStyle(.roundedBorder)
      }
      HStack {
        TextField(store.t("可选筛选列", "Optional filter column"), text: $filterColumn)
        TextField(store.t("精确值", "Exact value"), text: $filterValue).disabled(filterNull)
        Toggle(store.t("匹配 NULL", "Match NULL"), isOn: $filterNull)
      }.textFieldStyle(.roundedBorder)
      HStack {
        Stepper(store.t("每表最多 \(limit) 行", "Up to \(limit) rows per table"),
                value: $limit, in: 100...5000, step: 100)
        Spacer()
        Button(store.t("导出 JSON…", "Export JSON…"), action: export)
          .disabled(result == .null)
        Button(store.t("比较", "Compare")) { Task { await compare() } }
          .disabled(target.isEmpty || trimmed(left).isEmpty || trimmed(right).isEmpty)
          .keyboardShortcut(.defaultAction)
      }
    }
  }

  var searchForm: some View {
    VStack(alignment: .leading, spacing: 9) {
      HStack {
        TextField(store.t("关键词", "Search term"), text: $query).textFieldStyle(.roundedBorder)
        Button(store.t("搜索", "Search")) { Task { await search() } }
          .disabled(trimmed(query).isEmpty || searchFields.isEmpty)
          .keyboardShortcut(.defaultAction)
      }
      HStack {
        fieldToggle("name", "对象名称", "Object name")
        fieldToggle("column", "列名", "Column name")
        fieldToggle("type", "列类型", "Column type")
        fieldToggle("definition", "视图定义", "View definition")
      }
    }
  }

  func fieldToggle(_ key: String, _ zh: String, _ en: String) -> some View {
    Toggle(store.t(zh, en), isOn: Binding(
      get: { searchFields.contains(key) },
      set: { enabled in
        if enabled {
          searchFields.insert(key)
        } else {
          searchFields.remove(key)
        }
      }))
  }

  func trimmed(_ value: String) -> String {
    value.trimmingCharacters(in: .whitespacesAndNewlines)
  }

  func compare() async {
    var params: [String: WireValue] = [
      "left_connection_id": .string(connectionID), "left_table": .string(trimmed(left)),
      "right_connection_id": .string(target), "right_table": .string(trimmed(right)),
      "limit": .int(Int64(limit))
    ]
    let column = trimmed(filterColumn)
    if !column.isEmpty {
      params["filters"] = .userObject([column: filterNull ? .null : .string(filterValue)])
    }
    if let payload = await request("table_data_diff", params: params) {
      let summary = payload["summary"]
      let source = summary?["left_only"]?.displayText ?? "0"
      let destination = summary?["right_only"]?.displayText ?? "0"
      let changed = summary?["changed"]?.displayText ?? "0"
      let equal = summary?["equal"]?.displayText ?? "0"
      status = store.t("仅源端 \(source) · 仅目标端 \(destination) · 已更改 \(changed) · 相同 \(equal)",
                       "Source only \(source) · Target only \(destination) · Changed \(changed) · Equal \(equal)")
    }
  }

  func search() async {
    let params: [String: WireValue] = [
      "connection_id": .string(connectionID), "query": .string(trimmed(query)),
      "fields": .array(searchFields.sorted().map(WireValue.string))
    ]
    if let payload = await request("metadata_search", params: params) {
      let count = values(payload["rows"]).count
      status = store.t("\(count) 项匹配", "\(count) matches")
      if payload["truncated"]?.bool == true {
        status += store.t(" · 结果受目录或条数上限限制", " · Results limited by catalog or result bounds")
      }
    }
  }

  func request(_ method: String, params: [String: WireValue]) async -> WireValue? {
    guard !busy else { return nil }
    busy = true
    result = .null
    status = ""
    defer { busy = false }
    do {
      let payload = try await store.rpc.call(method, params: params)
      result = payload
      return payload
    } catch {
      status = error.localizedDescription
      return nil
    }
  }

  func export() {
    let panel = NSSavePanel()
    panel.nameFieldStringValue = "data-diff.json"
    guard panel.runModal() == .OK, let url = panel.url else { return }
    do {
      let encoder = JSONEncoder()
      encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
      try encoder.encode(result).write(to: url, options: .atomic)
    } catch {
      status = error.localizedDescription
    }
  }
}

struct RelatedRows: View {
  @ObservedObject var store: WorkbenchStore
  let connectionID: String
  let table: WireValue
  let row: [String: WireValue]
  @Environment(\.dismiss) private var dismiss
  @State private var links: [WireValue] = []
  @State private var chosen = 0
  @State private var result: WireValue = .null
  @State private var selected: Int?
  @State private var status = ""
  @State private var busy = false

  var body: some View {
    VStack(alignment: .leading, spacing: 12) {
      HStack {
        Text(store.t("外键关联记录", "Foreign-key related rows")).font(.headline)
        Spacer()
        Button(store.t("关闭", "Close")) { dismiss() }.keyboardShortcut(.cancelAction)
      }
      HStack {
        Picker(store.t("关系", "Relationship"), selection: $chosen) {
          if links.isEmpty { Text("—").tag(0) }
          ForEach(links.indices, id: \.self) { index in
            let link = links[index]
            let direction = text(link["direction"]) == "outgoing"
              ? store.t("此行引用", "References") : store.t("引用此行", "Referenced by")
            Text(direction + " · " + text(link["table"]) + " · " + text(link["name"])).tag(index)
          }
        }.frame(maxWidth: 480)
        Button(store.t("查看关联记录", "Show related rows")) { Task { await open() } }
          .disabled(busy || links.isEmpty)
        if busy { ProgressView().controlSize(.small) }
      }
      Text(status).foregroundStyle(Color.muted)
      if result != .null {
        NativeGrid(columns: values(result["columns"]).map(\.displayText),
                   rows: values(result["rows"]).map { fields($0) }, selectedRow: $selected)
      } else {
        Spacer()
      }
    }.padding(20).frame(width: 760, height: 500)
      .task { await load() }
  }

  func load() async {
    busy = true
    defer { busy = false }
    do {
      let current = try await store.rpc.call("row_links", params: [
        "connection_id": .string(connectionID), "table": table, "row": .userObject(row)
      ])
      links = values(current["links"])
      if current["truncated"]?.bool == true {
        status = store.t("外键目录达到扫描上限。", "The foreign-key catalog reached its scan limit.")
      } else if links.isEmpty {
        status = store.t("此行没有可查看的外键关联。", "This row has no available foreign-key relationships.")
      }
    } catch {
      status = error.localizedDescription
    }
  }

  func open() async {
    guard !busy, links.indices.contains(chosen), let table = links[chosen]["table"],
          let filters = links[chosen]["filters"] else { return }
    busy = true
    result = .null
    selected = nil
    defer { busy = false }
    do {
      result = try await store.rpc.call("linked_rows", params: [
        "connection_id": .string(connectionID), "table": table, "filters": filters
      ])
      let count = values(result["rows"]).count
      status = store.t("\(count) 条关联记录", "\(count) related rows")
      if result["truncated"]?.bool == true {
        status += store.t(" · 已达到显示上限", " · Display limit reached")
      }
    } catch {
      status = error.localizedDescription
    }
  }
}
