"""Build a local, self-contained user interface. Does not contact a remote."""
import plistlib
import subprocess
import tempfile
from pathlib import Path

DESKTOP = Path(__file__).resolve().parent
ROOT = DESKTOP.parent
APP = 'AI4S 论文标注'
IDENTIFIER = 'org.ai4s.paperlabeling.local'
BIN = 'PaperLabeler'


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
        info = dict(CFBundleExecutable=BIN, CFBundleIdentifier=IDENTIFIER,
                    CFBundleName=APP, CFBundleDisplayName=APP, CFBundlePackageType='APPL',
                    CFBundleIconFile='AppIcon', CFBundleShortVersionString='1.2.1',
                    CFBundleVersion='4', CFBundleDevelopmentRegion='zh_CN',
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
        run('codesign','--verify','--strict',bundle)
        if destination.exists():
            existing = destination / 'Contents' / 'Info.plist'
            if not existing.is_file() or plistlib.loads(existing.read_bytes()).get('CFBundleIdentifier') != IDENTIFIER:
                raise RuntimeError("已存在同名文件或其他应用，未覆盖")
            destination.rename(tmp / 'old.app')
        bundle.rename(destination)
        print(destination)


if __name__ == '__main__':
    build(ROOT / (APP+'.app'))
