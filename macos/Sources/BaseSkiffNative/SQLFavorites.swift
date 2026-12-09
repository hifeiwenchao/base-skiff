import SwiftUI

struct FavoriteArgument {
  var mode: String
  var value: String

  static func payload(_ arguments: [String: FavoriteArgument]) -> [String: WireValue] {
    arguments.compactMapValues { argument in
      switch argument.mode {
      case "value": return .string(argument.value)
      case "null": return .null
      default: return nil
      }
    }
  }
}

private struct FavoriteParameter: Identifiable {
  static let types = ["text", "integer", "number", "boolean", "date", "timestamp", "null"]
  let id = UUID()
  var name = ""
  var type = "text"
  var hasDefault = false
  var defaultIsNull = false
  var defaultValue = ""

  init(_ item: WireValue = .null) {
    name = text(item["name"])
    type = text(item["type"], "text")
    hasDefault = item["default"] != nil
    defaultIsNull = item["default"] == .null
    defaultValue = defaultIsNull ? "" : item["default"]?.displayText ?? ""
  }

  var payload: WireValue {
    var item: [String: WireValue] = ["name": .string(name), "type": .string(type)]
    if hasDefault { item["default"] = defaultIsNull || type == "null" ? .null : .string(defaultValue) }
    return .object(item)
  }
}

struct SQLFavorites: View {
  @ObservedObject var store: WorkbenchStore
  var initial: WireValue?
  @Environment(\.dismiss) private var dismiss
  @State private var favorites: [WireValue] = []
  @State private var selected = ""
  @State private var name = ""
  @State private var sql = ""
  @State private var tags = ""
  @State private var parameters: [FavoriteParameter] = []
  @State private var arguments: [String: FavoriteArgument] = [:]
  @State private var connectionID = ""
  @State private var search = ""
  @State private var busy = false
  @State private var error = ""
  @State private var result: WireValue = .null
  @State private var history: [WireValue] = []
  @State private var mode = "edit"
  @State private var confirmDelete = false
  @State private var confirmRun = false

  private var sqlConnections: [WireValue] {
    store.connections.filter { sqlKinds.contains(text($0["kind"])) }
  }

  private var selectedConnection: WireValue? {
    sqlConnections.first { text($0["id"]) == connectionID }
  }

  private var savedFavorite: WireValue? {
    favorites.first { text($0["id"]) == selected }
  }

  var body: some View {
    HStack(spacing: 12) {
      sidebar.frame(width: 205)
      Divider()
      VStack(alignment: .leading, spacing: 10) {
        HStack {
          Picker(store.t("显示", "Show"), selection: $mode) {
            Text(store.t("编辑", "Edit")).tag("edit")
            Text(store.t("运行", "Run")).tag("run")
            Text(store.t("历史", "History")).tag("history")
          }.pickerStyle(.segmented).labelsHidden().disabled(selected.isEmpty)
          if busy { ProgressView().controlSize(.small) }
          Button(store.t("关闭", "Close")) { dismiss() }.keyboardShortcut(.cancelAction)
            .disabled(busy)
        }
        Group {
          if mode == "run" { runner }
          else if mode == "history" { historyView }
          else { editor }
        }.disabled(busy)
        if !error.isEmpty { Text(error).foregroundStyle(.red).textSelection(.enabled) }
      }
    }
    .padding(18).frame(width: 920, height: 625)
    .interactiveDismissDisabled(busy)
    .task {
      busy = true
      connectionID = store.current.flatMap { tab in
        sqlKinds.contains(tab.kind) ? tab.connectionID : nil
      } ?? sqlConnections.first.map { text($0["id"]) } ?? ""
      do {
        try await refresh()
        if let initial,
          let favorite = favorites.first(where: { $0["id"] == initial["id"] })
        {
          select(favorite)
          mode = "run"
        }
        else if let favorite = favorites.first { select(favorite) }
      } catch { self.error = error.localizedDescription }
      busy = false
    }
    .alert(store.t("删除此收藏？", "Delete this favorite?"), isPresented: $confirmDelete) {
      Button(store.t("删除", "Delete"), role: .destructive) { Task { await deleteFavorite() } }
      Button(store.t("取消", "Cancel"), role: .cancel) {}
    }
    .alert(store.t("运行保存的 SQL？", "Run the saved SQL?"), isPresented: $confirmRun) {
      Button(store.t("运行", "Run")) { Task { await runFavorite() } }
      Button(store.t("取消", "Cancel"), role: .cancel) {}
    } message: {
      Text(store.t("将在所选连接上执行，写入会自动提交。", "Executes on the selected connection. Writes commit automatically."))
    }
  }

