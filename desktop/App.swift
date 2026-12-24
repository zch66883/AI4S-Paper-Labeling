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
    picker.message = "请选择你信任的项目目录。启动标注时会运行其中的 Python 脚本。"
    picker.canChooseDirectories = true
    picker.canChooseFiles = false
    picker.allowsMultipleSelection = false
    while picker.runModal() == .OK {
        if let url = picker.url, validProject(url) {
            UserDefaults.standard.set(url, forKey: "folder")
            return url
        }
        picker.message = "没有找到标注脚本或分块清单，请选择项目根目录。"
    }
    return nil
}

private enum Phase: String {
    case ready = "待启动", running = "运行中", waiting = "等待网络", finishing = "收尾中", stopped = "已停止"
    case done = "已结束", quota = "额度用尽", error = "需检查", missing = "未连接"
    var tint: Color {
        switch self {
        case .ready, .running, .done: return Brand.accent
        case .quota, .error, .finishing, .missing, .waiting: return .orange
        default: return .secondary
        }
    }
}
private enum Brand {
    static let accent = Color(red: 0.02, green: 0.49, blue: 0.45)
    static let line = Color(nsColor: .separatorColor).opacity(0.55)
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
        return (nil, "本机应用缺少更新组件，请重新下载安装包。")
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
    private var lastRunWorkspace: String?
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
                    self.updateDialog = UpdateDialog(title:"检查更新失败", text:error ?? "无法读取 GitHub 版本信息，请稍后重试。")
                    return
                }
                self.presentUpdate(plan)
            }
        }
    }

    func presentUpdate(_ plan: UpdatePlan) {
        guard plan.app || plan.project else {
            updateDialog = UpdateDialog(title:"已是最新版本", text:"AI4S 论文标注 v\(plan.current) 和配套项目文件均已是最新版本。")
            return
        }
        let title = plan.app ? "发现新版本 v\(plan.latest)" : "项目文件可更新"
        var text = "当前版本 v\(plan.current)"
        if !plan.notes.isEmpty { text += "\n\n" + plan.notes }
        if active || busy {
            updateDialog = UpdateDialog(title:title, text:text+"\n\n本机任务结束后，请再次检查更新并安装。")
            return
        }
        let target = plan.app ? (plan.project ? "应用和配套项目文件" : "应用") : "配套项目文件"
        text += "\n\n将更新\(target)，保留本机设置。" + (plan.app ? "完成后应用会重新打开。" : "")
        updateDialog = UpdateDialog(title:title, text:text, plan:plan)
    }

    func installUpdate(_ plan: UpdatePlan) {
        refresh()
        guard !frozen && !checking else {
            updateDialog = UpdateDialog(title:"暂时不能安装", text:"请等本机任务结束后再更新。")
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
                    self.updateDialog = UpdateDialog(title:"更新完成", text:"配套项目文件已更新，本机设置已保留。")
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
                            self.updateDialog = UpdateDialog(title:"安装已完成", text:"请退出并重新打开应用，以使用新版本。")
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
                self.connectionError = error ?? (list == nil ? "无法读取线上工作区。" : "")
                if self.workspaces.isEmpty && self.connectionError.isEmpty {
                    self.connectionError = "远端 data 目录下暂无工作区。"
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
        if number(workers) == nil { return "并行数请输入正整数。" }
        if !continuous && number(batches) == nil { return "块数请输入正整数。" }
        if let space = current, !continuous, (number(batches) ?? 0) > space.blocks {
            return "该工作区共 \(space.blocks) 块，请调整领取块数。"
        }
        return nil
    }
    var summary: String {
        if installing { return "正在下载并校验更新，请保持应用打开…" }
        if !notice.isEmpty { return notice }
        if active || phase == .error { return message }
        if !connectionError.isEmpty { return connectionError }
        if fetching && current == nil { return "正在读取远端 data 目录…" }
        if let invalid = validation { return invalid }
        if !message.isEmpty && selected == lastRunWorkspace { return message }
        return retry ? "先处理待领取块，再重跑启动时已有的异常块。" : "关闭窗口会中断本机任务，未完成块将标为异常。"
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
                message = "已停止领取，完成正在进行的块后停止。关闭窗口将中断任务。"
            } else if state?.phase == "waiting" {
                phase = .waiting
                message = "GitHub 暂时无法连接，已暂停领取。最多等待 5 分钟，网络恢复后自动继续。"
            } else if let s = state, s.issued > 0 {
                message = "本机 · \(info.workspace) 已领 \(s.issued) 块，完成 \(s.completed) 块" + (s.failed > 0 ? "，异常 \(s.failed) 块。" : "。") + "关闭窗口会中断任务。"
            } else { message = "正在向仓库领取任务…" }
        } else if state?.phase == "finished" && state?.reason == "network_timeout" && selected == info.workspace {
            phase = .error
            message = "等待 GitHub 恢复超时，已停止。请刷新查看远端进度。"
        } else if !connected || selected != info.workspace {
            phase = connected ? .ready : .missing
            message = ""
        } else if let s = state, s.phase == "finished" {
            let counts = "完成 \(s.completed) 块" + (s.failed > 0 ? "，异常 \(s.failed) 块。" : "。")
            switch s.reason {
            case "quota": phase = .quota; message = "额度已用完，已中断本机任务。" + counts
            case "error": phase = .error; message = "会话异常，已停止补领。" + counts
            case "app_closed", "interrupted": phase = .stopped; message = "任务已中断。" + counts
            case "stopped": phase = .stopped; message = "本机已停止。" + counts
            case "empty": phase = .done; message = "没有可领取的块。" + counts
            default: phase = .done; message = "本次已结束。" + counts
            }
        } else {
            phase = .error
            message = "后台任务中断，请检查网络和本机 .local 目录中的日志。"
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
        notice = start ? "正在启动…" : "正在停止补领…"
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
            return (Data(), "读取或执行失败，请检查网络、Git 和本机日志。")
        }
        return (Data(), String(raw.prefix(110)))
    } catch {
        return (Data(), "无法打开项目中的脚本，请检查目录权限。")
    }
}

