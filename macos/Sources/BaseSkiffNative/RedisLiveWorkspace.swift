import AppKit
import SwiftUI

@MainActor final class RedisLiveState: ObservableObject {
  @Published var section = "topology"
  @Published var topology: WireValue = .null
  @Published var channels = ""
  @Published var patterns = ""
  @Published var sessionID: String? {
    didSet { if let sessionID { lastSessionID = sessionID } }
  }
  @Published private(set) var lastSessionID: String?
  @Published var sessionState = "idle"
  @Published var messages: [[String: WireValue]] = []
  @Published var paused = false
  @Published var serverDropped = 0
  @Published var localDropped = 0
  @Published var buffered = 0
  @Published var error = ""
  @Published var publishChannel = ""
  @Published var publishMessage = ""
  @Published var publishStatus = ""
  @Published var streamKey = ""
  @Published var streamOperation = "range"
  @Published var startID = "-"
  @Published var endID = "+"
  @Published var count = "100"
  @Published var group = ""
  @Published var consumer = ""
  @Published var messageIDs = ""
  @Published var minimumIdle = "60000"
  @Published var maxLength = "1000"
  @Published var fieldName = ""
  @Published var fieldValue = ""
  @Published var groupStartID = "$"
  @Published var makeStream = false
  @Published var streamResult: WireValue = .null
  var maximumMessages = 1000
  var maximumMessageBytes = 16 * 1024 * 1024
  private var messageSizes: [Int] = []
  private var pollingTask: Task<Void, Never>?
  var active: Bool { sessionID != nil }
  var streamWrites: Bool {
    ["add", "delete", "trim", "ack", "claim", "groupcreate", "groupdelete"].contains(streamOperation)
  }
  func workerLost(_ message: String) {
    let wasActive = active
    sessionID = nil
    lastSessionID = nil
    pollingTask?.cancel()
    pollingTask = nil
    buffered = 0
    if wasActive {
      sessionState = "disconnected"
      error = message
    }
  }
  func acceptPoll(_ result: WireValue, session: String) {
    guard sessionID == session else { return }
    sessionState = text(result["state"], "subscribed")
    serverDropped = number(result["dropped"])
    buffered = number(result["buffered"])
    error = text(result["error"])
    if messageSizes.count != messages.count { messageSizes = messages.map { (try? JSONEncoder().encode(WireValue.object($0)).count) ?? 0 } }
    let incoming = values(result["messages"]).map { fields($0) }
    messages.append(contentsOf: incoming)
    messageSizes.append(contentsOf: incoming.map { (try? JSONEncoder().encode(WireValue.object($0)).count) ?? 0 })
    var retainedBytes = messageSizes.reduce(0, +)
    var remove = 0
    while remove < messages.count && (messages.count - remove > maximumMessages || retainedBytes > maximumMessageBytes) {
      retainedBytes -= messageSizes[remove]
      remove += 1
    }
    if remove > 0 { localDropped += remove; messages.removeFirst(remove); messageSizes.removeFirst(remove) }
    if ["stopped", "failed"].contains(sessionState) { sessionID = nil }
  }
  func beginPolling(store: WorkbenchStore, tab: WorkTab) {
    pollingTask?.cancel()
    guard let identifier = sessionID else { return }
    pollingTask = Task { [weak self, weak store, weak tab] in
      while !Task.isCancelled {
        guard let self, let store, let tab, tab.alive, self.sessionID == identifier else { return }
        if !self.paused {
          do {
            let result = try await store.rpc.call("redis_poll", params: [
              "session_id": .string(identifier), "limit": .int(100), "timeout": .int(0),
            ])
            self.acceptPoll(result, session: identifier)
          } catch {
            guard self.sessionID == identifier else { return }
            self.error = error.localizedDescription
            self.sessionState = "disconnected"
            return
          }
        }
        try? await Task.sleep(for: .milliseconds(500))
      }
    }
  }
  @discardableResult func stop(store: WorkbenchStore) async -> Bool {
    guard let identifier = sessionID else { return true }
    do {
      let result = try await store.rpc.call("redis_stop", params: ["session_id": .string(identifier)])
      guard sessionID == identifier else { return !active }
      sessionState = text(result["state"])
      error = text(result["error"])
      if ["stopped", "failed"].contains(sessionState) {
        sessionID = nil
        pollingTask?.cancel()
        return true
      }
    } catch { self.error = error.localizedDescription }
    return false
  }
  static func names(_ draft: String) -> [WireValue] {
    draft.components(separatedBy: .newlines).filter { !$0.isEmpty }.map { .string($0) }
  }
  func streamArguments() throws -> [String: WireValue] {
    func integer(_ value: String, _ label: String, minimum: Int64 = 0, maximum: Int64 = 2_147_483_647) throws -> WireValue {
      guard let result = Int64(value), (minimum...maximum).contains(result) else {
        throw RPCError.remote("\(label): \(minimum)…\(maximum)")
      }
      return .int(result)
    }
    func required(_ value: String, _ label: String) throws -> WireValue {
      guard !value.isEmpty else { throw RPCError.remote("\(label) required / 必填") }
      return .string(value)
    }
    func ids() throws -> WireValue {
      let identifiers = messageIDs.split(whereSeparator: { $0.isWhitespace || $0 == "," }).map(String.init)
      guard !identifiers.isEmpty, identifiers.count <= 1000 else { throw RPCError.remote("Message IDs: 1…1000 / 消息 ID 必填") }
      return .array(identifiers.map { .string($0) })
    }
    switch streamOperation {
    case "range": return ["min": .string(startID), "max": .string(endID), "count": try integer(count, "Count", minimum: 1, maximum: 1000)]
    case "info", "groups": return [:]
    case "consumers", "pending": return ["group": try required(group, "Group")]
    case "add":
      _ = try required(fieldName, "Field")
      return ["fields": .userObject([fieldName: .string(fieldValue)])]
    case "delete": return ["ids": try ids()]
    case "trim": return ["maxlen": try integer(maxLength, "Maximum length"), "approximate": .bool(false)]
    case "ack": return ["group": try required(group, "Group"), "ids": try ids()]
    case "claim": return ["group": try required(group, "Group"), "consumer": try required(consumer, "Consumer"), "ids": try ids(), "min_idle_ms": try integer(minimumIdle, "Minimum idle ms")]
    case "groupcreate": return ["group": try required(group, "Group"), "id": .string(groupStartID), "mkstream": .bool(makeStream)]
    case "groupdelete": return ["group": try required(group, "Group")]
    default: throw RPCError.remote("Unsupported Stream operation / 不支持的操作")
    }
  }
}

