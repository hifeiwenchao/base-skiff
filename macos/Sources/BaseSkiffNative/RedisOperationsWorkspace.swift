import AppKit
import SwiftUI

@MainActor final class RedisOperationsState: ObservableObject {
  @Published var section = "overview"
  @Published var overview: WireValue = .null
  @Published var analysisRows: [[String: WireValue]] = []
  @Published var cursor: WireValue = .int(0)
  @Published var complete = false
  @Published var scanned = 0
  @Published var selected: Set<Int> = []
  @Published var selectedRow: Int?
  @Published var prefix = ""
  var submittedPrefix = ""
  @Published var action = "ttl"
  @Published var seconds = "3600"
  @Published var permanent = false
  @Published var replacementPrefix = ""
  @Published var backup = false
  @Published var plan: WireValue = .null
  @Published var result: WireValue = .null
  @Published var scanErrors: WireValue = .null
  @Published var initialized = false
  private var indexes: [WireValueIdentity: Int] = [:]
  func workerLost() {
    plan = .null
    if var history = result.object {
      history.removeValue(forKey: "operation_id")
      result = .object(history)
    }
    cursor = .int(0)
    complete = false
    scanned = 0
    analysisRows = []
    indexes = [:]
    selected = []
    selectedRow = nil
  }
  func setAction(_ value: String) {
    action = value
    plan = .null
  }
  func setSelection(_ value: Set<Int>) {
    selected = value
    plan = .null
  }
  func acceptAnalysis(_ result: WireValue, reset: Bool) {
    if reset {
      analysisRows = []
      indexes = [:]
      scanned = 0
      selected = []
      selectedRow = nil
      plan = .null
    }
    for item in values(result["items"]) {
      let row = fields(item)
      let identity = WireValueIdentity(row["key"] ?? .null)
      if let index = indexes[identity] {
        analysisRows[index] = row
      } else {
        indexes[identity] = analysisRows.count
        analysisRows.append(row)
      }
    }
    cursor = result["cursor"] ?? .int(0)
    complete = result["complete"]?.bool ?? false
    scanned += number(result["scanned"])
    scanErrors = result["errors"] ?? .null
  }
  var selectedKeys: [WireValue] {
    selected.sorted().compactMap {
      analysisRows.indices.contains($0) ? analysisRows[$0]["key"] : nil
    }
  }
}
struct WireValueIdentity: Hashable {
  let data: Data
  init(_ value: WireValue) {
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.sortedKeys]
    data = (try? encoder.encode(value)) ?? Data()
  }
}

