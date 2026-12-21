import AppKit
import SwiftUI

struct PrivacySettings {
  var startup = false
  var crashes = false
}

extension WorkbenchStore {
  func privacySettings() async throws -> PrivacySettings {
    let response = try await rpc.call("telemetry_settings", timeout: 5)
    guard let startup = response["startup"]?.bool, let crashes = response["crashes"]?.bool else {
      throw RPCError.protocolError("Invalid reporting preferences")
    }
    NativeFaults.configure(response)
    return PrivacySettings(startup: startup, crashes: crashes)
  }

  func savePrivacy(_ settings: PrivacySettings) async throws {
    let response = try await rpc.call(
      "telemetry_configure",
      params: ["startup": .bool(settings.startup), "crashes": .bool(settings.crashes)], timeout: 5)
    NativeFaults.configure(response)
    guard response["startup"]?.bool == settings.startup, response["crashes"]?.bool == settings.crashes
    else { throw RPCError.protocolError("Reporting preferences were not saved") }
  }
}

/// The exception handler only creates an empty file. The worker imports its time on next launch.
enum NativeFaults {
  private static let lock = NSLock()
  private static var exceptionPath: String?
  private static var workerPath: String?
  private static let previous = NSGetUncaughtExceptionHandler()
  private static let install: Void = {
    _ = previous
    NSSetUncaughtExceptionHandler { exception in
      if NativeFaults.lock.try() {
        NativeFaults.mark(NativeFaults.exceptionPath)
        NativeFaults.lock.unlock()
      }
      NativeFaults.previous?(exception)
    }
  }()

  static func configure(_ response: WireValue?) {
    let prefix = response?["crashes"]?.bool == true ? response?["marker"]?.string : nil
    lock.withLock {
      exceptionPath = prefix.map { $0 + ".exception" }
      workerPath = prefix.map { $0 + ".worker" }
      if prefix != nil { _ = install }
    }
  }

  static func recordWorkerLoss() {
    lock.withLock {
      mark(workerPath)
      workerPath = nil
      exceptionPath = nil
    }
  }

  private static func mark(_ path: String?) {
    guard let path else { return }
    let file = open(path, O_CREAT | O_EXCL | O_WRONLY, S_IRUSR | S_IWUSR)
    if file >= 0 { close(file) }
  }
}

struct PrivacyView: View {
  @ObservedObject var store: WorkbenchStore
  @Environment(\.dismiss) private var dismiss
  @State private var options = PrivacySettings()
  @State private var loaded = false
  @State private var saving = false
  @State private var error = ""

  var body: some View {
    VStack(alignment: .leading, spacing: 16) {
      Text(store.t("隐私与诊断", "Privacy and diagnostics")).font(.title2.bold())
      VStack(alignment: .leading, spacing: 8) {
        Toggle(store.t("分享启动统计", "Share startup statistics"), isOn: $options.startup)
        detail(
          "从下次成功启动起统计安装量、启动次数和活跃情况。启动明细保留 30 天，安装和每日活跃记录长期保留。",
          "Count installations, launches and activity from the next successful launch. Launch details are kept for 30 days. Installation and daily activity records are retained long term.")
        Divider().padding(.vertical, 4)
        Toggle(store.t("分享崩溃与异常报告", "Share crash and error reports"), isOn: $options.crashes)
        detail(
          "帮助定位故障，发送严重程度、异常类别、应用代码位置和运行时版本。待发报告在本机最多保留 7 天，服务端明细保留 30 天，问题汇总长期保留。",
          "Help diagnose failures with severity, error category, app code locations and runtime version. Pending reports are kept locally for up to 7 days. The server keeps details for 30 days and issue totals long term.")
      }.disabled(!loaded || saving)
      detail(
        "开启的项目会向 api.feiwenchao.com 发送随机安装和事件编号、时间、应用版本、系统版本和处理器架构。统计与诊断会排除 SQL、查询结果、路径和凭据。",
        "Enabled reports send random installation and event IDs, time, app and OS versions and architecture to api.feiwenchao.com. These reports exclude SQL, results, paths and credentials.")
      detail(
        "两端共用同一数据目录时共享设置。随时在此取消勾选并保存，即可停止对应上报并清除待发记录。",
        "Both editions share these choices. Uncheck and save here at any time to stop reporting and clear pending events.")
      if !error.isEmpty { Text(error).foregroundStyle(.red) }
      HStack {
        Spacer()
        Button(store.t("取消", "Cancel")) { dismiss() }.keyboardShortcut(.cancelAction)
          .disabled(saving)
        Button(store.t("保存", "Save")) {
          saving = true
          Task {
            defer { saving = false }
            do {
              try await store.savePrivacy(options)
              dismiss()
            } catch {
              self.error = store.t("无法保存隐私设置，请检查本地存储并重试。",
                                   "Could not save privacy settings. Check local storage and try again.")
            }
          }
        }.keyboardShortcut(.defaultAction).disabled(!loaded || saving || !store.connected)
      }
    }.padding(24).frame(width: 520).interactiveDismissDisabled(saving)
      .task {
        do {
          options = try await store.privacySettings()
          loaded = true
        } catch {
          self.error = store.t("无法读取隐私设置，请稍后重试。",
                               "Could not read privacy settings. Try again later.")
        }
      }
  }

  private func detail(_ zh: String, _ en: String) -> some View {
    Text(store.t(zh, en)).font(.callout).foregroundStyle(.secondary)
      .fixedSize(horizontal: false, vertical: true)
  }
}