private struct ActionStyle: ButtonStyle {
    let primary: Bool
    @Environment(\.isEnabled) private var enabled
    func makeBody(configuration: Configuration) -> some View {
        let bg = primary ? Brand.accent : Color(nsColor: .controlBackgroundColor)
        return configuration.label
            .font(.system(size: 15, weight: .semibold))
            .frame(maxWidth: .infinity, minHeight: 43)
            .foregroundStyle(primary ? Color.white : (enabled ? Color.red : Color.secondary))
            .background(bg, in: RoundedRectangle(cornerRadius: 12))
            .overlay(RoundedRectangle(cornerRadius: 12).stroke(primary ? Color.clear : Brand.line))
            .opacity(enabled ? (configuration.isPressed ? 0.68 : 1) : (primary ? 0.5 : 0.65))
            .scaleEffect(configuration.isPressed ? 0.988 : 1)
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
                .font(.system(size: 12, weight: .semibold))
                .frame(width: 35, height: 30).contentShape(Rectangle())
        }.buttonStyle(.plain).accessibilityLabel((plus ? "增加" : "减少") + name)
         .disabled(plus ? (Int(value) ?? 0) >= 9999 : (Int(value) ?? 2) <= 1)
    }
    var body: some View {
        HStack(spacing: 0) {
            if stepper { control(false); Divider().frame(height: 15) }
            TextField("", text: $value)
                .textFieldStyle(.plain)
                .multilineTextAlignment(.center)
                .font(.system(size: 15, weight: .medium, design: .rounded).monospacedDigit())
                .accessibilityLabel(name)
                .frame(width: 56)
            if stepper { Divider().frame(height: 15); control(true) }
        }
        .frame(height: 31)
        .background(Color(nsColor: .textBackgroundColor), in: RoundedRectangle(cornerRadius: 8))
        .overlay(RoundedRectangle(cornerRadius: 8).stroke(Brand.line))
    }
}