struct RedisLiveWorkspace: View {
  @ObservedObject var store: WorkbenchStore
  @ObservedObject var tab: WorkTab
  @ObservedObject var state: RedisLiveState
  init(store: WorkbenchStore, tab: WorkTab) {
    self.store = store
    self.tab = tab
    state = tab.redisLive
  }
  var body: some View {
    VStack(spacing: 0) {
      HStack {
        Text("Redis · DB" + tab.database).font(.headline)
        Picker("", selection: $state.section) {
          Text(store.t("拓扑", "Topology")).tag("topology")
          Text("Pub/Sub").tag("pubsub")
          Text("Stream").tag("stream")
        }.labelsHidden().pickerStyle(.segmented).frame(maxWidth: 420)
        Spacer()
        if tab.busy { ProgressView().controlSize(.small) }
      }.padding(16)
      Divider()
      if state.section == "topology" { topology }
      else if state.section == "pubsub" { pubsub }
      else { stream }
    }
  }
  var topology: some View {
    VStack(alignment: .leading, spacing: 12) {
      HStack {
        Button(store.t("读取拓扑", "Read topology")) {
          Task {
            if let result = await store.operation(tab, method: "redis_topology", params: tab.base) { state.topology = result }
          }
        }.buttonStyle(SkiffButtonStyle()).disabled(tab.busy)
        Text(store.t("仅手动读取；节点不可达或权限不足会单独显示。", "Read on request; node and permission failures are reported separately.")).font(.caption).foregroundStyle(Color.muted)
      }
      ScrollView([.horizontal, .vertical]) {
        Text(pretty(state.topology)).font(.system(size: 11, design: .monospaced)).textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
      }
    }.padding(18)
  }
  var pubsub: some View {
    VStack(alignment: .leading, spacing: 12) {
      HStack(alignment: .top) {
        VStack(alignment: .leading) {
          Text(store.t("频道（每行一个，保留空格）", "Channels (one per line; spaces preserved)"))
          TextEditor(text: $state.channels).font(.system(size: 11, design: .monospaced)).frame(height: 55).overlay(RoundedRectangle(cornerRadius: 5).stroke(Color.gray.opacity(0.3)))
        }
        VStack(alignment: .leading) {
          Text(store.t("模式（每行一个）", "Patterns (one per line)"))
          TextEditor(text: $state.patterns).font(.system(size: 11, design: .monospaced)).frame(height: 55).overlay(RoundedRectangle(cornerRadius: 5).stroke(Color.gray.opacity(0.3)))
        }
      }.disabled(state.active)
      HStack {
        Button(store.t("订阅", "Subscribe")) { Task { await subscribe() } }.buttonStyle(SkiffButtonStyle(primary: true)).disabled(state.active || tab.busy)
        Button(store.t("停止订阅", "Stop")) { Task { await state.stop(store: store) } }.buttonStyle(SkiffButtonStyle()).disabled(!state.active)
        Toggle(store.t("暂停显示", "Pause display"), isOn: $state.paused).toggleStyle(.checkbox)
        Text(state.sessionState).font(.caption)
        Spacer()
        Button(store.t("导出保留消息…", "Export retained messages…")) { exportMessages() }.disabled(state.sessionID == nil && state.lastSessionID == nil)
      }
      Text(store.t("服务端持续推送；暂停时缓冲区满会丢弃旧消息。导出保留最近收到的消息，省略数量写入导出文件。", "The server keeps publishing while display is paused; a full buffer drops old messages. Export keeps recent received messages and records omitted counts.")).font(.caption).foregroundStyle(Color.muted)
      NativeGrid(columns: ["received_at_ms", "type", "channel", "pattern", "data"], rows: state.messages)
      HStack {
        Text(store.t("保留 \(state.messages.count) · 缓冲 \(state.buffered) · 丢弃 \(state.serverDropped + state.localDropped)", "Retained \(state.messages.count) · buffered \(state.buffered) · dropped \(state.serverDropped + state.localDropped)")).font(.caption).foregroundStyle(Color.muted)
        Spacer()
      }
      HStack {
        TextField(store.t("发布频道", "Publish channel"), text: $state.publishChannel).frame(maxWidth: 220)
        TextField(store.t("消息原文", "Message text"), text: $state.publishMessage)
        Button(store.t("发布…", "Publish…")) { confirmPublish() }.buttonStyle(SkiffButtonStyle()).disabled(tab.readOnly || tab.busy)
      }.textFieldStyle(.roundedBorder)
      if !state.publishStatus.isEmpty { Text(state.publishStatus).font(.caption) }
      if !state.error.isEmpty { Text(state.error).foregroundStyle(.red).textSelection(.enabled) }
    }.padding(16)
  }
  var stream: some View {
    VStack(alignment: .leading, spacing: 12) {
      HStack {
        TextField(store.t("Stream 原始键名", "Stream key"), text: $state.streamKey).textFieldStyle(.roundedBorder)
        Picker(store.t("操作", "Operation"), selection: $state.streamOperation) {
          ForEach(["range", "info", "groups", "consumers", "pending", "add", "delete", "trim", "ack", "claim", "groupcreate", "groupdelete"], id: \.self) { operation in
            Text(operationLabel(operation)).tag(operation)
          }
        }.frame(width: 220)
        Button(state.streamWrites ? store.t("执行修改…", "Apply change…") : store.t("读取", "Read")) { executeStream() }.buttonStyle(SkiffButtonStyle(primary: true)).disabled(tab.busy || state.streamWrites && tab.readOnly)
      }
      streamFields
      Text(store.t("读取不会自动确认消息；ACK、Claim、修剪及组操作仅在确认后执行。", "Reads never acknowledge messages. ACK, Claim, trimming and group changes require confirmation.")).font(.caption).foregroundStyle(Color.muted)
      ScrollView([.horizontal, .vertical]) {
        Text(pretty(state.streamResult)).font(.system(size: 11, design: .monospaced)).textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
      }
    }.padding(18)
  }
  @ViewBuilder var streamFields: some View {
    if state.streamOperation == "range" {
      HStack { entry("Start ID", $state.startID); entry("End ID", $state.endID); entry(store.t("条数", "Count"), $state.count) }
    }
    if ["consumers", "pending", "ack", "claim", "groupcreate", "groupdelete"].contains(state.streamOperation) { entry(store.t("消费组", "Consumer group"), $state.group) }
    if state.streamOperation == "claim" { HStack { entry(store.t("消费者", "Consumer"), $state.consumer); entry(store.t("最短空闲毫秒", "Minimum idle ms"), $state.minimumIdle) } }
    if ["delete", "ack", "claim"].contains(state.streamOperation) { entry(store.t("消息 ID（空格或逗号分隔）", "Message IDs (space or comma separated)"), $state.messageIDs) }
    if state.streamOperation == "trim" { entry(store.t("最大长度（精确修剪）", "Maximum length (exact trim)"), $state.maxLength) }
    if state.streamOperation == "add" { HStack { entry(store.t("字段", "Field"), $state.fieldName); entry(store.t("原始文本值", "Text value"), $state.fieldValue) } }
    if state.streamOperation == "groupcreate" { HStack { entry("Start ID", $state.groupStartID); Toggle(store.t("不存在时创建 Stream", "Create Stream if missing"), isOn: $state.makeStream).toggleStyle(.checkbox) } }
  }
  func entry(_ label: String, _ binding: Binding<String>) -> some View {
    HStack { Text(label).font(.caption); TextField(label, text: binding).textFieldStyle(.roundedBorder) }
  }
  func operationLabel(_ operation: String) -> String {
    switch operation {
    case "range": return store.t("分页消息", "Messages")
    case "info": return store.t("信息", "Info")
    case "groups": return store.t("消费组", "Groups")
    case "consumers": return store.t("消费者", "Consumers")
    case "pending": return "Pending"
    case "add": return store.t("添加消息", "Add message")
    case "delete": return store.t("删除消息", "Delete messages")
    case "trim": return store.t("修剪", "Trim")
    case "ack": return "ACK"
    case "claim": return "Claim"
    case "groupcreate": return store.t("创建消费组", "Create group")
    default: return store.t("删除消费组", "Delete group")
    }
  }
  func subscribe() async {
    var params = tab.base
    params["channels"] = .array(RedisLiveState.names(state.channels))
    params["patterns"] = .array(RedisLiveState.names(state.patterns))
    if let result = await store.operation(tab, method: "redis_subscribe", params: params), let identifier = result["session_id"]?.string {
      state.messages = []; state.localDropped = 0; state.serverDropped = 0; state.error = ""
      state.sessionID = identifier; state.sessionState = text(result["state"], "subscribed")
      state.beginPolling(store: store, tab: tab)
    }
  }
  func confirmation(_ title: String, detail: String) -> Bool {
    let alert = NSAlert()
    alert.messageText = title; alert.informativeText = detail
    alert.addButton(withTitle: store.t("执行", "Execute")); alert.addButton(withTitle: store.t("取消", "Cancel"))
    return alert.runModal() == .alertFirstButtonReturn
  }
  func confirmPublish() {
    guard !tab.readOnly, confirmation(store.t("发布消息？", "Publish message?"), detail: state.publishChannel) else { return }
    let params = tab.base.merging(["channel": .string(state.publishChannel), "message": .string(state.publishMessage)]) { _, new in new }
    Task {
      if let result = await store.operation(tab, method: "redis_publish", params: params) {
        state.publishStatus = store.t("已送达 \(number(result["receivers"])) 个订阅者", "Delivered to \(number(result["receivers"])) subscribers")
      }
    }
  }
  func executeStream() {
    do {
      let args = try state.streamArguments()
      let operation = state.streamOperation
      if state.streamWrites && (tab.readOnly || !confirmation(store.t("修改 Stream？", "Modify Stream?"), detail: state.streamKey + " · " + operationLabel(operation))) { return }
      let params = tab.base.merging(["key": .string(state.streamKey), "operation": .string(operation), "args": .object(args)]) { _, new in new }
      Task { if let result = await store.operation(tab, method: "redis_stream", params: params) { state.streamResult = result } }
    } catch { store.report(error) }
  }
  func exportMessages() {
    guard let identifier = state.sessionID ?? state.lastSessionID else { return }
    let panel = NSSavePanel(); panel.nameFieldStringValue = "redis-messages.ndjson"
    guard panel.runModal() == .OK, let destination = panel.url else { return }
    Task {
      _ = await store.operation(tab, method: "redis_export_messages", params: ["session_id": .string(identifier), "destination": .string(destination.path)])
    }
  }
}
