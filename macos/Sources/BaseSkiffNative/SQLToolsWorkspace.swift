import AppKit
import SwiftUI

@MainActor final class SQLToolsState: ObservableObject {
  @Published var query = ""
  @Published var parameters = "[]"
  @Published var diagnostics: WireValue = .null
  @Published var execution: WireValue = .null
  @Published var selectedResult = 0
  @Published var offset = 0
  @Published var rows: [[String: WireValue]] = []
  @Published var columns: [String] = []
  @Published var truncated = false
  @Published var hasMore = false
  @Published var cachedTotal: Int?
  @Published var oldName = ""
  @Published var newName = ""
  @Published var refactor: WireValue = .null
  @Published var project = ""
  @Published var migrationName = ""
  @Published var migrationStatus: WireValue = .null
  @Published var plan: [WireValue] = []
  @Published var currentPlan: WireValue = .null
  @Published var previousPlan: WireValue = .null
  @Published var exportFormat = "csv"
  @Published var selectedColumns: Set<String> = []
  @Published var nullMarker = "\\N"
  @Published var delimiter = ","
  var lastQuery = ""
  func acceptPage(_ result: WireValue) {
    columns = values(result["columns"]).map(\.displayText)
    rows = values(result["rows"]).map { fields($0) }
    truncated = result["truncated"]?.bool ?? false
    hasMore = result["has_more"]?.bool ?? false
    cachedTotal = result["total"]?.integer.flatMap(Int.init(exactly:))
    if selectedColumns.isEmpty { selectedColumns = Set(columns) }
  }
}
struct SQLToolsWorkspace: View {
  @ObservedObject var store: WorkbenchStore
  @ObservedObject var tab: WorkTab
  @ObservedObject var state: SQLToolsState
  @AppStorage("native.resultExportTemplates") private var templatesData = "{}"
  init(store: WorkbenchStore, tab: WorkTab) {
    self.store = store
    self.tab = tab
    state = tab.sqlTools
  }
  var body: some View {
    VSplitView {
      VStack(spacing: 0) {
        HStack {
          Button(store.t("执行脚本…", "Run script…")) { runScript() }.buttonStyle(
            SkiffButtonStyle(primary: true)
          ).disabled(tab.busy)
          if tab.busy {
            ProgressView().controlSize(.small)
            Button(store.t("中断", "Stop")) { Task { await store.cancel(tab) } }
          }
          Button(store.t("语法检查", "Diagnose")) { Task { await diagnose() } }.disabled(tab.busy)
          Button(store.t("AST 格式化", "AST format")) {
            Task {
              if let result = await store.operation(
                tab, method: "sql_format",
                params: ["query": .string(state.query), "engine": .string(tab.kind)])
              {
                state.query = result.string ?? state.query
              }
            }
          }.disabled(tab.busy)
          Button(store.t("实际执行分析…", "Analyze execution…")) { analyze() }.disabled(tab.busy)
          Button(store.t("比较上次计划", "Compare previous plan")) { comparePlans() }
            .disabled(tab.busy || state.previousPlan == .null || state.currentPlan == .null)
          Spacer()
          TextField(
            store.t("每条语句的参数数组，如 [[1],[]]", "Parameters per statement, e.g. [[1],[]]"),
            text: $state.parameters
          ).textFieldStyle(.roundedBorder).frame(maxWidth: 300)
        }.padding(14)
        NativeEditor(text: $state.query, onRun: { _ in runScript() }).disabled(tab.busy)
        HStack {
          TextField(store.t("原表名", "Original table"), text: $state.oldName)
          TextField(store.t("新表名", "New table"), text: $state.newName)
          Button(store.t("预览表名重构", "Preview table refactor")) {
            Task {
              if let result = await store.operation(
                tab, method: "sql_refactor",
                params: [
                  "query": .string(state.query), "engine": .string(tab.kind),
                  "kind": .string("table"), "old": .string(state.oldName),
                  "new": .string(state.newName),
                ])
              {
                state.refactor = result
              }
            }
          }.disabled(tab.busy)
          if state.refactor != .null {
            Button(store.t("采用预览", "Use preview")) {
              state.query = text(state.refactor["sql"], state.query)
              state.refactor = .null
            }
          }
        }.textFieldStyle(.roundedBorder).padding(.horizontal, 14).padding(.vertical, 6)
        if state.diagnostics != .null || state.refactor != .null {
          ScrollView {
            Text(pretty(state.refactor != .null ? state.refactor : state.diagnostics)).font(
              .system(size: 10, design: .monospaced)
            ).textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
          }.frame(maxHeight: 100)
        }
      }.frame(minHeight: 200)
      VStack(spacing: 0) {
        HStack {
          Picker(store.t("结果集", "Result set"), selection: $state.selectedResult) {
            ForEach(values(state.execution["results"]).indices, id: \.self) { i in
              Text("Result \(i+1)").tag(i)
            }
          }.frame(maxWidth: 200).onChange(of: state.selectedResult) { _, _ in
            state.offset = 0
            Task { await resultPage() }
          }
          Text(
            "\(text(state.execution["state"])) · \(number(state.execution["completed"])) "
              + store.t("条已执行", "executed")
          ).font(.caption).foregroundStyle(Color.muted)
          Spacer()
          Button {
            state.offset = max(0, state.offset - 100)
            Task { await resultPage() }
          } label: {
            Image(systemName: "chevron.left")
          }.disabled(tab.busy || state.offset == 0)
          Text("\(state.offset+1)")
          Button {
            state.offset += 100
            Task { await resultPage() }
          } label: {
            Image(systemName: "chevron.right")
          }.disabled(tab.busy || !state.hasMore)
          Menu(store.t("导出模板", "Export template")) {
            Picker("Format", selection: $state.exportFormat) {
              Text("CSV").tag("csv")
              Text("JSON").tag("json")
              Text("Markdown").tag("markdown")
            }
            TextField("NULL", text: $state.nullMarker)
            ForEach(state.columns, id: \.self) { column in
              Toggle(
                column,
                isOn: Binding(
                  get: { state.selectedColumns.contains(column) },
                  set: {
                    if $0 {
                      state.selectedColumns.insert(column)
                    } else {
                      state.selectedColumns.remove(column)
                    }
                  }))
            }
            Button(store.t("保存模板", "Save template")) { saveTemplate() }
            Button(store.t("载入模板", "Load template")) { loadTemplate() }
            Button(store.t("导出当前结果页…", "Export current result page…")) { export() }
            Button(store.t("导出全部缓存行（类型 JSON）…", "Export all cached rows (typed JSON)…")) { exportCached() }
          }.disabled(state.rows.isEmpty)
        }.padding(10)
        if !state.plan.isEmpty {
          QueryPlanView(plan: state.plan)
        } else {
          NativeGrid(columns: state.columns, rows: state.rows)
        }
        if state.truncated {
          Text(store.t("结果已截断；仅缓存前 \(state.cachedTotal ?? state.rows.count) 行，后续数据未载入。", "Result truncated; only the first \(state.cachedTotal ?? state.rows.count) rows are cached. Remaining rows were not loaded."))
            .font(.caption).foregroundStyle(.orange).padding(8)
        }
        if state.execution["failed"] != nil && state.execution["failed"] != .null {
          Text(pretty(state.execution["failed"] ?? .null)).font(.caption).foregroundStyle(.orange)
            .textSelection(.enabled).padding(8)
        }
        HStack {
          Text(store.t("迁移项目", "Migration project")).font(.caption)
          TextField(store.t("选择本机项目目录", "Choose a local project directory"), text: $state.project)
            .textFieldStyle(.roundedBorder)
          Button(store.t("选择…", "Choose…")) { chooseProject() }
          Button(store.t("初始化项目", "Initialize")) {
            Task {
              if let result = await store.operation(
                tab, method: "migration_create_project",
                params: [
                  "directory": .string(state.project), "name": .string("BaseSkiff migrations"),
                  "engine": .string(tab.kind),
                ])
              {
                state.migrationStatus = result
              }
            }
          }.disabled(state.project.isEmpty || tab.busy)
          Button(store.t("检查版本", "Versions")) { Task { await versions() } }.disabled(
            state.project.isEmpty || tab.busy)
        }.padding(.horizontal, 14).padding(.top, 10)
        HStack {
          TextField(store.t("迁移名称", "Migration name"), text: $state.migrationName).textFieldStyle(
            .roundedBorder)
          Button(store.t("保存当前SQL为新版本", "Save SQL as migration")) {
            Task {
              if let result = await store.operation(
                tab, method: "migration_write",
                params: [
                  "directory": .string(state.project), "name": .string(state.migrationName),
                  "sql": .string(state.query),
                ])
              {
                state.migrationStatus = result
              }
            }
          }.disabled(tab.busy || state.project.isEmpty || state.migrationName.isEmpty)
          Button(store.t("应用迁移…", "Apply migrations…")) { applyMigration() }.disabled(
            tab.busy || tab.readOnly || state.project.isEmpty)
        }.padding(14)
        if state.migrationStatus != .null {
          ScrollView {
            Text(pretty(state.migrationStatus)).font(.system(size: 10, design: .monospaced))
              .textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
          }.frame(maxHeight: 90).padding(.horizontal, 14)
        }
      }.frame(minHeight: 210)
    }
  }
  func diagnose() async {
    if let result = await store.operation(
      tab, method: "sql_diagnose",
      params: ["query": .string(state.query), "engine": .string(tab.kind)])
    {
      state.diagnostics = result
    }
  }
  func runScript() {
    guard !state.query.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return }
    let alert = NSAlert()
    alert.messageText = store.t("执行脚本中的全部语句？", "Execute every statement in this script?")
    alert.informativeText = store.t(
      "自动提交模式逐条提交，出错可能部分完成。当前工具不会自动加入其他 Console 的事务。",
      "Auto-commit runs and commits each statement independently; errors may leave partial results. This tool does not join other Console transactions."
    )
    alert.addButton(withTitle: store.t("执行", "Run"))
    alert.addButton(withTitle: store.t("取消", "Cancel"))
    guard alert.runModal() == .alertFirstButtonReturn else { return }
    Task {
      do {
        let parameters = try JSONDecoder().decode(WireValue.self, from: Data(state.parameters.utf8))
        guard let array = parameters.array else {
          throw RPCError.remote("Parameters must be arrays per statement")
        }
        var params: [String: WireValue] = [
          "connection_id": .string(tab.connectionID), "script": .string(state.query),
        ]
        if !array.isEmpty { params["parameters"] = parameters }
        let old = state.execution["script_id"]?.string
        if let result = await store.operation(tab, method: "sql_run_script", params: params) {
          state.execution = result
          state.lastQuery = state.query
          state.selectedResult = 0
          state.offset = 0
          state.plan = []
          await resultPage()
          if let old {
            _ = try? await store.rpc.call("sql_release_result", params: ["script_id": .string(old)])
          }
        }
      } catch { store.report(error) }
    }
  }
  func resultPage() async {
    guard let id = state.execution["script_id"]?.string else { return }
    if let result = await store.operation(
      tab, method: "sql_result_page",
      params: [
        "script_id": .string(id), "index": .int(Int64(state.selectedResult)),
        "offset": .int(Int64(state.offset)), "limit": .int(100),
      ])
    {
      state.acceptPage(result)
    }
  }
  func analyze() {
    let a = NSAlert()
    a.messageText = store.t("实际执行此 SELECT 并分析？", "Execute this SELECT and analyze it?")
    a.informativeText = store.t(
      "这会真实运行查询，可能耗时、占用资源、加锁或触发函数；不会执行普通写语句。",
      "The query actually runs and may consume resources, acquire locks or invoke functions. Ordinary writes are not allowed."
    )
    a.addButton(withTitle: store.t("执行分析", "Analyze"))
    a.addButton(withTitle: store.t("取消", "Cancel"))
    guard a.runModal() == .alertFirstButtonReturn else { return }
    Task {
      if let result = await store.operation(
        tab, method: "sql_actual_analyze",
        params: ["connection_id": .string(tab.connectionID), "query": .string(state.query)])
      {
        if result["available"]?.bool == false {
          state.diagnostics = result
        } else {
          state.previousPlan = state.currentPlan
          state.currentPlan = result
          do {
            let plan = try await store.rpc.call("plan_nodes", params: ["result": result])
            state.plan = values(plan)
          } catch { store.report(error) }
        }
      }
    }
  }
  func comparePlans() {
    guard state.previousPlan != .null, state.currentPlan != .null else { return }
    Task {
      if let result = await store.operation(tab, method: "sql_compare_plans", params: [
        "before": state.previousPlan, "after": state.currentPlan,
      ]) {
        state.diagnostics = result
      }
    }
  }
  func exportCached() {
    guard let id = state.execution["script_id"]?.string else { return }
    let panel = NSSavePanel()
    panel.title = store.t("导出全部已缓存行；未载入的数据库行不在此文件中", "Export all cached rows; unloaded database rows are not included")
    panel.nameFieldStringValue = "cached-result.json"
    guard panel.runModal() == .OK, let url = panel.url else { return }
    Task {
      if let result = await store.operation(tab, method: "sql_export_result", params: [
        "script_id": .string(id), "index": .int(Int64(state.selectedResult)),
        "destination": .string(url.path),
      ]) {
        state.diagnostics = result
      }
    }
  }
  func chooseProject() {
    let p = NSOpenPanel()
    p.canChooseFiles = false
    p.canChooseDirectories = true
    p.canCreateDirectories = true
    guard p.runModal() == .OK, let url = p.url else { return }
    state.project = url.path
  }
  func versions() async {
    if let result = await store.operation(
      tab, method: "migration_list", params: ["directory": .string(state.project)])
    {
      state.migrationStatus = result
    }
  }
  func applyMigration() {
    let a = NSAlert()
    a.messageText = store.t("将迁移应用到当前数据库？", "Apply migrations to this database?")
    a.informativeText =
      text(tab.connection["name"]) + "\n" + state.project + "\n"
      + store.t(
        "先检查版本和SQL。DDL可能逐条提交，失败后保留执行记录，不自动重试或逆向回滚。",
        "Inspect versions and SQL first. DDL may commit per statement; failures keep a ledger and are never automatically retried or reversed."
      )
    a.addButton(withTitle: store.t("应用", "Apply"))
    a.addButton(withTitle: store.t("取消", "Cancel"))
    guard a.runModal() == .alertFirstButtonReturn else { return }
    Task {
      if let result = await store.operation(
        tab, method: "migration_apply",
        params: ["connection_id": .string(tab.connectionID), "directory": .string(state.project)])
      {
        state.migrationStatus = result
      }
    }
  }
  func saveTemplate() {
    let value: WireValue = .object([
      "format": .string(state.exportFormat),
      "columns": .array(state.selectedColumns.sorted().map(WireValue.string)),
      "null": .string(state.nullMarker),
    ])
    templatesData = pretty(value)
  }
  func loadTemplate() {
    guard let value = try? JSONDecoder().decode(WireValue.self, from: Data(templatesData.utf8))
    else { return }
    state.exportFormat = text(value["format"], "csv")
    state.selectedColumns = Set(values(value["columns"]).map(\.displayText)).intersection(
      state.columns)
    state.nullMarker = text(value["null"], "\\N")
  }
  func export() {
    let columns = state.columns.filter(state.selectedColumns.contains)
    let p = NSSavePanel()
    p.nameFieldStringValue =
      "result." + (state.exportFormat == "markdown" ? "md" : state.exportFormat)
    guard p.runModal() == .OK, let url = p.url else { return }
    do {
      let data: Data
      if state.exportFormat == "csv" {
        data = try displayedCSVData(
          columns: columns, rows: state.rows, encoding: "utf-8-sig", delimiter: ",",
          nullValue: state.nullMarker)
      } else if state.exportFormat == "json" {
        data = Data(
          pretty(.array(state.rows.map { .userObject($0.filter { columns.contains($0.key) }) }))
            .utf8)
      } else {
        func escape(_ value: String) -> String {
          value.replacingOccurrences(of: "|", with: "\\|").replacingOccurrences(
            of: "\n", with: "<br>")
        }
        let rows =
          [columns, columns.map { _ in "---" }]
          + state.rows.map { row in columns.map { row[$0]?.displayText ?? state.nullMarker } }
        data = Data(
          rows.map { "| " + $0.map(escape).joined(separator: " | ") + " |" }.joined(separator: "\n")
            .utf8)
      }
      try data.write(to: url, options: .atomic)
    } catch { store.report(error) }
  }
}