private struct Panel: View {
    @ObservedObject var model: Controller
    var body: some View {
        VStack(spacing: 0) {
            HStack(spacing: 13) {
                ZStack {
                    RoundedRectangle(cornerRadius: 13).fill(LinearGradient(
                        colors: [Color(red: 0.09, green: 0.68, blue: 0.60), Brand.accent],
                        startPoint: .topLeading, endPoint: .bottomTrailing))
                    Image(systemName: "doc.text.magnifyingglass")
                        .font(.system(size: 25, weight: .medium)).foregroundStyle(.white)
                }.frame(width: 47, height: 47)
                VStack(alignment: .leading, spacing: 4) {
                    HStack(alignment: .firstTextBaseline, spacing: 7) {
                        Text("AI4S 论文标注").font(.system(size: 20, weight: .semibold))
                        Text("v" + appVersion).font(.system(size: 11, weight: .medium)).foregroundStyle(.secondary)
                    }
                    Text("Astra 6.3 轻度  ·  每块 500 篇").font(.system(size: 12.5)).foregroundStyle(.secondary)
                }
                Spacer(minLength: 0)
                Button { model.checkUpdates() } label: {
                    HStack(spacing: 4) {
                        if model.checking || model.installing {
                            ProgressView().controlSize(.small)
                        } else {
                            Image(systemName: "arrow.down.circle")
                        }
                        Text(model.installing ? "更新中" : model.checking ? "检查中" : "检查更新")
                    }
                    .font(.system(size: 12, weight: .medium))
                    .padding(.vertical, 6).padding(.horizontal, 7)
                    .background(Brand.accent.opacity(0.075), in: RoundedRectangle(cornerRadius: 7))
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain).foregroundStyle(Brand.accent).fixedSize()
                .help("检查应用和配套项目文件更新")
                .disabled(model.checking || model.installing || model.busy)
                HStack(spacing: 6) {
                    Circle().fill(model.phase.tint).frame(width: 7, height: 7)
                    Text(model.phase.rawValue).font(.system(size: 12, weight: .medium))
                }
                .padding(.vertical, 6).padding(.horizontal, 10)
                .background(model.phase.tint.opacity(0.105), in: Capsule())
            }
            .padding(.bottom, 15)
            VStack(spacing: 10) {
                HStack(spacing: 12) {
                    Text(model.active ? "查看工作区进度" : "工作区").fontWeight(.medium)
                    Spacer()
                    if model.workspaces.isEmpty {
                        Text(model.fetching ? "读取中…" : "暂无线上工作区")
                            .foregroundStyle(.secondary)
                    } else {
                        Picker("工作区", selection: $model.selected) {
                            ForEach(model.workspaces) { ws in
                                Text(ws.name).tag(ws.name)
                            }
                        }
                        .labelsHidden().frame(maxWidth: 214, alignment: .trailing)
                        .disabled(model.busy || model.fetching || model.installing)
                    }
                    Button { model.discover() } label: {
                        Image(systemName: "arrow.clockwise")
                            .frame(width: 24, height: 24)
                    }
                    .buttonStyle(.plain).foregroundStyle(Brand.accent)
                    .help("刷新线上工作区和进度").disabled(model.fetching || model.busy || model.installing)
                    .accessibilityLabel("刷新线上工作区和进度")
                }
                if let w = model.current, w.issue == nil {
                    HStack(alignment: .firstTextBaseline) {
                        Text(String(format: "%.2f%%", w.ratio * 100))
                            .font(.system(size: 21, weight: .semibold)).foregroundStyle(Brand.accent)
                        Spacer()
                        Text("已标注 \(w.completed.formatted()) / \(w.count.formatted()) 篇")
                            .font(.system(size: 13))
                    }
                    ProgressView(value: w.ratio).tint(Brand.accent)
                    HStack {
                        Text("已完成 \(w.done) / \(w.blocks) 块")
                        Spacer()
                        Text("进行中 \(w.running)")
                        Spacer()
                        Text("待领取 \(max(0, w.blocks - w.running - w.done - w.errors))")
                        Spacer()
                        Text("异常 \(w.errors)").foregroundStyle(w.errors > 0 ? Color.orange : Color.secondary)
                    }.font(.system(size: 12.5)).foregroundStyle(.secondary)
                } else {
                    HStack {
                        Image(systemName: "cloud")
                        Text(model.fetching ? "正在读取 GitHub…" : "连接到 GitHub 后显示工作区进度")
                    }.font(.system(size: 13)).foregroundStyle(.secondary).frame(height: 67)
                }
            }
            .monospacedDigit().font(.system(size: 14))
            .padding(.vertical, 13).padding(.horizontal, 17)
            .background(Brand.accent.opacity(0.055), in: RoundedRectangle(cornerRadius: 15))
            .padding(.bottom, 12)
            VStack(spacing: 0) {
                HStack {
                    Text("本机并行 Agent 数")
                    Spacer()
                    NumberBox(value: $model.workers, name: "并行数", stepper: true)
                }.frame(height: 50)
                Divider()
                HStack {
                    Text("领取块数")
                    Spacer()
                    Picker("领取块数", selection: $model.continuous) {
                        Text("一直运行").tag(true)
                        Text("指定块数").tag(false)
                    }.pickerStyle(.segmented).labelsHidden().frame(width: 172)
                }.frame(height: 42)
                .padding(.top, 8)
                HStack(spacing: 7) {
                    if model.continuous {
                        Text("持续领取，直到任务领完或额度耗尽。")
                    } else {
                        Text("本机合计领取")
                        NumberBox(value: $model.batches, name: "块数上限")
                        Text("块")
                        Spacer()
                        if let n = model.number(model.batches), let w = model.current, n <= w.blocks {
                            Text("最多 \(min(n * w.size, w.count).formatted()) 篇")
                        }
                    }
                    if model.continuous { Spacer() }
                }
                .font(.system(size: 12.5)).foregroundStyle(.secondary)
                .frame(height: 34).padding(.bottom, 5)
                Divider()
                HStack {
                    Text("允许处理异常块")
                    Spacer()
                    Toggle("允许处理异常块", isOn: $model.retry)
                        .labelsHidden().toggleStyle(.switch).controlSize(.small).tint(Brand.accent)
                }
                .frame(height: 41)
                .help("普通块优先。启动时已有的异常块最多重跑一次，从整块开始。")
            }
            .font(.system(size: 14, weight: .medium))
            .padding(.horizontal, 17)
            .background(Color(nsColor: .controlBackgroundColor).opacity(0.88), in: RoundedRectangle(cornerRadius: 15))
            .overlay(RoundedRectangle(cornerRadius: 15).stroke(Brand.line, lineWidth: 0.8))
            .disabled(model.frozen)
            HStack(spacing: 12) {
                Button { model.act(start: true) } label: {
                    Label("启动", systemImage: "play.fill")
                }.buttonStyle(ActionStyle(primary: true))
                    .disabled(!model.canStart)
                Button { model.act(start: false) } label: {
                    Label("停止", systemImage: "stop.fill")
                }.buttonStyle(ActionStyle(primary: false))
                    .disabled(model.busy || !model.active || model.phase == .finishing)
                    .help("停止新领取，做完已领取的块后退出")
            }.padding(.top, 19)
            Text(model.summary)
                .font(.system(size: 12.5))
                .foregroundStyle(model.validation != nil || model.phase == .error || model.phase == .finishing ? Color.red : Color.secondary)
                .multilineTextAlignment(.center)
                .lineLimit(2).frame(height: 38).padding(.top, 7)
                .help(model.summary)
        }
        .padding(.horizontal, 26).padding(.top, 12).padding(.bottom, 12)
        .frame(width: 486, height: 518)
        .background(Color(nsColor: .windowBackgroundColor))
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
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 486, height: 518),
                          styleMask: [.titled, .closable, .miniaturizable, .fullSizeContentView],
                          backing: .buffered, defer: false)
        window.delegate = self
        window.title = "AI4S 论文标注"
        window.titleVisibility = .hidden
        window.titlebarAppearsTransparent = true
        window.isMovableByWindowBackground = true
        window.isReleasedWhenClosed = false
        window.contentView = host
        window.setContentSize(NSSize(width: 486, height: 518))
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
            precondition(model.arguments(start: true)?.contains("--retry-errors") == model.retry)
            precondition(model.arguments(start: false) == ["stop"])
            if dest.contains("stop") {
                model.active = true
                model.phase = .finishing
                model.message = "已停止领取，完成正在进行的块后停止。关闭窗口将中断任务。"
            }
            if dest.contains("offline") {
                model.workspaces = []
                model.connectionError = "尚未连接 GitHub，请先配置仓库 origin"
                model.phase = .missing
            }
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
