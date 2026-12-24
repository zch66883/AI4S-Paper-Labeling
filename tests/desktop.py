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
        precondition(model.message.contains("完成正在进行的块后停止"))
        model.selected = "2026"
        try await waitFor {model.phase == .stopped && model.current?.done==1}
        print("PASS  运行时切换看板不改领取范围，停止后等待已领取任务完成")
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
