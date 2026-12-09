import SwiftUI

struct PaletteEntry: Identifiable {
  let id: String
  let title: String
  let detail: String
  let icon: String
  var keywords: [String] = []
  let action: () -> Void

  static func matches(_ query: String, in fields: [String]) -> Bool {
    query.split(whereSeparator: \.isWhitespace).allSatisfy { term in
      fields.contains { $0.range(of: term, options: [.caseInsensitive, .diacriticInsensitive]) != nil }
    }
  }
}

struct CommandPalette: View {
  @ObservedObject var store: WorkbenchStore
  let openFavorites: (WireValue?) -> Void
  @Environment(\.dismiss) private var dismiss
  @FocusState private var focused: Bool
  @State private var query = ""
  @State private var scopeID = ""
  @State private var database = "0"
  @State private var searchMode = "prefix"
  @State private var remote: [PaletteEntry] = []
  @State private var favorites: [WireValue] = []
  @State private var selection: String?
  @State private var error = ""
  @State private var searchGeneration = UUID()
  @State private var searching = false
  @State private var remoteTruncated = false

  private var scope: WireValue? {
    store.connections.first { text($0["id"]) == scopeID }
  }

  private var redisScope: Bool { text(scope?["kind"]) == "Redis" }

  private var entries: [PaletteEntry] {
    let connections = store.connections.map { connection in
      let id = text(connection["id"])
      return PaletteEntry(
        id: "connection-" + id, title: text(connection["name"]), detail: text(connection["kind"]),
        icon: "externaldrive") {
          dismiss()
          store.selectedNode = id
          if let node = store.nodes.first(where: { $0.id == id }) {
            Task { await store.expand(node, true) }
          }
        }
    }
    let consoles = store.connections.filter { sqlKinds.contains(text($0["kind"])) }.map { connection in
      PaletteEntry(
        id: "console-" + text(connection["id"]), title: store.t("新建 Console", "New Console"),
        detail: text(connection["name"]), icon: "terminal") {
          dismiss()
          Task {
            let source = WorkTab(connection: connection, database: text(connection["database"]),
                                 object: .null, mode: "console", title: "Console")
            _ = await store.createSQLDraft(from: source, sql: "", name: store.t("新建 Console", "New Console"))
          }
        }
    }
    let tabs = store.tabs.map { tab in
      PaletteEntry(id: "tab-" + tab.id.uuidString, title: tab.title,
                   detail: text(tab.connection["name"]), icon: "rectangle.on.rectangle") {
        store.activeID = tab.id
        dismiss()
      }
    }
    let saved = favorites.map { favorite in
      PaletteEntry(id: "favorite-" + text(favorite["id"]), title: text(favorite["name"]),
                   detail: store.t("SQL 收藏", "SQL favorite"), icon: "star",
                   keywords: values(favorite["tags"]).map(\.displayText)) {
        openFavorites(favorite)
      }
    }
    let manage = PaletteEntry(
      id: "favorites", title: store.t("管理 SQL 收藏", "Manage SQL favorites"),
      detail: "", icon: "star.circle") { openFavorites(nil) }
    let catalog = store.targets.values.filter {
      $0.action == "table" && (scopeID.isEmpty || text($0.connection["id"]) == scopeID)
    }.map { target in
      objectEntry(target, kind: text(target.connection["kind"]) == "MongoDB" ? "collection" : "table")
    }.sorted { $0.title.localizedStandardCompare($1.title) == .orderedAscending }
    var seen: Set<String> = []
    let localMatches = (tabs + saved + consoles + connections + [manage] + catalog)
      .filter { PaletteEntry.matches(query, in: [$0.title, $0.detail] + $0.keywords) }
    let remoteMatches = redisScope ? remote : remote.filter {
      PaletteEntry.matches(query, in: [$0.title, $0.detail] + $0.keywords)
    }
    return (remoteMatches + localMatches)
      .filter { seen.insert($0.id).inserted }
  }

