import AppKit
import SwiftUI
import Foundation

private struct Scheduler: Decodable {
    let pid: Int32
    let device: String
    let workers: Int
    let batches: Int?
    let workspace: String
    let retry: Bool
}
private struct Progress: Decodable {
    let pid: Int32
    let phase: String
    let issued, completed, failed: Int
    let reason: String
}

private func read<T: Decodable>(_ file: URL) -> T? {
    guard let data = try? Data(contentsOf: file) else { return nil }
    return try? JSONDecoder().decode(T.self, from: data)
}

private func validProject(_ url: URL) -> Bool {
    ["scripts/worker.py", "config.json", "scripts/monitor.py", ".git"].allSatisfy {
        FileManager.default.fileExists(atPath: url.appendingPathComponent($0).path)
    }
}

private func projectRoot() -> URL? {
    let folder = Bundle.main.bundleURL.deletingLastPathComponent()
    var paths = [folder, folder.appendingPathComponent("AI4S-Paper-Labeling")]
    if let prior = UserDefaults.standard.url(forKey: "folder") { paths.append(prior) }
    if let url = paths.first(where: validProject) { return url }
    let picker = NSOpenPanel()
    picker.title = "选择 AI4S-Paper-Labeling 项目文件夹"
    picker.message = "选择用 Git 克隆的项目文件夹。"
    picker.canChooseDirectories = true
    picker.canChooseFiles = false
    picker.allowsMultipleSelection = false
    while picker.runModal() == .OK {
        if let url = picker.url, validProject(url) {
            UserDefaults.standard.set(url, forKey: "folder")
            return url
        }
        picker.message = "未找到 .git、scripts 或 config.json。请选择项目根目录。"
    }
    return nil
}

private enum Phase: String {
    case ready = "待启动", running = "运行中", waiting = "等待同步", finishing = "正在停止", stopped = "已停止"
    case done = "已结束", quota = "额度用尽", error = "运行异常", missing = "未连接"
    var tint: Color {
        switch self {
        case .ready, .running, .done: return Brand.accent
        case .quota, .missing, .waiting: return Brand.warning
        case .error, .finishing: return Brand.danger
        case .stopped: return Brand.muted
        }
    }
}

private enum Brand {
    static let size = NSSize(width: 486, height: 511)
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
    static let danger = adaptive(0xBF343D, 0xFF9196)
}

private struct Workspace: Decodable, Identifiable {
    let name: String
    let blocks, count, completed, done, errors, running, size: Int
    let issue: String?
    var id: String { name }
    var ratio: Double { count > 0 ? Double(completed) / Double(count) : 0 }
}

private struct UpdatePlan: Decodable {
    let current, latest, ticket, notes: String
    let app, project: Bool
}
private struct UpdateDialog: Identifiable {
    let id = UUID()
    let title, text: String
    var plan: UpdatePlan? = nil
}
private struct Installed: Decodable { let restart: Bool }

