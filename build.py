"""Build in the isolated environment; no global compiler installation."""
from pathlib import Path
import subprocess
import sys

root=Path(__file__).parent
# Never build on a coding tool's private Python: Codex's runtime patched its ssl.py to read a file the bundle lacked,
# and every frozen build since lost HTTPS (PROJECT_HANDOFF.md, 2026-10-23). The TLS self-test below catches the effect.
if "codex-runtimes" in sys.base_prefix.lower().replace("\\","/"):
    sys.exit(f"拒绝构建：当前 Python 是 Codex 自带的运行时（{sys.base_prefix}），打包后会无法联网。请用干净的 CPython 建 .venv（见 AGENTS.md）")
# --dist-dir lets a new build land beside a copy that is still running (its files are locked).
dist=root/(sys.argv[sys.argv.index("--dist-dir")+1] if "--dist-dir" in sys.argv else "dist")
native_source=root/"native"/"ae_probe.c";native_dll=root/"native"/"ae_probe.dll"
parameter_source=root/"native"/"ae_parameters.c";parameter_dll=root/"native"/"ae_parameters_v8.dll"
dynamic_dll=root/"native"/"ae_parameters_v9.dll"
popup_source=root/'native'/'ae_popup.c';popup_dll=root/'native'/'ae_popup_v2.dll'
scan_source=root/"native"/"ae_scan.c";scan_dll=root/"native"/"ae_scan_v1.dll"
import os,time
# A helper an AE run from the source tree still has loaded cannot be overwritten, but Windows lets a loaded DLL be
# renamed: the new build goes to a temporary file, the loaded one is moved aside (AE keeps using it until it
# restarts) and the new one takes its name. Set-aside copies are removed once nothing holds them any more.
for stale in (root/"native").glob("*.locked-*.dll"):
    try:stale.unlink()
    except OSError:pass
# Plain x86-64 (SSE2) code. Without a target zig builds for this machine's own CPU, and the helpers then carried
# GFNI/AVX2/BMI instructions that AE on an AMD Zen 1-3 or an older Intel CPU cannot run (cpu_check.py checks).
CPU=["-target","x86_64-windows-gnu","-mcpu=baseline"]
import json,shutil
def program_source()->Path:
    """A copy of the program's Python for the assistant to read and patch on a user's computer: the same set the public
    repository carries, so nothing private ships this way."""
    stage=root/"build"/"source-stage"
    if stage.exists():shutil.rmtree(stage)
    stage.mkdir(parents=True)
    for file in root.glob("*.py"):
        if file.name not in ("package_release.py","sync_public.py","make_installer.py","build.py","publish_update.py"):shutil.copy2(file,stage/file.name)
    return stage
# Which CPU target each helper was built for: a helper from before this target (or another one) is rebuilt.
stamp_path=root/"native"/"build-target.json"
try:stamps=json.loads(stamp_path.read_text(encoding="utf-8"))
except (OSError,ValueError):stamps={}
def outdated(target,source):
    return not target.exists() or target.stat().st_mtime<source.stat().st_mtime or stamps.get(target.name)!=" ".join(CPU)
def put(fresh,target):
    """Moves a new file into place, setting a copy AE still has loaded aside."""
    try:os.replace(fresh,target)
    except PermissionError:
        os.replace(target,target.with_name(f"{target.stem}.locked-{time.strftime('%Y%m%d%H%M%S')}.dll"));os.replace(fresh,target)
        print(f"{target.name} 正被 AE 加载，已改名保留旧文件，新文件已就位（AE 重启后生效）")
    stamps[target.name]=" ".join(CPU);stamp_path.write_text(json.dumps(stamps,indent=1),encoding="utf-8")
def compile_dll(target,args):
    fresh=target.with_name(target.stem+".new.dll")
    subprocess.run([sys.executable,"-m","ziglang","cc",*CPU,*args,"-o",str(fresh)],check=True,cwd=root)
    put(fresh,target)
identity_source=root/'native'/'ae_host_identity.c';identity_dll=root/'native'/'ae_host_identity_v1.dll'
if outdated(popup_dll,popup_source) or popup_dll.stat().st_mtime<parameter_source.stat().st_mtime:
    compile_dll(popup_dll,['-shared','-O2','-std=c11','-DAE_DYNAMIC=1',str(popup_source),'-luser32'])