  private var sidebar: some View {
    VStack(alignment: .leading) {
      TextField(store.t("筛选收藏", "Filter favorites"), text: $search)
      List(favorites.filter { favorite in
        PaletteEntry.matches(search, in: [text(favorite["name"])] + values(favorite["tags"]).map(\.displayText))
      }, id: \.displayText) { favorite in
        let id = text(favorite["id"])
        Button { select(favorite) } label: {
          VStack(alignment: .leading) {
            Text(text(favorite["name"])).lineLimit(1)
            let tagText = values(favorite["tags"]).map(\.displayText).joined(separator: ", ")
            if !tagText.isEmpty { Text(tagText).font(.caption).foregroundStyle(.secondary).lineLimit(1) }
          }.frame(maxWidth: .infinity, alignment: .leading).contentShape(Rectangle())
        }.buttonStyle(.plain)
          .listRowBackground(selected == id ? Color.skiff.opacity(0.14) : Color.clear)
      }
      HStack {
        Button(store.t("新建", "New")) { select(.null) }
        Button(store.t("从 Console 添加", "Add from Console")) {
          let draft = store.current?.draft ?? ""
          select(.null)
          sql = draft
        }.disabled(store.current?.mode != "console" || store.current?.draft.isEmpty != false)
      }
    }.disabled(busy)
  }

