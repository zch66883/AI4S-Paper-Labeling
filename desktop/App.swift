import AppKit
import SwiftUI
import Foundation
import UniformTypeIdentifiers

private struct Scheduler: Decodable {
    let pid: Int32
    let device: String
    let workers: Int
    let batches: Int?
    let currentOnly: Bool?
    let deadline: TimeInterval?
    let workspace: String
}
private struct Progress: Decodable {
    let pid: Int32
    let phase: String
    let workspace: String?
    let requeued, probe: Int?
    let retryAt: TimeInterval?
    let issued, completed, failed: Int
    let reason: String
}

private func read<T: Decodable>(_ file: URL) -> T? {
    guard let data = try? Data(contentsOf: file) else { return nil }
    return try? JSONDecoder().decode(T.self, from: data)
}

private func projectRoot() -> URL? {
    let fm = FileManager.default
    guard let resources = Bundle.main.resourceURL,
          let home = try? fm.url(for: .applicationSupportDirectory, in: .userDomainMask,
                                 appropriateFor: nil, create: true) else { return nil }
    let client = resources.appendingPathComponent("client")
    guard ["scripts/worker.py", "scripts/portal.py", "scripts/dbclient.py", "config.json"].allSatisfy({
        fm.fileExists(atPath: client.appendingPathComponent($0).path)
    }) else { return nil }
    let root = home.appendingPathComponent("AI4S-Paper-Labeling")
    do {
        try fm.createDirectory(at:root.appendingPathComponent(".local"), withIntermediateDirectories:true,
                               attributes:[.posixPermissions:0o700])
        return root
    } catch { return nil }
}


private enum ClaimMode: String, CaseIterable {
    case continuous, current, fixed, timed

    var title: String {
        switch self {
        case .continuous: return "持续领取"
        case .current: return "当前工作区"
        case .fixed: return "指定块数"
        case .timed: return "定时领取"
        }
    }
}

private enum Phase: String {
    case ready = "就绪", running = "运行中", waiting = "等待重连", finishing = "收尾中", stopped = "已停止"
    case cooldown = "暂停领取", probe = "试领中", delivering = "核对结果", revisit = "等待交回"
    case done = "已结束", quota = "额度用尽", error = "运行异常", missing = "未连接"
    var tint: Color {
        switch self {
        case .ready, .running, .done, .probe, .delivering: return Brand.accent
        case .quota, .waiting, .cooldown, .revisit: return Brand.warning
        case .missing: return Brand.muted
        case .error: return Brand.danger
        case .finishing: return Brand.warning
        case .stopped: return Brand.muted
        }
    }
}

private enum Brand {
    static let size = NSSize(width: 508, height: 590)
    static func adaptive(_ light: Int, _ dark: Int) -> Color {
        Color(nsColor: NSColor(name: nil) { appearance in
            let value = appearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua ? dark : light
            return NSColor(srgbRed: CGFloat(value >> 16) / 255, green: CGFloat(value >> 8 & 255) / 255,
                           blue: CGFloat(value & 255) / 255, alpha: 1)
        })
    }
    static let accent = adaptive(0x185BCE, 0x83B7FF)
    static let solid = Color(.sRGB, red: 0.08, green: 0.36, blue: 0.85)
    static let ink = adaptive(0x18283E, 0xEEF3FA)
    static let muted = adaptive(0x586B84, 0xA5B5CA)
    static let canvas = adaptive(0xF3F6FB, 0x141A23)
    static let surface = adaptive(0xFFFFFF, 0x202937)
    static let line = adaptive(0xDFE6F0, 0x374354)
    static let track = adaptive(0xE4ECF8, 0x344560)
    static let warning = adaptive(0xA95A06, 0xFFBA61)
    static let success = adaptive(0x087F61, 0x50DBB3)
    static let danger = adaptive(0xBF343D, 0xFF9196)
}

private struct Workspace: Decodable, Identifiable {
    let name: String
    let blocks, done, errors, running: Int
    var device: String? = nil
    var id: String { name }
    var ratio: Double { blocks > 0 ? Double(done) / Double(blocks) : 0 }
    var pending: Int { max(0, blocks - running - done - errors) }
}

private struct UpdatePlan: Decodable {
    let current, latest, ticket, notes: String
    let app: Bool
}
private struct UpdateDialog: Identifiable {
    let id = UUID()
    let title, text: String
    var plan: UpdatePlan? = nil
}
private struct Installed: Decodable { let restart: Bool }
private struct DeviceKey: Decodable { let key: String }
private struct Imported: Decodable { let imported: [String] }

private let appVersion = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "开发版"
private let boardURL = URL(string: "http://127.0.0.1:18080/")!

private func updateHelper<T: Decodable>(_ type: T.Type, in root: URL, plan: UpdatePlan? = nil) -> (T?, String?) {
    guard let helper = Bundle.main.url(forResource: "updater", withExtension: "py") else {
        return (nil, "缺少更新组件，请重新下载应用。")
    }
    var args = ["-I", "-B", helper.path, plan == nil ? "check" : "install", Bundle.main.bundleURL.path]
    if let plan { args.append(plan.ticket) }
    let (data, error) = callScript(in: root, args: args)
    return (try? JSONDecoder().decode(type, from:data), error)
}