private let appVersion = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "开发版"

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
    @Published var continuous: Bool
    @Published var retry = false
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
    private var lastQuery = Date.distantPast
    fileprivate var lastRunWorkspace: String?
    var frozen: Bool { busy || active || installing }
    var current: Workspace? { workspaces.first { $0.name == selected } }
    var connected: Bool { current != nil && connectionError.isEmpty }
    var canStart: Bool { !frozen && !checking && !fetching && connected && validation == nil }
    init(_ url: URL, defaults: UserDefaults = .standard, load: Bool = true) {
        folder = url
        self.defaults = defaults
        workers = defaults.string(forKey: "workers") ?? "4"
        batches = defaults.string(forKey: "batches") ?? "1"
        continuous = !defaults.bool(forKey: "fixedCount")
        selected = defaults.string(forKey: "workspace") ?? ""
        refresh()
        if load { discover() }
    }
    func checkUpdates() {
        guard !checking && !installing && !busy else { return }
        checking = true
        let root = folder
        DispatchQueue.global(qos: .userInitiated).async {
            let (plan, error) = updateHelper(UpdatePlan.self, in:root)
            DispatchQueue.main.async {
                self.checking = false
                self.refresh()
                guard let plan else {
                    self.updateDialog = UpdateDialog(title:"检查更新失败", text:error ?? "无法读取 GitHub 版本信息，请重试。")
                    return
                }
                self.presentUpdate(plan)
            }
        }
    }

    func presentUpdate(_ plan: UpdatePlan) {
        guard plan.app || plan.project else {
            updateDialog = UpdateDialog(title:"已是最新版本", text:"当前版本 v\(plan.current)，项目文件已同步。")
            return
        }
        let title = plan.app ? "发现新版本 v\(plan.latest)" : "项目文件可更新"
        var text = "当前版本 v\(plan.current)"
        if !plan.notes.isEmpty { text += "\n\n" + plan.notes }
        if active || busy {
            updateDialog = UpdateDialog(title:title, text:text+"\n\n请在本机任务结束后更新。")
            return
        }
        let target = plan.app ? (plan.project ? "应用和配套项目文件" : "应用") : "配套项目文件"
        text += "\n\n更新\(target)，保留本机设置。" + (plan.app ? "更新后自动重启应用。" : "")
        updateDialog = UpdateDialog(title:title, text:text, plan:plan)
    }

    func installUpdate(_ plan: UpdatePlan) {
        refresh()
        guard !frozen && !checking else {
            updateDialog = UpdateDialog(title:"暂时不能安装", text:"请在本机任务结束后更新。")
            return
        }
        installing = true
        let root = folder
        DispatchQueue.global(qos: .userInitiated).async {
            let (result, error) = updateHelper(Installed.self, in:root, plan:plan)
            DispatchQueue.main.async {
                guard let result else {
                    self.installing = false
                    self.updateDialog = UpdateDialog(title:"未完成更新", text:error ?? "无法确认安装结果，请再次检查版本。")
                    return
                }
                if !result.restart {
                    self.installing = false
                    self.discover()
                    self.updateDialog = UpdateDialog(title:"更新完成", text:"项目文件已更新。")
                    return
                }
                let config = NSWorkspace.OpenConfiguration()
                config.createsNewApplicationInstance = true
                NSWorkspace.shared.openApplication(at:Bundle.main.bundleURL, configuration:config) { app, _ in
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
        guard !fetching && !installing else { return }
        fetching = true
        notice = ""
        let root = folder
        DispatchQueue.global(qos: .utility).async {
            let (data, error) = callScript(in: root, args: ["scripts/monitor.py", "--workspaces"])
            let list = try? JSONDecoder().decode([Workspace].self, from: data)
            DispatchQueue.main.async {
                self.lastQuery = Date()
                self.fetching = false
                self.workspaces = list ?? []
                self.connectionError = error ?? (list == nil ? "无法读取工作区，请刷新。" : "")
                if self.workspaces.isEmpty && self.connectionError.isEmpty {
                    self.connectionError = "GitHub 上还没有工作区。"
                }
                if self.current == nil {
                    let prior = self.defaults.string(forKey: "workspace") ?? ""
                    self.selected = self.workspaces.contains(where: { $0.name == prior }) ?
                        prior : (self.workspaces.first?.name ?? "")
                }
                self.refresh()
            }
        }
    }
    func tick() {
        refresh()
        if Date().timeIntervalSince(lastQuery) >= 60 && !busy { discover() }
    }
    func remember() {
        guard !active else { return }
        if let n = number(workers) { defaults.set(String(n), forKey: "workers") }
        if let n = number(batches) { defaults.set(String(n), forKey: "batches") }
        if connected { defaults.set(selected, forKey: "workspace") }
        defaults.set(!continuous, forKey: "fixedCount")
        notice = ""
    }
    func number(_ value: String) -> Int? {
        guard let n = Int(value.trimmingCharacters(in: .whitespaces)), n > 0 else { return nil }
        return n
    }
    var validation: String? {
        if active { return nil }
        if let issue = current?.issue { return issue }
        if number(workers) == nil { return "并行数请填正整数。" }
        if !continuous && number(batches) == nil { return "块数请填正整数。" }
        if let space = current, !continuous, (number(batches) ?? 0) > space.blocks {
            return "最多可选 \(space.blocks) 块。"
        }
        return nil
    }
    var summary: String {
        if installing { return "正在安装更新…" }
        if !notice.isEmpty { return notice }
        if active { return message }
        if fetching && current == nil { return "正在读取工作区…" }
        if !connectionError.isEmpty { return connectionError }
        if let invalid = validation { return invalid }
        if !message.isEmpty && selected == lastRunWorkspace { return message }
        if !continuous, let n = number(batches), let w = current, n <= w.blocks {
            return "本机最多标注 \(min(n * w.size, w.count).formatted()) 篇"
        }
        return retry ? "先领普通块，再重试已有的异常块。" : ""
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
        let running = info.pid > 1 && kill(info.pid, 0) == 0
        let latest: Progress? = read(local.appendingPathComponent("run-state.json"))
        let state = latest?.pid == info.pid ? latest : nil
        active = running
        lastRunWorkspace = info.workspace
        let stop = local.appendingPathComponent("STOP-" + info.device)
        if running {
            if !wasActive {
                workers = String(info.workers)
                continuous = info.batches == nil
                if let n = info.batches { batches = String(n) }
                selected = info.workspace
                retry = info.retry
            }
            let closing = FileManager.default.fileExists(atPath: stop.path) || state?.phase == "draining"
            phase = closing ? .finishing : .running
            if closing {
                message = "完成已领取的块后停止。请保持窗口打开。"
            } else if state?.phase == "waiting" {
                phase = .waiting
                message = "已暂停领取，同步恢复后继续。最多等待 5 分钟。"
            } else if state?.phase == "maintenance" {
                message = "正在整理本机缓存，完成后继续领取。"
            } else if let s = state, s.issued > 0 {
                message = "\(info.workspace) · 已领 \(s.issued) 块，完成 \(s.completed) 块"
                    + (s.failed > 0 ? "，异常 \(s.failed) 块" : "")
            } else { message = "正在领取任务…" }
        } else if state?.phase == "finished" && state?.reason == "network_timeout" && selected == info.workspace {
            phase = .error
            message = "同步超时，已停止。请刷新进度。"
        } else if !connected || selected != info.workspace {
            phase = connected ? .ready : .missing
            message = ""
        } else if let s = state, s.phase == "finished" {
            let counts = "完成 \(s.completed) 块" + (s.failed > 0 ? "，异常 \(s.failed) 块" : "")
            switch s.reason {
            case "quota": phase = .quota; message = counts
            case "sync_error": phase = .error; message = "同步失败，请查看本机日志。" + counts
            case "error": phase = .error; message = "会话失败，已停止领取。" + counts
            case "app_closed", "interrupted": phase = .stopped; message = "任务中断。" + counts
            case "stopped": phase = .stopped; message = counts
            case "empty": phase = .done; message = "没有可领取的块。" + counts
            default: phase = .done; message = counts
            }
        } else {
            phase = .error
            message = "任务中断，请查看 .local 中的日志。"
        }
        if wasActive && !running {
            retry = false
            discover()
        }
    }
    func arguments(start: Bool) -> [String]? {
        if !start { return ["stop"] }
        guard let count = number(workers), canStart, let space = current else { return nil }
        var args = ["start", "--workspace", selected, "--workers", String(min(count, space.blocks)),
                    "--owner-pid", String(ProcessInfo.processInfo.processIdentifier)]
        if !continuous, let n = number(batches) { args += ["--blocks", String(n)] }
        if retry { args.append("--retry-errors") }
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
    proc.arguments = ["python3"] + args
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
            return (Data(), "脚本执行失败，请查看 .local 中的日志。")
        }
        if raw.contains("找不到 Codex CLI") { return (Data(), "未找到 Codex CLI，请先安装。") }
        if raw.contains("git fetch 失败") || raw.contains("GitHub 暂时无法连接") {
            return (Data(), "无法连接 GitHub，请检查网络后刷新。")
        }
        if raw.contains("尚未连接 GitHub") { return (Data(), "请先配置 Git 远程仓库 origin。") }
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

private struct RetrySwitch: ToggleStyle {
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    func makeBody(configuration: Configuration) -> some View {
        Button { configuration.isOn.toggle() } label: {
            Capsule()
                .fill(configuration.isOn ? Brand.solid : Brand.adaptive(0xC7D1DF, 0x4D5D70))
                .frame(width: 35, height: 20)
                .overlay(alignment: configuration.isOn ? .trailing : .leading) {
                    Circle().fill(Color.white).frame(width: 16, height: 16).padding(2)
                }
                .animation(reduceMotion ? nil : .easeOut(duration: 0.12), value: configuration.isOn)
                .frame(height: 32).contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityRepresentation { Toggle(isOn: configuration.$isOn) { configuration.label }.toggleStyle(.switch) }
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
    private static let icon = Bundle.main.url(forResource: "AppIcon", withExtension: "icns")
        .flatMap { NSImage(contentsOf: $0) }

    private var header: some View {
        HStack(spacing: 9) {
            if let icon = Self.icon {
                Image(nsImage: icon).resizable().interpolation(.high).frame(width: 54, height: 54)
                    .accessibilityHidden(true)
            }
            VStack(alignment: .leading, spacing: 4) {
                HStack(alignment: .firstTextBaseline, spacing: 7) {
                    Text("AI4S 论文标注").font(.system(size: 20, weight: .semibold))
                    Text("v" + appVersion).font(.system(size: 11.5, weight: .medium)).foregroundStyle(Brand.muted)
                }
                Text("Astra 6.3 轻度  ·  每块 \(model.current.flatMap { $0.size > 0 ? $0.size : nil } ?? 500) 篇")
                    .font(.system(size: 12.5)).foregroundStyle(Brand.muted)
            }
            Spacer(minLength: 4)
            Button { model.checkUpdates() } label: {
                HStack(spacing: 5) {
                    if model.checking || model.installing { ProgressView().controlSize(.small) }
                    else { Image(systemName: "arrow.down.circle").font(.system(size: 14)) }
                    Text(model.installing ? "更新中" : model.checking ? "检查中" : "检查更新")
                }
                .font(.system(size: 13, weight: .medium))
                .frame(height: 32).padding(.horizontal, 4).contentShape(Rectangle())
            }
            .buttonStyle(.plain).foregroundStyle(Brand.accent).fixedSize()
            .help("检查应用和项目更新").disabled(model.checking || model.installing || model.busy)
        }
        .padding(.leading, -4)
    }

    private var workspaceSelector: some View {
        HStack(spacing: 10) {
            Text("工作区").font(.system(size: 14, weight: .semibold))
            if !model.workspaces.isEmpty {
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
                .disabled(model.busy || model.fetching || model.installing)
                .accessibilityLabel("选择工作区").accessibilityValue(model.selected)
                .help(model.active ? "切换查看进度，本机任务保持不变" : "选择工作区")
            }
            Spacer(minLength: 0)
            if let w = model.current, w.issue == nil {
                Text("共 \(w.blocks) 块").font(.system(size: 12.5)).foregroundStyle(Brand.muted).fixedSize()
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
            if let w = model.current, w.issue == nil {
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    Text(String(format: "%.2f%%", w.ratio * 100))
                        .font(.system(size: 26, weight: .semibold)).foregroundStyle(Brand.accent)
                    Spacer(minLength: 0)
                    Text("已标注 \(w.completed.formatted()) / \(w.count.formatted()) 篇")
                        .font(.system(size: 13)).foregroundStyle(Brand.muted)
                }.lineLimit(1).minimumScaleFactor(0.85).padding(.top, 10)
                GeometryReader { geo in
                    Capsule().fill(Brand.track).overlay(alignment: .leading) {
                        Capsule().fill(Brand.accent).frame(width: geo.size.width * min(1, max(0, w.ratio)))
                    }
                }
                .frame(height: 7).padding(.top, 8).accessibilityHidden(true)
                HStack(spacing: 0) {
                    metric("已完成", w.done)
                    Brand.line.frame(width: 1, height: 26)
                    metric("进行中", w.running, color: w.running > 0 ? Brand.accent : Brand.ink)
                    Brand.line.frame(width: 1, height: 26)
                    metric("待领取", max(0, w.blocks - w.running - w.done - w.errors))
                    Brand.line.frame(width: 1, height: 26)
                    metric("异常", w.errors, color: w.errors > 0 ? Brand.danger : Brand.ink)
                }.padding(.top, 17)
            } else {
                VStack(spacing: 10) {
                    Image(systemName: model.fetching ? "cloud" : "icloud.slash")
                        .font(.system(size: 23)).accessibilityHidden(true)
                    Text(model.fetching ? "正在读取工作区…" : (model.current?.issue ?? model.connectionError))
                        .multilineTextAlignment(.center).lineLimit(3).textSelection(.enabled)
                }.font(.system(size: 13)).foregroundStyle(Brand.muted).frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
        .monospacedDigit().padding(.vertical, 15).frame(height: 174, alignment: .top)
        .panelCard()
    }

    private func mode(_ title: String, continuous: Bool) -> some View {
        let selected = model.continuous == continuous
        return Button { model.continuous = continuous } label: {
            Text(title).font(.system(size: 12.5, weight: .medium))
                .foregroundStyle(selected ? Brand.accent : Brand.muted)
                .frame(width: 78, height: 26)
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
                Text(model.continuous ? "领取方式" : "领取上限")
                if !model.continuous {
                    NumberBox(value: $model.batches, name: "本机领取块数")
                    Text("块").foregroundStyle(Brand.muted)
                }
                Spacer()
                HStack(spacing: 0) {
                    mode("持续领取", continuous: true)
                    mode("指定块数", continuous: false)
                }.padding(2).background(Brand.track, in: RoundedRectangle(cornerRadius: 8))
                 .accessibilityElement(children: .contain).accessibilityLabel("领取方式")
                 .help("有空位就领取，直到没有可领的块或额度用尽。也可以指定本机总块数。")
            }.frame(height: 46)
            Brand.line.frame(height: 1)
            HStack {
                Text("重试异常块")
                Spacer()
                Toggle("重试异常块", isOn: $model.retry)
                    .toggleStyle(RetrySwitch())
            }
            .frame(height: 46).help("先领普通块，再从头重试启动前已有的异常块。每块只重试一次。")
        }
        .font(.system(size: 14, weight: .medium)).panelCard().disabled(model.frozen)
    }

    private var status: some View {
        let loading = model.fetching && model.current == nil && !model.active
        let invalid = model.validation != nil && model.current?.issue == nil
        let issue = model.current?.issue != nil && !model.active
        let commandFailed = !model.notice.isEmpty && !model.busy
        let warn = invalid || issue || commandFailed || model.phase == .error || model.phase == .finishing
        let tint = warn ? Brand.danger : (loading ? Brand.muted : model.phase.tint)
        let title: String
        if commandFailed { title = model.active ? "停止失败" : "启动失败" }
        else if invalid { title = "检查设置" }
        else if issue { title = "工作区异常" }
        else if loading { title = "连接中" }
        else { title = model.phase.rawValue }
        let showDetail = model.active || (model.connected && !issue) || model.installing || commandFailed
        return HStack(spacing: 8) {
            Text("本机任务").font(.system(size: 14, weight: .semibold)).fixedSize()
            if showDetail && !model.summary.isEmpty {
                let showClose = model.active && model.phase == .running && !commandFailed
                VStack(alignment: .leading, spacing: 2) {
                    Text(model.summary).foregroundStyle(warn ? Brand.danger : Brand.muted)
                        .lineLimit(showClose ? 1 : 2).help(model.summary)
                    if showClose { Text("关闭窗口会中断标注。").foregroundStyle(Brand.muted) }
                }.font(.system(size: 12))
            }
            Spacer(minLength: 0)
            HStack(spacing: 5) {
                Circle().fill(tint).frame(width: 7, height: 7)
                Text(title).font(.system(size: 12.5, weight: .medium)).foregroundStyle(tint)
            }.fixedSize()
        }.frame(height: 49).padding(.horizontal, 4)
    }

    private var actions: some View {
        HStack(spacing: 12) {
            Button { model.act(start: true) } label: {
                Label("启动标注", systemImage: "play.fill")
            }.buttonStyle(ActionStyle(primary: true)).disabled(!model.canStart)
            Button { model.act(start: false) } label: {
                Label("停止", systemImage: "stop.fill")
            }.buttonStyle(ActionStyle(primary: false))
                .disabled(model.busy || !model.active || model.phase == .finishing)
                .help("停止领取，完成已领取的块后停止")
        }
    }

    var body: some View {
        VStack(spacing: 0) {
            header.padding(.bottom, 12)
            progressCard
            status
            settings
            actions.padding(.top, 16)
        }
        .padding(.horizontal, 22).padding(.top, 4).padding(.bottom, 19)
        .frame(width: Brand.size.width, height: Brand.size.height)
        .foregroundStyle(Brand.ink).tint(Brand.accent).background(Brand.canvas)
        .alert(item: $model.updateDialog) { dialog in
            if let plan = dialog.plan {
                return Alert(title:Text(dialog.title), message:Text(dialog.text),
                             primaryButton:.default(Text("立即更新")) { model.installUpdate(plan) },
                             secondaryButton:.cancel(Text("稍后")))
            }
            return Alert(title:Text(dialog.title), message:Text(dialog.text), dismissButton:.default(Text("好")))
        }
        .onChange(of: model.selected) { _ in
            if !model.active { model.retry = false }
            model.remember()
            model.refresh()
        }
        .onChange(of: model.workers) { _ in model.remember() }
        .onChange(of: model.batches) { _ in model.remember() }
        .onChange(of: model.continuous) { _ in model.remember() }
        .onReceive(Timer.publish(every: 1.5, on: .main, in: .common).autoconnect()) { _ in
            model.tick()
        }
    }
}

@MainActor private class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate {
    private var controller: Controller?
    func windowShouldClose(_ sender: NSWindow) -> Bool { controller?.installing != true }
    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        controller?.installing == true ? .terminateCancel : .terminateNow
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
        guard let root = projectRoot() else { NSApp.terminate(nil); return }
        let model = Controller(root)
        #endif
        controller = model
        let host = NSHostingView(rootView: Panel(model: model))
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
            model.workspaces = [Workspace(name: "2026", blocks: 372, count: 185804, completed: 0, done: 0,
                                           errors: 0, running: 0, size: 500, issue: nil)]
            model.selected = "2026"
            model.phase = .ready
            precondition(model.arguments(start: true)?.contains("2026") == true)
            model.continuous = !dest.contains("fixed")
            model.retry = !model.continuous
            if !model.continuous { model.batches = "8" }
            precondition(model.arguments(start: true)?.contains("--retry-errors") == model.retry)
            precondition(model.arguments(start: false) == ["stop"])
            if dest.contains("run") || dest.contains("stop") || dest.contains("wait") {
                model.workspaces = [Workspace(name: "2026", blocks: 372, count: 185804, completed: 63000,
                                    done: 126, errors: 2, running: 8, size: 500, issue: nil)]
                model.active = true
                model.phase = .running
                model.message = "2026 · 已领 12 块，完成 8 块"
            }
            if dest.contains("wait") {
                model.phase = .waiting
                model.message = "已暂停领取，同步恢复后继续。最多等待 5 分钟。"
            }
            if dest.contains("stop") {
                model.active = true
                model.phase = .finishing
                model.message = "完成已领取的块后停止。请保持窗口打开。"
            }
            if dest.contains("offline") {
                model.workspaces = []
                model.connectionError = "无法连接 GitHub，请检查网络后刷新。"
                model.phase = .missing
            }
            if dest.contains("maintenance") {
                model.active = true
                model.phase = .running
                model.message = "正在整理本机缓存，完成后继续领取。"
            }
            if dest.contains("syncerror") {
                model.lastRunWorkspace = model.selected
                model.phase = .error
                model.message = "同步失败，请查看本机日志。完成 3 块，异常 2 块"
            }
            if dest.contains("invalid") { model.workers = "0" }
            window.appearance = NSAppearance(named: dest.contains("dark") ? .darkAqua : .aqua)
            host.layoutSubtreeIfNeeded()
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.35) {
                let bitmap = host.bitmapImageRepForCachingDisplay(in: host.bounds)!
                host.cacheDisplay(in: host.bounds, to: bitmap)
                try! bitmap.representation(using: .png, properties: [:])!.write(to: URL(fileURLWithPath: dest))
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
