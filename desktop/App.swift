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
    let errorsFirst: Bool?
    let stopOnRefresh: Bool?
    let follow: Bool?
    let deadline: TimeInterval?
    let workspace: String
}
private struct Progress: Decodable {
    let pid: Int32
    let phase: String
    let workspace: String?
    let requeued, probe: Int?
    let processingErrors: Bool?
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
    guard ["scripts/worker.py", "scripts/portal.py", "scripts/dbclient.py", "config.json",
           "scripts/import_papers.py", "uploader/relay.py", "uploader/push.py", "uploader/inbox.py"].allSatisfy({
        fm.fileExists(atPath: client.appendingPathComponent($0).path)
    }) else { return nil }
    let root = home.appendingPathComponent("AI4S-Paper-Labeling")
    do {
        try fm.createDirectory(at:root.appendingPathComponent(".local"), withIntermediateDirectories:true,
                               attributes:[.posixPermissions:0o700])
        return root
    } catch { return nil }
}


// Only the presentation of a deadline uses Beijing time. The scheduler and
// previously saved preferences share the same absolute instant.
private enum ClaimTime {
    static let zone = TimeZone(identifier: "Asia/Shanghai") ?? TimeZone(secondsFromGMT: 8 * 3600)!
    static let locale = Locale(identifier: "zh_CN")
    static let calendar: Calendar = {
        var value = Calendar(identifier: .gregorian)
        value.locale = locale
        value.timeZone = zone
        return value
    }()
    static let formatter: DateFormatter = {
        let value = DateFormatter()
        value.locale = Locale(identifier: "en_US_POSIX")
        value.calendar = calendar
        value.timeZone = zone
        value.dateFormat = "yyyy/MM/dd HH:mm"
        return value
    }()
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

private enum Phase: String, CaseIterable {
    case ready = "就绪", running = "运行中", waiting = "等待重连", finishing = "收尾中", stopped = "已停止"
    case cooldown = "暂停领取", probe = "试领中", delivering = "核对结果", revisit = "等待交回"
    case listening = "等待新数据"
    case done = "已结束", quota = "额度用尽", error = "运行异常", missing = "未连接"

    var tone: Signal {
        switch self {
        case .ready: return .white
        case .running, .done: return .green
        case .waiting, .cooldown, .probe, .finishing, .revisit, .delivering, .listening: return .yellow
        case .quota, .error: return .red
        case .missing, .stopped: return .gray
        }
    }

    var symbol: String {
        switch self {
        case .ready: return "checkmark.circle"
        case .running: return "play.circle.fill"
        case .waiting: return "wifi.slash"
        case .finishing: return "hourglass"
        case .stopped: return "stop.circle.fill"
        case .cooldown: return "pause.circle.fill"
        case .probe: return "arrow.clockwise.circle.fill"
        case .delivering: return "arrow.up.circle.fill"
        case .revisit: return "clock.fill"
        case .listening: return "tray.and.arrow.down.fill"
        case .done: return "checkmark.circle.fill"
        case .quota: return "exclamationmark.octagon.fill"
        case .error: return "exclamationmark.triangle.fill"
        case .missing: return "link"
        }
    }
}

private enum Brand {
    static let size = NSSize(width: 604, height: 600)
    static func adaptive(_ light: Int, _ dark: Int) -> Color {
        Color(nsColor: NSColor(name: nil) { appearance in
            let value = appearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua ? dark : light
            return NSColor(srgbRed: CGFloat(value >> 16) / 255, green: CGFloat(value >> 8 & 255) / 255,
                           blue: CGFloat(value & 255) / 255, alpha: 1)
        })
    }
    static let accent = adaptive(0x1456BD, 0x94C3FF)
    static let solid = Color(.sRGB, red: 0.08, green: 0.36, blue: 0.81)
    static let ink = adaptive(0x142B47, 0xF1F6FE)
    static let muted = adaptive(0x48617B, 0xB0C3D8)
    static let canvas = adaptive(0xE8F3FF, 0x101E30)
    static let surface = adaptive(0xFFFFFF, 0x1C2C40)
    static let line = adaptive(0xD6E4F2, 0x344A62)
    static let outline = adaptive(0xC2D6EB, 0x4A6482)
    static let selector = adaptive(0xECF4FF, 0x263F5D)
    static let track = adaptive(0xECF2F9, 0x132237)
    static let pending = adaptive(0xCDD8E6, 0x526783)
    static let subdued = adaptive(0x60748A, 0x9AAFC5)
    static let inactive = adaptive(0xF2F6FA, 0x223449)
    static let shadow = adaptive(0x264F80, 0x020914)
}

// Blue is reserved for controls. Status also has a label and symbol in every state.
private enum Signal: String, CaseIterable {
    case red, green, yellow, gray, white

    var ink: Color {
        switch self {
        case .red: return Brand.adaptive(0xAE2536, 0xFF9FA8)
        case .green: return Brand.adaptive(0x006949, 0x69E4BC)
        case .yellow: return Brand.adaptive(0x845000, 0xFFCF69)
        case .gray: return Brand.adaptive(0x465A70, 0xBDCCDA)
        case .white: return Brand.ink
        }
    }
    var mark: Color {
        switch self {
        case .red: return Brand.adaptive(0xDD4053, 0xFF7E8B)
        case .green: return Brand.adaptive(0x0B9C72, 0x41CBA3)
        case .yellow: return Brand.adaptive(0xF2B72B, 0xF7C259)
        case .gray: return Brand.adaptive(0x8596AA, 0x91A4BB)
        case .white: return Brand.surface
        }
    }
    var surface: Color {
        switch self {
        case .red: return Brand.adaptive(0xFFF0F2, 0x432630)
        case .green: return Brand.adaptive(0xE9FAF3, 0x123A34)
        case .yellow: return Brand.adaptive(0xFFF7DD, 0x41341C)
        case .gray: return Brand.adaptive(0xF0F3F7, 0x273648)
        case .white: return Brand.surface
        }
    }
}

private struct Feedback {
    let tone: Signal
    let title: String
    let detail: String
    let symbol: String