@MainActor private final class Controller: ObservableObject {
    let folder: URL
    let defaults: UserDefaults
    @Published var workers: String
    @Published var batches: String
    @Published var mode: ClaimMode
    @Published var deadline: Date
    @Published var phase: Phase = .missing
    @Published var message = ""
    @Published var busy = false
    @Published var checking = false
    @Published var installing = false
    @Published var updateDialog: UpdateDialog?
    @Published var active = false
    @Published var notice = ""
    @Published var workspaces: [Workspace] = []
    @Published var selected = ""
    @Published var fetching = false
    @Published var connectionError = ""
    @Published var recoveryNote = ""
    @Published var showSetup = false
    @Published var configuring = false
    @Published var setupMessage = ""
    @Published var setupFailed = false
    @Published var pendingUpdate: UpdatePlan?
    @Published var updateNote = ""
    @Published var automatic: Bool {
        didSet {
            defaults.set(automatic, forKey: "autoInstall")
            if !automatic { pendingUpdate = nil }
            updateNote = ""
            nextCheck = .distantPast
        }
    }
    private var lastQuery = Date.distantPast
    private var nextCheck = Date.distantPast
    fileprivate var lastRunWorkspace: String?
    fileprivate var startWorkspace: String?
    private var completedDeadline: TimeInterval?
    var timedEnd: Bool {
        mode == .timed && phase == .done && completedDeadline == TimeInterval(cutoff)
    }
    var frozen: Bool { busy || active || installing || configuring }
    var idleForUpdate: Bool { !frozen && !fetching && !checking && !showSetup && updateDialog == nil }
    var current: Workspace? { workspaces.first { $0.name == selected } }
    var connected: Bool { current?.device != nil && connectionError.isEmpty && !(active && phase == .waiting) }
    var canStart: Bool { !frozen && !fetching && connected && validation == nil }
    var scopeDescription: String {
        switch mode {
        case .continuous: return "自动跨工作区领取"
        case .current:
            let target = active ? (startWorkspace ?? selected) : selected
            return target.isEmpty || !connected ? "仅在所选工作区领取" : "仅在 \(target) 工作区领取"
        case .fixed: return "跨工作区合计，含重试"
        case .timed: return "自动跨工作区领取"
        }
    }
    // The picker shows minutes. Never carry hidden seconds into the scheduler.
    var cutoff: Int { Int(floor(deadline.timeIntervalSince1970 / 60)) * 60 }
    var needsSetup: Bool { !active && !busy && !connected }
    var local: URL { folder.appendingPathComponent(".local") }
    init(_ url: URL, defaults: UserDefaults = .standard, load: Bool = true) {
        folder = url
        self.defaults = defaults
        workers = defaults.string(forKey: "workers") ?? "4"
        batches = defaults.string(forKey: "batches") ?? "1"
        mode = ClaimMode(rawValue:defaults.string(forKey:"claimMode") ?? "")
            ?? (defaults.bool(forKey:"fixedCount") ? .fixed : .continuous)
        deadline = (defaults.object(forKey:"claimDeadline") as? Date)
            ?? Date(timeIntervalSince1970:(floor(Date().timeIntervalSince1970 / 60) + 60) * 60)
        automatic = (defaults.object(forKey: "autoInstall") as? Bool) ?? true
        selected = defaults.string(forKey: "workspace") ?? ""
        refresh()
        if load { discover() }
    }

    var connectionTitle: String {
        if connected, let device = current?.device { return "已连接  ·  \(device)" }
        return "未连接"
    }

    var updateStatus: String {
        if installing { return "正在安装更新…" }
        if let plan = pendingUpdate { return "空闲时更新到 v\(plan.latest)" }
        if checking { return "正在检查版本…" }
        return updateNote
    }

    func deviceAction(_ action: String, path: String? = nil) {
        guard !busy && !active && !installing && !configuring else { return }
        configuring = true
        setupFailed = false
        setupMessage = action == "public-key" ? "正在读取本机公钥…" : "正在连接并验证设备…"
        let args = ["scripts/portal.py", action] + (path.map { [$0] } ?? [])
        let root = folder
        DispatchQueue.global(qos: .userInitiated).async {
            let (data, error) = callScript(in: root, args: args)
            DispatchQueue.main.async {
                self.configuring = false
                if let error {
                    self.setupFailed = true
                    self.setupMessage = error
                } else if action == "public-key", let item = try? JSONDecoder().decode(DeviceKey.self, from:data) {
                    NSPasteboard.general.clearContents()
                    let copied = NSPasteboard.general.setString(item.key, forType: .string)
                    self.setupFailed = !copied
                    self.setupMessage = copied ? "已复制公钥。请发给管理员，获取这台 Mac 的接入文件。" : "复制失败，请重试。"
                } else if let info = try? JSONDecoder().decode(Imported.self, from:data) {
                    self.setupMessage = "已连接 · " + info.imported.joined(separator:"、")
                    if let ws = info.imported.first { self.selected = ws }
                    self.discover()
                } else {
                    self.setupFailed = true
                    self.setupMessage = "无法确认接入结果，请刷新。"
                }
            }
        }
    }

    func importProfile() {
        let panel = NSOpenPanel()
        panel.title = "导入本机接入文件"
        panel.message = "选择管理员为这台 Mac 签发的 .device.json 文件。"
        panel.allowedContentTypes = [.json]
        panel.allowsMultipleSelection = false
        if panel.runModal() == .OK, let url = panel.url { deviceAction("import", path: url.path) }
    }

    func checkUpdates(background: Bool = false) {
        guard !checking && !installing && !busy && !configuring else { return }
        if background && !automatic { return }
        checking = true
        nextCheck = Date().addingTimeInterval(6 * 3600)
        if !background { pendingUpdate = nil }
        let root = folder
        DispatchQueue.global(qos: .utility).async {
            let (plan, error) = updateHelper(UpdatePlan.self, in:root)
            DispatchQueue.main.async {
                self.checking = false
                self.refresh()
                if background && !self.automatic { return }
                guard let plan else {
                    self.nextCheck = Date().addingTimeInterval(30 * 60)
                    self.updateNote = "暂时无法检查更新"
                    if !background {
                        self.updateDialog = UpdateDialog(title:"检查更新失败", text:error ?? "无法读取 GitHub 版本信息，请重试。")
                    }
                    return
                }
                self.presentUpdate(plan, background:background)
            }
        }
    }

    func presentUpdate(_ plan: UpdatePlan, background: Bool = false) {
        updateNote = ""
        guard plan.app else {
            pendingUpdate = nil
            if !background {
                updateDialog = UpdateDialog(title:"已是最新版本", text:"当前版本 v\(plan.current)。")
            }
            return
        }
        if background {
            if automatic { pendingUpdate = plan }
            return
        }
        let title = "发现新版本 v\(plan.latest)"
        var text = "当前版本 v\(plan.current)"
        if !plan.notes.isEmpty { text += "\n\n" + plan.notes }
        if frozen {
            if automatic { pendingUpdate = plan }
            text += automatic ? "\n\n本机任务结束后会自动安装并重启应用。" : "\n\n请在本机任务结束后更新。"
            updateDialog = UpdateDialog(title:title, text:text)
            return
        }
        text += "\n\n安装后自动重启应用，保留连接和标注设置。"
        updateDialog = UpdateDialog(title:title, text:text, plan:plan)
    }

