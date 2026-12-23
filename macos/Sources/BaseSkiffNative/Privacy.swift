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
          "应用启动成功后自动上报，用于统计安装量、启动次数和活跃情况。",
          "BaseSkiff automatically reports successful launches to measure installs and activity.")
        Divider().padding(.vertical, 4)
        Toggle(store.t("允许自动发送崩溃与异常报告", "Automatically send crash and error reports"),
               isOn: $options.crashes).disabled(original == nil || saving)
        detail(
          "开启后会补发本机近 7 天的脱敏报告。关闭并保存会清除待发报告，30 天内不再询问。",
          "Enabling sends pending reports from the last 7 days. Turning it off and saving clears pending reports and pauses prompts for 30 days.")
        detail(
          "统计和诊断不含 SQL、查询结果、路径或凭据。",
          "Statistics and diagnostics exclude SQL, results, paths and credentials.")
      }
      DisclosureGroup(store.t("数据与保留期限", "Data and retention")) {
        VStack(alignment: .leading, spacing: 10) {
          detail(
            "统计和诊断会向 api.feiwenchao.com 发送随机安装和事件编号、时间、应用和系统版本、处理器架构。诊断还包含严重程度、异常类型、应用代码位置和运行时版本。",
            "Statistics and diagnostics send random installation and event IDs, time, app and OS versions and architecture to api.feiwenchao.com. Diagnostics also include severity, error type, app code locations and runtime version.")
          detail(
            "本机暂存报告最多 7 天，共用数据目录的客户端共享此设置。服务端保留启动和诊断明细 30 天，长期保留安装记录、每日活跃记录和问题汇总。",
            "Reports stay on this device for up to 7 days. Clients using the same data folder share this setting. The server keeps launch and diagnostic details for 30 days and retains installation records, daily activity and issue totals long term.")
          detail(
            "反馈提交至 api.feiwenchao.com，邮箱仅用于联系。截图直传至 BaseSkiff 私有存储，仅发布后的 WebP 可通过链接查看。反馈和截图保留 90 天，已保存的副本无法收回。",
            "Feedback goes to api.feiwenchao.com. Email is for follow-up only. Screenshots go directly to private BaseSkiff storage. Anyone with the link can view the published WebP. Feedback and screenshots are kept for 90 days. Saved copies cannot be recalled.")
        }.padding(.top, 6)
      }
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
