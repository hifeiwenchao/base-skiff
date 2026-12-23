import AppKit
import SwiftUI
import UniformTypeIdentifiers

@MainActor final class FeedbackComposer: ObservableObject {
  struct Screenshot: Identifiable {
    let id = UUID()
    let thumbnail: NSImage
    let selection: WireValue
  }

  @Published var content = ""
  @Published var email = ""
  @Published var confirmed = false
  @Published private(set) var images: [Screenshot] = []
  @Published private(set) var busy = false
  @Published private(set) var message = ""
  @Published private(set) var receipt = ""
  @Published private var submission: WireValue?
  @Published private var conflict = false
  private let requestID = UUID().uuidString.lowercased()

  var locked: Bool { submission != nil || conflict }
  var canSend: Bool {
    !busy && !conflict && receipt.isEmpty && content.unicodeScalars.count <= 2000
      && (!content.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || !images.isEmpty)
      && (images.isEmpty || confirmed)
  }

  func add(_ url: URL, using rpc: RPCClient, language: String) async {
    guard !busy, !locked, images.count < 3 else { return }
    busy = true
    defer { busy = false }
    message = ""
    do {
      let result = try await rpc.call("feedback_preview", params: ["path": .string(url.path)])
      if failed(result, language: language) { return }
      guard let digest = result["digest"]?.string,
        let encoded = result["thumbnail"]?["value"]?.string,
        let data = Data(base64Encoded: encoded), let thumbnail = NSImage(data: data)
      else { throw CocoaError(.coderInvalidValue) }
      let selection = WireValue.object(["path": .string(url.path), "digest": .string(digest)])
      images.append(Screenshot(thumbnail: thumbnail, selection: selection))
      confirmed = false
    } catch {
      message = label("无法生成截图预览，请重新选择。", "Could not preview this image. Choose another file.", language)
    }
  }

  func remove(_ image: Screenshot) {
    guard !busy, !locked else { return }
    images.removeAll { $0.id == image.id }
    confirmed = false
    message = ""
  }

  func send(using rpc: RPCClient, language: String) async {
    guard canSend else { return }
    busy = true
    defer { busy = false }
    message = ""
    do {
      if submission == nil {
        let prepared = try await rpc.call(
          "feedback_prepare",
          params: [
            "request_id": .string(requestID),
            "content": .string(content), "email": .string(email),
            "screenshots": .array(images.map(\.selection)), "confirmed": .bool(confirmed),
          ])
        if failed(prepared, language: language) { return }
        submission = prepared["submission"]
      }
      // Keep the immutable request across timeouts and even a local worker restart.
      guard let submission else { throw CocoaError(.coderInvalidValue) }
      try Task.checkCancellation()
      // The worker may make three 60-second image submissions, with backoff.
      let response = try await rpc.call("feedback_submit", params: ["submission": submission],
                                        timeout: submission["upload_ids"] == nil ? 120 : 240)
      if failed(response, language: language) { return }
      guard let id = response["feedback_id"]?.string, UUID(uuidString: id) != nil else {
        throw CocoaError(.coderInvalidValue)
      }
      receipt = id
    } catch {
      message = label("尚未收到回执，请重试。", "No receipt yet. Please retry.", language)
    }
  }

  private func failed(_ result: WireValue, language: String) -> Bool {
    guard let code = result["error"]?.string else { return false }
    message = label(text(result["zh"]), text(result["en"]), language)
    conflict = code == "conflict"
    if result["locked"]?.bool == false { submission = nil }
    return true
  }
}

struct FeedbackView: View {
  @ObservedObject var store: WorkbenchStore
  @StateObject private var draft = FeedbackComposer()
  @Environment(\.dismiss) private var dismiss
  @State private var task: Task<Void, Never>?