    func installUpdate(_ plan: UpdatePlan, background: Bool = false) {
        refresh()
        if background && (!automatic || !idleForUpdate) { return }
        guard !frozen && !checking && !fetching else {
            if !background { updateDialog = UpdateDialog(title:"暂时不能安装", text:"请在本机任务和连接检查结束后重试。") }
            return
        }
        pendingUpdate = nil
        installing = true
        let installedPath = Bundle.main.bundleURL
        let root = folder
        DispatchQueue.global(qos: .userInitiated).async {
            let (result, error) = updateHelper(Installed.self, in:root, plan:plan)
            DispatchQueue.main.async {
                guard result?.restart == true else {
                    self.installing = false
                    self.updateNote = "更新未完成，请手动检查"
                    self.nextCheck = Date().addingTimeInterval(30 * 60)
                    if !background {
                        self.updateDialog = UpdateDialog(title:"未完成更新", text:error ?? "无法确认安装结果，请再次检查版本。")
                    }
                    return
                }
                let config = NSWorkspace.OpenConfiguration()
                config.createsNewApplicationInstance = true
                NSWorkspace.shared.openApplication(at:installedPath, configuration:config) { app, _ in
                    DispatchQueue.main.async {
                        self.installing = false
                        if app != nil {
                            NSApp.terminate(nil)
                        } else {
                            self.updateDialog = UpdateDialog(title:"安装已完成", text:"请重新打开应用。")
                        }
                    }
                }
            }
        }
    }

    func discover() {
        guard !fetching && !installing && !configuring && !busy else { return }
        fetching = true
        let root = folder
        let choice = selected
        let recover = !active && ["inflight", "outbox"].contains { name in
            let path = local.appendingPathComponent(name).path
            return (try? FileManager.default.contentsOfDirectory(atPath:path).isEmpty) == false
        }
        DispatchQueue.global(qos: .utility).async {
            let (data, error) = callScript(in: root, args: ["scripts/portal.py", "status", choice])
            let list = try? JSONDecoder().decode([Workspace].self, from: data)
            // This command only settles previously validated results under the scheduler lock.
            let deliveryError = recover ? callScript(in:root, args:["scripts/worker.py", "recover"]).1 : nil
            DispatchQueue.main.async {
                self.recoveryNote = deliveryError == nil ? "" : "待提交结果尚未确认，已保留。请检查网络、设备授权和日志。"
                self.lastQuery = Date()
                self.fetching = false
                if let list { self.workspaces = list }
                else { self.workspaces = self.workspaces.map { var item = $0; item.device = nil; return item } }
                self.connectionError = error ?? (list == nil ? "无法读取工作区，请刷新。" : "")
                if self.workspaces.isEmpty && self.connectionError.isEmpty {
                    self.connectionError = "服务器上还没有工作区。"
                }
                if !self.workspaces.isEmpty && self.current == nil {
                    self.selected = self.workspaces[0].name
                }
                self.refresh()
                if self.connected && !self.active { self.defaults.set(self.selected, forKey: "workspace") }
                if list != nil && !choice.isEmpty && choice != self.selected && self.current != nil && self.current?.device == nil {
                    self.discover()
                }
            }
        }
    }

    func tick() {
        refresh()
        if automatic, let plan = pendingUpdate, idleForUpdate {
            installUpdate(plan, background:true)
            return
        }
        if automatic && pendingUpdate == nil && nextCheck <= Date() && !showSetup && updateDialog == nil {
            checkUpdates(background:true)
        }
        let interval: TimeInterval = phase == .waiting ? 8 : (active ? 20 : 60)
        if Date().timeIntervalSince(lastQuery) >= interval && !busy { discover() }
    }

    func remember() {
        guard !active else { return }
        if let n = number(workers) { defaults.set(String(n), forKey:"workers") }
        if let n = number(batches) { defaults.set(String(n), forKey:"batches") }
        if connected { defaults.set(selected, forKey:"workspace") }
        defaults.set(mode.rawValue, forKey:"claimMode")
        defaults.set(mode == .fixed, forKey:"fixedCount")
        if mode == .timed { defaults.set(deadline, forKey:"claimDeadline") }
        notice = ""
    }

    func number(_ value: String) -> Int? {
        guard let n = Int(value.trimmingCharacters(in:.whitespaces)), n > 0 else { return nil }
        return n
    }

    var validation: String? {
        if active { return nil }
        if number(workers) == nil { return "并行 Agent 数请填正整数。" }
        if mode == .fixed && number(batches) == nil { return "领取块数请填正整数。" }
        if mode == .timed && TimeInterval(cutoff) <= Date().timeIntervalSince1970 {
            return "已到截止时间，请设置新的截止时间。"
        }
        return nil
    }

    var summary: String {
        if installing { return "正在安装新版，完成后将重新打开应用。" }
        if !notice.isEmpty { return notice }
        if active { return message }
        if !recoveryNote.isEmpty { return recoveryNote }
        if phase == .error && !message.isEmpty { return message }
        if fetching && current == nil { return "正在读取工作区…" }
        if !connected { return "连接成功后即可开始标注。" }
        if let invalid = validation {
            if timedEnd {
                return message + " 重新领取请调整时间。"
            }
            return invalid
        }
        if !message.isEmpty && selected == lastRunWorkspace { return message }
        if mode == .fixed, let n = number(batches) { return "本轮最多领取 \(n) 块，达到上限后完成在途任务。" }
        if mode == .timed { return "按本机时间停止领取，已领取的块会继续处理并提交。" }
        return "优先领取普通块，首次失败的块排到队尾。"
    }

