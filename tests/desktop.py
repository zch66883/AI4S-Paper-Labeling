"""Compile the real Swift controller. Use an isolated local database and simulated Codex."""
import json
from pathlib import Path
import subprocess as sp
import tempfile
from database import ROOT, Client, check, cluster, local_api, scalar

scenario = r'''
@main struct Scenario {
    @MainActor static func main() async throws {
        let root = URL(fileURLWithPath: FileManager.default.currentDirectoryPath)
        let name = "org.ai4s.test." + UUID().uuidString
        let preferences = UserDefaults(suiteName:name)!
        defer { preferences.removePersistentDomain(forName:name) }
        let model = Controller(root, defaults:preferences)
        func waitFor(_ check: () -> Bool) async throws {
            for _ in 0..<320 {
                try await Task.sleep(nanoseconds:80_000_000)
                model.refresh()
                if !model.busy && !model.fetching && !model.configuring && check() { return }
            }
            fatalError(model.taskFeedback.detail + " — " + model.phase.rawValue + " " + model.connectionError + " " + model.setupMessage)
        }
        try await waitFor { !model.connected }
        precondition(!model.canStart && model.connectionTitle == "未连接" && model.automatic)
        precondition(!model.errorsFirst && model.arguments(start:true) == nil)
        precondition(model.taskFeedback.tone == .gray && model.setupFeedback.tone == .white)
        precondition(Set(Phase.allCases.map(\.tone)) == Set(Signal.allCases))
        for phase in Phase.allCases {
            precondition(NSImage(systemSymbolName:phase.symbol, accessibilityDescription:nil) != nil)
        }
        let archive = model.archive
        try FileManager.default.createDirectory(at:archive,withIntermediateDirectories:true)
        for n in 1...6 { try Data().write(to: archive.appendingPathComponent("\(n).json")) }
        model.openSetup()
        precondition(model.archivedCount == 6 && model.recoveryNote.isEmpty)
        try FileManager.default.removeItem(at:archive)
        model.openSetup()
        precondition(model.archivedCount == 0)
        print("PASS  连接设置显示保留结果份数，独立于自动补交状态")
        model.setupMessage = "复制成功"
        model.copiedKey = true
        precondition(model.setupFeedback.tone == .green && model.setupFeedback.title.contains("复制"))
        model.openSetup()
        precondition(!model.copiedKey && model.setupMessage.isEmpty)
        model.deviceAction("import", path:root.appendingPathComponent("missing.json").path)
        try await waitFor {model.setupFailed}
        precondition(model.setupFeedback.tone == .red && !model.canStart)
        model.openSetup()
        precondition(!model.setupFailed && model.setupFeedback.tone == .white)
        model.showSetup = false
        model.deviceAction("import", path:root.appendingPathComponent("fixture.json").path)
        try await waitFor { model.connected }
        precondition(model.current?.blocks==4 && model.current?.done==0 && model.canStart)
        precondition(model.taskFeedback.tone == .white && model.setupFeedback.tone == .green)
        model.notice = "无法启动"
        precondition(model.taskFeedback.tone == .red && model.taskFeedback.title == "启动失败")
        model.notice = ""
        model.recoveryNote = "结果待确认"
        precondition(model.taskFeedback.tone == .yellow && model.taskFeedback.detail == model.recoveryNote)
        model.recoveryNote = ""
        print("PASS  五种提示色与状态图标、未连接、复制公钥、导入失败与恢复、待确认结果")
        precondition(model.connectionTitle.contains("已连接") && model.connectionTitle.contains("test-0"))
        let first = model.selected
        let second = model.workspaces.first(where: { $0.name != first })!.name
        model.selected=second
        precondition(!model.canStart)
        model.discover()
        try await waitFor { model.connected }
        precondition(model.current?.blocks == 2 && model.current?.device=="test-1")
        model.selected=first
        model.discover()
        try await waitFor { model.connected }
        model.workers = "0"
        precondition(!model.canStart && model.taskFeedback.detail.contains("并行"))
        precondition(model.taskFeedback.tone == .red && model.taskFeedback.title == "检查设置")
        model.workers = "4"
        model.mode = .fixed
        model.batches = "2"
        precondition(model.taskFeedback.detail.contains("2 块") && model.canStart)
        model.batches = "5"
        precondition(model.canStart && model.taskFeedback.detail.contains("5 块") && model.arguments(start:true)!.suffix(2)==["--blocks","5"])
        precondition(!model.arguments(start:true)!.contains("--errors-first"))
        precondition(!model.stopOnRefresh && !model.arguments(start:true)!.contains("--stop-on-refresh"))
        model.follow = true
        precondition(!model.arguments(start:true)!.contains("--follow"))
        for selection in [ClaimMode.continuous, .current, .timed] {
            model.mode = selection
            model.deadline = Date().addingTimeInterval(7200)
            precondition(model.arguments(start:true)!.contains("--follow"))
            precondition(model.taskFeedback.detail.contains(selection == .current ? "只等当前工作区" : "所有已授权工作区"))
            if selection == .timed { precondition(model.taskFeedback.detail.contains("到点停领")) }
        }
        model.follow = false
        model.mode = .fixed
        model.errorsFirst = true
        model.refresh()
        precondition(!model.active && !model.busy && model.errorsFirst && model.taskFeedback.detail.contains("先处理异常块"))
        precondition(model.arguments(start:true)!.suffix(3)==["--errors-first","--blocks","5"])
        model.mode = .timed
        model.batches = "0"
        model.deadline = Date().addingTimeInterval(-90)
        precondition(!model.canStart && model.validation!.contains("截止时间") && model.arguments(start:true)==nil)
        precondition(model.taskFeedback.tone == .red && model.taskFeedback.detail == model.validation)
        precondition(model.errorsFirst && model.arguments(start:true) == nil)
        // Beijing dates must map to the same absolute instant either side of
        // daylight saving elsewhere. Include a day/year rollover and hidden seconds.
        let iso = ISO8601DateFormatter()
        for (utc, wall) in [("2035-07-01T14:00:00Z","2035/07/01 22:00"),
                            ("2035-12-31T16:00:00Z","2036/01/01 00:00"),
                            ("2036-01-01T00:00:00Z","2036/01/01 08:00")] {
            let instant = iso.date(from:utc)!
            precondition(ClaimTime.formatter.string(from:instant)==wall)
            precondition(ClaimTime.formatter.date(from:wall)==instant)
            precondition(ClaimTime.calendar.timeZone.secondsFromGMT(for:instant)==8*3600)
            model.deadline = instant.addingTimeInterval(59)
            precondition(model.cutoff==Int(instant.timeIntervalSince1970))
        }
        let target = (Int(Date().timeIntervalSince1970)/60+90)*60
        model.deadline = Date(timeIntervalSince1970:Double(target+59))
        precondition(model.canStart && model.taskFeedback.detail.contains("北京时间") && model.scopeDescription.contains("跨工作区"))
        precondition(model.arguments(start:true)!.suffix(3)==["--errors-first","--deadline",String(target)])
        let timed = model.arguments(start:true)!
        precondition(timed.suffix(2)==["--deadline",String(target)] && !timed.contains("--blocks") && !timed.contains("--current-only"))
        model.remember()
        let restored=Controller(root,defaults:preferences,load:false)
        precondition(restored.mode == .timed && restored.cutoff==target)
        precondition(restored.deadline==model.deadline && !restored.errorsFirst)
        print("PASS  北京时间跨日与跨年、隐藏秒数、过期禁领和旧截止时刻原样恢复")
        model.mode = .current
        model.batches = "0"
        precondition(model.canStart && model.scopeDescription.contains(first))
        precondition(model.priorityHelp.contains("当前工作区"))
        precondition(model.arguments(start:true)!.suffix(2)==["--errors-first","--current-only"])
        precondition(model.arguments(start:true)!.contains("--current-only") && !model.arguments(start:true)!.contains("--blocks"))
        model.remember()
        precondition(Controller(root,defaults:preferences,load:false).mode == .current)
        model.batches = "5"
        model.mode = .continuous
        precondition(model.priorityHelp.contains("各工作区") && model.taskFeedback.detail.contains("异常块"))
        precondition(model.arguments(start:true)!.last == "--errors-first")
        precondition(model.arguments(start:false)==["stop"])
        for mode in ClaimMode.allCases {
            model.mode = mode
            model.errorsFirst = false
            let normal = model.arguments(start:true)!
            precondition(!normal.contains("--errors-first"))
            model.errorsFirst = true
            let priority = model.arguments(start:true)!
            precondition(priority.count == normal.count + 1 && priority.filter { $0 != "--errors-first" } == normal)
            model.stopOnRefresh = true
            let guarded = model.arguments(start:true)!
            precondition(guarded.count == priority.count + 1 && guarded.filter { $0 != "--stop-on-refresh" } == priority)
            precondition(model.taskFeedback.detail.contains("周剩余额度") && !model.active)
            model.stopOnRefresh = false
        }
        model.mode = .continuous
        model.errorsFirst = false
        precondition(model.taskFeedback.detail.contains("队尾") && !model.arguments(start:true)!.contains("--blocks") && !model.arguments(start:true)!.contains("--current-only"))
        precondition(!model.busy && !model.active && !FileManager.default.fileExists(atPath:model.local.appendingPathComponent("scheduler.json").path))
        print("PASS  未连接禁止领取、导入凭证、已连接、跨区重新核验、块数校验和异常勾选参数")
        let update = UpdatePlan(current:"2.1.1",latest:"2.1.2",ticket:"test",notes:"更新内容",app:true)
        model.presentUpdate(update)
        precondition(model.updateDialog?.plan?.ticket=="test" && model.updateDialog!.text.contains("更新内容"))
        model.updateDialog = nil
        precondition(!model.installing && model.canStart)
        model.presentUpdate(UpdatePlan(current:"2.1.1",latest:"2.1.1",ticket:"same",notes:"",app:false))
        precondition(model.updateDialog?.plan==nil && model.updateDialog!.title.contains("最新"))
        model.updateDialog = nil
        model.automatic=false
        model.presentUpdate(update,background:true)
        precondition(model.pendingUpdate==nil && !preferences.bool(forKey:"autoInstall"))
        model.automatic=true
        model.mode = .current
        model.workers="1"
        try Data("slow".utf8).write(to:root.appendingPathComponent(".local/mode"))
        model.act(start:true)
        try await waitFor {model.active && model.message.contains("已领 1 块")}
        precondition(model.taskFeedback.tone == .green && model.taskFeedback.detail == model.message)
        precondition(model.setupFeedback.tone == .gray && model.frozen)
        model.presentUpdate(update,background:true)
        model.tick()
        precondition(model.pendingUpdate?.latest=="2.1.2" && !model.installing && model.active && model.updateDialog==nil)
        model.installUpdate(update)
        precondition(!model.installing && model.updateDialog?.plan==nil)
        model.updateDialog=nil
        model.act(start:false)
        try await waitFor {model.phase == .finishing}
        precondition(model.message.contains("停止领取") && !model.idleForUpdate)
        precondition(model.taskFeedback.tone == .yellow)
        try await waitFor {model.phase == .stopped}
        precondition(model.taskFeedback.tone == .gray)
        precondition(model.pendingUpdate != nil && model.idleForUpdate)
        model.automatic=false
        precondition(model.pendingUpdate==nil)
        print("PASS  真实后台调度、停止收尾、任务期间延后更新、关闭自动更新取消待安装")
        let local = root.appendingPathComponent(".local")
        let infoFile = local.appendingPathComponent("scheduler.json")
        let stateFile = local.appendingPathComponent("run-state.json")
        model.mode = .fixed
        model.batches = "2"
        model.errorsFirst = true
        model.refresh()
        precondition(model.errorsFirst && !model.active && model.mode == .fixed)
        model.act(start:true)
        try await waitFor { model.active && model.message.contains("处理异常块") }
        precondition(model.errorsFirst && model.frozen && !model.canStart && model.arguments(start:true)==nil)
        try await waitFor { model.active && model.message.contains("已领 2 块") }
        precondition(model.errorsFirst && !model.message.contains("处理异常块"))
        try await waitFor { model.phase == .done && !model.active }
        precondition(model.message.contains("完成 2 块"))
        precondition(!model.errorsFirst && !model.arguments(start:true)!.contains("--errors-first"))
        precondition(model.mode == .fixed && model.batches == "2")
        print("PASS  勾选不启动，点开始后先红块再普通块，运行期间锁定，结束后只取消异常勾选")
        let pid = ProcessInfo.processInfo.processIdentifier
        let fakeInfo: [String:Any] = ["pid":pid,"device":"wait","workers":1,"workspace":first]
        let fakeState: [String:Any] = ["pid":pid,"phase":"waiting","issued":1,"completed":0,"failed":0,"reason":""]
        var timedInfo=fakeInfo
        let end=(Int(Date().timeIntervalSince1970)/60-1)*60
        timedInfo["deadline"]=end
        var timedState=fakeState
        timedState["phase"]="running"
        try JSONSerialization.data(withJSONObject:timedInfo).write(to:infoFile)
        try JSONSerialization.data(withJSONObject:timedState).write(to:stateFile)
        model.refresh()
        precondition(model.phase == .finishing && model.mode == .timed && model.cutoff == end)
        precondition(model.message.contains("截止时间") && !model.canStart)
        timedInfo["pid"]=0
        timedState["pid"]=0
        timedState["phase"]="finished"
        timedState["reason"]="deadline"
        timedState["completed"]=1
        try JSONSerialization.data(withJSONObject:timedInfo).write(to:infoFile)
        try JSONSerialization.data(withJSONObject:timedState).write(to:stateFile)
        model.refresh()
        try await waitFor {model.timedEnd}
        precondition(!model.canStart && model.taskFeedback.detail.contains("完成 1 块"))
        precondition(model.taskFeedback.tone == .green && model.taskFeedback.detail.contains("调整时间"))
        model.workers = "0"
        precondition(model.taskFeedback.tone == .red && model.taskFeedback.detail.contains("并行"))
        model.workers = "1"
        model.deadline=Date().addingTimeInterval(7200)
        model.refresh()
        precondition(model.phase == .ready && model.canStart && !model.timedEnd)
        print("PASS  到点显示收尾和完成数，更改至未来时间后可再次启动")
        try JSONSerialization.data(withJSONObject:fakeInfo).write(to:infoFile)
        try JSONSerialization.data(withJSONObject:fakeState).write(to:stateFile)
        model.refresh()
        precondition(model.phase == .waiting && !model.connected && !model.canStart && model.taskFeedback.detail.contains("5 分钟"))
        for (phase, expected, text) in [
            ("offline",Phase.waiting,"联网后自动"),
            ("cooldown",Phase.cooldown,"1 个 Agent"),
            ("model_wait",Phase.cooldown,"模型服务"),
            ("delivering",Phase.delivering,"补交"),
            ("probe",Phase.probe,"第 2 次"),
            ("listening",Phase.listening,"每 20 秒"),
            ("revisit",Phase.revisit,"自动接续")] {
            var temporary = fakeState
            temporary["phase"] = phase
            temporary["retryAt"] = Date().timeIntervalSince1970 + 267
            temporary["probe"] = 2
            try JSONSerialization.data(withJSONObject:temporary).write(to:stateFile)
            model.refresh()
            precondition(model.phase == expected && model.taskFeedback.detail.contains(text))
            precondition(model.taskFeedback.tone == .yellow && model.taskFeedback.title == expected.rawValue)
            precondition(!model.canStart && !model.idleForUpdate)
        }
        print("PASS  长断网、冷却倒计时、模型服务恢复、补交、单 Agent 试领和回看")
        model.mode = .current
        model.selected = second
        precondition(!model.scopeDescription.contains(second))
        model.selected = first
        model.mode = .continuous
        var inactive = fakeInfo
        inactive["pid"] = 0
        var paused=fakeState
        paused["pid"] = 0
        paused["phase"] = "finished"
        paused["reason"] = "network_timeout"
        try JSONSerialization.data(withJSONObject:inactive).write(to:infoFile)
        try JSONSerialization.data(withJSONObject:paused).write(to:stateFile)
        model.refresh()
        try await waitFor {model.phase == .error}
        precondition(model.taskFeedback.detail.contains("超时"))
        for (reason, message) in [("quota","额度用尽"),("circuit_open","3 次试领"),
                                    ("storage","磁盘空间"),("configuration","模型权限"),("access","设备授权")] {
            paused["reason"] = reason
            try JSONSerialization.data(withJSONObject:paused).write(to:stateFile)
            model.refresh()
            precondition(!model.active && (model.taskFeedback.title + model.taskFeedback.detail).contains(message))
            precondition(model.taskFeedback.tone == .red)
        }
        let cred = local.appendingPathComponent("database.json")
        paused["reason"] = "limit"
        for (failed, requeued, tone) in [(1,0,Signal.yellow), (0,1,Signal.yellow), (0,0,Signal.green)] {
            paused["failed"] = failed
            paused["requeued"] = requeued
            try JSONSerialization.data(withJSONObject:paused).write(to:stateFile)
            model.refresh()
            precondition(model.phase == .done && model.taskFeedback.tone == tone)
        }
        print("PASS  在途收尾与恢复提示、过期输入和本轮未完成或回队提示")
        try FileManager.default.moveItem(at:cred,to:local.appendingPathComponent("removed"))
        model.discover()
        try await waitFor {!model.connected}
        precondition(!model.canStart && model.connectionTitle=="未连接")
        print("PASS  断网状态、服务超时、凭证失效时不沿用旧权限")
        model.automatic=true
        model.showSetup = true
        model.presentUpdate(update,background:true)
        model.tick()
        precondition(!model.installing && model.pendingUpdate != nil)
        model.showSetup=false
        model.tick()
        precondition(model.installing && model.pendingUpdate==nil)
        try await waitFor {!model.installing}
        precondition(model.updateDialog==nil && model.updateNote.contains("更新未完成"))
        print("PASS  设置期间延后自动更新，空闲后启动安装，缺失升级组件时无弹窗干扰")
    }
}
'''


