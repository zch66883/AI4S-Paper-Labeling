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
            fatalError(model.summary + " — " + model.phase.rawValue + " " + model.connectionError + " " + model.setupMessage)
        }
        try await waitFor { !model.connected }
        precondition(!model.canStart && model.connectionTitle == "未连接" && model.automatic)
        model.deviceAction("import", path:root.appendingPathComponent("fixture.json").path)
        try await waitFor { model.connected }
        precondition(model.current?.blocks==4 && model.current?.done==0 && model.canStart)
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
        precondition(!model.canStart && model.summary.contains("并行"))
        model.workers = "4"
        model.continuous = false
        model.batches = "2"
        precondition(model.summary.contains("2 块") && model.canStart)
        model.batches = "5"
        precondition(model.canStart && model.summary.contains("5 块") && model.route==[first,second])
        model.continuous = true
        precondition(model.summary.contains("队尾") && !model.arguments(start:true)!.contains("--blocks"))
        print("PASS  未连接禁止领取、导入凭证、已连接、跨区重新核验、块数校验")
        let update = UpdatePlan(current:"2.0.0",latest:"2.1.0",ticket:"test",notes:"更新内容",app:true)
        model.presentUpdate(update)
        precondition(model.updateDialog?.plan?.ticket=="test" && model.updateDialog!.text.contains("更新内容"))
        model.updateDialog = nil
        precondition(!model.installing && model.canStart)
        model.presentUpdate(UpdatePlan(current:"2.0.0",latest:"2.0.0",ticket:"same",notes:"",app:false))
        precondition(model.updateDialog?.plan==nil && model.updateDialog!.title.contains("最新"))
        model.updateDialog = nil
        model.automatic=false
        model.presentUpdate(update,background:true)
        precondition(model.pendingUpdate==nil && !preferences.bool(forKey:"autoInstall"))
        model.automatic=true
        model.workers="1"
        try Data("slow".utf8).write(to:root.appendingPathComponent(".local/mode"))
        model.act(start:true)
        try await waitFor {model.active && model.message.contains("已领 1 块")}
        model.presentUpdate(update,background:true)
        model.tick()
        precondition(model.pendingUpdate?.latest=="2.1.0" && !model.installing && model.active && model.updateDialog==nil)
        model.installUpdate(update)
        precondition(!model.installing && model.updateDialog?.plan==nil)
        model.updateDialog=nil
        model.act(start:false)
        try await waitFor {model.phase == .finishing}
        precondition(model.message.contains("停止领取") && !model.idleForUpdate)
        try await waitFor {model.phase == .stopped}
        precondition(model.pendingUpdate != nil && model.idleForUpdate)
        model.automatic=false
        precondition(model.pendingUpdate==nil)
        print("PASS  真实后台调度、停止收尾、任务期间延后更新、关闭自动更新取消待安装")
        let local = root.appendingPathComponent(".local")
        let infoFile = local.appendingPathComponent("scheduler.json")
        let stateFile = local.appendingPathComponent("run-state.json")
        let pid = ProcessInfo.processInfo.processIdentifier
        let fakeInfo: [String:Any] = ["pid":pid,"device":"wait","workers":1,"workspace":first]
        let fakeState: [String:Any] = ["pid":pid,"phase":"waiting","issued":1,"completed":0,"failed":0,"reason":""]
        try JSONSerialization.data(withJSONObject:fakeInfo).write(to:infoFile)
        try JSONSerialization.data(withJSONObject:fakeState).write(to:stateFile)
        model.refresh()
        precondition(model.phase == .waiting && !model.connected && !model.canStart && model.summary.contains("5 分钟"))
        model.lastRunWorkspace=second
        precondition(model.route==[second])
        model.lastRunWorkspace=first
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
        precondition(model.summary.contains("超时"))
        let cred = local.appendingPathComponent("database.json")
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
        db.execute("UPDATE workspaces SET synthetic=false WHERE revision='test'")
        db.commit()
        try:
            c=Client(folder,port,first[0])
            profile = {"workspaces": {w[0]: {"device":f"test-{i}", "token":w[2][i]} for i,w in enumerate([first,second])}}
            (folder/"fixture.json").write_text(json.dumps(profile))
            p=sp.run([binary],cwd=folder,env=c.env,capture_output=True,timeout=95)
            print(p.stdout.decode())
            assert p.returncode==0,(p.returncode,p.stderr.decode()[:1500])
            assert scalar(db,"SELECT count(*) FROM results WHERE ws=%s",first[0])==1
            assert scalar(db,"SELECT count(*) FROM requests WHERE ws=%s",second[0])==0
            c.clean()
        finally:
            db.execute("UPDATE workspaces SET synthetic=true WHERE revision='test'")
            db.commit()


if __name__=="__main__":
    with tempfile.TemporaryDirectory() as tmp:
        test(Path(tmp))