    func refresh() {
        guard !busy else { return }
        let local = folder.appendingPathComponent(".local")
        guard let info: Scheduler = read(local.appendingPathComponent("scheduler.json")) else {
            active = false
            phase = connected ? .ready : .missing
            return
        }
        let wasActive = active
        completedDeadline = nil
        let running = info.pid > 1 && kill(info.pid, 0) == 0
        let latest: Progress? = read(local.appendingPathComponent("run-state.json"))
        let state = latest?.pid == info.pid ? latest : nil
        active = running
        startWorkspace = info.workspace
        let actual = state?.workspace ?? info.workspace
        let moved = lastRunWorkspace != actual
        lastRunWorkspace = actual
        let stop = local.appendingPathComponent("STOP-" + info.device)
        if running {
            if !wasActive {
                workers = String(info.workers)
                if let end = info.deadline {
                    deadline = Date(timeIntervalSince1970:end)
                    mode = .timed
                } else {
                    mode = info.currentOnly == true ? .current : (info.batches == nil ? .continuous : .fixed)
                }
                if let n = info.batches { batches = String(n) }
            }
            if !wasActive || moved {
                selected = actual
                if moved && !fetching { discover() }
            }
            let due = info.deadline.map { $0 <= Date().timeIntervalSince1970 } ?? false
            let closing = due || FileManager.default.fileExists(atPath: stop.path) || state?.phase == "draining"
            phase = closing ? .finishing : .running
            if state?.phase == "waiting" || state?.phase == "offline" {
                phase = .waiting
                if closing { message = "已停领，正在核对尚未确认的结果。" }
                else if state?.phase == "offline" { message = "持续断网，已停止计算。联网后自动核对并接续。" }
                else { message = "暂停领取，5 分钟内尝试恢复当前任务。" }
            } else if closing {
                message = due ? "已到截止时间，正在完成已领取的块。" : "已停止领取，正在提交在途结果。"
            } else if let s = state, s.phase == "cooldown" {
                phase = .cooldown
                let seconds = max(0, Int((s.retryAt ?? 0) - Date().timeIntervalSince1970))
                let countdown = String(format:"%d:%02d", seconds/60, seconds%60)
                message = seconds > 0 ? "连续失败或服务异常，\(countdown) 后用 1 个 Agent 试领。" : "等待在途块收尾，随后用 1 个 Agent 试领。"
            } else if state?.phase == "model_wait" {
                phase = .cooldown
                message = "模型服务暂不可用，核对领取权后自动重试。"
            } else if state?.phase == "probe" {
                phase = .probe
                message = "第 \(state?.probe ?? 1) 次单 Agent 试领，成功后恢复原并行数。"
            } else if state?.phase == "delivering" {
                phase = .delivering
                message = "正在核对和补交上次已完成的结果。"
            } else if state?.phase == "revisit" {
                phase = .revisit
                message = "其他设备还有在途块。发现交回的任务后自动接续。"
            } else if let s = state, s.issued > 0 {
                message = "\(actual) · 已领 \(s.issued) 块，完成 \(s.completed) 块"
                    + (s.failed > 0 ? "，未完成 \(s.failed) 块" : "")
                    + ((s.requeued ?? 0) > 0 ? "，回队 \(s.requeued ?? 0) 次" : "")
            } else { message = "正在领取任务…" }
        } else if state?.phase == "finished" && state?.reason == "network_timeout" && selected == actual {
            phase = .error
            message = "服务器连接超时，已停领。请重连后核对进度。"
        } else if state?.phase == "finished" && state?.reason == "access" && selected == actual {
            phase = .error
            message = "已停止领取。请检查设备授权、工作区开放状态和客户端版本。"
        } else if !connected || selected != actual {
            phase = connected ? .ready : .missing
            message = ""
        } else if let s = state, s.phase == "finished" {
            let counts = "完成 \(s.completed) 块" + (s.failed > 0 ? "，未完成 \(s.failed) 块" : "")
                    + ((s.requeued ?? 0) > 0 ? "，回队 \(s.requeued ?? 0) 次" : "")
            switch s.reason {
            case "quota": phase = .quota; message = "Codex 额度用尽，已停止领取。" + counts
            case "circuit_open": phase = .error; message = "连续 3 次试领失败。请排查后手动启动。" + counts
            case "storage": phase = .error; message = "本机存储不可用。请检查磁盘空间和目录权限。"
            case "local_error": phase = .error; message = "本机执行失败，已停领。请查看本机日志。"
            case "configuration": phase = .error; message = "已停止领取。请检查 Codex 版本、模型权限和配置。"
            case "sync_error": phase = .error; message = "服务器未确认提交，请核对进度和日志。" + counts
            case "error": phase = .error; message = "请检查 Codex 登录和会话日志。" + counts
            case "app_closed", "interrupted": phase = .stopped; message = "任务中断。" + counts
            case "stopped": phase = .stopped; message = counts
            case "deadline":
                completedDeadline = info.deadline
                if mode == .timed && info.deadline == TimeInterval(cutoff) {
                    phase = .done
                    message = "已到截止时间，" + counts
                } else {
                    phase = .ready
                    message = ""
                }
            case "empty": phase = .done; message = "没有可领取的块。" + counts
            default: phase = .done; message = counts
            }
        } else {
            phase = .error
            message = "上次任务中断，请在连接设置中查看日志。"
        }
        if wasActive && !running {
            discover()
        }
    }
    func arguments(start: Bool) -> [String]? {
        if !start { return ["stop"] }
        guard let count = number(workers), canStart else { return nil }
        var args = ["start", "--workspace", selected, "--workers", String(count),
                    "--owner-pid", String(ProcessInfo.processInfo.processIdentifier)]
        if mode == .current { args.append("--current-only") }
        if mode == .timed { args += ["--deadline", String(cutoff)] }
        if mode == .fixed, let n = number(batches) { args += ["--blocks", String(n)] }
        return args
    }
    func act(start: Bool) {
        guard !busy, active != start, let args = arguments(start: start) else { return }
        if start { remember() }
        busy = true
        notice = start ? "正在启动…" : "正在停止领取…"
        let root = folder
        DispatchQueue.global(qos: .userInitiated).async {
            let (_, error) = callScript(in: root, args: ["scripts/worker.py"] + args)
            DispatchQueue.main.async {
                self.busy = false
                self.notice = error ?? ""
                self.refresh()
                if error != nil || (start && !self.active) { self.discover() }
            }
        }
    }
}

