import AppKit
import SwiftUI

struct PrivacySettings {
  var crashes = false
}

extension WorkbenchStore {
  func privacySettings() async throws -> PrivacySettings {
    let response = try await rpc.call("telemetry_settings", timeout: 5)
    guard let crashes = response["crashes"]?.bool else {
      throw RPCError.protocolError("Invalid reporting preferences")
    }
    NativeFaults.configure(response)
    return PrivacySettings(crashes: crashes)
  }

  func savePrivacy(_ settings: PrivacySettings) async throws {
    let response = try await rpc.call(
      "telemetry_configure", params: ["crashes": .bool(settings.crashes)], timeout: 5)
    NativeFaults.configure(response)
    guard response["crashes"]?.bool == settings.crashes
    else { throw RPCError.protocolError("Reporting preferences were not saved") }
  }

  func respondToCrashPrompt(allow: Bool) async {
    showingCrashConsent = false
    do {
      try await savePrivacy(PrivacySettings(crashes: allow))
    } catch {
      self.error = t("无法保存选择，请在「隐私与诊断」中重试。",
                     "Could not save your choice. Try again in Privacy and diagnostics.")
    }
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
    let prefix = response?["marker"]?.string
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
  @State private var original: Bool?
  @State private var saving = false
  @State private var error = ""

  var body: some View {
    VStack(alignment: .leading, spacing: 16) {
      Text(store.t("隐私与诊断", "Privacy and diagnostics")).font(.title2.bold())
      VStack(alignment: .leading, spacing: 8) {
        Text(store.t("启动统计", "Startup statistics")).font(.headline)
        detail(
          "每次成功启动时自动上报，用于统计安装量、启动次数和活跃情况。启动明细保留 30 天，安装和每日活跃记录长期保留。",
          "Successful launches are reported automatically to count installations, launches and activity. Launch details are kept for 30 days. Installation and daily activity records are retained long term.")
        Divider().padding(.vertical, 4)
        Toggle(store.t("允许自动发送崩溃与异常报告", "Automatically send crash and error reports"),
               isOn: $options.crashes).disabled(original == nil || saving)
        detail(
          "本机最多暂存 7 天的脱敏报告。允许后会补发有效报告，包含严重程度、异常类型、应用代码位置和运行时版本。服务端保留明细 30 天，长期保留问题汇总。",
          "Sanitized reports stay on this device for up to 7 days. Allowing sends pending reports with severity, error type, app code locations and runtime version. The server keeps details for 30 days and issue totals long term.")
        detail(
          "关闭并保存会清除当前待发报告，30 天内不再询问。你可以随时重新允许。两端共用同一数据目录时共享此选择。",
          "Turn off and save to clear pending reports and pause prompts for 30 days. You can allow sending anytime. Both editions share this choice in the same data directory.")
      }
      detail(
        "统计与诊断会向 api.feiwenchao.com 发送随机安装和事件编号、时间、应用版本、系统版本和处理器架构。报告会排除 SQL、查询结果、路径和凭据。",
        "Reports send random installation and event IDs, time, app and OS versions and architecture to api.feiwenchao.com. These reports exclude SQL, results, paths and credentials.")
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
        }.keyboardShortcut(.defaultAction)
          .disabled(original == nil || original == options.crashes || saving || !store.connected)
      }
    }.padding(24).frame(width: 520).interactiveDismissDisabled(saving)
      .task {
        do {
          options = try await store.privacySettings()
          original = options.crashes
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