def test(folder):
    swift = folder / "flow.swift"
    binary = folder / "flow"
    source = (ROOT/"desktop/App.swift").read_text().split("@MainActor private class AppDelegate")[0]
    swift.write_text(source + scenario)
    arch = sp.check_output(["uname","-m"],text=True).strip()
    sp.run(["swiftc", "-D", "TEST_CONTROLLER", "-parse-as-library", "-swift-version", "5", "-target",
            arch+"-apple-macosx13.0", str(swift), "-o",str(binary)], check=True)
    with cluster() as (sock,db), local_api(sock) as (port,_), check.fixture(db,4) as first, check.fixture(db,2) as second:
        db.execute("""UPDATE tasks SET t=t || jsonb_build_object(
            'status','error','claim',repeat('a',32),'device','test-1','failures',2,'started',1,'ended',2)
            WHERE ws=%s AND batch='004'""",(first[0],))
        db.execute("UPDATE workspaces SET synthetic=false WHERE revision='test'")
        db.commit()
        try:
            c=Client(folder,port,first[0])
            profile = {"workspaces": {w[0]: {"device":f"test-{i}", "token":w[2][i]} for i,w in enumerate([first,second])}}
            (folder/"fixture.json").write_text(json.dumps(profile))
            p=sp.run([binary],cwd=folder,env=dict(c.env,TZ="America/Los_Angeles"),capture_output=True,timeout=95)
            print(p.stdout.decode())
            assert p.returncode==0,(p.returncode,p.stderr.decode()[:1500])
            assert scalar(db,"SELECT count(*) FROM results WHERE ws=%s",first[0])==3
            assert scalar(db,"SELECT state FROM tasks WHERE ws=%s AND batch='004'",first[0])=="done"
            assert scalar(db,"SELECT state FROM tasks WHERE ws=%s AND batch='003'",first[0])=="pending"
            assert scalar(db,"SELECT count(*) FROM requests WHERE ws=%s",second[0])==0
            c.clean()
        finally:
            db.execute("UPDATE workspaces SET synthetic=true WHERE revision='test'")
            db.commit()


if __name__=="__main__":
    with tempfile.TemporaryDirectory() as tmp:
        test(Path(tmp))
