import AppKit
import SwiftUI
import UniformTypeIdentifiers

@MainActor final class FeedbackComposer: ObservableObject {
  struct Screenshot: Identifiable {
    let id = UUID()
    let thumbnail: NSImage
    let selection: WireValue
  }

  @Published var category = "other"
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
            "request_id": .string(requestID), "category": .string(category),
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

  private var form: some View {
    VStack(alignment: .leading, spacing: 12) {
      HStack {
        Picker(store.t("反馈类型", "Category"), selection: $draft.category) {
          Text(store.t("其他", "Other")).tag("other")
          Text(store.t("问题", "Bug")).tag("bug")
          Text(store.t("建议", "Suggestion")).tag("suggestion")
        }.frame(width: 210)
        Spacer()
        Text("\(draft.content.unicodeScalars.count) / 2000").foregroundStyle(.secondary)
      }
      TextEditor(text: $draft.content).frame(height: 106).padding(6)
        .background(.white, in: RoundedRectangle(cornerRadius: 6))
        .overlay(RoundedRectangle(cornerRadius: 6).stroke(Color.line))
        .accessibilityLabel(store.t("反馈内容", "Feedback"))
      TextField(store.t("联系邮箱（选填）", "Email for follow-up (optional)"), text: $draft.email)
        .textFieldStyle(.roundedBorder)
      Button(store.t("添加截图…", "Add screenshot…"), action: chooseImage)
        .disabled(draft.images.count >= 3)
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
          "原图和校验副本保存在私有存储中。发布后的 WebP 截图可由任何持有链接的人查看。请先遮挡账号、密钥和个人信息。下架后，别人保存的副本仍可能存在。",
          "Originals and verification copies stay private. Anyone with the link can view the published WebP. Hide accounts, keys and personal information first. Others may keep copies after removal."
        )).fixedSize(horizontal: false, vertical: true)
        Toggle(store.t("我已检查截图，同意公开展示", "I checked the screenshots and agree to share them publicly"),
               isOn: $draft.confirmed)
      }
      Text(store.t(
        "最多 3 张静态 PNG、JPEG 或 WebP，每张 5 MiB。反馈提交至 api.feiwenchao.com，截图直传至 BaseSkiff 专属存储桶，保留 90 天。邮箱仅用于联系。",
        "Up to 3 still PNG, JPEG or WebP images, 5 MiB each. Feedback goes to api.feiwenchao.com and images go directly to BaseSkiff’s private storage. Both are kept for 90 days. Email is only for follow-up."
      )).font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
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
    panel.allowedContentTypes = [.png, .jpeg, .webP]
    panel.canChooseDirectories = false
    if panel.runModal() == .OK, let url = panel.url {
      task = Task { await draft.add(url, using: store.rpc, language: store.language) }
    }
  }
}