    init(_ tone: Signal, _ title: String, _ detail: String, _ symbol: String) {
        self.tone = tone
        self.title = title
        self.detail = detail
        self.symbol = symbol
    }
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

#if LOCAL_DEMO
private let appVersion = "2.4.0 · 本地演示"
private let boardURL = URL(string: "http://127.0.0.1:\(Int(ProcessInfo.processInfo.environment["AI4S_DEMO_PORT"]!)!)/")!
#else
private let appVersion = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "开发版"
private let boardURL = URL(string: "http://127.0.0.1:18080/")!
#endif

private func updateHelper<T: Decodable>(_ type: T.Type, in root: URL, plan: UpdatePlan? = nil) -> (T?, String?) {
    guard let helper = Bundle.main.url(forResource: "updater", withExtension: "py") else {
        return (nil, "缺少更新组件，请重新下载应用。")
    }
    var args = ["-I", "-B", helper.path, plan == nil ? "check" : "install", Bundle.main.bundleURL.path]
    if let plan { args.append(plan.ticket) }
    let (data, error) = callScript(in: root, args: args)
    return (try? JSONDecoder().decode(type, from:data), error)
}

private struct WaitingPapers: Decodable {
    let pending, manual: Int
    let unconfirmed: Bool
    let ticket: String
    let folder: String?
}
private struct ImportCounts: Decodable {
    var files, total, added, duplicate, no_abstract, excluded, invalid, known, sent, blocks, pending: Int?
    var created, stopped: Bool?
    var last, issue: String?
}
private struct InboxFiles: Decodable {
    let files: [String]
    let archive, warning: String
}
private struct ImportReply: Decodable {
    let scope: String
    let queues: [String:WaitingPapers]
    let stats: ImportCounts?
    let error: String?
    let visible: InboxFiles?
}
private struct FolderImport {
    var scope = ""
    var workspace = ""
    var path = ""
    var interval = 5
    var watching = false
    var busy = false
    var stopping = false
    var askManual = false
    var session = ""
    var next = Date.distantFuture
    var checked: Date?
    var counts: ImportCounts?
    var queues: [String:WaitingPapers] = [:]
    var issue = ""
    var warning = ""
    var notice = ""
    var ws: String { workspace.trimmingCharacters(in: .whitespacesAndNewlines) }
    var waiting: WaitingPapers? { queues[ws] }
    var pending: Int { waiting?.pending ?? 0 }
    var manual: Int { waiting?.manual ?? 0 }
    var locked: Bool { watching || busy }
    var ready: Bool { !scope.isEmpty && !ws.isEmpty && !path.isEmpty && !busy }
    var hint: String {
        if stopping { return "正在停止，核对已发请求并保存剩余论文…" }
        if !issue.isEmpty { return issue }
        if busy { return notice }
        if !warning.isEmpty { return warning }
        if waiting?.unconfirmed == true {
            return manual > 0 ? "上次尾块尚未确认，请再点一次手动上传核对回执。" : "回执尚未确认，下次检查会先核对原块。"
        }
        if manual > 0 && pending >= 300 { return "下一块超过 4 MiB，请手动确认较小的分块。" }
        if !notice.isEmpty { return notice }
        if pending > 0 { return "上次留下 \(pending) 篇，下一份文件会接着凑满 300 篇。" }
        return "每次检查会自动筛选、去重，满 300 篇就上传一块。"
    }
    var buttonLabel: String {
        if !issue.isEmpty { return "导入异常" }
        if stopping { return "正在停止" }
        if busy { return "检查中" }
        if watching { return "监控中" }
        if pending > 0 { return "待上传 \(pending)" }
        return "论文导入"
    }
}

@MainActor private final class Controller: ObservableObject {
    let folder: URL
    let defaults: UserDefaults
    @Published var workers: String
    @Published var batches: String
    @Published var mode: ClaimMode
    @Published var errorsFirst = false
    @Published var stopOnRefresh = false
    @Published var follow = false
    @Published var deadline: Date
    @Published var phase: Phase = .missing
    @Published var message = ""
    @Published var incompleteRun = false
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
    @Published var archivedCount = 0
    @Published var showSetup = false
    @Published var showImport = false
    @Published var inbox = FolderImport()
    @Published var configuring = false
    @Published var setupMessage = ""
    @Published var setupFailed = false
    @Published var copiedKey = false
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
    var idleForUpdate: Bool { !frozen && !fetching && !checking && !showSetup && !showImport && !inbox.locked && updateDialog == nil }
    var current: Workspace? { workspaces.first { $0.name == selected } }
    var connected: Bool { current?.device != nil && connectionError.isEmpty && !(active && phase == .waiting) }
    var canStart: Bool { !frozen && !fetching && connected && validation == nil }
    var prioritySummary: String {
        let scope = mode == .current ? "当前工作区" : "各工作区"
        return "\(scope)内先处理异常块，再领取普通块和回队块"
    }
    var priorityHelp: String {
        "勾选后点「开始标注」，\(prioritySummary)。仅本次生效，未勾选时跳过异常块。"
    }
    let refreshHelp = "每次新领取前只读取 ChatGPT 周剩余额度。首次记录，之后比上次领取时多就停领，已领任务继续完成。仅本次生效。"
    var followHelp: String {
        switch mode {
        case .current: return "空闲时只等当前工作区的新块，直到手动停止。"
        case .timed: return "等待所有已授权工作区的新块，包括新开放的工作区。到点停领。"
        case .continuous: return "等待所有已授权工作区的新块，包括新开放的工作区。"
        case .fixed: return "指定块数时，当前范围没有可领取任务就结束。"
        }
    }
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
    var archive: URL { local.appendingPathComponent("unsubmitted") }
    func refreshArchive() {
        let values = try? archive.resourceValues(forKeys: [.isDirectoryKey, .isSymbolicLinkKey])
        guard values?.isDirectory == true, values?.isSymbolicLink != true,
              let files = try? FileManager.default.contentsOfDirectory(atPath: archive.path) else {
            archivedCount = 0
            return
        }
        archivedCount = files.filter { $0.hasSuffix(".json") }.count
    }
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
        guard !busy && !active && !installing && !configuring && !inbox.locked else { return }
        configuring = true
        copiedKey = false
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
                    self.copiedKey = copied
                    self.setupFailed = !copied
                    self.setupMessage = copied ? "请将整行公钥私下发给管理员，获取接入文件。" : "复制失败，请重试。"
                } else if let info = try? JSONDecoder().decode(Imported.self, from:data) {
                    self.setupMessage = "已导入 " + String(info.imported.count) + " 个工作区。"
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
        guard !frozen && !checking && !fetching && !showImport && !inbox.locked else {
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
                self.refreshArchive()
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
        tickImport()
        let wasListening = phase == .listening
        refresh()
        if automatic, let plan = pendingUpdate, idleForUpdate {
            installUpdate(plan, background:true)
            return
        }
        if automatic && pendingUpdate == nil && nextCheck <= Date() && !showSetup && !showImport && updateDialog == nil {
            checkUpdates(background:true)
        }
        let interval: TimeInterval = phase == .waiting ? 8 : (active ? 20 : 60)
        if (!wasListening && phase == .listening) || Date().timeIntervalSince(lastQuery) >= interval {
            discover()
        }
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
            return "截止时间已过，请选择未来的时间。"
        }
        return nil
    }

    var hasConnectionProblem: Bool {
        !connectionError.isEmpty && !connectionError.hasPrefix("请先导入")
    }

    // Choose the title, detail, symbol, and color together, even when multiple events overlap.
    var taskFeedback: Feedback {
        if installing {
            return Feedback(.yellow, "更新中", "安装完成后将重新打开应用。", "arrow.down.circle.fill")
        }
        if busy {
            return active
                ? Feedback(.yellow, "停止领取", "正在通知本机任务收尾。", "hourglass")
                : Feedback(.yellow, "启动中", "正在启动本机任务。", "hourglass")
        }
        if !notice.isEmpty {
            return Feedback(.red, active ? "停止失败" : "启动失败", notice, Phase.error.symbol)
        }
        if active { return Feedback(phase.tone, phase.rawValue, message, phase.symbol) }
        if !recoveryNote.isEmpty {
            return Feedback(.yellow, "待确认", recoveryNote, Phase.delivering.symbol)
        }
        if connected, let problem = validation, !timedEnd || number(workers) == nil {
            return Feedback(.red, "检查设置", problem, Phase.error.symbol)
        }
        if phase == .error && !message.isEmpty {
            return Feedback(.red, phase.rawValue, message, phase.symbol)
        }
        if fetching && current == nil {
            return Feedback(.yellow, "连接中", "正在读取工作区…", "network")
        }
        if !connected {
            let hint = hasConnectionProblem ? "请打开「连接设置」核对接入信息。" : "连接服务器后即可开始标注。"
            return Feedback(.gray, "未连接", hint, Phase.missing.symbol)
        }
        if !message.isEmpty && selected == lastRunWorkspace {
            let detail = timedEnd ? message + " 再次领取请调整时间。" : message
            if incompleteRun && (phase == .done || phase == .stopped) {
                return Feedback(.yellow, phase.rawValue, detail, "exclamationmark.circle.fill")
            }
            return Feedback(phase.tone, phase.rawValue, detail, phase.symbol)
        }
        let hint: String
        if stopOnRefresh {
            hint = "每次领取前比较周剩余额度，增加时停领并完成已领任务。"
        } else if follow && mode != .fixed {
            hint = followHelp
        } else if errorsFirst {
            if mode == .fixed, let n = number(batches) {
                hint = "每区先处理异常块，再领普通块和回队块，合计最多 \(n) 块。"
            } else if mode == .timed {
                hint = "每区先处理异常块，再领普通块和回队块，按北京时间停领。"
            } else {
                hint = prioritySummary + "。"
            }
        } else if mode == .fixed, let n = number(batches) {
            hint = "本轮最多领取 \(n) 块，每次领取都计入上限。"
        } else if mode == .timed {
            hint = "按北京时间停领，已领的块继续处理并提交。"
        } else {
            hint = "首次失败回本区队尾，默认只跳过标红的块。"
        }
        return Feedback(.white, Phase.ready.rawValue, hint, Phase.ready.symbol)
    }

    var setupFeedback: Feedback {
        if active { return Feedback(.gray, "任务运行中", "任务结束后可更改连接。", "lock.fill") }
        if configuring { return Feedback(.yellow, "处理中", setupMessage, "hourglass") }
        if setupFailed { return Feedback(.red, "操作失败", setupMessage, Phase.error.symbol) }
        if copiedKey { return Feedback(.green, "已复制公钥", setupMessage, "checkmark.circle.fill") }
        if fetching { return Feedback(.yellow, "连接中", "正在核对设备和工作区。", "network") }
        if connected {
            let detail = setupMessage.isEmpty ? "下次打开应用时会自动连接。" : setupMessage
            return Feedback(.green, "已连接", detail, "checkmark.circle.fill")
        }
        if hasConnectionProblem {
            return Feedback(.red, "连接失败", connectionError, Phase.error.symbol)
        }
        return Feedback(.white, "首次接入", "每台 Mac 单独登记，私钥保存在本机。", "info.circle")
    }

