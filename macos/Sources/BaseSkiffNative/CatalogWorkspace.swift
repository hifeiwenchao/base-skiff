import AppKit
import SwiftUI

@MainActor final class CatalogState: ObservableObject {
  @Published var listing: WireValue = .null
  @Published var selected: Int?
  @Published var type = "all"
  @Published var filter = ""
  @Published var definition = ""
  @Published var available = false
  @Published var references: WireValue = .null
  @Published var graph: WireValue = .null
  @Published var snapshot: WireValue = .null
  @Published var comparison: WireValue = .null
  @Published var targetConnection = ""
  @Published var layout: [String: CGPoint] = [:]
  var initialized = false
  var selectedIdentity: WireValue = .null
  var rows: [[String: WireValue]] {
    values(listing["rows"]).map { fields($0) }.filter { row in
      (type == "all" || text(row["kind"]) == type)
        && (filter.isEmpty || text(row["name"]).localizedCaseInsensitiveContains(filter))
    }
  }
}
struct CatalogWorkspace: View {
  @ObservedObject var store: WorkbenchStore
  @ObservedObject var tab: WorkTab
  @ObservedObject var state: CatalogState
  init(store: WorkbenchStore, tab: WorkTab) {
    self.store = store
    self.tab = tab
    state = tab.catalog
  }
  var body: some View {
    VSplitView {
      VStack(spacing: 0) {
        HStack {
          Text(store.t("数据库对象", "Database objects")).font(.headline)
          Picker("", selection: $state.type) {
            Text(store.t("所有类型", "All types")).tag("all")
            ForEach(values(state.listing["supported_types"]).map(\.displayText), id: \.self) {
              Text($0).tag($0)
            }
          }.labelsHidden().frame(width: 160)
          TextField(store.t("过滤已载入的对象", "Filter loaded objects"), text: $state.filter)
            .textFieldStyle(.roundedBorder)
          Button(store.t("刷新目录", "Refresh catalog")) { Task { await loadObjects() } }.disabled(
            tab.busy)
          if tab.busy { ProgressView().controlSize(.small) }
        }.padding(14)
        NativeGrid(
          columns: ["schema", "kind", "name"], rows: state.rows, selectedRow: $state.selected
        )
        .onChange(of: state.selected) { _, _ in Task { await loadDefinition() } }
        if state.listing["truncated"]?.bool == true {
          Text(store.t("目录达到上限；并非完整数据库对象。", "Catalog limit reached; this is not a complete list."))
            .font(.caption).foregroundStyle(.orange)
        }
      }.frame(minHeight: 160)
      VStack(alignment: .leading, spacing: 10) {
        HStack {
          Text(store.t("定义与依赖", "Definition and dependencies")).font(.headline)
          Button(store.t("编辑定义到 Console", "Edit definition in Console")) {
            Task { await openDefinition() }
          }.disabled(!state.available || state.definition.isEmpty)
          Button(store.t("引用关系", "References")) { Task { await references() } }.disabled(
            state.selected == nil || tab.busy)
          Spacer()
          Menu {
            Button(store.t("保存结构快照…", "Save schema snapshot…")) { Task { await saveSnapshot() } }
            Button(store.t("与快照文件比较…", "Compare with snapshot file…")) { compareFile() }
            Button(store.t("生成关系图", "Load ER diagram")) { Task { await graph() } }
            Button(store.t("导出关系图 Mermaid…", "Export ER diagram as Mermaid…")) { exportGraph() }
              .disabled(state.graph == .null)
          } label: {
            Image(systemName: "ellipsis")
          }.disabled(tab.busy)
        }
        HStack {
          Picker(store.t("对比目标", "Compare target"), selection: $state.targetConnection) {
            Text(store.t("选择同类型连接", "Choose a connection of the same type")).tag("")
            ForEach(store.connections.filter { text($0["kind"]) == tab.kind }, id: \.selfID) { c in
              Text(text(c["name"])).tag(text(c["id"]))
            }
          }.frame(maxWidth: 360)
          Button(store.t("比较当前 → 目标", "Compare current → target")) {
            Task { await compareConnection() }
          }.disabled(state.targetConnection.isEmpty || tab.busy)
          Text(store.t("只预览差异，不自动执行DDL。", "Preview only; never runs DDL automatically.")).font(
            .caption
          ).foregroundStyle(Color.muted)
        }
        if state.graph != .null {
          ERDiagram(graph: state.graph, positions: $state.layout).frame(minHeight: 180)
          Text(
            store.t(
              "关系来自实际外键；拖动节点调整布局。",
              "Relationships come from declared foreign keys; drag nodes to arrange.")
          ).font(.caption).foregroundStyle(Color.muted)
        } else {
          TextEditor(text: $state.definition).font(.system(size: 12, design: .monospaced)).disabled(
            true
          ).frame(minHeight: 100)
        }
        if state.references != .null {
          ScrollView {
            Text(pretty(state.references)).font(.system(size: 10, design: .monospaced))
              .textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
          }.frame(maxHeight: 90)
        }
        if state.comparison != .null {
          HStack {
            Text(store.t("结构差异预览", "Schema diff preview")).font(.headline)
            Spacer()
            Button(store.t("生成SQL草稿", "Open SQL draft")) {
              let sql = values(state.comparison["statements"]).map(\.displayText).joined(
                separator: ";\n")
              Task {
                await store.createSQLDraft(from: tab, sql: sql, name: store.t("结构对比", "Schema comparison"))
              }
            }
          }
          ScrollView {
            Text(pretty(state.comparison)).font(.system(size: 10, design: .monospaced))
              .textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
          }.frame(height: 120)
        }
      }.padding(16).frame(minHeight: 210)
    }.task {
      if !state.initialized {
        state.initialized = true
        restoreLayout()
        await loadObjects()
      }
    }.onChange(of: state.layout) { _, _ in saveLayout() }
  }
  func loadObjects() async {
    if let result = await store.operation(
      tab, method: "catalog_objects", params: ["connection_id": .string(tab.connectionID)])
    {
      state.listing = result
      state.selected = nil
      state.definition = ""
      state.graph = .null
    }
  }
  var layoutKey: String { "BaseSkiff.ERLayout." + tab.connectionID + "." + tab.database }
  func restoreLayout() {
    guard let data = UserDefaults.standard.data(forKey: layoutKey), let saved = try? JSONDecoder().decode([String: [Double]].self, from: data) else { return }
    state.layout = saved.compactMapValues { value in
      guard value.count == 2, value.allSatisfy({ $0.isFinite }) else { return nil }
      return CGPoint(x: value[0], y: value[1])
    }
  }
  func saveLayout() {
    let saved = state.layout.mapValues { [Double($0.x), Double($0.y)] }
    if let data = try? JSONEncoder().encode(saved) { UserDefaults.standard.set(data, forKey: layoutKey) }
  }
  func objectParams() -> [String: WireValue]? {
    guard let i = state.selected, state.rows.indices.contains(i) else { return nil }
    let row = state.rows[i]
    return [
      "connection_id": .string(tab.connectionID), "kind": row["kind"] ?? .null,
      "name": row["name"] ?? .null, "schema": row["schema"] ?? .string(""),
    ]
  }
  func loadDefinition() async {
    guard let params = objectParams() else { return }
    let identity = WireValue.object(params)
    state.selectedIdentity = identity
    do {
      let result = try await store.rpc.call("catalog_definition", params: params)
      guard tab.alive, state.selectedIdentity == identity else { return }
      state.definition = text(result["sql"])
      state.available = result["available"]?.bool ?? false
      state.graph = .null
      if !state.available {
        state.definition = text(result["reason"], store.t("该对象无可用定义", "Definition unavailable"))
      }
    } catch { store.report(error) }
  }
  func openDefinition() async {
    let sql = state.definition
    await store.createSQLDraft(from: tab, sql: sql, name: store.t("对象定义", "Object definition"))
  }
  func references() async {
    guard let params = objectParams() else { return }
    if let result = await store.operation(tab, method: "object_references", params: params) {
      state.references = result
    }
  }
  func graph() async {
    if let result = await store.operation(tab, method: "schema_relationships", params: tab.base) {
      state.graph = result
    }
  }
  func saveSnapshot() async {
    guard let result = await store.operation(tab, method: "schema_snapshot", params: tab.base)
    else { return }
    state.snapshot = result
    let panel = NSSavePanel()
    panel.nameFieldStringValue = "schema-snapshot.json"
    if panel.runModal() == .OK, let url = panel.url {
      do { try Data(pretty(result).utf8).write(to: url, options: .atomic) } catch {
        store.report(error)
      }
    }
  }
  func compareConnection() async {
    guard !state.targetConnection.isEmpty else { return }
    guard let left = await store.operation(tab, method: "schema_snapshot", params: tab.base),
      let right = await store.operation(
        tab, method: "schema_snapshot", params: ["connection_id": .string(state.targetConnection)])
    else { return }
    if let result = await store.operation(
      tab, method: "compare_schema_snapshots", params: ["left": left, "right": right])
    {
      state.comparison = result
    }
  }
  func compareFile() {
    let panel = NSOpenPanel()
    guard panel.runModal() == .OK, let url = panel.url else { return }
    do {
      let right = try JSONDecoder().decode(WireValue.self, from: Data(contentsOf: url))
      Task {
        guard let left = await store.operation(tab, method: "schema_snapshot", params: tab.base)
        else { return }
        if let result = await store.operation(
          tab, method: "compare_schema_snapshots", params: ["left": left, "right": right])
        {
          state.comparison = result
        }
      }
    } catch { store.report(error) }
  }
  func exportGraph() {
    let panel = NSSavePanel()
    panel.nameFieldStringValue = "relationships.mmd"
    guard panel.runModal() == .OK, let url = panel.url else { return }
    do { try mermaidER(state.graph).write(to: url, atomically: true, encoding: .utf8) } catch {
      store.report(error)
    }
  }
}
extension WireValue { var selfID: String { text(self["id"]) } }
func mermaidER(_ graph: WireValue) -> String {
  let nodes = values(graph["nodes"])
  let ids = Dictionary(
    uniqueKeysWithValues: nodes.enumerated().map { (text($0.element["id"]), "t\($0.offset)") })
  var lines = ["flowchart LR"]
  for node in nodes {
    guard let id = ids[text(node["id"])] else { continue }
    let label = text(node["id"]).replacingOccurrences(of: "&", with: "&amp;").replacingOccurrences(
      of: "\"", with: "&quot;"
    ).replacingOccurrences(of: "<", with: "&lt;").replacingOccurrences(of: "\n", with: " ")
    lines.append("  \(id)[\"\(label)\"]")
  }
  for edge in values(graph["edges"]) {
    if let source = ids[text(edge["source"])], let target = ids[text(edge["target"])] {
      lines.append("  \(source) --> \(target)")
    }
  }
  return lines.joined(separator: "\n") + "\n"
}
struct ERDiagram: View {
  let graph: WireValue
  @Binding var positions: [String: CGPoint]
  var nodes: [WireValue] { values(graph["nodes"]) }
  func position(_ index: Int) -> CGPoint {
    positions[text(nodes[index]["id"])]
      ?? CGPoint(x: 110 + (index % 4) * 220, y: 45 + (index / 4) * 100)
  }
  var body: some View {
    ScrollView([.horizontal, .vertical]) {
      ZStack(alignment: .topLeading) {
        Canvas { context, _ in
          let indexes = Dictionary(
            uniqueKeysWithValues: nodes.enumerated().map { (text($0.element["id"]), $0.offset) })
          for edge in values(graph["edges"]) {
            guard let a = indexes[text(edge["source"])], let b = indexes[text(edge["target"])],
              a != b
            else { continue }
            var path = Path()
            path.move(to: position(a))
            path.addLine(to: position(b))
            context.stroke(path, with: .color(.skiff.opacity(0.5)), lineWidth: 1.5)
          }
        }
        ForEach(Array(nodes.enumerated()), id: \.offset) { index, node in
          Text(text(node["id"])).font(.system(size: 11, weight: .medium)).lineLimit(2).padding(12)
            .frame(width: 180).background(Color.sidebar).clipShape(
              RoundedRectangle(cornerRadius: 7)
            ).overlay(RoundedRectangle(cornerRadius: 7).stroke(Color.skiff.opacity(0.4))).position(
              position(index)
            ).gesture(
              DragGesture(coordinateSpace: .named("diagram")).onChanged { value in
                positions[text(node["id"])] = value.location
              })
        }
      }.coordinateSpace(name: "diagram").frame(
        width: 950, height: CGFloat(max(300, ((nodes.count + 3) / 4) * 100)))
    }.background(Color.white)
  }
}
