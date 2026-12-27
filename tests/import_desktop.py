"""Run a real one-minute monitoring interval in the Swift controller on a temporary Mac."""
from contextlib import ExitStack
from pathlib import Path
import platform
import subprocess as sp
import tempfile

from database import ROOT, cluster, local_api, scalar
from automatic_access import create, grant
from live_upload import mac


PROGRAM = r'''
@main struct Scenario {
    @MainActor static func main() async throws {
        let root = URL(fileURLWithPath:FileManager.default.currentDirectoryPath)
        let suite = "org.ai4s.test." + UUID().uuidString
        let preferences = UserDefaults(suiteName:suite)!
        defer { preferences.removePersistentDomain(forName:suite) }
        preferences.set(false,forKey:"autoInstall")
        let model = Controller(root,defaults:preferences,load:false)
        let watched = root.appendingPathComponent("测试收件箱",isDirectory:true)
        try FileManager.default.createDirectory(at:watched,withIntermediateDirectories:true)
        var input = watched.appendingPathComponent("papers.json")
        func feed(_ range:Range<Int>) throws {
            let records = range.map { ["id":String($0),"title":"模拟题目","abstract":"模拟摘要","article_type":"unknown"] }
            try JSONSerialization.data(withJSONObject:records).write(to:input,options:.atomic)
        }
        func remaining() throws -> [Int] {
            let files = try FileManager.default.contentsOfDirectory(at:watched,includingPropertiesForKeys:nil,options:.skipsHiddenFiles)
            return try files.filter { $0.lastPathComponent.hasPrefix("待上传-") }.map {
                precondition($0.lastPathComponent.hasPrefix("待上传-"))
                return (try JSONSerialization.jsonObject(with:Data(contentsOf:$0)) as! [Any]).count
            }
        }
        func done(_ current:Controller) async throws {
            for _ in 0..<500 {
                try await Task.sleep(nanoseconds:50_000_000)
                if !current.inbox.busy && !current.fetching {
                    precondition(current.inbox.issue.isEmpty,current.inbox.issue)
                    return
                }
            }
            fatalError(current.inbox.hint)
        }
        model.selected="2026"
        model.openImport()
        try await done(model)
        precondition(!model.inbox.watching && model.inbox.interval == 5 && model.inbox.scope == "demo")
        model.inbox.workspace="2032"
        model.inbox.path=watched.path
        model.inbox.interval=1
        try feed(0..<500)
        let firstFile = input
        let original = try Data(contentsOf:input)
        try (input as NSURL).setResourceValue(["用户标签"], forKey:.tagNamesKey)
        func checkFile(_ file:URL, data:Data, tags:Set<String>) throws {
            let current = URL(fileURLWithPath:file.path)
            let actual = try current.resourceValues(forKeys:[.tagNamesKey]).tagNames ?? []
            let bytes = try Data(contentsOf:current)
            precondition(bytes == data && Set(actual) == tags,"Unexpected Finder tags: \(actual)")
        }
        model.beginImport(watch:true)
        precondition(model.inbox.busy && !model.idleForUpdate)
        try await done(model)
        precondition(model.inbox.pending==200 && model.inbox.counts?.sent==300)
        let first = try remaining()
        precondition(first==[200])
        try checkFile(firstFile,data:original,tags:["用户标签","部分待传"])
        model.showImport=false
        let newFolder = watched.appendingPathComponent("期刊 A/第 1 期",isDirectory:true)
        try FileManager.default.createDirectory(at:newFolder,withIntermediateDirectories:true)
        input = newFolder.appendingPathComponent("papers.json")
        try feed(500..<600)
        let secondInput = try Data(contentsOf:input)
        try checkFile(input,data:secondInput,tags:[])
        let start=Date()
        print("PASS  首次立即检查 500 篇，留下 200 篇，关闭面板后继续监控。")
        fflush(stdout)
        while !model.inbox.busy && Date().timeIntervalSince(start)<67 {
            try await Task.sleep(nanoseconds:1_500_000_000)
            model.tick()
        }
        precondition(model.inbox.busy && Date().timeIntervalSince(start)>=59)
        try await done(model)
        let second=try remaining()
        precondition(second.isEmpty && model.inbox.pending==0 && model.inbox.counts?.sent==300)
        try checkFile(firstFile,data:original,tags:["用户标签","已上传"])
        try checkFile(input,data:secondInput,tags:["已上传"])
        precondition(model.inbox.ws=="2032" && model.inbox.path==watched.path)
        print("PASS  满一分钟后自动读取新建的二级子目录，合并 200 + 100 并上传，原工作区选择未变。")
        fflush(stdout)
        model.stopImport()
        try feed(600..<625)
        let thirdInput = try Data(contentsOf:input)
        model.tickImport(at:.distantFuture)
        precondition(!model.inbox.busy && !model.inbox.watching && FileManager.default.fileExists(atPath:input.path))
        model.beginImport(watch:false)
        try await done(model)
        precondition(model.inbox.manual==25 && !model.inbox.watching)
        let tail=try remaining()
        precondition(tail==[25])
        try checkFile(input,data:thirdInput,tags:[])
        let other = Controller(root,defaults:preferences,load:false)
        other.openImport()
        try await done(other)
        precondition(!other.inbox.watching && other.inbox.manual==25 && other.inbox.interval==1)
        precondition(other.inbox.ws=="2032" && other.inbox.path==watched.path)
        other.runImport("flush")
        try await done(other)
        let third=try remaining()
        precondition(third.isEmpty && other.inbox.pending==0 && other.inbox.counts?.sent==25)
        try checkFile(input,data:thirdInput,tags:["已上传"])
        print("PASS  Finder 验证原件、用户标签、部分待传、合块后已上传、无标签新文件和手动尾块。")
        try feed(625..<1480)
        other.beginImport(watch:true)
        other.stopImport()
        try await done(other)
        precondition(!other.inbox.watching && other.inbox.counts?.stopped==true)
        precondition(FileManager.default.fileExists(atPath:input.path))
        print("PASS  停止后不再检查，重新打开不自动上传，25 篇尾块手动确认，扫描时停止不发新请求。")
    }
}
'''


def main():
    with ExitStack() as stack:
        sock,db=stack.enter_context(cluster())
        create(db,"2026",True)
        port,proxy=stack.enter_context(local_api(sock,uploads=True))
        c=mac(stack,port,"2026",grant(db,"2026","swift-import"),"swift-import")
        script=c.root/"test.swift"
        swift=(ROOT/"desktop/App.swift").read_text().split("@MainActor private class AppDelegate")[0]
        script.write_text(swift+PROGRAM)
        binary=c.root/"test"
        sp.run(["xcrun","swiftc","-swift-version","5","-target",platform.machine()+"-apple-macosx13.0",
                "-D","TEST_CONTROLLER","-parse-as-library",script,"-o",binary],check=True)
        sp.run([binary],cwd=c.root,env=c.env,timeout=135,check=True)
        assert proxy.log.count("append")==3,proxy.log
        assert db.execute("SELECT nrows FROM ingest_blocks WHERE ws='2032' ORDER BY first_row").fetchall()==[(300,),(300,),(25,)]
        assert not scalar(db,"SELECT count(*) FROM requests")


if __name__=="__main__":
    main()