    func openSetup() {
        refreshArchive()
        setupMessage = ""
        copiedKey = false
        setupFailed = false
        showSetup = true
    }

    func refresh() {
        guard !busy else { return }
        let local = folder.appendingPathComponent(".local")
        guard let info: Scheduler = read(local.appendingPathComponent("scheduler.json")) else {
            if active { errorsFirst = false; stopOnRefresh = false; follow = false }
            active = false
            incompleteRun = false
            message = ""
            phase = connected ? .ready : .missing
            return
        }
        let wasActive = active
        completedDeadline = nil
        let running = info.pid > 1 && kill(info.pid, 0) == 0
        let latest: Progress? = read(local.appendingPathComponent("run-state.json"))
        let state = latest?.pid == info.pid ? latest : nil
        active = running
        incompleteRun = !running && ((state?.failed ?? 0) > 0 || (state?.requeued ?? 0) > 0)
        startWorkspace = info.workspace
        let actual = state?.workspace ?? info.workspace
        let moved = lastRunWorkspace != actual
        lastRunWorkspace = actual
        let stop = local.appendingPathComponent("STOP-" + info.device)
        if running {
            if !wasActive {
                errorsFirst = info.errorsFirst ?? false
                stopOnRefresh = info.stopOnRefresh ?? false
                follow = info.follow ?? false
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
                if state?.reason == "quota_refreshed" { message = "周额度已刷新，已停领，正在完成在途任务。" }
                else if state?.reason == "quota_unavailable" { message = "未读到周额度，已停领，正在完成在途任务。" }
                else { message = due ? "已到截止时间，正在完成已领取的块。" : "已停止领取，正在提交在途结果。" }
            } else if state?.phase == "quota_check" {
                message = "正在核对本次领取前的周剩余额度…"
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
            } else if let s = state, s.phase == "listening" {
                phase = .listening
                let scope = mode == .current ? "只检查 \(actual) 的新块" : "检查各授权区的新块和新工作区"
                message = "完成 \(s.completed) 块，每 20 秒" + scope + "。"
            } else if state?.phase == "revisit" {
                phase = .revisit
                message = "\(actual) 仍有在途块，交回后在本区自动接续。"
            } else if let s = state, s.processingErrors == true {
                message = s.issued == 0 ? "正在核对异常块…" : "\(actual) · 处理异常块，已领 \(s.issued) 块，完成 \(s.completed) 块"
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
            case "quota": phase = .quota; message = "额度恢复后点「开始标注」。" + counts
            case "quota_refreshed": phase = .done; message = "周额度已刷新，已停止领取。" + counts
            case "quota_unavailable": phase = .stopped; message = "未读到周额度，已停领。请检查 ChatGPT 登录或取消勾选「刷新」。"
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
            errorsFirst = false
            stopOnRefresh = false
            follow = false
            discover()
        }
    }
    func arguments(start: Bool) -> [String]? {
        if !start { return ["stop"] }
        guard let count = number(workers), canStart else { return nil }
        var args = ["start", "--workspace", selected, "--workers", String(count),
                    "--owner-pid", String(ProcessInfo.processInfo.processIdentifier)]
        if errorsFirst { args.append("--errors-first") }
        if stopOnRefresh { args.append("--stop-on-refresh") }
        if follow && mode != .fixed { args.append("--follow") }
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
                // A short run may finish before the first status poll.
                if start && error == nil && !self.active {
                    self.errorsFirst = false
                    self.stopOnRefresh = false
                    self.follow = false
                }
                if error != nil || (start && !self.active) { self.discover() }
            }
        }
    }
}

@MainActor private extension Controller {
    func openImport() {
        guard !installing && !configuring else { return }
        showImport = true
        if !inbox.locked { runImport("status") }
    }

    func selectInbox() {
        guard !inbox.locked else { return }
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.canCreateDirectories = true
        panel.allowsMultipleSelection = false
        panel.title = "选择论文文件夹"
        panel.prompt = "选择"
        panel.message = "请使用只存放同一工作区论文的专用文件夹。处理后，原件会移到废纸篓。"
        if panel.runModal() == .OK, let location = panel.url {
            inbox.path = location.resolvingSymlinksInPath().path
            inbox.notice = ""
            inbox.warning = ""
            if !inbox.scope.isEmpty { inbox.issue = "" }
        }
    }

    #if LOCAL_DEMO
    func dropDemoPapers() {
        let id = UUID().uuidString
        let rows = (1...100).map { n in
            ["id":id + "-" + String(n), "title":"模拟论文 \(n)", "abstract":"演示用模拟摘要", "article_type":"unknown"]
        }
        let target = folder.appendingPathComponent("模拟收件箱/papers-" + id + ".json")
        do {
            try JSONSerialization.data(withJSONObject:rows).write(to:target,options:.atomic)
            inbox.notice = "已放入 100 篇模拟论文，等待下一次检查。"
        } catch { inbox.issue = "模拟文件写入失败。" }
    }
    #endif

    func beginImport(watch: Bool) {
        guard inbox.ready && !configuring && !installing else { return }
        let name = inbox.ws
        inbox.workspace = name
        let k = "folderImport." + inbox.scope
        defaults.set(inbox.path, forKey:k + ".path")
        defaults.set(name, forKey:k + ".workspace")
        defaults.set(inbox.interval, forKey:k + ".minutes")
        if watch { inbox.watching = true }
        runImport("scan")
    }

    func stopImport() {
        inbox.watching = false
        inbox.next = .distantFuture
        if inbox.busy && !inbox.session.isEmpty {
            inbox.stopping = true
            let path = local.appendingPathComponent("import-" + inbox.session + ".stop")
            do { try Data().write(to: path, options:.atomic) }
            catch { inbox.issue = "停止标记写入失败。请检查本机空间，当前检查结束后不会再启动。" }
        } else {
            inbox.notice = "已停止监控，剩余论文留在文件夹中。"
        }
    }

    func tickImport(at now: Date = Date()) {
        if inbox.busy && !inbox.session.isEmpty && !inbox.stopping {
            let url = local.appendingPathComponent("import-" + inbox.session + ".json")
            if let progress: ImportCounts = read(url) {
                inbox.counts = progress
                if let sent = progress.sent {
                    inbox.notice = "正在上传整块，已确认 \(sent) 篇，剩余 \(progress.pending ?? 0) 篇。"
                } else {
                    inbox.notice = "正在筛选论文，已读取 \(progress.total ?? 0) 篇。"
                }
            }
        }
        if inbox.watching && !inbox.busy && !inbox.askManual && !installing && !configuring && now >= inbox.next {
            runImport("scan")
        }
    }