ansi_parameter=root/'native'/'ae_parameters_v10.dll'
ansi_popup=root/'native'/'ae_popup_v3.dll'
for target,source in ((ansi_parameter,parameter_source),(ansi_popup,popup_source)):
    if outdated(target,source) or target.stat().st_mtime<parameter_source.stat().st_mtime:
        compile_dll(target,['-shared','-O2','-std=c11','-DAE_DYNAMIC=1',str(source),'-luser32'])
if outdated(identity_dll,identity_source):
    compile_dll(identity_dll,['-shared','-O2','-std=c11',str(identity_source)])
if outdated(scan_dll,scan_source):
    compile_dll(scan_dll,["-shared","-O3","-std=c11",str(scan_source)])
if outdated(dynamic_dll,parameter_source):
    compile_dll(dynamic_dll,["-shared","-O2","-std=c11","-DAE_DYNAMIC=1",str(parameter_source),"-luser32"])
if outdated(parameter_dll,parameter_source):
    compile_dll(parameter_dll,["-shared","-O2","-std=c11",str(parameter_source),"-luser32"])
# The preceding helper names still ship for older portable sessions (no current call loads them). They are copies of
# the current helpers, refreshed whenever those were built for another CPU target.
legacy_parameter=root/'native'/'ae_parameters_v6.dll';legacy_dynamic=root/'native'/'ae_parameters_v7.dll'
for current,legacy in ((parameter_dll,legacy_parameter),(dynamic_dll,legacy_dynamic)):
    if not legacy.exists() or stamps.get(legacy.name)!=" ".join(CPU):
        fresh=legacy.with_name(legacy.stem+".new.dll");shutil.copy2(current,fresh);put(fresh,legacy)
if outdated(native_dll,native_source) or "--native-only" in sys.argv:
    compile_dll(native_dll,["-shared","-O2","-std=c11",str(native_source),"-lpsapi","-lversion"])
def sign_bridge():
    """The background CEP extension (cep/ plus scripts/parameter_bridge.jsx), signed for AE with Adobe's ZXPSignCmd
    (set ZXPSIGNCMD, or put it at build/tools/zxpsign/ZXPSignCmd.exe) and a self-signed certificate kept in
    build/signing (generated on first use, never committed or shipped). Re-signed only when its content changes,
    so an installed copy stays current across builds. Returns the folder to bundle, or None without the tool."""
    import hashlib,secrets,zipfile
    ext_id="com.verse.aelocalizer.bridge";signed=root/"build"/"cep"/"signed"
    sources=[root/"cep"/"CSXS"/"manifest.xml",root/"cep"/"index.html",root/"cep"/"main.js",root/"scripts"/"parameter_bridge.jsx",identity_dll]
    bridge_id=hashlib.sha256(b"".join(p.read_bytes() for p in sources)).hexdigest()[:16]
    if (signed/"bridge.id").is_file() and (signed/"bridge.id").read_text(encoding="ascii")==bridge_id and (signed/ext_id/"META-INF"/"signatures.xml").is_file():return signed
    import os
    tool=Path(os.environ.get("ZXPSIGNCMD") or root/"build"/"tools"/"zxpsign"/"ZXPSignCmd.exe")
    if not tool.is_file():print("未找到 ZXPSignCmd，跳过后台连接扩展（软件仍用命令行转交）");return None
    keys=root/"build"/"signing";keys.mkdir(parents=True,exist_ok=True);cert=keys/"cep-selfsigned.p12";secret=keys/"cep-selfsigned.key"
    if not cert.is_file():
        secret.write_text(secrets.token_urlsafe(24),encoding="ascii")
        subprocess.run([str(tool),"-selfSignedCert","CN","Beijing","verse","AE Localizer Bridge",secret.read_text(encoding="ascii"),str(cert),"-validityDays","36500"],check=True,stdout=subprocess.DEVNULL)
    stage=root/"build"/"cep"/"stage"/ext_id;shutil.rmtree(stage.parent,ignore_errors=True);(stage/"CSXS").mkdir(parents=True)
    shutil.copy2(identity_dll,stage/identity_dll.name)
    shutil.copy2(sources[0],stage/"CSXS"/"manifest.xml");shutil.copy2(sources[1],stage/"index.html");shutil.copy2(sources[3],stage/"parameter_bridge.jsx")
    (stage/"main.js").write_text(sources[2].read_text(encoding="utf-8").replace("@@BRIDGE_ID@@",bridge_id),encoding="utf-8")
    package=root/"build"/"cep"/"bridge.zxp";package.unlink(missing_ok=True)
    subprocess.run([str(tool),"-sign",str(stage),str(package),str(cert),secret.read_text(encoding="ascii")],check=True,stdout=subprocess.DEVNULL)
    subprocess.run([str(tool),"-verify",str(package)],check=True,stdout=subprocess.DEVNULL)
    shutil.rmtree(signed,ignore_errors=True);(signed/ext_id).mkdir(parents=True)
    with zipfile.ZipFile(package) as archive:archive.extractall(signed/ext_id)
    (signed/"bridge.id").write_text(bridge_id,encoding="ascii")
    return signed