private func callScript(in root: URL, args: [String]) -> (Data, String?) {
    let proc = Process(), pipe = Pipe()
    var env = ProcessInfo.processInfo.environment
    let home = FileManager.default.homeDirectoryForCurrentUser.path
    env["PATH"] = [env["PATH"] ?? "", "/opt/homebrew/bin", "/usr/local/bin",
                   home + "/.local/bin", "/usr/bin", "/bin"].filter { !$0.isEmpty }.joined(separator: ":")
    env["PYTHONUTF8"] = "1"
    proc.environment = env
    proc.executableURL = URL(fileURLWithPath: "/usr/bin/env")
    proc.currentDirectoryURL = root
    if let path = args.first, path.hasPrefix("scripts/") {
        #if TEST_CONTROLLER
        let script = root.appendingPathComponent(path)
        #else
        guard let script = Bundle.main.resourceURL?.appendingPathComponent("client").appendingPathComponent(path),
              FileManager.default.fileExists(atPath:script.path) else { return (Data(), "应用组件缺失，请重新安装。") }
        #endif
        proc.arguments = ["python3", "-E", "-s", "-B", script.path] + args.dropFirst()
    } else {
        proc.arguments = ["python3"] + args
    }
    proc.standardInput = FileHandle.nullDevice
    proc.standardOutput = pipe
    proc.standardError = pipe
    do {
        try proc.run()
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        proc.waitUntilExit()
        if proc.terminationStatus == 0 { return (data, nil) }
        let raw = String(decoding: data, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
        if raw.contains("Traceback") || raw.isEmpty {
            return (Data(), "请检查 Python 版本，或在连接设置中查看日志。")
        }
        if raw.contains("找不到 Codex CLI") { return (Data(), "未找到 Codex CLI，请先安装。") }
        if raw.contains("env: python3:") { return (Data(), "请安装 Python 3.9 或更高版本。") }
        return (Data(), String(raw.prefix(110)))
    } catch {
        return (Data(), "无法运行脚本，请检查文件权限。")
    }
}

private struct ActionStyle: ButtonStyle {
    let primary: Bool
    @Environment(\.isEnabled) private var enabled

    func makeBody(configuration: Configuration) -> some View {
        let fill = enabled ? (primary ? Brand.solid : Brand.danger.opacity(0.08)) : Brand.surface
        let text = enabled ? (primary ? Color.white : Brand.danger) : Brand.muted.opacity(0.62)
        let border = enabled ? (primary ? Color.clear : Brand.danger.opacity(0.4)) : Brand.line
        return configuration.label
            .font(.system(size: 15, weight: .semibold))
            .frame(maxWidth: .infinity, minHeight: 43)
            .foregroundStyle(text)
            .background(fill, in: RoundedRectangle(cornerRadius: 10))
            .overlay(RoundedRectangle(cornerRadius: 10).strokeBorder(border))
            .opacity(configuration.isPressed ? 0.75 : 1)
            .contentShape(Rectangle())
    }
}

private struct NumberBox: View {
    @Binding var value: String
    var name: String
    var stepper = false
    func change(_ amount: Int) {
        let prior = max(1, min(9999, Int(value) ?? 1))
        value = String(max(1, min(9999, prior + amount)))
    }
    func control(_ plus: Bool) -> some View {
        Button(action: { change(plus ? 1 : -1) }) {
            Image(systemName: plus ? "plus" : "minus")
                .font(.system(size: 12, weight: .semibold)).foregroundStyle(Brand.accent)
                .frame(width: 36, height: 30).contentShape(Rectangle())
        }.buttonStyle(.plain).accessibilityLabel((plus ? "增加" : "减少") + name)
         .disabled(plus ? (Int(value) ?? 0) >= 9999 : (Int(value) ?? 2) <= 1)
    }
    var body: some View {
        HStack(spacing: 0) {
            if stepper { control(false); Brand.line.frame(width: 1, height: 16) }
            TextField("", text: $value)
                .textFieldStyle(.plain).multilineTextAlignment(.center)
                .font(.system(size: 15, weight: .medium).monospacedDigit())
                .accessibilityLabel(name).frame(width: stepper ? 68 : 55)
            if stepper { Brand.line.frame(width: 1, height: 16); control(true) }
        }
        .frame(height: 30)
        .background(Brand.surface, in: RoundedRectangle(cornerRadius: 7))
        .overlay(RoundedRectangle(cornerRadius: 7).strokeBorder(Brand.line))
    }
}

private extension View {
    func panelCard() -> some View {
        self.padding(.horizontal, 18)
            .background(Brand.surface, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
            .overlay(RoundedRectangle(cornerRadius: 14, style: .continuous).strokeBorder(Brand.line))
    }
}

private struct Panel: View {
    @ObservedObject var model: Controller
    private static let deadlineText: DateFormatter = {
        let value = DateFormatter()
        value.locale = Locale(identifier:"en_US_POSIX")
        value.timeZone = .autoupdatingCurrent
        value.dateFormat = "yyyy/MM/dd HH:mm"
        return value
    }()
    private static let icon = Bundle.main.url(forResource: "AppIcon", withExtension: "icns")
        .flatMap { NSImage(contentsOf: $0) }

    private var header: some View {
        HStack(spacing: 10) {
            if let icon = Self.icon {
                Image(nsImage: icon).resizable().interpolation(.high).frame(width: 52, height: 52)
                    .accessibilityHidden(true)
            }
            VStack(alignment: .leading, spacing: 5) {
                HStack(alignment: .firstTextBaseline, spacing: 7) {
                    Text("AI4S 论文标注").font(.system(size: 20, weight: .semibold))
                    Text("v" + appVersion).font(.system(size: 11.5, weight: .medium)).foregroundStyle(Brand.muted)
                }
                HStack(spacing:6) {
                    Circle().fill(model.connected ? Brand.success : Brand.muted).frame(width:7,height:7)
                    Text(model.connectionTitle).lineLimit(1).truncationMode(.middle)
                        .font(.system(size:12.5, weight:.medium)).foregroundStyle(model.connected ? Brand.success : Brand.muted)
                }
            }
            Spacer(minLength:8)
            Button { model.showSetup = true } label: {
                Label("连接设置", systemImage:"slider.horizontal.3")
                    .font(.system(size:13, weight:.medium))
                    .padding(.horizontal,11).frame(height:30)
                    .background(Brand.surface, in:RoundedRectangle(cornerRadius:8))
                    .overlay(RoundedRectangle(cornerRadius:8).strokeBorder(Brand.line))
                    .contentShape(Rectangle())
            }.fixedSize().buttonStyle(.plain).foregroundStyle(Brand.accent).disabled(model.installing)
        }.frame(height:54).padding(.leading,-4)
    }

    fileprivate var setup: some View {
        VStack(alignment: .leading, spacing: 18) {
            HStack {
                Text("连接标注服务器").font(.system(size:19, weight:.semibold))
                Spacer()
                Circle().fill(model.connected ? Brand.success : Brand.muted).frame(width:7, height:7)
                Text(model.connected ? "已连接" : "未连接").foregroundStyle(Brand.muted)
            }
            VStack(alignment:.leading, spacing: 0) {
                HStack {
                    VStack(alignment:.leading, spacing:5) {
                        Text("1   将本机公钥发给管理员").fontWeight(.semibold)
                        Text("私钥保存在这台 Mac 上。").font(.system(size:12)).foregroundStyle(Brand.muted)
                    }
                    Spacer()
                    Button("复制本机公钥") { model.deviceAction("public-key") }
                }.frame(height:72)
                Brand.line.frame(height:1)
                HStack {
                    VStack(alignment:.leading, spacing:5) {
                        Text("2   导入管理员发来的文件").fontWeight(.semibold)
                        Text("验证成功后，下次打开会自动连接。").font(.system(size:12)).foregroundStyle(Brand.muted)
                    }
                    Spacer()
                    Button("导入接入文件…") { model.importProfile() }
                }.frame(height:72)
            }.panelCard().disabled(model.frozen || model.fetching)
            HStack(alignment:.top,spacing:7) {
                if model.configuring { ProgressView().controlSize(.small) }
                Text(model.active ? "任务运行期间无法更改连接。" : model.setupMessage)
                    .font(.system(size:12.5)).foregroundStyle(model.setupFailed ? Brand.danger : Brand.muted)
                    .lineLimit(3).textSelection(.enabled).fixedSize(horizontal:false, vertical:true)
            }.frame(minHeight:30, alignment:.top)
            HStack {
                Button("查看本机日志") { NSWorkspace.shared.open(model.local) }
                    .buttonStyle(.link)
                Spacer()
                Button("重新连接") { model.setupMessage = ""; model.discover() }
                    .disabled(model.configuring || model.fetching || model.busy)
                Button("完成") { model.showSetup = false }
                    .keyboardShortcut(.defaultAction).disabled(model.configuring)
            }
        }.font(.system(size:13.5)).padding(24).frame(width:455)
        .foregroundStyle(Brand.ink).background(Brand.canvas).interactiveDismissDisabled(model.configuring)
    }

    private var workspaceSelector: some View {
        HStack(spacing: 10) {
            Text("工作区").font(.system(size: 14, weight: .semibold))
            if !model.workspaces.isEmpty && (model.connected || model.workspaces.count > 1) {
                Menu {
                    Picker("工作区", selection: $model.selected) {
                        ForEach(model.workspaces) { ws in Text(ws.name).tag(ws.name) }
                    }.pickerStyle(.inline)
                } label: {
                    HStack(spacing: 7) {
                        Text(model.selected).lineLimit(1).truncationMode(.middle)
                        Image(systemName: "chevron.down").font(.system(size: 10, weight: .bold))
                    }
                    .font(.system(size: 13, weight: .semibold)).foregroundStyle(Brand.accent)
                    .padding(.horizontal, 10).frame(height: 26)
                    .background(Brand.accent.opacity(0.085), in: RoundedRectangle(cornerRadius: 6))
                    .contentShape(Rectangle())
                }
                .menuStyle(.button).buttonStyle(.plain).menuIndicator(.hidden)
                .frame(maxWidth: 184, alignment: .leading)
                .disabled(model.busy || model.fetching || model.installing || model.configuring)
                .accessibilityLabel("选择工作区").accessibilityValue(model.selected)
                .help(model.active ? "切换查看进度，本机任务保持不变" : "选择工作区")
            }
            Spacer(minLength: 0)
            if model.connected {
                Button { NSWorkspace.shared.open(boardURL) } label: {
                    HStack(spacing: 4) {
                        Text("进度看板")
                        Image(systemName: "arrow.up.right").font(.system(size: 11, weight: .semibold))
                    }.font(.system(size: 12.5, weight: .medium))
                }.buttonStyle(.plain).foregroundStyle(Brand.accent).help("在浏览器中打开服务器看板")
            }
            Button { model.discover() } label: {
                Group {
                    if model.fetching { ProgressView().controlSize(.small) }
                    else { Image(systemName: "arrow.clockwise").font(.system(size: 14, weight: .medium)) }
                }.frame(width: 26, height: 26).contentShape(Rectangle())
            }
            .buttonStyle(.plain).foregroundStyle(Brand.accent)
            .help("刷新工作区和进度").disabled(model.fetching || model.busy || model.installing)
            .accessibilityLabel("刷新工作区和进度")
        }
    }

    private func metric(_ title: String, _ value: Int, color: Color = Brand.ink) -> some View {
        VStack(spacing: 3) {
            Text(value.formatted()).font(.system(size: 19, weight: .semibold))
                .foregroundStyle(color).lineLimit(1).minimumScaleFactor(0.8)
            Text(title).font(.system(size: 12)).foregroundStyle(Brand.muted)
        }.frame(maxWidth: .infinity)
         .accessibilityElement(children: .ignore).accessibilityLabel("\(title) \(value) 块")
    }

    private var progressCard: some View {
        VStack(spacing: 0) {
            workspaceSelector
            if model.connected, let w = model.current {
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    Text(String(format: "%.2f%%", w.ratio * 100))
                        .font(.system(size: 26, weight: .semibold)).foregroundStyle(Brand.accent)
                    Spacer(minLength: 0)
                    Text("已完成 \(w.done.formatted()) / \(w.blocks.formatted()) 块")
                        .font(.system(size: 13)).foregroundStyle(Brand.muted)
                }.lineLimit(1).minimumScaleFactor(0.85).padding(.top, 10)
                GeometryReader { geo in
                    let width = geo.size.width / CGFloat(max(1,w.blocks))
                    HStack(spacing:0) {
                        Brand.accent.frame(width: width * CGFloat(w.done))
                        Brand.success.frame(width: width * CGFloat(w.running))
                        Brand.track
                        Brand.danger.frame(width: width * CGFloat(w.errors))
                    }.clipShape(Capsule())
                }
                .frame(height: 7).padding(.top, 8).accessibilityHidden(true)
                HStack(spacing: 0) {
                    metric("已完成", w.done, color: Brand.accent)
                    Brand.line.frame(width: 1, height: 26)
                    metric("进行中", w.running, color: w.running > 0 ? Brand.success : Brand.ink)
                    Brand.line.frame(width: 1, height: 26)
                    metric("待领取", w.pending)
                    Brand.line.frame(width: 1, height: 26)
                    metric("异常", w.errors, color: w.errors > 0 ? Brand.danger : Brand.ink)
                }.padding(.top, 17)
            } else {
                VStack(spacing: 10) {
                    Image(systemName: model.fetching ? "network" : "network.slash")
                        .font(.system(size: 23)).accessibilityHidden(true)
                    Text(model.fetching ? "正在连接标注服务器…" : (model.phase == .waiting ? "正在尝试重新连接标注服务器…" : (model.connectionError.isEmpty ? "请先连接标注服务器" : model.connectionError)))
                        .multilineTextAlignment(.center).lineLimit(3).textSelection(.enabled)
                }.font(.system(size: 13)).foregroundStyle(Brand.muted).frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
        .monospacedDigit().padding(.vertical, 15).frame(height: 174, alignment: .top)
        .panelCard()
    }

    private func modeButton(_ choice: ClaimMode) -> some View {
        let selected = model.mode == choice
        return Button { model.mode = choice } label: {
            Text(choice.title).font(.system(size: 12.5, weight: .medium))
                .foregroundStyle(selected ? Brand.accent : Brand.muted)
                .frame(width: 82, height: 27)
                .background(selected ? Brand.surface : Color.clear, in: RoundedRectangle(cornerRadius: 6))
                .overlay(RoundedRectangle(cornerRadius: 6).strokeBorder(selected ? Brand.line : Color.clear))
                .contentShape(Rectangle())
        }.buttonStyle(.plain).accessibilityAddTraits(selected ? .isSelected : [])
    }

    private var settings: some View {
        VStack(spacing: 0) {
            HStack {
                Text("并行 Agent 数")
                Spacer()
                NumberBox(value: $model.workers, name: "并行数", stepper: true)
            }
            .frame(height: 46).help("每个 Agent 同时处理 1 块")
            Brand.line.frame(height: 1)
            HStack(spacing: 8) {
                Text("领取方式")
                Spacer()
                HStack(spacing: 0) {
                    ForEach(ClaimMode.allCases, id: \.self) { choice in modeButton(choice) }
                }
                .padding(2).background(Brand.track, in: RoundedRectangle(cornerRadius: 8))
                .accessibilityElement(children: .contain)
                .accessibilityLabel("领取方式")
            }.frame(height: 46)
            Brand.line.frame(height: 1)
            HStack(spacing: 8) {
                Image(systemName: model.mode == .timed ? "clock" : (model.mode == .current ? "tray" : "tray.2"))
                    .font(.system(size: 13, weight: .medium)).foregroundStyle(Brand.accent)
                Text(model.scopeDescription)
                    .font(.system(size:13,weight:.medium)).foregroundStyle(Brand.muted)
                    .lineLimit(1).truncationMode(.middle).help(model.scopeDescription)
                Spacer(minLength: 4)
                if model.mode == .fixed {
                    Text("上限").foregroundStyle(Brand.muted)
                    NumberBox(value: $model.batches, name: "本轮领取上限")
                    Text("块")
                } else if model.mode == .timed {
                    Text("截止").foregroundStyle(Brand.muted)
                    if model.active {
                        Text(Self.deadlineText.string(from:model.deadline))
                            .monospacedDigit().fontWeight(.medium)
                    } else {
                        DatePicker("领取截止时间", selection:$model.deadline, displayedComponents:[.date,.hourAndMinute])
                            .datePickerStyle(.compact).labelsHidden().fixedSize()
                            .environment(\.locale, Locale(identifier:"zh_CN"))
                            .accessibilityLabel("领取截止时间")
                            .help("按这台 Mac 的本地日期和时间停止领取，已领取的块正常完成。")
                    }
                }
            }.frame(height:46)
        }
        .font(.system(size: 14, weight: .medium)).panelCard().disabled(model.frozen)
    }

    private var status: some View {
        let invalid = model.connected && model.validation != nil && !model.timedEnd
        let commandFailed = !model.notice.isEmpty && !model.busy
        let warn = invalid || commandFailed || model.phase == .error
        let tint = warn ? Brand.danger : model.phase.tint
        let title: String
        if commandFailed { title = model.active ? "停止失败" : "启动失败" }
        else if invalid { title = "检查设置" }
        else if model.busy { title = model.active ? "收尾中" : "启动中" }
        else if !model.connected && !model.active && model.phase != .error { title = "未启动" }
        else { title = model.phase.rawValue }
        return HStack(spacing: 10) {
            VStack(alignment: .leading, spacing: 4) {
                Text("本机任务").font(.system(size: 14, weight: .semibold))
                Text(model.summary).font(.system(size: 12.5))
                    .foregroundStyle(warn ? Brand.danger : Brand.muted)
                    .lineLimit(2).help(model.summary)
            }
            Spacer(minLength: 0)
            HStack(spacing: 5) {
                Circle().fill(tint).frame(width: 6, height: 6)
                Text(title).font(.system(size: 12.5, weight: .medium)).foregroundStyle(tint)
            }.padding(.horizontal,10).padding(.vertical,6)
                .background(tint.opacity(0.08), in:Capsule()).fixedSize()
        }.frame(height: 72).padding(.horizontal, 3)
    }

    private var actions: some View {
        HStack(spacing: 12) {
            if model.needsSetup {
                Button { model.showSetup = true } label: {
                    Label("连接服务器", systemImage: "link")
                }.buttonStyle(ActionStyle(primary:true)).disabled(model.frozen)
            } else {
                Button { model.act(start: true) } label: {
                    Label("开始标注", systemImage: "play.fill")
                }.buttonStyle(ActionStyle(primary: true)).disabled(!model.canStart)
            }
            Button { model.act(start: false) } label: {
                Label("停止领取", systemImage: "stop.fill")
            }.buttonStyle(ActionStyle(primary: false))
                .disabled(model.busy || !model.active || model.phase == .finishing)
                .help("停止领取，完成已领取的块后停止")
        }
    }

    private var updateBar: some View {
        HStack(spacing: 8) {
            Toggle("自动更新", isOn:$model.automatic)
                .toggleStyle(.checkbox).font(.system(size:12.5)).fixedSize().disabled(model.installing)
                .help("启动时和每 6 小时检查正式版，本机任务结束后安装并重启。")
            Spacer(minLength:0)
            if model.checking || model.installing { ProgressView().controlSize(.small) }
            Text(model.updateStatus).font(.system(size:12)).lineLimit(1)
                .foregroundStyle(Brand.muted).help(model.updateStatus)
            if !model.installing && !model.checking {
                Button { model.checkUpdates() } label: {
                    Label("检查更新", systemImage:"arrow.down.circle").font(.system(size:12.5,weight:.medium))
                }.buttonStyle(.plain).foregroundStyle(Brand.accent).fixedSize()
                    .disabled(model.busy || model.configuring)
            }
        }.frame(height:26).padding(.horizontal,3)
    }

    var body: some View {
        VStack(spacing: 0) {
            header.padding(.bottom, 12)
            progressCard
            status
            settings
            actions.padding(.top, 16)
            updateBar.padding(.top, 12)
        }
        .padding(.horizontal, 22).padding(.top, 12).padding(.bottom, 15)
        .frame(width: Brand.size.width, height: Brand.size.height)
        .foregroundStyle(Brand.ink).tint(Brand.accent).background(Brand.canvas)
        .sheet(isPresented:$model.showSetup) { setup }
        .alert(item: $model.updateDialog) { dialog in
            if let plan = dialog.plan {
                return Alert(title:Text(dialog.title), message:Text(dialog.text),
                             primaryButton:.default(Text("立即更新")) { model.installUpdate(plan) },
                             secondaryButton:.cancel(Text("稍后")))
            }
            return Alert(title:Text(dialog.title), message:Text(dialog.text), dismissButton:.default(Text("好")))
        }
        .onChange(of: model.selected) { _ in
            if !model.connected && model.current != nil { model.discover() }
            model.remember()
            model.refresh()
        }
        .onChange(of: model.workers) { _ in model.remember() }
        .onChange(of: model.batches) { _ in model.remember() }
        .onChange(of: model.mode) { _ in model.remember(); model.refresh() }
        .onChange(of: model.deadline) { _ in model.remember(); model.refresh() }
        .onReceive(Timer.publish(every: 1.5, on: .main, in: .common).autoconnect()) { _ in
            model.tick()
        }
    }
}

@MainActor private class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate {
    private var controller: Controller?
    private var quitConfirmed = false
    private func allowQuit() -> Bool {
        guard let model = controller else { return true }
        if model.installing || model.busy || model.configuring { return false }
        guard model.active && !quitConfirmed else { return true }
        let alert = NSAlert()
        alert.messageText = "本机还有任务正在处理"
        alert.informativeText = "立即退出会中断未提交的块。如需正常收尾，点「停止领取」，等待本机任务结束。"
        alert.addButton(withTitle:"保持运行")
        alert.addButton(withTitle:"停止领取")
        alert.addButton(withTitle:"立即退出")
        switch alert.runModal() {
        case .alertSecondButtonReturn: model.act(start:false); return false
        case .alertThirdButtonReturn: quitConfirmed = true; return true
        default: return false
        }
    }
    func windowShouldClose(_ sender: NSWindow) -> Bool { allowQuit() }
    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        allowQuit() ? .terminateNow : .terminateCancel
    }
    var window: NSWindow!
    func applicationDidFinishLaunching(_ note: Notification) {
        let bar = NSMenu()
        let app = NSMenuItem()
        let menu = NSMenu()
        menu.addItem(withTitle: "关闭窗口", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        menu.addItem(withTitle: "退出 AI4S 论文标注", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        app.submenu = menu
        bar.addItem(app)
        let edit = NSMenuItem()
        let editing = NSMenu(title: "编辑")
        for (name, action, key) in [("剪切","cut:","x"),("复制","copy:","c"),("粘贴","paste:","v"),("全选","selectAll:","a")] {
            editing.addItem(withTitle: name, action: Selector(action), keyEquivalent: key)
        }
        edit.submenu = editing
        bar.addItem(edit)
        NSApp.mainMenu = bar
        #if DEBUG
        let model = Controller(URL(fileURLWithPath: FileManager.default.currentDirectoryPath),
                               defaults: UserDefaults(suiteName: "ai4s.preview." + UUID().uuidString)!, load: false)
        #else
        guard let root = projectRoot() else {
            let alert = NSAlert()
            alert.messageText = "无法打开客户端"
            alert.informativeText = "请检查本机应用支持目录权限，或重新下载完整安装包。"
            alert.runModal()
            NSApp.terminate(nil)
            return
        }
        let model = Controller(root)
        #endif
        controller = model
        let panel = Panel(model: model)
        #if DEBUG
        let setupOnly = ProcessInfo.processInfo.environment["PANEL_PREVIEW"]?.contains("setup") == true
        let host = NSHostingView(rootView:setupOnly ? AnyView(panel.setup) : AnyView(panel))
        #else
        let host = NSHostingView(rootView:panel)
        #endif
        window = NSWindow(contentRect: NSRect(origin: .zero, size: Brand.size),
                          styleMask: [.titled, .closable, .miniaturizable, .fullSizeContentView],
                          backing: .buffered, defer: false)
        window.delegate = self
        window.title = "AI4S 论文标注"
        window.titleVisibility = .hidden
        window.titlebarAppearsTransparent = true
        window.backgroundColor = NSColor(Brand.canvas)
        window.isMovableByWindowBackground = true
        window.isReleasedWhenClosed = false
        window.contentView = host
        window.setContentSize(Brand.size)
        window.center()
        window.makeFirstResponder(nil)
        #if DEBUG
        if let dest = ProcessInfo.processInfo.environment["PANEL_PREVIEW"] {
            model.workspaces = [Workspace(name:"2026", blocks:100, done:68, errors:2, running:6, device:"mac-01")]
            for name in ["2025","2024","2023"] {
                model.workspaces.append(Workspace(name:name,blocks:300,done:0,errors:0,running:0))
            }
            model.selected = "2026"
            model.phase = .ready
            precondition(model.arguments(start:true)?.contains("2026") == true)
            model.mode = dest.contains("fixed") ? .fixed : (dest.contains("current") ? .current : .continuous)
            if model.mode == .fixed { model.batches = "8" }
            if dest.contains("timed") {
                model.mode = .timed
                let tomorrow = Calendar.current.date(byAdding:.day,value:1,to:Date())!
                model.deadline = Calendar.current.date(bySettingHour:8,minute:0,second:0,of:tomorrow)!
                if dest.contains("expired") { model.deadline = Date().addingTimeInterval(-3600) }
            }
            precondition(model.arguments(start:false) == ["stop"])
            if dest.contains("run") || dest.contains("stop") || dest.contains("wait") {
                model.active = true
                model.phase = .running
                model.message = "2026 · 已领 12 块，完成 8 块"
            }
            if dest.contains("wait") {
                model.phase = .waiting
                model.message = "暂停领取，5 分钟内尝试恢复当前任务。"
            }
            if dest.contains("cooldown") {
                model.active = true
                model.phase = .cooldown
                model.message = "连续失败或服务异常，4:32 后用 1 个 Agent 试领。"
            }
            if dest.contains("probe") {
                model.active = true
                model.phase = .probe
                model.message = "第 1 次单 Agent 试领，成功后恢复原并行数。"
            }
            if dest.contains("longwait") {
                model.active = true
                model.phase = .waiting
                model.message = "持续断网，已停止计算。联网后自动核对并接续。"
            }
            if dest.contains("stop") {
                model.phase = .finishing
                model.message = "已停止领取，正在提交在途结果。"
            }
            if dest.contains("offline") || setupOnly {
                model.workspaces = []
                model.connectionError = "请先导入管理员发放的接入文件。"
                model.phase = .missing
            }
            if dest.contains("syncerror") {
                model.lastRunWorkspace = model.selected
                model.phase = .error
                model.message = "服务器未确认提交，请核对进度和日志。"
            }
            if dest.contains("invalid") { model.workers = "0" }
            if dest.contains("update") {
                model.pendingUpdate = UpdatePlan(current:"2.1.0",latest:"2.1.1",ticket:"demo",notes:"",app:true)
            }
            window.appearance = NSAppearance(named: dest.contains("dark") ? .darkAqua : .aqua)
            if setupOnly { window.setContentSize(host.fittingSize) }
            host.layoutSubtreeIfNeeded()
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.35) {
                let bitmap = host.bitmapImageRepForCachingDisplay(in: host.bounds)!
                host.cacheDisplay(in: host.bounds, to: bitmap)
                try! bitmap.representation(using: .png, properties: [:])!.write(to: URL(fileURLWithPath: dest))
                self.quitConfirmed = true
                NSApp.terminate(nil)
            }
            return
        }
        #endif
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }
    func applicationShouldTerminateAfterLastWindowClosed(_ app: NSApplication) -> Bool { true }
}

@main struct Main {
    @MainActor static func main() {
        let app = NSApplication.shared
        let delegate = AppDelegate()
        app.delegate = delegate
        app.setActivationPolicy(.regular)
        withExtendedLifetime(delegate) { app.run() }
    }
}
