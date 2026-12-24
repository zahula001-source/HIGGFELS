from pathlib import Path
import os, sys, zipfile, importlib.metadata as md
from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.standard_browsers import BRAVE_FOLDER
from playwright.sync_api import sync_playwright
PY = Path(sys.base_prefix)
SITE = PY / 'Lib' / 'site-packages'
OUT = Path(os.environ.get('HIGGSFIELD_ZIP_OUTPUT', ROOT / 'Higgsfield-VIDEOAI-Windows-moi.zip'))
packages = ['fastapi','uvicorn','python-multipart','pydantic','playwright','camoufox','browserforge','httpx','cloakbrowser','requests','aiofiles']
seen = set()
files = {}
def add(path, name):
    if path.is_file() and '__pycache__' not in path.parts and path.suffix not in ('.pyc', '.pyo'):
        files[str(name).replace('\\','/')] = path

def tree(path, name, excluded=()):
    for f in path.rglob('*'):
        if f.is_file() and not any(part in excluded for part in f.relative_to(path).parts): add(f, Path(name) / f.relative_to(path))

while packages:
    name = packages.pop()
    d = md.distribution(name)
    name = d.metadata['Name'].lower().replace('_','-')
    if name in seen: continue
    seen.add(name)
    for item in d.files or []:
        path = Path(d.locate_file(item)).resolve()
        if path.is_relative_to(SITE.resolve()): add(path, Path('runtime/Lib/site-packages') / path.relative_to(SITE.resolve()))
    for dep in d.requires or []:
        req = Requirement(dep)
        if req.marker is None or req.marker.evaluate({'extra': ''}): packages.append(req.name)
for f in PY.iterdir():
    if f.is_file() and (f.suffix in ('.exe', '.dll') or f.name == 'LICENSE.txt'): add(f, Path('runtime') / f.name)
tree(PY/'DLLs', 'runtime/DLLs')
tree(PY/'Lib', 'runtime/Lib', ('site-packages','__pycache__','test','tests','idlelib','tkinter','turtledemo','ensurepip'))
for folder in ('app','static','higgsfield_EX'):
    tree(ROOT/folder, folder, ('__pycache__',))
for f in ('main.py','requirements.txt'):
    add(ROOT/f, f)
for name in ('1clickvpn','urbanvpn'):
    tree(ROOT/'data'/'extensions'/name, 'data/extensions/'+name)
for name in ('chrome-136','aliasmode-v155.0.8059.85-aliasmode.5'):
    p = ROOT/'data'/'browser_bins'/name
    if not p.exists(): raise RuntimeError('Missing browser: '+str(p))
    tree(p, 'data/browser_bins/'+name)
cloak = Path.home()/'.cloakbrowser'/'chromium-146.0.7680.177.5'
if not (cloak/'chrome.exe').is_file(): raise RuntimeError('Missing CloakBrowser')
tree(cloak, 'data/browser_bins/cloakbrowser-146.0.7680.177.5')
with sync_playwright() as pw:
    chromium = Path(pw.chromium.executable_path)
    if not chromium.is_file():
        raise RuntimeError('Missing Playwright Chromium. Run python -m playwright install chromium')
    tree(chromium.parent, 'data/browser_bins/playwright-chromium')
brave = ROOT / 'data' / 'browser_bins' / BRAVE_FOLDER
if (brave / 'brave.exe').is_file():
    tree(brave, 'data/browser_bins/' + BRAVE_FOLDER)
launcher = '@echo off\r\ncd /d "%~dp0"\r\nset PYTHONUTF8=1\r\nstart "" http://localhost:5333\r\n"%~dp0runtime\\python.exe" -X utf8 main.py\r\necho.\r\necho Tool da dung.\r\npause\r\n'
guide = 'HIGGSFIELD VIDEOAI - WINDOWS 64 BIT\r\n\r\nGiai nen toan bo file ZIP vao thu muc co quyen ghi.\r\nChay Chay_Tool.bat. Cho tool khoi dong va vao http://localhost:5333.\r\nDong cua so dong lenh de tat tool. Can ket noi Internet de su dung Higgsfield.\r\nBan nay khong kem tai khoan, profile, cookie, cau hinh VPN rieng hay lich su may cu. Tu nhap tai khoan moi tren may moi.\r\nDu lieu moi duoc luu trong thu muc data cua ban giai nen. Giu lai thu muc nay khi chuyen may.\r\nCac chuc nang VPN ung dung ben ngoai can cai va dang nhap VPN tuong ung tren may moi.\r\n'
if not (brave / 'brave.exe').is_file():
    guide += 'De dung Brave, cai Brave tu https://brave.com/download/ tren may nay.\r\n'
print('Packaging',len(files),'files; packages:', ', '.join(sorted(seen)), flush=True)
with zipfile.ZipFile(OUT, 'w', zipfile.ZIP_DEFLATED, compresslevel=5, allowZip64=True) as z:
    for name, path in files.items(): z.write(path, name)
    z.writestr('Chay_Tool.bat',launcher)
    z.writestr('HUONG_DAN.txt',guide)
print('Created',OUT,OUT.stat().st_size,flush=True)