if "--native-only" not in sys.argv:
    bridge=sign_bridge()
    subprocess.run([sys.executable,"-c","import comtypes.client; comtypes.client.GetModule(r'C:\\Windows\\System32\\UIAutomationCore.dll')"],check=True,cwd=root)
    # PyInstaller resolves _ssl/_hashlib dependencies along PATH. Git's mingw64
    # or Poppler's bin then supply foreign same-named OpenSSL/ICU/UCRT DLLs, so
    # the bundle changed with the shell. Pin Python's own DLLs and Windows only.
    import os
    system=Path(os.environ.get("SystemRoot",r"C:\Windows"))
    clean_path=os.pathsep.join(str(p) for p in (Path(sys.base_prefix)/"DLLs",Path(sys.base_prefix),Path(sys.executable).parent,system/"System32",system,system/"System32"/"Wbem"))
    subprocess.run([sys.executable,"-m","PyInstaller","--noconfirm","--clean","--windowed","--onedir","--distpath",str(dist),"--name","AE汉化工具","--add-data",str(root/"scripts")+";scripts","--add-data",str(root/"assistant_help.md")+";.","--add-data",str(program_source())+";source",*(["--add-data",str(bridge)+";cep_signed"] if bridge else []),"--add-binary",str(ansi_parameter)+";native","--add-binary",str(ansi_popup)+";native","--add-binary",str(popup_dll)+";native","--add-binary",str(identity_dll)+";native","--add-binary",str(native_dll)+";native","--add-binary",str(scan_dll)+";native","--add-binary",str(parameter_dll)+";native","--add-binary",str(dynamic_dll)+";native","--add-binary",str(legacy_parameter)+";native","--add-binary",str(legacy_dynamic)+";native","--hidden-import","comtypes.gen.UIAutomationClient","--exclude-module","PySide6.QtWebEngineCore","--exclude-module","PySide6.QtWebEngineWidgets","--exclude-module","PySide6.QtQml",str(root/"app_live.py")],check=True,cwd=root,env={**os.environ,"PATH":clean_path})
    # Qt 6.12 on Windows 11 uses the OS ICU shim. PyInstaller picked Poppler's
    # same-named versioned ICU from the build host PATH; it has different exports.
    for name in ("icuuc.dll","icuin.dll","icudt.dll"):
        copied=dist/"AE汉化工具"/"_internal"/name
        if copied.exists():copied.unlink()
    # The bundle must open HTTPS by itself: Codex's own Python once patched ssl.py to read a .pem beside it, which the
    # bundle lacked, so every frozen build failed all translation and update requests while the source ran fine.
    import tempfile
    with tempfile.TemporaryDirectory() as folder:
        report=Path(folder)/"tls.txt"
        code=subprocess.run([str(dist/"AE汉化工具"/"AE汉化工具.exe"),"--selftest-tls",str(report)],timeout=60).returncode
        result=report.read_text(encoding="utf8") if report.exists() else "没有结果"
    if code or result!="ok":sys.exit(f"打包结果无法建立 HTTPS 连接（{result}），翻译与更新都会失败：请换用未改动标准库的 Python 构建")
    print("打包自检：HTTPS 连接可用")