    func runImport(_ action: String) {
        guard !inbox.busy && !configuring && !installing else { return }
        #if TEST_CONTROLLER || LOCAL_DEMO
        let script = "scripts/demo_import.py"
        #else
        let script = "scripts/import_papers.py"
        #endif
        var command = [script, action]
        let ws = inbox.ws
        let root = folder
        let path = inbox.waiting?.folder ?? inbox.path
        let session = action == "status" ? "" : UUID().uuidString.lowercased().replacingOccurrences(of:"-",with:"")
        if action != "status" {
            guard !inbox.scope.isEmpty && !ws.isEmpty else { return }
            command += ["--workspace",ws,"--session",session,"--scope",inbox.scope]
            if action == "scan" {
                guard !inbox.path.isEmpty else { return }
                command += ["--folder",inbox.path]
            } else if action == "flush" {
                guard let item = inbox.waiting, item.manual > 0 else { return }
                command += ["--ticket",item.ticket]
            }
            inbox.notice = action == "flush" ? "正在核对尾块并上传…" : "正在检查文件夹…"
            inbox.counts = nil
            inbox.warning = ""
        }
        let args = command
        inbox.session = session
        inbox.busy = true
        inbox.issue = ""
        DispatchQueue.global(qos:.utility).async {
            let (data, error) = callScript(in:root, args:args)
            let reply = try? JSONDecoder().decode(ImportReply.self, from:data)
            let fileWarning = fileCleanup(reply?.visible, expectedFolder:path, failed:reply?.error != nil)
            DispatchQueue.main.async {
                let stopping = self.inbox.stopping
                self.inbox.stopping = false
                self.inbox.busy = false
                self.inbox.session = ""
                if !session.isEmpty {
                    try? FileManager.default.removeItem(at:self.local.appendingPathComponent("import-" + session + ".stop"))
                }
                guard let item = reply, error == nil else {
                    self.inbox.issue = error ?? "无法确认本次导入，请检查目录后重试。"
                    self.inbox.watching = false
                    return
                }
                if item.scope != self.inbox.scope {
                    self.inbox = FolderImport()
                    self.inbox.scope = item.scope
                    let k = "folderImport." + item.scope
                    self.inbox.workspace = self.defaults.string(forKey:k + ".workspace") ?? self.selected
                    self.inbox.path = self.defaults.string(forKey:k + ".path") ?? ""
                    let saved = self.defaults.integer(forKey:k + ".minutes")
                    self.inbox.interval = [1,5,10,15,30,60].contains(saved) ? saved : 5
                    #if LOCAL_DEMO
                    self.inbox.path = self.folder.appendingPathComponent("模拟收件箱").path
                    #endif
                }
                self.inbox.queues = item.queues
                if let directory = self.inbox.waiting?.folder, self.inbox.path.isEmpty {
                    self.inbox.path = directory
                }
                guard action != "status" else { return }
                self.inbox.checked = Date()
                self.inbox.counts = item.stats
                self.inbox.warning = fileWarning
                if let failure = item.error {
                    self.inbox.issue = failure
                    if !failure.hasPrefix("HTTP 429") && !failure.hasPrefix("HTTP 5")
                            && !failure.contains("未取得回执") && !failure.contains("SSH 连接") {
                        self.inbox.watching = false
                    }
                }
                if let info = item.stats {
                    if info.stopped == true || stopping {
                        self.inbox.notice = "已停止监控，剩余论文已保留。"
                    } else if (info.invalid ?? 0) > 0 {
                        self.inbox.warning = "已保留 \(info.invalid ?? 0) 份未处理文件。" + (info.issue ?? "")
                    } else if (info.sent ?? 0) > 0 {
                        let origin = info.created == true ? "已创建 \(ws) 工作区" : "\(ws) 已追加 \(info.blocks ?? 0) 块"
                        self.inbox.notice = origin + "，共确认 \(info.sent ?? 0) 篇。"
                    } else if self.inbox.pending > 0 {
                        self.inbox.notice = "剩余 \(self.inbox.pending) 篇已保存在文件夹，可继续等新文件。"
                    } else {
                        self.inbox.notice = (info.known ?? 0) > 0 ? "这些论文已在工作区，无需重复上传。" : "检查完成，暂无新论文。"
                    }
                    if (info.sent ?? 0) > 0 { self.discover() }
                }
                if self.inbox.watching {
                    self.inbox.next = Date().addingTimeInterval(TimeInterval(self.inbox.interval * 60))
                }
            }
        }
    }
}

private func fileCleanup(_ info: InboxFiles?, expectedFolder: String, failed:Bool=false,
                         trash:((URL) throws -> Void)?=nil) -> String {
    guard let info else { return "" }
    #if LOCAL_DEMO || TEST_CONTROLLER || DEBUG
    if trash == nil { return info.warning }
    #endif
    if !info.archive.isEmpty {
        let src = URL(fileURLWithPath:info.archive)
        let expected = URL(fileURLWithPath:expectedFolder).resolvingSymlinksInPath().standardizedFileURL
        let values = try? src.resourceValues(forKeys:[.isSymbolicLinkKey, .isDirectoryKey])
        guard values?.isSymbolicLink == false && values?.isDirectory == true,
              src.deletingLastPathComponent().resolvingSymlinksInPath().path == expected.path,
              src.lastPathComponent.range(of:#"^\.ai4s-processed-[0-9a-f]{32}$"#,options:.regularExpression) != nil
        else { return "原件位置有变化，未移到废纸篓。" }
        if failed { return "导入异常，原件保留在 " + src.lastPathComponent }
        do {
            if let trash { try trash(src) }
            else { try FileManager.default.trashItem(at:src, resultingItemURL:nil) }
        } catch {
            return "剩余数据已保存。废纸篓不可用，原件保留在 " + src.lastPathComponent
        }
    }
    return info.warning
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
        #if TEST_CONTROLLER || LOCAL_DEMO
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
        let fill = enabled ? (primary ? Brand.solid : Brand.surface) : Brand.inactive
        let text = enabled ? (primary ? Color.white : Brand.ink) : Brand.subdued
        let border = enabled ? (primary ? Color.clear : Brand.accent) : Brand.line
        let shape = RoundedRectangle(cornerRadius: 11, style: .continuous)
        return configuration.label
            .font(.system(size: 15, weight: .semibold))
            .frame(maxWidth: .infinity, minHeight: 45)
            .foregroundStyle(text)
            .background(fill, in: shape)
            .overlay(shape.strokeBorder(border))
            .opacity(configuration.isPressed ? 0.75 : 1)
            .contentShape(shape)
    }
}

private struct NumberBox: View {
    @Binding var value: String
    let name: String
    let invalid: Bool
    let locked: Bool

    private func step(_ amount: Int) {
        let prior = max(1, min(9999, Int(value) ?? 1))
        value = String(max(1, min(9999, prior + amount)))
    }

    private func control(_ plus: Bool) -> some View {
        let atLimit = plus ? (Int(value) ?? 0) >= 9999 : (Int(value) ?? 2) <= 1
        return Button { step(plus ? 1 : -1) } label: {
            Image(systemName: plus ? "plus" : "minus")
                .font(.system(size: 12, weight: .semibold)).foregroundStyle(Brand.accent)
                .frame(width: 32, height: 30).contentShape(Rectangle())
        }.buttonStyle(.plain).accessibilityLabel((plus ? "增加" : "减少") + name)
         .disabled(locked || atLimit)
    }

    var body: some View {
        HStack(spacing: 0) {
            control(false)
            Brand.line.frame(width: 1, height: 16)
            Group {
                if locked {
                    Text(value).lineLimit(1).minimumScaleFactor(0.7)
                        .accessibilityLabel(name).accessibilityValue(value)
                } else {
                    TextField("", text: $value)
                        .textFieldStyle(.plain).multilineTextAlignment(.center).accessibilityLabel(name)
                }
            }
            .font(.system(size: 15, weight: .semibold).monospacedDigit())
            .frame(width: 58)
            Brand.line.frame(width: 1, height: 16)
            control(true)
        }
        .frame(height: 30)
        .background(locked ? Brand.inactive : Brand.surface, in: RoundedRectangle(cornerRadius: 8))
        .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(invalid ? Signal.red.mark : Brand.outline))
    }
}

private extension View {
    func panelCard() -> some View {
        let shape = RoundedRectangle(cornerRadius: 16, style: .continuous)
        return self.background(Brand.surface, in: shape)
            .clipShape(shape)
            .overlay(shape.strokeBorder(Brand.line))
            .shadow(color: Brand.shadow.opacity(0.055), radius: 5, x: 0, y: 2)
    }

    func utilityButton() -> some View {
        self.font(.system(size: 13, weight: .medium))
            .padding(.horizontal, 12).frame(height: 31)
            .background(Brand.surface, in: RoundedRectangle(cornerRadius: 8))
            .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(Brand.outline))
            .contentShape(Rectangle())
    }
}

private struct StatusStrip: View {
    let feedback: Feedback
    var expandable = false

    var body: some View {
        HStack(spacing: 10) {
            Image(systemName: feedback.symbol)
                .font(.system(size: 17, weight: .medium)).frame(width: 19)
                .accessibilityHidden(true)
            Text(feedback.title)
                .font(.system(size: 13.5, weight: .semibold)).fixedSize()
            feedback.tone.ink.opacity(0.28).frame(width: 1, height: 15)
            Text(verbatim: feedback.detail)
                .font(.system(size: 12.5)).lineSpacing(2)
                .lineLimit(expandable ? nil : 2).textSelection(.enabled)
                .fixedSize(horizontal: false, vertical: true)
                .frame(maxWidth: .infinity, alignment: .leading)
                .help(feedback.detail)
        }
        .foregroundStyle(feedback.tone.ink)
        .padding(.horizontal, 18).padding(.vertical, 8)
        .frame(minHeight: 52)
        .background { feedback.tone.surface }
        .overlay(alignment: .top) { Brand.line.frame(height: 1) }
        .accessibilityElement(children: .combine)
    }
}

private struct ProgressSummary: View {
    let workspace: Workspace

    private func metric(_ title: String, _ count: Int, _ color: Color) -> some View {
        VStack(spacing: 4) {
            HStack(spacing: 6) {
                Circle().fill(color).frame(width: 8, height: 8)
                Text(title).font(.system(size: 12.5, weight: .medium)).foregroundStyle(Brand.muted)
            }
            Text(count.formatted()).font(.system(size: 20, weight: .semibold, design: .rounded))
                .lineLimit(1).minimumScaleFactor(0.65)
        }
        .frame(maxWidth: .infinity)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("\(title) \(count) 块")
    }