  private var editor: some View {
    VStack(alignment: .leading, spacing: 8) {
      TextField(store.t("名称", "Name"), text: $name)
      TextField(store.t("标签（逗号分隔）", "Tags (comma-separated)"), text: $tags)
      TextEditor(text: $sql).font(.system(.body, design: .monospaced))
        .border(Color.line).frame(minHeight: 130)
        .accessibilityLabel("SQL")
      HStack {
        Text(store.t("参数使用 :名称", "Parameters use :name")).foregroundStyle(.secondary)
        Spacer()
        Button(store.t("添加参数", "Add parameter")) { parameters.append(FavoriteParameter()) }
      }
      ScrollView {
        ForEach($parameters) { $parameter in
          HStack {
            TextField(store.t("参数名称", "Parameter name"), text: $parameter.name).frame(width: 120)
            Picker(store.t("类型", "Type"), selection: $parameter.type) {
              ForEach(FavoriteParameter.types, id: \.self) { Text($0).tag($0) }
            }.labelsHidden().frame(width: 95)
            Toggle(store.t("默认值", "Default"), isOn: $parameter.hasDefault)
            if parameter.hasDefault {
              Toggle("NULL", isOn: $parameter.defaultIsNull).disabled(parameter.type == "null")
              if !parameter.defaultIsNull && parameter.type != "null" {
                TextField(store.t("默认值", "Default value"), text: $parameter.defaultValue)
              }
            }
            Spacer()
            Button(role: .destructive) { parameters.removeAll { $0.id == parameter.id } } label: {
              Image(systemName: "minus.circle")
            }.accessibilityLabel(store.t("移除参数", "Remove parameter"))
          }
        }
      }.frame(maxHeight: 140)
      HStack {
        if !selected.isEmpty {
          Button(store.t("删除", "Delete"), role: .destructive) { confirmDelete = true }
        }
        Spacer()
        Button(store.t("保存", "Save")) { Task { await saveFavorite() } }
          .buttonStyle(SkiffButtonStyle(primary: true))
          .disabled(name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                    || sql.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
      }
    }
  }

  private var runner: some View {
    VStack(alignment: .leading, spacing: 8) {
      Text(text(savedFavorite?["sql"])).font(.system(.body, design: .monospaced))
        .lineLimit(4).textSelection(.enabled)
      Picker(store.t("连接", "Connection"), selection: $connectionID) {
        if sqlConnections.isEmpty { Text(store.t("没有 SQL 连接", "No SQL connections")).tag("") }
        ForEach(sqlConnections, id: \.displayText) { connection in
          Text(text(connection["name"])).tag(text(connection["id"]))
        }
      }
      if let connection = selectedConnection, connection["read_only"]?.bool == true {
        Text(store.t("所选连接为只读。", "The selected connection is read-only.")).font(.caption)
      }
      ScrollView {
        let savedParameters = values(savedFavorite?["parameters"])
        ForEach(savedParameters, id: \.displayText) { parameter in
          let name = text(parameter["name"])
          let argument = Binding(
            get: { arguments[name] ?? FavoriteArgument(mode: "value", value: "") },
            set: { arguments[name] = $0 })
          HStack {
            Text(":" + name).font(.system(.body, design: .monospaced))
            Picker(text(parameter["type"]), selection: argument.mode) {
              if text(parameter["type"]) != "null" { Text(store.t("输入值", "Enter value")).tag("value") }
              if parameter["default"] != nil { Text(store.t("使用默认值", "Use default")).tag("default") }
              Text("NULL").tag("null")
            }.frame(width: 175)
            if argument.wrappedValue.mode == "value" {
              TextField(store.t("参数值", "Parameter value"), text: argument.value)
            }
          }
        }
      }.frame(maxHeight: 120)
      let columns = values(result["columns"]).map(\.displayText)
      if !columns.isEmpty {
        NativeGrid(columns: columns, rows: values(result["rows"]).map { fields($0) })
      }
      if result != .null {
        Text(store.t("影响行数", "Rows affected") + " " + (result["affected"]?.displayText ?? "0"))
          .font(.caption)
      }
      Spacer(minLength: 4)
      HStack {
        Button(store.t("在新 Console 中打开", "Open in new Console")) { Task { await openConsole() } }
          .disabled(selectedConnection == nil)
        Spacer()
        Button(store.t("运行", "Run")) { confirmRun = true }
          .buttonStyle(SkiffButtonStyle(primary: true)).disabled(selectedConnection == nil)
      }
    }
  }

  private var historyView: some View {
    VStack(alignment: .leading, spacing: 8) {
      Button(store.t("刷新历史", "Refresh history")) { Task { await loadHistory() } }
      if history.isEmpty {
        ContentUnavailableView(store.t("暂无运行记录", "No runs"), systemImage: "clock")
      } else {
        List(history.indices, id: \.self) { index in
          let row = history[index]
          VStack(alignment: .leading, spacing: 4) {
            HStack {
              Text(text(row["timestamp"]))
              Text(text(row["connection_name"], text(row["connection_id"])))
              Spacer()
              Text(row["success"]?.bool == true ? store.t("成功", "Succeeded") : store.t("失败", "Failed"))
              Text((row["elapsed_ms"]?.displayText ?? "") + " ms")
            }
            if let error = row["error"]?.string, !error.isEmpty {
              Text(error).font(.caption).foregroundStyle(.red).textSelection(.enabled)
            }
          }
        }
      }
    }.task(id: selected) { await loadHistory() }
  }

  private func select(_ favorite: WireValue) {
    selected = text(favorite["id"])
    name = text(favorite["name"])
    sql = text(favorite["sql"])
    tags = values(favorite["tags"]).map(\.displayText).joined(separator: ", ")
    parameters = values(favorite["parameters"]).map(FavoriteParameter.init)
    arguments = Dictionary(uniqueKeysWithValues: parameters.map { parameter in
      let mode = parameter.hasDefault ? "default" : parameter.type == "null" ? "null" : "value"
      return (parameter.name, FavoriteArgument(mode: mode, value: ""))
    })
    mode = "edit"
    error = ""
    result = .null
    history = []
  }

  private func refresh() async throws {
    favorites = values(try await store.rpc.call("sql_favorites_list"))
  }

  private func saveFavorite() async {
    await perform {
      var params: [String: WireValue] = [
        "name": .string(name), "sql": .string(sql),
        "tags": .array(tags.split(separator: ",").map { .string($0.trimmingCharacters(in: .whitespacesAndNewlines)) }
          .filter { $0 != .string("") }),
        "parameters": .array(parameters.map(\.payload)),
      ]
      if !selected.isEmpty { params["favorite_id"] = .string(selected) }
      let saved = try await store.rpc.call("sql_favorites_save", params: params)
      select(saved)
      try await refresh()
    }
  }

  private func deleteFavorite() async {
    await perform {
      _ = try await store.rpc.call("sql_favorites_delete", params: ["favorite_id": .string(selected)])
      select(.null)
      try await refresh()
    }
  }

  private func runFavorite() async {
    await perform {
      store.activeFavoriteRuns += 1
      defer { store.activeFavoriteRuns -= 1 }
      result = .null
      result = try await store.rpc.call("sql_favorites_run", params: [
        "favorite_id": .string(selected), "connection_id": .string(connectionID),
        "arguments": .userObject(FavoriteArgument.payload(arguments)),
      ])
    }
  }

  private func loadHistory() async {
    await perform {
      let identifier = selected
      guard !identifier.isEmpty else { return }
      let value = try await store.rpc.call("sql_favorites_history", params: ["favorite_id": .string(identifier)])
      if selected == identifier { history = values(value) }
    }
  }

  private func openConsole() async {
    guard let connection = selectedConnection, let favorite = savedFavorite else { return }
    let source = WorkTab(connection: connection, database: text(connection["database"]),
                         object: .null, mode: "console", title: "Console")
    await perform {
      if await store.createSQLDraft(from: source, sql: text(favorite["sql"]), name: text(favorite["name"])) != nil {
        dismiss()
      }
    }
  }

  private func perform(_ operation: () async throws -> Void) async {
    guard !busy else { return }
    busy = true
    error = ""
    defer { busy = false }
    do { try await operation() }
    catch { self.error = error.localizedDescription }
  }
}
