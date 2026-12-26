"""Run the real Swift controller against temporary Git repositories and fake sessions."""
import subprocess
import tempfile
from pathlib import Path
from offline import ROOT, PYTHON, fixture, invoke, commit, partial

scenario = r'''
@main struct Scenario {
    @MainActor static func main() async throws {
        let root = URL(fileURLWithPath: FileManager.default.currentDirectoryPath)
        let name="org.ai4s.test."+UUID().uuidString
        let preferences = UserDefaults(suiteName:name)!
        defer { preferences.removePersistentDomain(forName:name) }
        let model = Controller(root, defaults:preferences)
        func waitFor(_ check: () -> Bool) async throws {
            for _ in 0..<500 {
                try await Task.sleep(nanoseconds: 100_000_000)
                model.refresh()
                if !model.busy && !model.fetching && check() { return }
            }
            fatalError(model.summary + " — " + model.phase.rawValue)
        }
        try await waitFor { model.connected }
        precondition(model.workspaces.count==2 && model.current?.name=="2026")
        precondition(model.current?.count==2000)
        precondition(model.summary.isEmpty)
        model.workers = "0"
        precondition(!model.canStart && model.summary.contains("并行数"))
        model.workers = "4"
        model.continuous = false
        model.batches = "2"
        precondition(model.summary.contains("篇") && model.canStart)
        model.batches = "5"
        precondition(!model.canStart && model.summary.contains("最多可选 4 块"))
        model.continuous = true
        model.retry = true
        precondition(model.summary.contains("重试"))
        model.retry = false
        print("PASS  待启动、输入校验、指定块数上限和异常块提示")
        let update = UpdatePlan(current:"1.2.1",latest:"1.3.0",ticket:"test",notes:"新功能",app:true,project:true)
        model.presentUpdate(update)
        precondition(model.updateDialog?.plan?.ticket=="test" && model.updateDialog!.text.contains("新功能"))
        model.updateDialog = nil
        precondition(!model.installing && model.canStart)
        let same = UpdatePlan(current:"1.3.0",latest:"1.3.0",ticket:"same",notes:"",app:false,project:false)
        model.presentUpdate(same)
        precondition(model.updateDialog?.plan == nil && model.updateDialog!.title.contains("最新"))
        model.updateDialog = nil
        let projectOnly = UpdatePlan(current:"1.3.0",latest:"1.3.0",ticket:"project",notes:"",app:false,project:true)
        model.presentUpdate(projectOnly)
        precondition(model.updateDialog?.plan?.project==true && model.updateDialog?.plan?.app==false)
        model.updateDialog = nil
        print("PASS  版本信息、稍后、当前最新和仅项目文件更新")
        model.selected = "测试 2027"
        precondition(model.current?.count==1)
        model.continuous = false
        model.batches = "1"
        model.retry = true
        let args=model.arguments(start:true)!
        precondition(args.contains("--retry-errors") && args.contains("测试 2027"))
        model.act(start:true)
        try await waitFor {model.phase == .done && model.current?.completed == 1}
        print("PASS  线上目录、工作区切换、指定块数、重新获取完成进度")
        model.selected = "2026"
        model.continuous=true
        model.workers="1"
        try Data("slow".utf8).write(to: root.appendingPathComponent(".local/mode"))
        model.act(start:true)
        try await waitFor {model.active && model.message.contains("已领 1 块")}
        model.selected = "测试 2027"
        precondition(model.current?.completed == 1 && model.message.contains("2026"))
        model.act(start:false)
        try await waitFor {model.phase == .finishing}
        precondition(model.message.contains("完成已领取的块后停止"))
        model.selected = "2026"
        try await waitFor {model.phase == .stopped && model.current?.done==1}
        print("PASS  运行时切换看板不改领取范围，停止后等待已领取任务完成")
        let local = root.appendingPathComponent(".local")
        let infoFile = local.appendingPathComponent("scheduler.json")
        let stateFile = local.appendingPathComponent("run-state.json")
        let oldInfo = try Data(contentsOf:infoFile), oldState = try Data(contentsOf:stateFile)
        let pid = ProcessInfo.processInfo.processIdentifier
        let fakeInfo: [String:Any] = ["pid":pid,"device":"wait","workers":1,"workspace":"2026","retry":false]
        let fakeState: [String:Any] = ["pid":pid,"phase":"waiting","issued":1,"completed":0,"failed":0,"reason":""]
        try JSONSerialization.data(withJSONObject:fakeInfo).write(to:infoFile)
        try JSONSerialization.data(withJSONObject:fakeState).write(to:stateFile)
        model.refresh()
        precondition(model.phase == .waiting && model.active && !model.canStart && model.summary.contains("5 分钟"))
        model.presentUpdate(update)
        precondition(model.updateDialog?.plan == nil && model.updateDialog!.text.contains("任务结束"))
        model.installUpdate(update)
        precondition(!model.installing && model.updateDialog?.plan == nil)
        model.updateDialog = nil
        print("PASS  任务运行时可检查版本，拒绝安装")
        var paused = fakeState
        paused["phase"] = "maintenance"
        try JSONSerialization.data(withJSONObject:paused).write(to:stateFile)
        model.refresh()
        precondition(model.active && !model.canStart && model.summary.contains("整理本机缓存"))
        var inactive = fakeInfo
        inactive["pid"] = 0
        paused["pid"] = 0
        paused["phase"] = "finished"
        paused["reason"] = "sync_error"
        try JSONSerialization.data(withJSONObject:inactive).write(to:infoFile)
        try JSONSerialization.data(withJSONObject:paused).write(to:stateFile)
        model.refresh()
        precondition(model.phase == .error && model.summary.contains("同步失败"))
        print("PASS  空闲整理期间禁止重复启动，同步失败提示运行异常")
        try oldInfo.write(to:infoFile)
        try oldState.write(to:stateFile)
        try await waitFor { model.phase == .stopped }
        print("PASS  等待同步期间显示五分钟提示，禁止重复启动")
        let config = root.appendingPathComponent(".git/config")
        try FileManager.default.moveItem(at: config, to: root.appendingPathComponent(".git/test-config"))
        model.discover()
        try await waitFor {!model.connected}
        precondition(!model.canStart && model.workspaces.isEmpty)
        print("PASS  失去远端连接后不再使用本地旧目录")
    }
}
'''

with tempfile.TemporaryDirectory() as td:
    wd=Path(td)
    code=(ROOT/"desktop/App.swift").read_text().split('@MainActor private class AppDelegate')[0]
    (wd/"flow.swift").write_text(code+scenario)
    subprocess.run(["swiftc","-parse-as-library","-swift-version","5","-target",
                    subprocess.check_output(["uname","-m"],text=True).strip()+"-apple-macosx13.0",
                    str(wd/"flow.swift"),"-o",str(wd/"flow")],check=True)
    src,origin=fixture(wd,2000)
    local=wd/"client"
    partial(origin,local)
    f=wd/"second"
    f.write_text('{"id":"S","abstract":"fake_abstract"}\n')
    name="测试 2027"
    invoke(src,PYTHON,"scripts/split.py","--workspace",name,"--create",str(f))
    invoke(src,PYTHON,"scripts/monitor.py","--workspace",name,"--init")
    invoke(src,"git","add",".")
    commit(src)
    invoke(src,"git","push","-q","origin","main")
    print(invoke(local,str(wd/"flow")))