  var body: some View {
    VStack(alignment: .leading, spacing: 12) {
      HStack {
        Image(systemName: "magnifyingglass")
        TextField(store.t("搜索命令或对象", "Search commands or objects"), text: $query)
          .focused($focused)
          .onSubmit {
            if redisScope && remote.isEmpty && !query.isEmpty {
              if !searching { submitRemoteSearch() }
            } else {
              activate()
            }
          }
        Button(store.t("关闭", "Close")) { dismiss() }.keyboardShortcut(.cancelAction)
      }
      HStack {
        Picker(store.t("搜索范围", "Search scope"), selection: $scopeID) {
          Text(store.t("工作台", "Workspace")).tag("")
          ForEach(store.connections, id: \.displayText) { connection in
            Text(text(connection["name"])).tag(text(connection["id"]))
          }
        }.frame(maxWidth: 320)
        if redisScope {
          TextField("DB", text: $database).frame(width: 70)
          Picker(store.t("匹配", "Match"), selection: $searchMode) {
            Text(store.t("前缀", "Prefix")).tag("prefix")
            Text(store.t("精确", "Exact")).tag("exact")
          }.labelsHidden()
        }
        Button(redisScope ? store.t("查询 Key", "Search keys") : store.t("获取目录", "Load catalog")) {
          submitRemoteSearch()
        }.disabled(scope == nil || searching || (redisScope && query.isEmpty))
        if searching { ProgressView().controlSize(.small) }
      }
      if !error.isEmpty { Text(error).font(.caption).foregroundStyle(.red).textSelection(.enabled) }
      if remoteTruncated {
        Text(store.t("仅显示首批匹配 Key。", "Showing the first batch of matching keys.")).font(.caption)
      }
      let visible = Array(entries.prefix(100))
      if visible.isEmpty {
        ContentUnavailableView(store.t("没有匹配项", "No matches"), systemImage: "magnifyingglass")
      } else {
        List(visible, selection: $selection) { entry in
          HStack {
            Image(systemName: entry.icon).frame(width: 20)
            Text(entry.title).lineLimit(1)
            Spacer()
            Text(entry.detail).foregroundStyle(.secondary).lineLimit(1)
          }
          .contentShape(Rectangle())
          .onTapGesture(count: 2) { entry.action() }
          .tag(entry.id)
        }
        .onKeyPress(.return) { activate(); return .handled }
      }
      HStack {
        Spacer()
        Button(store.t("打开", "Open"), action: activate).disabled(visible.isEmpty)
      }
    }
    .padding(18).frame(width: 700, height: 480)
    .task {
      focused = true
      do { favorites = values(try await store.rpc.call("sql_favorites_list")) }
      catch { self.error = error.localizedDescription }
    }
    .onChange(of: query) {
      selection = nil
      if redisScope { clearRemote() }
    }
    .onChange(of: scopeID) {
      clearRemote()
      database = text(scope?["database"], "0")
      if database.isEmpty { database = "0" }
    }
    .onChange(of: database) { clearRemote() }
    .onChange(of: searchMode) { clearRemote() }
    .onDisappear { clearRemote() }
  }

  private func activate() {
    let visible = Array(entries.prefix(100))
    (visible.first { $0.id == selection } ?? visible.first)?.action()
  }

  private func objectEntry(_ target: TreeTarget, kind: String) -> PaletteEntry {
    let redis = target.action == "redis"
    let title = redis ? keyDisplayLabel(target.object) : target.object.displayText
    let name = text(target.connection["name"])
    let label: String
    let icon: String
    switch kind {
    case "view": label = store.t("视图", "View"); icon = "rectangle.stack"
    case "collection": label = store.t("集合", "Collection"); icon = "shippingbox"
    case "table": label = store.t("表", "Table"); icon = "tablecells"
    default: label = "DB" + target.database + " · " + kind; icon = "key"
    }
    return PaletteEntry(
      id: [text(target.connection["id"]), target.database, target.action,
           text(target.object["$type"]), target.object.displayText]
        .joined(separator: "\u{0}"),
      title: title, detail: name + " · " + label, icon: icon) {
        dismiss()
        Task { await store.open(target) }
      }
  }

  private func clearRemote() {
    // Let the pending RPC finish so the worker can release a returned continuation.
    searchGeneration = UUID()
    searching = false
    remoteTruncated = false
    remote = []
    error = ""
  }

  private func submitRemoteSearch() {
    guard let connection = scope else { return }
    let generation = UUID()
    let isRedis = redisScope
    let name = query, selectedMode = searchMode
    guard !isRedis || (!name.isEmpty && Int(database).map { $0 >= 0 } == true) else {
      error = store.t("请输入非负的 Redis DB 编号。", "Enter a nonnegative Redis DB index.")
      return
    }
    let db = isRedis ? database : text(connection["database"])
    let id = text(connection["id"])
    searchGeneration = generation
    remote = []
    remoteTruncated = false
    searching = true
    error = ""
    Task {
      defer {
        if generation == searchGeneration { searching = false }
      }
      do {
        var params: [String: WireValue] = ["connection_id": .string(id)]
        if isRedis {
          params["database"] = .string(db)
          params["text"] = .string(name)
          params["mode"] = .string(selectedMode)
        }
        let result = try await store.rpc.call(isRedis ? "search_redis_keys" : "list_tables", params: params)
        if isRedis {
          let handles = SessionPersistence.handles(in: result)
          if !handles.isEmpty {
            _ = try? await store.rpc.call("release", params: ["handles": .array(handles.map(WireValue.string))])
          }
        }
        guard generation == searchGeneration else { return }
        remoteTruncated = isRedis && result["truncated"]?.bool == true
        remote = values(isRedis ? result["keys"] : result).compactMap { item in
          guard let rawName = item["name"], rawName != .null else { return nil }
          let schema = text(item["schema"])
          let object = schema.isEmpty ? rawName : .string(schema + "." + rawName.displayText)
          let kind = text(item["kind"], text(connection["kind"]) == "MongoDB" ? "collection" : "table")
          return objectEntry(TreeTarget(connection: connection, database: db, object: object,
                                        action: isRedis ? "redis" : "table"), kind: kind)
        }
      } catch {
        if generation == searchGeneration { self.error = error.localizedDescription }
      }
    }
  }
}
