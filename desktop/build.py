"""Build a local, self-contained desktop client. Does not contact a remote."""
import json
import plistlib
import shutil
import zipfile
import subprocess
import tempfile
from pathlib import Path

DESKTOP = Path(__file__).resolve().parent
ROOT = DESKTOP.parent
APP = 'AI4S 论文标注'
IDENTIFIER = 'org.ai4s.paperlabeling.local'
BIN = 'PaperLabeler'
VERSION = json.loads((DESKTOP / 'version.json').read_bytes())


SCRIPTS = ("common", "tunnel", "dbclient", "portal", "monitor", "validate", "run", "worker", "claim", "resilience", "quota", "import_papers")
UPLOADER = ("push", "relay", "inbox")
RULES = (json.loads((ROOT / "config.json").read_bytes())["rules"], "标注提示词.md", "补标提示词.md")


def stage_client(assets):
    # Only include named, public runtime files. No working directory or device settings.
    paths = ["config.json", *("scripts/" + name + ".py" for name in SCRIPTS),
             *("uploader/" + name + ".py" for name in UPLOADER),
             *("rules/" + name for name in RULES)]
    for path in paths:
        target = assets / "client" / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / path, target)


def run(*cmd):
    subprocess.run(list(map(str, cmd)), check=True)


def build(destination):
    with tempfile.TemporaryDirectory(dir=destination.parent) as td:
        tmp = Path(td)
        bundle = tmp / (APP+'.app')
        contents = bundle / 'Contents'
        mac = contents / 'MacOS'
        assets = contents / 'Resources'
        mac.mkdir(parents=True)
        assets.mkdir()
        shutil.copyfile(DESKTOP / 'updater.py', assets / 'updater.py')
        stage_client(assets)
        info = dict(CFBundleExecutable=BIN, CFBundleIdentifier=IDENTIFIER,
                    CFBundleName=APP, CFBundleDisplayName=APP, CFBundlePackageType='APPL',
                    CFBundleIconFile='AppIcon', CFBundleShortVersionString=VERSION['version'],
                    CFBundleVersion=str(VERSION['build']), CFBundleDevelopmentRegion='zh_CN',
                    LSMinimumSystemVersion='13.0', NSHighResolutionCapable=True,
                    NSPrincipalClass='NSApplication', LSApplicationCategoryType='public.app-category.productivity')
        (contents / 'Info.plist').write_bytes(plistlib.dumps(info))
        iconset = tmp / 'AppIcon.iconset'
        iconset.mkdir()
        run('xcrun','swift',DESKTOP/'Icon.swift',iconset)
        run('iconutil','-c','icns',iconset,'-o',assets/'AppIcon.icns')
        parts = []
        for arch in ('arm64','x86_64'):
            binary = tmp / arch
            run('xcrun','swiftc','-swift-version','5','-O','-parse-as-library',
                '-target',arch+'-apple-macosx13.0',DESKTOP/'App.swift','-o',binary)
            parts.append(binary)
        run('lipo','-create',*parts,'-output',mac/BIN)
        run('codesign','--force','--sign','-','--timestamp=none',bundle)
        run('codesign','--verify','--strict','--all-architectures',bundle)
        if destination.exists():
            existing = destination / 'Contents' / 'Info.plist'
            if not existing.is_file() or plistlib.loads(existing.read_bytes()).get('CFBundleIdentifier') != IDENTIFIER:
                raise RuntimeError("已存在同名文件或其他应用，未覆盖")
            destination.rename(tmp / 'old.app')
        bundle.rename(destination)
        print(destination)


def package(bundle, destination):
    with zipfile.ZipFile(destination, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for f in sorted(bundle.rglob('*')):
            if f.is_file() and f.name!='.DS_Store':
                archive.write(f, f.relative_to(bundle.parent).as_posix())


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('--zip', type=Path, help='同时生成可供应用内更新的安装包')
    args = parser.parse_args()
    bundle = ROOT / (APP+'.app')
    build(bundle)
    if args.zip:
        package(bundle, args.zip)