    var body: some View {
        VStack(spacing: 0) {
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Text(String(format: "%.2f%%", workspace.ratio * 100))
                    .font(.system(size: 29, weight: .semibold, design: .rounded))
                Text("完成率").font(.system(size: 13, weight: .medium)).foregroundStyle(Brand.muted)
                Spacer(minLength: 6)
                Text("共 \(workspace.blocks.formatted()) 块")
                    .font(.system(size: 13, weight: .medium)).foregroundStyle(Brand.muted)
            }.lineLimit(1).minimumScaleFactor(0.8).accessibilityElement(children: .combine)
            GeometryReader { frame in
                let unit = frame.size.width / CGFloat(max(1, workspace.blocks))
                HStack(spacing: 0) {
                    Signal.green.mark.frame(width: unit * CGFloat(workspace.done))
                    Signal.yellow.mark.frame(width: unit * CGFloat(workspace.running))
                    Brand.pending.frame(width: unit * CGFloat(workspace.pending))
                    Signal.red.mark.frame(width: unit * CGFloat(workspace.errors))
                }.frame(maxWidth: .infinity, alignment: .leading)
                    .background(Brand.track).clipShape(Capsule())
            }
            .frame(height: 9).padding(.top, 9).accessibilityHidden(true)
            HStack(spacing: 0) {
                metric("已完成", workspace.done, Signal.green.mark)
                Brand.line.frame(width: 1, height: 33)
                metric("进行中", workspace.running, Signal.yellow.mark)
                Brand.line.frame(width: 1, height: 33)
                metric("待领取", workspace.pending, Brand.pending)
                Brand.line.frame(width: 1, height: 33)
                metric("异常", workspace.errors, Signal.red.mark)
            }.padding(.top, 16)
        }.monospacedDigit()
    }
}

private struct ConnectionLabel: View {
    @ObservedObject var model: Controller

    var body: some View {
        let tone: Signal = model.connected ? .green : .gray
        return HStack(spacing: 6) {
            Circle().fill(tone.mark).frame(width: 8, height: 8)
            Text(model.connectionTitle).lineLimit(1).truncationMode(.middle)
                .font(.system(size: 12.5, weight: .medium)).foregroundStyle(tone.ink)
        }.help(model.connectionTitle)
    }
}

private struct ConnectionSheet: View {
    @ObservedObject var model: Controller

    private func connectionStep(_ number: Int, _ title: String, _ hint: String,
                                _ action: String, perform: @escaping () -> Void) -> some View {
        HStack(spacing: 12) {
            Text(String(number)).font(.system(size: 14, weight: .bold, design: .rounded))
                .foregroundStyle(Brand.accent).frame(width: 27, height: 27)
                .background(Brand.selector, in: Circle())
            VStack(alignment: .leading, spacing: 5) {
                Text(title).font(.system(size: 14, weight: .semibold))
                Text(hint).font(.system(size: 12)).foregroundStyle(Brand.muted)
            }
            Spacer(minLength: 0)
            Button(action: perform) {
                Text(action).frame(width: 96).utilityButton()
            }.fixedSize().buttonStyle(.plain).foregroundStyle(Brand.accent)
                .disabled(model.frozen || model.fetching || model.inbox.locked)
        }.padding(.horizontal, 18).frame(height: 76)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 17) {
            HStack {
                Text("连接设置").font(.system(size: 19, weight: .semibold)).fixedSize()
                Spacer(minLength: 14)
                ConnectionLabel(model: model)
            }
            VStack(spacing: 0) {
                connectionStep(1, "申请设备权限", "将本机公钥私下发给管理员。", "复制本机公钥") {
                    model.deviceAction("public-key")
                }
                Brand.line.frame(height: 1).padding(.horizontal, 18)
                connectionStep(2, "验证并连接", "选择管理员发来的 .device.json 文件。", "导入接入文件…") {
                    model.importProfile()
                }
                StatusStrip(feedback: model.setupFeedback, expandable: true)
            }.panelCard()
            if model.archivedCount > 0 {
                HStack(spacing: 10) {
                    Image(systemName: "archivebox").foregroundStyle(Brand.accent)
                    Text("有 \(model.archivedCount) 份未提交结果已保留，不会自动重传。")
                        .font(.system(size: 12)).foregroundStyle(Brand.muted)
                    Spacer()
                    Button("查看归档") { NSWorkspace.shared.open(model.archive) }
                        .buttonStyle(.link).foregroundStyle(Brand.accent)
                }
            }
            HStack(spacing: 10) {
                Button("查看本机日志") { NSWorkspace.shared.open(model.local) }.buttonStyle(.link).foregroundStyle(Brand.accent)
                Spacer()
                Button("重新连接") {
                    model.openSetup()
                    model.discover()
                }.disabled(model.configuring || model.fetching || model.busy)
                Button("完成") { model.showSetup = false }
                    .keyboardShortcut(.defaultAction).disabled(model.configuring)
            }
        }
        .font(.system(size: 13.5)).padding(22).frame(width: 486)
        .foregroundStyle(Brand.ink).tint(Brand.accent).background(Brand.canvas)
        .interactiveDismissDisabled(model.configuring)
    }
}