  var body: some View {
    VStack(alignment: .leading, spacing: 16) {
      if draft.receipt.isEmpty {
        Text(store.t("意见反馈", "Send feedback")).font(.title2.bold())
        form.disabled(draft.busy || draft.locked)
        if !draft.message.isEmpty {
          Text(draft.message).foregroundStyle(.red).fixedSize(horizontal: false, vertical: true)
        }
      } else {
        Text(store.t("已收到反馈", "Feedback received")).font(.title2.bold())
        HStack {
          Text(draft.receipt).textSelection(.enabled).font(.system(.body, design: .monospaced))
          Spacer()
          Button(store.t("复制回执号", "Copy receipt")) {
            NSPasteboard.general.clearContents()
            NSPasteboard.general.setString(draft.receipt, forType: .string)
          }
        }
      }
      actions
    }.padding(24).frame(width: 520)
      .onDisappear { task?.cancel() }
  }

  private var screenshotLimits: String {
    store.t("最多 3 张静态 PNG、JPEG 或 WebP，每张不超过 5 MiB。",
            "Up to 3 still PNG, JPEG or WebP images, 5 MiB each.")
  }

  private var form: some View {
    VStack(alignment: .leading, spacing: 12) {
      TextEditor(text: $draft.content).frame(height: 120).padding(6)
        .background(.white, in: RoundedRectangle(cornerRadius: 6))
        .overlay(RoundedRectangle(cornerRadius: 6).stroke(Color.line))
        .overlay(alignment: .topLeading) {
          if draft.content.isEmpty {
            Text(store.t("描述问题或建议…", "Describe a problem or suggestion…"))
              .foregroundStyle(Color(nsColor: .placeholderTextColor))
              .padding(.leading, 11).padding(.top, 6)
              .allowsHitTesting(false).accessibilityHidden(true)
          }
        }
        .accessibilityLabel(store.t("反馈内容", "Feedback"))
      HStack {
        let progress = draft.images.isEmpty ? "" : " (\(draft.images.count)/3)"
        Button(store.t("添加截图", "Add screenshot") + progress + "…", action: chooseImage)
          .disabled(draft.images.count >= 3).help(screenshotLimits)
        Spacer()
        if !draft.content.isEmpty {
          let count = draft.content.unicodeScalars.count
          Text("\(count) / 2000").monospacedDigit()
            .foregroundStyle(count > 2000 ? Color.red : Color.secondary)
        }
      }
      if !draft.images.isEmpty {
        HStack(spacing: 16) {
          ForEach(draft.images) { image in
            VStack {
              Image(nsImage: image.thumbnail).resizable().scaledToFit().frame(width: 120, height: 68)
              Button(store.t("移除", "Remove")) { draft.remove(image) }
            }
          }
        }
        Text(store.t(
          "任何持有链接的人都能查看和保存已发布的截图。请先遮挡敏感信息。",
          "Anyone with the link can view and save published screenshots. Hide sensitive information first."
        )).fixedSize(horizontal: false, vertical: true)
        Toggle(store.t("我已检查截图，同意公开展示", "I agree to share these screenshots publicly"),
               isOn: $draft.confirmed)
      }
      TextField(store.t("联系邮箱（选填）", "Email for follow-up (optional)"), text: $draft.email)
        .textFieldStyle(.roundedBorder)
    }
  }

  private var actions: some View {
    HStack {
      if draft.busy { ProgressView().controlSize(.small) }
      Spacer()
      Button(draft.receipt.isEmpty ? store.t("取消", "Cancel") : store.t("关闭", "Close")) {
        task?.cancel()
        dismiss()
      }.keyboardShortcut(.cancelAction)
      if draft.receipt.isEmpty {
        if !store.connected {
          Button(store.t("重新连接", "Reconnect")) { Task { await store.start() } }
            .disabled(store.connecting)
        } else {
          Button(draft.locked ? store.t("重试提交", "Retry submission") : store.t("提交反馈", "Send feedback")) {
            task = Task { await draft.send(using: store.rpc, language: store.language) }
          }.disabled(!draft.canSend)
        }
      }
    }
  }

  private func chooseImage() {
    let panel = NSOpenPanel()
    panel.message = screenshotLimits
    panel.allowedContentTypes = [.png, .jpeg, .webP]
    panel.canChooseDirectories = false
    if panel.runModal() == .OK, let url = panel.url {
      task = Task { await draft.add(url, using: store.rpc, language: store.language) }
    }
  }
}