struct RedisOperationsWorkspace: View {
  @ObservedObject var store: WorkbenchStore
  @ObservedObject var tab: WorkTab
  @ObservedObject var state: RedisOperationsState
  init(store: WorkbenchStore, tab: WorkTab) {
    self.store = store
    self.tab = tab
    state = tab.redisOperations
  }
  var body: some View {
    VStack(spacing: 0) {
      HStack {
        Text("Redis · DB" + tab.database).font(.headline)
        Picker("", selection: $state.section) {
          Text(store.t("概览与拓扑", "Overview / topology")).tag("overview")
          Text("Slowlog").tag("slowlog")
          Text(store.t("内存与批量操作", "Memory / batch")).tag("analysis")
        }.labelsHidden().pickerStyle(.segmented).frame(maxWidth: 560)
        Spacer()
        if tab.busy {
          ProgressView().controlSize(.small)
          Button(store.t("中断", "Stop")) { Task { await store.cancel(tab) } }
        }
      }.padding(16).overlay(alignment: .bottom) { Divider() }
      if state.section == "overview" {
        overview
      } else if state.section == "slowlog" {
        slowlog
      } else {
        analysis
      }
    }.task {
      if !state.initialized {
        state.initialized = true
        await loadOverview()
      }
    }
  }
  var overview: some View {
    VStack(alignment: .leading, spacing: 12) {
      HStack {
        Button(store.t("刷新概览", "Refresh overview")) { Task { await loadOverview() } }.buttonStyle(
          SkiffButtonStyle()
        ).disabled(tab.busy)
        Text(store.t("仅点击刷新时读取，不后台轮询。", "Read on refresh only; no background polling.")).font(
          .caption
        ).foregroundStyle(Color.muted)
        Spacer()
      }
      ScrollView {
        VStack(alignment: .leading, spacing: 16) {
          ForEach(fields(state.overview["sections"]).keys.sorted(), id: \.self) { section in
            GroupBox(section.uppercased()) {
              let rows = fields(state.overview["sections"]?[section]).sorted { $0.key < $1.key }
              VStack(alignment: .leading, spacing: 6) {
                ForEach(rows, id: \.key) { field in
                  HStack(alignment: .top) {
                    Text(field.key).font(.system(size: 11, design: .monospaced)).frame(
                      width: 230, alignment: .leading)
                    Text(field.value.displayText).font(.system(size: 11, design: .monospaced))
                      .textSelection(.enabled)
                    Spacer()
                  }
                }
              }.padding(6).frame(maxWidth: .infinity, alignment: .leading)
            }
          }
          errorDetails(state.overview["errors"])
        }
      }.frame(maxWidth: .infinity)
    }.padding(18)
  }
  var slowlog: some View {
    VStack(alignment: .leading, spacing: 10) {
      HStack {
        Button(store.t("读取 Slowlog", "Read Slowlog")) { Task { await loadOverview() } }.buttonStyle(
          SkiffButtonStyle()
        ).disabled(tab.busy)
        Text(
          store.t(
            "最多 100 条；参数可能包含业务数据。", "Up to 100 entries; arguments may contain application data.")
        ).font(.caption).foregroundStyle(Color.muted)
      }
      let records = values(state.overview["slowlog"]).map { fields($0) }
      NativeGrid(
        columns: ["id", "start_time", "duration", "command", "client_address", "client_name"],
        rows: records)
      errorDetails(state.overview["errors"])
    }.padding(18)
  }
  var analysis: some View {
    VStack(spacing: 0) {
      HStack(spacing: 8) {
        TextField(store.t("按字面前缀分析", "Analyze a literal prefix"), text: $state.prefix)
          .textFieldStyle(.roundedBorder).onSubmit { Task { await scan(reset: true) } }
        Button(store.t("开始分析", "Analyze")) { Task { await scan(reset: true) } }.buttonStyle(
          SkiffButtonStyle(primary: true)
        ).disabled(tab.busy)
        Button(store.t("继续扫描", "Continue")) { Task { await scan(reset: false) } }.buttonStyle(
          SkiffButtonStyle()
        ).disabled(
          tab.busy || state.complete || state.analysisRows.isEmpty && state.cursor == .int(0)
            || state.prefix != state.submittedPrefix)
      }.padding(14)
      HStack {
        Text(
          store.t(
            "已扫描 \(state.scanned)，已载入 \(state.analysisRows.count) 个键",
            "\(state.scanned) scanned; \(state.analysisRows.count) loaded keys"))
        Spacer()
        Text(
          state.complete
            ? store.t("本次扫描完成（弱一致）", "Scan complete (weak consistency)")
            : store.t("部分扫描 · 非全部键", "Partial scan · not all keys"))
      }.font(.caption).foregroundStyle(Color.muted).padding(.horizontal, 16)
      NativeGrid(
        columns: ["key", "kind", "memory_bytes", "length", "ttl_ms"], rows: state.analysisRows,
        selectedRow: $state.selectedRow,
        selectedRows: Binding(get: { state.selected }, set: state.setSelection))
      VStack(alignment: .leading, spacing: 10) {
        Text(
          store.t(
            "内存为服务端采样估计；NULL 表示权限或命令不支持，非零字节。",
            "Memory is a server sample estimate. NULL means unavailable, never zero bytes.")
        ).font(.caption).foregroundStyle(Color.muted)
        errorDetails(state.scanErrors)
        HStack {
          Text(store.t("已选 \(state.selected.count) 个键", "\(state.selected.count) selected"))
          Picker("", selection: Binding(get: { state.action }, set: state.setAction)) {
            Text("TTL").tag("ttl")
            Text(store.t("重命名", "Rename")).tag("rename")
            Text(store.t("删除", "Delete")).tag("delete")
          }.labelsHidden().frame(width: 120)
          if state.action == "ttl" {
            Toggle(store.t("永久", "Persist"), isOn: $state.permanent).toggleStyle(.checkbox)
            TextField(store.t("秒", "Seconds"), text: $state.seconds).frame(width: 90)
              .textFieldStyle(.roundedBorder).disabled(state.permanent)
          }
          if state.action == "rename" {
            TextField(
              store.t("目标前缀 + 原键完整名称", "Target prefix + complete original key"),
              text: $state.replacementPrefix
            ).textFieldStyle(.roundedBorder).frame(maxWidth: 260)
          }
          if state.action == "delete" {
            Toggle(store.t("删除前保存恢复快照", "Snapshot before deletion"), isOn: $state.backup)
              .toggleStyle(.checkbox)
          }
          Button(store.t("预览影响", "Preview")) { Task { await preview() } }.buttonStyle(
            SkiffButtonStyle()
          ).disabled(tab.readOnly || tab.busy || state.selected.isEmpty)
          Spacer()
          Button(store.t("导出所选…", "Export selected…")) { export() }.buttonStyle(SkiffButtonStyle())
            .disabled(tab.busy || state.selected.isEmpty)
        }
        if state.plan != .null {
          HStack {
            Text(store.t("预览已冻结目标列表；仅影响所选键。", "Preview freezes selected targets only.")).font(
              .caption)
            Spacer()
            Button(store.t("确认执行…", "Execute…")) { confirmApply() }.buttonStyle(
              SkiffButtonStyle(primary: true)
            ).disabled(tab.busy || tab.readOnly)
          }
          ScrollView(.horizontal) {
            Text(pretty(state.plan)).font(.system(size: 10, design: .monospaced)).textSelection(
              .enabled
            ).frame(maxWidth: .infinity, alignment: .leading)
          }.frame(maxHeight: 110)
        }
        if state.result != .null {
          HStack {
            Text(store.t("执行结果", "Operation result")).font(.headline)
            Spacer()
            if state.result["undo_available"]?.bool == true {
              Button(store.t("预览后补偿…", "Compensate…")) { compensate() }.disabled(
                tab.busy || tab.readOnly)
            }
          }
          let records = values(state.result["items"]).map { fields($0) }
          NativeGrid(columns: ["key", "target", "status", "error"], rows: records).frame(
            height: 120)
          Text(
            store.t(
              "已执行项不会因中断自动回滚；补偿遇并发修改会拒绝覆盖。",
              "Cancellation does not roll back completed items. Compensation refuses concurrent changes."
            )
          ).font(.caption).foregroundStyle(Color.muted)
        }
      }.padding(14).background(Color.sidebar.opacity(0.5))
    }
    .onChange(of: state.seconds) { _, _ in state.plan = .null }
    .onChange(of: state.permanent) { _, _ in state.plan = .null }
    .onChange(of: state.replacementPrefix) { _, _ in state.plan = .null }
    .onChange(of: state.backup) { _, _ in state.plan = .null }
  }
  func errorDetails(_ value: WireValue?) -> some View {
    Group {
      if let value, value != .null, value != .object([:]), value != .array([]) {
        Text(pretty(value)).font(.caption).foregroundStyle(.orange).textSelection(.enabled)
      }
    }
  }
  func loadOverview() async {
    if let result = await store.operation(tab, method: "redis_overview", params: tab.base) {
      state.overview = result
    }
  }
  func scan(reset: Bool) async {
    guard !tab.busy else { return }
    if reset {
      state.submittedPrefix = state.prefix
      state.plan = .null
    }
    guard state.prefix == state.submittedPrefix else { return }
    var params = tab.base
    params["prefix"] = .string(state.submittedPrefix)
    params["limit"] = .int(500)
    params["cursor"] = reset ? .int(0) : state.cursor
    if let result = await store.operation(tab, method: "analyze_redis_keys", params: params) {
      state.acceptAnalysis(result, reset: reset)
    }
  }
  func preview() async {
    do {
      let keys = state.selectedKeys
      var options: [String: WireValue] = [:]
      if state.action == "ttl" {
        if state.permanent {
          options["seconds"] = .null
        } else {
          guard let seconds = Int64(state.seconds), (1...2_147_483_647).contains(seconds) else {
            throw RPCError.remote(store.t("TTL 需要正整数秒。", "TTL must be a positive integer."))
          }
          options["seconds"] = .int(seconds)
        }
      }
      if state.action == "rename" {
        guard !state.replacementPrefix.isEmpty else {
          throw RPCError.remote(store.t("请输入目标前缀。", "Enter a target prefix."))
        }
        options["targets"] = .array(
          keys.map { key in
            .array([key, redisPrefixedKey(prefix: state.replacementPrefix, key: key)])
          })
      }
      if state.action == "delete" { options["backup"] = .bool(state.backup) }
      let params = tab.base.merging([
        "keys": .array(keys), "action": .string(state.action), "options": .object(options),
      ]) { _, new in new }
      if let result = await store.operation(tab, method: "preview_redis_batch", params: params) {
        state.plan = result
      }
    } catch { store.report(error) }
  }
  func confirmApply() {
    let alert = NSAlert()
    alert.messageText = store.t("执行预览中的批量操作？", "Execute the previewed batch?")
    alert.informativeText = store.t(
      "只影响预览中的键，可能部分完成。删除未启用快照时无法恢复。",
      "Only previewed keys are affected. Operations can partially complete. Deletion without a snapshot cannot be restored."
    )
    alert.addButton(withTitle: store.t("执行", "Execute"))
    alert.addButton(withTitle: store.t("取消", "Cancel"))
    guard alert.runModal() == .alertFirstButtonReturn else { return }
    Task {
      let plan = state.plan
      state.plan = .null
      if let result = await store.operation(
        tab, method: "apply_redis_batch",
        params: tab.base.merging(["plan_id": plan["plan_id"] ?? .null]) { _, new in new })
      {
        state.result = result
      }
    }
  }
  func compensate() {
    let alert = NSAlert()
    alert.messageText = store.t("补偿已完成的批量操作？", "Compensate completed batch items?")
    alert.informativeText = store.t(
      "原值与到期时间可核实时恢复，否则逐项报告冲突；不会覆盖他人的修改。",
      "Restore only verified values and original deadlines. Conflicts are reported without overwriting other changes."
    )
    alert.addButton(withTitle: store.t("执行补偿", "Compensate"))
    alert.addButton(withTitle: store.t("取消", "Cancel"))
    guard alert.runModal() == .alertFirstButtonReturn else { return }
    Task {
      if let result = await store.operation(
        tab, method: "compensate_redis_batch",
        params: tab.base.merging(["operation_id": state.result["operation_id"] ?? .null]) {
          _, new in new
        })
      {
        state.result = result
      }
    }
  }
  func export() {
    let panel = NSSavePanel()
    panel.nameFieldStringValue = "redis-snapshot.ndjson"
    guard panel.runModal() == .OK, let url = panel.url else { return }
    let keys = state.selectedKeys
    Task {
      if let result = await store.operation(
        tab, method: "export_redis_keys",
        params: tab.base.merging(["keys": .array(keys), "destination": .string(url.path)]) {
          _, new in new
        })
      {
        state.result = result
      }
    }
  }
}
func redisPrefixedKey(prefix: String, key: WireValue) -> WireValue {
  if key["$type"]?.string == "bytes", let data = Data(base64Encoded: text(key["value"])) {
    return .object([
      "$type": .string("bytes"), "value": .string((Data(prefix.utf8) + data).base64EncodedString()),
    ])
  }
  return .string(prefix + key.displayText)
}