private struct ImportSheet: View {
    @ObservedObject var model: Controller
    private var state: FolderImport { model.inbox }
    private func clock(_ date: Date) -> String {
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier:"zh_CN")
        formatter.dateFormat = "HH:mm:ss"
        return formatter.string(from:date)
    }

    private var heading: some View {
        HStack(spacing: 10) {
            Image(systemName: "folder.fill").font(.system(size:19)).foregroundStyle(Brand.accent)
            Text("论文导入").font(.system(size:19, weight:.semibold))
            if state.watching {
                Label("监控中", systemImage:"checkmark.circle.fill").font(.system(size:12,weight:.medium))
                    .foregroundStyle(Signal.green.ink)
            }
            Spacer()
            Button("完成") { model.showImport = false }
                .buttonStyle(.link).keyboardShortcut(.cancelAction)
        }
    }

    private var options: some View {
        VStack(alignment:.leading, spacing:13) {
            HStack(spacing:9) {
                Text("目标工作区").fontWeight(.medium)
                TextField("输入年份或名称", text:$model.inbox.workspace).textFieldStyle(.roundedBorder)
                    .frame(maxWidth:148)
                Menu {
                    ForEach(Set(model.workspaces.map(\.name)).union(state.queues.keys).sorted(by:>),id:\.self) { name in
                        Button(name + (state.queues[name].map { " · 本机待传 \($0.pending) 篇" } ?? "")) {
                            model.inbox.workspace = name
                            if let path = model.inbox.queues[name]?.folder { model.inbox.path = path }
                        }
                    }
                } label: {
                    Image(systemName:"chevron.down.circle").foregroundStyle(Brand.accent)
                }.menuStyle(.borderlessButton).menuIndicator(.hidden).fixedSize().help("选择已有或本机待传的工作区")
                Spacer(minLength: 4)
                Text("每").foregroundStyle(Brand.muted)
                Picker("检查间隔", selection: $model.inbox.interval) {
                    ForEach([1,5,10,15,30,60], id:\.self) { n in Text("\(n) 分钟").tag(n) }
                }.labelsHidden().frame(width:89)
                Text("检查").foregroundStyle(Brand.muted)
            }
            Brand.line.frame(height:1)
            HStack(spacing:11) {
                Image(systemName:"folder").font(.system(size:17)).foregroundStyle(Brand.accent)
                VStack(alignment:.leading,spacing:4) {
                    Text(state.path.isEmpty ? "请选择专用论文文件夹" : URL(fileURLWithPath:state.path).lastPathComponent)
                        .font(.system(size:14,weight:.medium)).lineLimit(1).truncationMode(.middle)
                    Text(state.path.isEmpty ? "每个文件夹对应一个工作区" : (state.path as NSString).abbreviatingWithTildeInPath)
                        .font(.system(size:12)).foregroundStyle(Brand.muted).lineLimit(1).truncationMode(.middle)
                }.help(state.path)
                Spacer(minLength:6)
                #if LOCAL_DEMO
                Text("仅模拟数据").font(.system(size:12)).foregroundStyle(Brand.accent)
                #else
                Button { model.selectInbox() } label: { Text("选择文件夹…").utilityButton() }
                    .buttonStyle(.plain).fixedSize().foregroundStyle(Brand.accent)
                #endif
            }
        }.padding(16).panelCard().disabled(state.locked)
    }

    private func metric(_ name:String, _ number:Int, _ emphasis:Bool=false) -> some View {
        VStack(alignment:.leading,spacing:6) {
            Text(name).font(.system(size:12)).foregroundStyle(Brand.muted)
            Text("\(number)").font(.system(size:23,weight:.semibold,design:.rounded))
                .foregroundStyle(emphasis ? Brand.accent : Brand.ink).monospacedDigit().lineLimit(1).minimumScaleFactor(0.7)
        }.frame(maxWidth:.infinity,alignment:.leading)
    }

    private var summary: some View {
        let stats=state.counts
        let filtered=(stats?.no_abstract ?? 0)+(stats?.excluded ?? 0)
        let duplicate=(stats?.duplicate ?? 0)+(stats?.known ?? 0)
        return VStack(alignment:.leading,spacing:13) {
            HStack(spacing:12) {
                metric("本次读取",stats?.total ?? 0)
                metric("筛除 / 重复",filtered+duplicate)
                metric("本次上传",stats?.sent ?? 0)
                metric("本机待传",state.busy ? stats?.pending ?? state.pending : state.pending,true)
            }
            Brand.line.frame(height:1)
            HStack(alignment:.center,spacing:8) {
                if state.busy { ProgressView().controlSize(.small) }
                else {
                    Image(systemName: !state.issue.isEmpty || !state.warning.isEmpty ? "exclamationmark.triangle" : "info.circle")
                        .foregroundStyle(!state.issue.isEmpty ? Signal.red.ink : !state.warning.isEmpty ? Signal.yellow.ink : Brand.accent)
                }
                Text(state.hint).font(.system(size:12.5)).foregroundStyle(state.issue.isEmpty ? Brand.muted : Signal.red.ink)
                    .lineLimit(3).help(state.hint).fixedSize(horizontal:false, vertical:true)
                Spacer(minLength:0)
            }.frame(minHeight:22)
            HStack {
                Button {
                    let folder = state.waiting?.folder ?? state.path
                    NSWorkspace.shared.open(URL(fileURLWithPath:folder))
                } label: { Label("打开文件夹",systemImage:"folder") }
                    .buttonStyle(.link).disabled(state.path.isEmpty && state.waiting?.folder == nil)
                #if LOCAL_DEMO
                Button("模拟新增 100 篇") { model.dropDemoPapers() }.buttonStyle(.link).disabled(state.busy)
                #endif
                Spacer()
                Button {
                    model.inbox.askManual = true
                } label: {
                    Text(state.manual > 0 ? "手动上传尾块（\(state.manual) 篇）" : "手动上传尾块").utilityButton()
                }.buttonStyle(.plain).foregroundStyle(Brand.accent).fixedSize()
                    .disabled(state.busy || state.manual == 0 || state.scope.isEmpty)
            }
        }.padding(16).panelCard()
    }

    var body: some View {
        VStack(alignment:.leading,spacing:14) {
            heading
            options
            VStack(alignment:.leading, spacing:5) {
                Text("只读取本层 JSON 和 JSONL，按 ID 去重。满 300 篇自动上传，首块可建区。")
                #if LOCAL_DEMO
                Text("不足 300 篇另存为 JSON。演示只处理临时文件，退出后清理。")
                #else
                Text("不足 300 篇另存为 JSON。处理完的原件移到废纸篓，未写完的文件保留。")
                #endif
            }.font(.system(size:12.5)).foregroundStyle(Brand.muted).padding(.horizontal,2)
            summary
            HStack {
                if state.watching && !state.busy {
                    Text("下次检查 " + clock(state.next))
                } else if let checked = state.checked {
                    Text("上次检查 " + clock(checked))
                } else { Text("首次启动立即检查") }
                Spacer()
                Text("关闭此面板后继续监控，退出应用后停止")
            }.font(.system(size:12)).foregroundStyle(Brand.muted)
            HStack(spacing:12) {
                Button { model.beginImport(watch:false) } label: { Label("立即检查",systemImage:"arrow.clockwise") }
                    .buttonStyle(ActionStyle(primary:false)).disabled(!state.ready)
                Button {
                    if state.locked { model.stopImport() }
                    else { model.beginImport(watch:true) }
                } label: {
                    Label(state.stopping ? "正在停止" : state.watching ? "停止监控" : state.busy ? "停止检查" : "开始监控",
                          systemImage:state.locked ? "stop.fill" : "play.fill")
                }.buttonStyle(ActionStyle(primary:true))
                    .disabled(state.stopping || (!state.ready && !state.locked) || (state.busy && state.session.isEmpty))
            }
        }.padding(20).frame(width:540).font(.system(size:13.5))
        .foregroundStyle(Brand.ink).tint(Brand.accent).background(Brand.canvas)
        .onChange(of:model.inbox.workspace) { _ in
            if !model.inbox.locked {
                model.inbox.counts = nil
                model.inbox.notice = ""
                model.inbox.warning = ""
                if !model.inbox.scope.isEmpty { model.inbox.issue = "" }
            }
        }
        .alert("手动上传尾块？",isPresented:$model.inbox.askManual) {
            Button("取消",role:.cancel) {}
            Button("确认上传") { model.runImport("flush") }
        } message: {
            Text("将本机等待的 \(state.manual) 篇发往「\(state.ws)」。这是一次手动操作，后续仍须满 300 篇才会自动上传。")
        }
    }
}

private struct Panel: View {
    @ObservedObject var model: Controller
    #if LOCAL_DEMO
    @State private var sending = false
    @State private var receipt = "模拟标注，不消耗额度"
    @State private var nextYear = 2027
    private func sendSample(newWorkspace: Bool) {
        guard !sending && model.connected else { return }
        sending = true
        let name = newWorkspace ? String(nextYear) : model.selected
        let root = model.folder
        DispatchQueue.global(qos: .userInitiated).async {
            let (data, problem) = callScript(in: root, args: ["scripts/demo_send.py",name])
            DispatchQueue.main.async {
                sending = false
                if problem == nil, newWorkspace { nextYear += 1 }
                receipt = problem ?? String(decoding:data,as:UTF8.self).trimmingCharacters(in:.whitespacesAndNewlines)
                model.discover()
            }
        }
    }
    #endif
    private static let icon = Bundle.main.url(forResource: "AppIcon", withExtension: "icns")
        .flatMap { NSImage(contentsOf: $0) }

    private var header: some View {
        HStack(spacing: 10) {
            if let icon = Self.icon {
                Image(nsImage: icon).resizable().interpolation(.high).frame(width: 53, height: 53)
                    .accessibilityHidden(true)
            }
            VStack(alignment: .leading, spacing: 4) {
                HStack(alignment: .firstTextBaseline, spacing: 7) {
                    Text("AI4S 论文标注").font(.system(size: 20, weight: .semibold))
                    Text("v" + appVersion).font(.system(size: 12, weight: .medium)).foregroundStyle(Brand.muted)
                }
                ConnectionLabel(model: model)
            }
            Spacer(minLength: 8)
            Button { model.openImport() } label: {
                Label(model.inbox.buttonLabel, systemImage: model.inbox.watching ? "folder.badge.gearshape" : "folder.badge.plus").utilityButton()
            }.fixedSize().buttonStyle(.plain)
                .foregroundStyle(!model.inbox.issue.isEmpty ? Signal.red.ink : model.inbox.watching ? Signal.green.ink : Brand.accent)
                .disabled(model.installing || model.configuring)
                .help("选择 Mac 上的论文文件夹，监控新文件或手动上传尾块")
            #if LOCAL_DEMO
            Label("模拟数据",systemImage:"desktopcomputer").foregroundStyle(Brand.muted)
            #else
            Button { model.openSetup() } label: {
                Label("连接设置", systemImage: "slider.horizontal.3").utilityButton()
            }.fixedSize().buttonStyle(.plain).foregroundStyle(Brand.accent).disabled(model.installing)
            #endif
        }.frame(height: 50).padding(.leading, -4)
    }

    private var workspaceSelector: some View {
        HStack(spacing: 11) {
            Text("工作区").font(.system(size: 16, weight: .semibold))
            if !model.workspaces.isEmpty && (model.connected || model.workspaces.count > 1) {
                Menu {
                    Picker("工作区", selection: $model.selected) {
                        ForEach(model.workspaces) { ws in Text(ws.name).tag(ws.name) }
                    }.pickerStyle(.inline)
                } label: {
                    HStack(spacing: 8) {
                        Text(model.selected).lineLimit(1).truncationMode(.middle)
                        Image(systemName: "chevron.down").font(.system(size: 10, weight: .bold))
                    }
                    .font(.system(size: 14, weight: .semibold)).foregroundStyle(Brand.accent)
                    .padding(.horizontal, 11).frame(height: 28)
                    .background(Brand.selector, in: RoundedRectangle(cornerRadius: 7))
                    .contentShape(Rectangle())
                }
                .menuStyle(.button).buttonStyle(.plain).menuIndicator(.hidden)
                .frame(maxWidth: 194, alignment: .leading)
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
                    }.font(.system(size: 13, weight: .medium))
                }.buttonStyle(.plain).foregroundStyle(Brand.accent).help("在浏览器中打开服务器看板")
                Brand.line.frame(width: 1, height: 15)
            }
            Button { model.discover() } label: {
                Group {
                    if model.fetching { ProgressView().controlSize(.small) }
                    else { Image(systemName: "arrow.clockwise").font(.system(size: 14, weight: .medium)) }
                }.frame(width: 26, height: 28).contentShape(Rectangle())
            }
            .buttonStyle(.plain).foregroundStyle(Brand.accent)
            .help("刷新工作区和进度").disabled(model.fetching || model.busy || model.installing)
            .accessibilityLabel("刷新工作区和进度")
        }.frame(height: 28)
    }

    private var emptyProgress: some View {
        let waiting = model.phase == .waiting
        let problem = model.hasConnectionProblem
        let tone: Signal = waiting || model.fetching ? .yellow : (problem ? .red : .gray)
        let title = waiting ? "正在重新连接" : (model.fetching ? "正在读取工作区" : (problem ? "无法读取进度" : "连接后查看工作区进度"))
        let detail = waiting ? "连接恢复后自动刷新进度。" : (model.fetching ? "" : (problem ? model.connectionError : "首次使用请在「连接设置」中申请设备权限。"))
        return VStack(spacing: 8) {
            Image(systemName: waiting ? "wifi.slash" : (problem && !model.fetching ? "exclamationmark.triangle" : "network"))
                .font(.system(size: 25)).foregroundStyle(tone.ink).accessibilityHidden(true)
            Text(title).font(.system(size: 15, weight: .semibold)).foregroundStyle(tone.ink)
            if !detail.isEmpty {
                Text(detail).font(.system(size: 13)).foregroundStyle(Brand.muted)
                    .multilineTextAlignment(.center).lineLimit(3).textSelection(.enabled).help(detail)
            }
        }.frame(maxWidth: .infinity, maxHeight: .infinity)
    }

    private var progressCard: some View {
        VStack(spacing: 10) {
            workspaceSelector
            if model.connected, let workspace = model.current {
                ProgressSummary(workspace: workspace)
            } else {
                emptyProgress
            }
        }
        .padding(.horizontal, 18).padding(.vertical, 15)
        .frame(height: 186, alignment: .top)
        .panelCard()
    }

    private func modeButton(_ choice: ClaimMode) -> some View {
        let selected = model.mode == choice
        let shape = RoundedRectangle(cornerRadius: 7, style: .continuous)
        return Button { model.mode = choice } label: {
            Text(choice.title).font(.system(size: 13.5, weight: selected ? .semibold : .medium))
                .foregroundStyle(selected ? Brand.accent : Brand.muted)
                .frame(maxWidth: .infinity, minHeight: 32)
                .background(selected ? Brand.surface : Color.clear, in: shape)
                .overlay(shape.strokeBorder(selected ? Brand.outline : Color.clear))
                .contentShape(shape)
        }
        .buttonStyle(ModeStyle()).accessibilityAddTraits(selected ? .isSelected : [])
        .disabled(model.frozen)
    }

    // Keep the selected mode legible when the active task locks the controls.
    private struct ModeStyle: ButtonStyle {
        func makeBody(configuration: Configuration) -> some View {
            configuration.label.opacity(configuration.isPressed ? 0.7 : 1)
        }
    }

    private var scope: some View {
        HStack(spacing: 8) {
            Image(systemName: model.mode == .timed ? "clock" : (model.mode == .current ? "tray" : "square.stack"))
                .font(.system(size: 13, weight: .medium)).foregroundStyle(Brand.muted).accessibilityHidden(true)
            Text(model.scopeDescription)
                .foregroundStyle(Brand.muted).lineLimit(1).truncationMode(.middle).help(model.scopeDescription)
            Spacer(minLength: 0)
            if model.mode == .fixed {
                Text("上限").foregroundStyle(Brand.muted)
                NumberBox(value: $model.batches, name: "本轮领取上限",
                          invalid: model.number(model.batches) == nil, locked: model.frozen)
                Text("块")
            } else if model.mode == .timed {
                let pastDue = !model.active && !model.timedEnd && TimeInterval(model.cutoff) <= Date().timeIntervalSince1970
                Text("截止（北京时间）").fixedSize().foregroundStyle(pastDue ? Signal.red.ink : Brand.muted)
                if model.frozen {
                    Text(ClaimTime.formatter.string(from: model.deadline)).monospacedDigit()
                } else {
                    DatePicker("领取截止时间（北京时间）", selection: $model.deadline, displayedComponents: [.date, .hourAndMinute])
                        .datePickerStyle(.compact).labelsHidden().fixedSize()
                        .environment(\.locale, ClaimTime.locale)
                        .environment(\.calendar, ClaimTime.calendar)
                        .environment(\.timeZone, ClaimTime.zone)
                        .accessibilityLabel("领取截止时间（北京时间）")
                        .help("按北京时间（UTC+8）停止领取，已领的块继续处理并提交。")
                        .padding(2).overlay(RoundedRectangle(cornerRadius: 6).strokeBorder(pastDue ? Signal.red.mark : Color.clear))
                }
            }
        }.font(.system(size: 13, weight: .medium)).frame(height: 32)
    }

    private var settings: some View {
        VStack(spacing: 0) {
            VStack(spacing: 12) {
                HStack(spacing: 7) {
                    Text("本机任务").font(.system(size: 16, weight: .semibold)).fixedSize()
                    Spacer(minLength: 0)
                    Toggle("异常", isOn: $model.errorsFirst)
                        .toggleStyle(.checkbox).font(.system(size: 13, weight: .medium))
                        .foregroundStyle(model.errorsFirst ? Brand.accent : Brand.muted)
                        .fixedSize().disabled(model.frozen)
                        .help(model.priorityHelp).accessibilityHint(model.priorityHelp)
                    Toggle("刷新", isOn: $model.stopOnRefresh)
                        .toggleStyle(.checkbox).font(.system(size: 13, weight: .medium))
                        .foregroundStyle(model.stopOnRefresh ? Brand.accent : Brand.muted)
                        .fixedSize().disabled(model.frozen)
                        .help(model.refreshHelp).accessibilityHint(model.refreshHelp)
                    Toggle("等待新数据", isOn: Binding(
                        get: { model.mode != .fixed && model.follow },
                        set: { model.follow = $0 }))
                        .toggleStyle(.checkbox).font(.system(size: 13, weight: .medium))
                        .foregroundStyle(model.follow && model.mode != .fixed ? Brand.accent : Brand.muted)
                        .fixedSize().disabled(model.frozen || model.mode == .fixed)
                        .help(model.followHelp).accessibilityHint(model.followHelp)
                    Spacer(minLength: 0)
                    HStack(spacing: 10) {
                        Text("并行 Agent 数").font(.system(size: 13, weight: .medium)).foregroundStyle(Brand.muted).fixedSize()
                        NumberBox(value: $model.workers, name: "并行 Agent 数",
                                  invalid: model.number(model.workers) == nil, locked: model.frozen)
                    }.help("每个 Agent 同时处理 1 块")
                }.frame(height: 30)
                HStack(spacing: 0) {
                    ForEach(ClaimMode.allCases, id: \.self) { choice in modeButton(choice) }
                }
                .padding(3).background(Brand.track, in: RoundedRectangle(cornerRadius: 10))
                .accessibilityElement(children: .contain).accessibilityLabel("领取方式")
                scope
            }.padding(.horizontal, 18).padding(.top, 16).padding(.bottom, 12)
            StatusStrip(feedback: model.taskFeedback)
        }
        .panelCard()
    }

    private var actions: some View {
        HStack(spacing: 12) {
            if model.needsSetup {
                #if LOCAL_DEMO
                Button("重新连接本地演示") { model.discover() }.buttonStyle(ActionStyle(primary:true))
                #else
                Button { model.openSetup() } label: {
                    Label("连接服务器", systemImage: "link")
                }.buttonStyle(ActionStyle(primary:true)).disabled(model.frozen)
                #endif
            } else {
                Button { model.act(start: true) } label: {
                    Label("开始标注", systemImage: "play.fill")
                }.buttonStyle(ActionStyle(primary: true)).disabled(!model.canStart)
                    .help(model.errorsFirst ? model.prioritySummary : "开始标注，跳过标红的异常块")
            }
            Button { model.act(start: false) } label: {
                Label("停止领取", systemImage: "stop.fill")
            }.buttonStyle(ActionStyle(primary: false))
                .disabled(model.busy || !model.active || model.phase == .finishing)
                .help("停止领取新块，已领的块继续处理并提交")
        }
    }

    private var updateBar: some View {
        HStack(spacing: 8) {
            Toggle("自动更新", isOn:$model.automatic)
                .toggleStyle(.checkbox).font(.system(size:12.5)).fixedSize().disabled(model.installing)
                .help("启动时和每 6 小时检查正式版，本机任务结束后安装并重启。")
            Spacer(minLength:0)
            if model.checking || model.installing { ProgressView().controlSize(.small) }
            if !model.updateStatus.isEmpty {
                let failure = !model.updateNote.isEmpty && !model.checking && !model.installing && model.pendingUpdate == nil
                HStack(spacing: 4) {
                    if failure { Image(systemName: "exclamationmark.triangle.fill") }
                    Text(model.updateStatus).lineLimit(1).help(model.updateStatus)
                }.font(.system(size: 12)).foregroundStyle(failure ? Signal.yellow.ink : Brand.muted)
            }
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
            settings.padding(.top, 14)
            actions.padding(.top, 15)
            #if LOCAL_DEMO
            HStack(spacing: 10) {
                Button("给 \(model.selected) 追加 300 篇") { sendSample(newWorkspace:false) }
                Button("新建 \(String(nextYear)) 工作区") { sendSample(newWorkspace:true) }
                Spacer(minLength:0)
                Text(sending ? "上传中…" : receipt).lineLimit(1).help(receipt).foregroundStyle(Brand.muted)
            }.font(.system(size:12.5)).frame(height:26).disabled(sending || !model.connected).padding(.top,10)
            #else
            updateBar.padding(.top, 10)
            #endif
        }
        .padding(.horizontal, 20).padding(.top, 10).padding(.bottom, 12)
        .frame(width: Brand.size.width, height: Brand.size.height)
        .foregroundStyle(Brand.ink).tint(Brand.accent).background(Brand.canvas)
        .sheet(isPresented:$model.showSetup) { ConnectionSheet(model: model) }
        .sheet(isPresented:$model.showImport) { ImportSheet(model: model) }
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
        if model.inbox.busy {
            model.stopImport()
            model.showImport = true
            return false
        }
        if model.installing || model.busy || model.configuring { return false }
        guard model.active && !quitConfirmed else { return true }
        let alert = NSAlert()
        alert.messageText = "本机还有任务正在处理"
        alert.informativeText = "立即退出会让未完成块回到原工作区，不增加失败次数。若要完成已领任务，请点「停止领取」等待收尾。"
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
        #if LOCAL_DEMO
        guard let port = ProcessInfo.processInfo.environment["AI4S_DEMO_PORT"], UInt16(port) != nil else {
            NSApp.terminate(nil)
            return
        }
        let defaults = UserDefaults(suiteName:"ai4s.demo." + UUID().uuidString)!
        defaults.set(false,forKey:"autoInstall")
        let model = Controller(URL(fileURLWithPath:FileManager.default.currentDirectoryPath),defaults:defaults)
        model.follow = true
        #elseif DEBUG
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
        let importOnly = ProcessInfo.processInfo.environment["PANEL_PREVIEW"]?.contains("import") == true
        let host = NSHostingView(rootView:setupOnly ? AnyView(ConnectionSheet(model: model)) :
            (importOnly ? AnyView(ImportSheet(model:model)) : AnyView(panel)))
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
            if dest.contains("large") {
                model.workspaces[0] = Workspace(name:"2026", blocks:123456, done:121080, errors:211, running:23, device:"mac-laboratory-team-device-00001")
            }
            if dest.contains("zero") {
                model.workspaces[0] = Workspace(name:"2026", blocks:0, done:0, errors:0, running:0, device:"mac-01")
            }
            if dest.contains("complete") {
                model.workspaces[0] = Workspace(name:"2026", blocks:100, done:100, errors:0, running:0, device:"mac-01")
                model.phase = .done
                model.lastRunWorkspace = model.selected
                model.message = "完成 8 块"
            }
            model.mode = dest.contains("fixed") ? .fixed : (dest.contains("current") ? .current : .continuous)
            if model.mode == .fixed { model.batches = "8" }
            if dest.contains("timed") {
                model.mode = .timed
                let tomorrow = ClaimTime.calendar.date(byAdding:.day,value:1,to:Date())!
                model.deadline = ClaimTime.calendar.date(bySettingHour:8,minute:0,second:0,of:tomorrow)!
                if dest.contains("expired") { model.deadline = Date().addingTimeInterval(-3600) }
            }
            precondition(model.arguments(start:false) == ["stop"])
            model.errorsFirst = dest.contains("priority") || dest.contains("errorsrun")
            model.stopOnRefresh = dest.contains("refresh")
            model.follow = dest.contains("follow")
            if dest.contains("listening") {
                model.follow = true
                model.active = true
                model.phase = .listening
                model.message = model.mode == .current ? "每 20 秒检查 2026 工作区，收到新块后自动领取。" :
                    "每 20 秒检查新工作区和追加块，收到后自动领取。"
            }
            if dest.contains("run") || dest.contains("stop") || dest.contains("wait") {
                model.active = true
                model.phase = .running
                model.message = "2026 · 已领 12 块，完成 8 块"
            }
            if dest.contains("errorsrun") {
                model.message = "2026 · 处理异常块，已领 2 块，完成 1 块"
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
            if dest.contains("offline") || (setupOnly && !dest.contains("connected")) {
                model.workspaces = []
                model.connectionError = "请先导入管理员发放的接入文件。"
                model.phase = .missing
            }
            if dest.contains("syncerror") {
                model.lastRunWorkspace = model.selected
                model.phase = .error
                model.message = "服务器未确认提交，请核对进度和日志。"
            }
            if dest.contains("partial") {
                model.incompleteRun = true
                model.lastRunWorkspace = model.selected
                model.phase = .done
                model.message = "完成 7 块，未完成 1 块，回队 1 次"
            }
            if dest.contains("stopped") {
                model.active = false
                model.phase = .stopped
                model.lastRunWorkspace = model.selected
                model.message = "完成 8 块"
            }
            if dest.contains("longtext") {
                model.phase = .error
                model.lastRunWorkspace = model.selected
                model.message = "服务器未确认提交，请核对进度和日志。完成 12,554 块，未完成 17 块，回队 66 次"
            }
            if dest.contains("archived") { model.archivedCount = 6 }
            if dest.contains("recovery") {
                model.recoveryNote = "待提交结果尚未确认，已保留。请检查网络、设备授权和日志。"
            }
            if dest.contains("quota") {
                model.phase = .quota
                model.lastRunWorkspace = model.selected
                model.message = "额度恢复后点「开始标注」。完成 7 块，未完成 1 块"
            }
            if dest.contains("importerror") {
                model.setupFailed = true
                model.setupMessage = "文件与本机公钥不匹配，请选择管理员为这台 Mac 签发的接入文件。"
            }
            if dest.contains("copied") {
                model.copiedKey = true
                model.setupMessage = "请将整行公钥私下发给管理员，获取接入文件。"
            }
            if dest.contains("auth") {
                model.connectionError = "设备授权失效，请联系管理员重新签发接入文件。"
            }
            if dest.contains("badcount") { model.batches = "0" }
            if dest.contains("invalid") { model.workers = "0" }
            if dest.contains("update") {
                model.pendingUpdate = UpdatePlan(current:"2.2.2",latest:"2.2.3",ticket:"demo",notes:"",app:true)
            }
            window.appearance = NSAppearance(named: dest.contains("dark") ? .darkAqua : .aqua)
            if importOnly {
                model.inbox.scope = "preview"
                model.inbox.workspace = "2026"
                if !dest.contains("empty") {
                    model.inbox.path = "/Users/demo/Documents/论文收件箱"
                    model.inbox.watching = true
                    model.inbox.next = Date(timeIntervalSince1970:1800000000)
                    model.inbox.queues["2026"] = WaitingPapers(pending:200,manual:200,unconfirmed:false,ticket:"demo",folder:nil)
                    model.inbox.counts = ImportCounts(total:500, sent:300)
                    model.inbox.notice = "2026 已追加 1 块，共确认 300 篇。"
                }
                if dest.contains("failure") {
                    model.inbox.issue = "未取得回执，原块已保留。请检查网络和设备连接。"
                }
            }
            if setupOnly || importOnly { window.setContentSize(host.fittingSize) }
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
