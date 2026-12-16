"""Pinned AE parameter labels. Discover read-only; mutate on AE's scripting thread.

No parameter values, expressions, keyframes, plugin files or code are patched.
Only currently attached FLT effect streams with verified parent/list/match guards
are eligible. Unsupported layouts fail closed.
"""
from __future__ import annotations
import ctypes as C
from ctypes import wintypes as W
import hashlib,json,os,struct,subprocess,time,uuid,sys,threading
from pathlib import Path
from live_names import current_process,Registry,_lock,_process_lock,_save,module_digest,profile_for
from runtime import asset_root,data_root,relay_script,write_json_atomic,unencodable,encoding_problem,start_host
from ae_profiles import get_profile,trial_projects
from runtime import file_version
from parameter_scan import check_read

TDB_SHA='8e1ea3d5e08d91dd25e899d43e0ad69a525b161716bb4c29250e3711b2591c80'
ROOT_VTABLE=0xc8e80
_cache={}
_project_context={}
_shape_context={}
_scan_reason={}
_unsupported={}
_scan_kind={} # (pid,creation) -> 'heap' | 'full': what the cached structure in _cache was found by
_timing_lock=threading.Lock()

def identity(effect,param):return json.dumps([effect,param],ensure_ascii=False,separators=(',',':'))
def split_identity(key):
    value=json.loads(key)
    if not isinstance(value,list) or len(value)!=2 or not all(isinstance(x,str) and x for x in value):raise ValueError('参数标识格式错误')
    return value
def _unnamed_effect(key)->bool:
    """A parameter of an effect a plugin registered without an internal name: it cannot be identified, so it is
    left out of every read (any other malformed identity still stops the read)."""
    try:value=json.loads(key)
    except (TypeError,ValueError):return False
    return isinstance(value,list) and len(value)==2 and value[0]=='' and isinstance(value[1],str)
def validate_label(name):
    if not isinstance(name,str):raise ValueError('参数名称必须是文字')
    name=name.strip()
    if not name or any(ord(c)<32 or ord(c)==127 for c in name):raise ValueError('参数名称不能为空或包含控制字符')
    if len(name.encode('utf8'))>31:raise ValueError('参数名称最多 31 个 UTF-8 字节（通常最多 10 个汉字）')
    return name

def validate_pf_name(name):
    if not isinstance(name,str) or not 1<=len(name)<=31 or any(ord(c)<32 or ord(c)==127 for c in name):raise ValueError('底层参数原名格式不正确')
    return name

def legacy_pf(profile,effect):
    # BCC Glow OBS rebuilds its panel from ANSI PF metadata on precompose.
    # TDB and the scripting catalog still use Unicode, even when the UI is wrong.
    return (effect=='BCC3Glow' and getattr(profile,'version',None)=='27.0.0.78'
            and profile.encoding=='utf8' and profile.native_dynamic and C.windll.kernel32.GetACP()==936)

def pf_label(raw,encoding,legacy,display=''):
    # A project may contain both old UTF-8 writes and new ANSI copies.
    if legacy and not raw.isascii():
        try:ansi=raw.decode('cp936')
        except UnicodeError:pass
        else:
            if ansi.encode('cp936')==raw and (ansi==display or not valid_utf8(raw)):
                return ansi,True
    return raw.decode(encoding),False

def valid_utf8(raw):
    try:raw.decode('utf8')
    except UnicodeError:return False
    return True

def pf_argument(text,ansi):
    # The tag travels only through the bridge. Native code strips it before
    # comparing/writing bytes. JSX rollback swaps the two tagged names too.
    if not ansi or text.isascii():return text
    try:raw=text.encode('cp936')
    except UnicodeError:raise ValueError('BCC 参数名无法用当前系统代码页表示：'+text) from None
    if len(raw)>31 or raw.decode('cp936')!=text:raise ValueError('BCC 参数名不能无损写入：'+text)
    return '\x01'+text

class MBI(C.Structure):
    _fields_=[('BaseAddress',C.c_void_p),('AllocationBase',C.c_void_p),('AllocationProtect',W.DWORD),('PartitionId',W.WORD),('RegionSize',C.c_size_t),('State',W.DWORD),('Protect',W.DWORD),('Type',W.DWORD)]

def bounded_ascii(p,address,limit=256,block=32):
    """Bound every read by a page; narrow failures without accepting unreadable bytes."""
    raw=bytearray()
    while len(raw)<limit:
        at=address+len(raw);size=min(block,limit-len(raw),4096-(at%4096))
        while True:
            try:data=p.read(at,size);break
            except (OSError,RuntimeError):
                if size==1:raise
                size=max(1,size//2)
        if len(data)!=size:raise RuntimeError('参数标识读取不完整')
        end=data.find(b'\0')
        if end>=0:return bytes(raw+data[:end]).decode('ascii')
        raw.extend(data)
    raise RuntimeError('参数内部标识未终止')

def record_read_timing(metrics):
    """A bounded statistics-only log. No host/project identity, strings or pointers."""
    allowed={'event','readId','setupMs','hostMs','modulesMs','matchPoolMs','scanMs','treeMs','totalMs','tableMs','scanCount','mode','rows','instances','scanEngine','scanMeasuredMs','scanEnumMs','scanReadMs','scanSearchMs','scanValidateMs','scanBufferMs','scanRegions','scanEligibleRegions','scanReadCalls','scanReadBytes','scanReadFailures','scanHits','scanAlignedHits','scanParentChecks','scanRepeatedParents','scanValidationReads','scanBufferCapacityBytes','scanMergedRegions','scanJobs','scanWorkerCount','scanRetryRegions','scanCoalesced','scanTimingMode','scanResourceFallback'}
    allowed.update(('readScope','scanTarget','scanEscalated','scanHeapMissed','labels','popups','popupMs','labelMs','readMs','operations','structureMs','nativeMs','readbackMs'))
    safe={k:v for k,v in metrics.items() if k in allowed and isinstance(v,(str,int,float))}
    try:
        with _timing_lock:
            path=data_root()/'parameter-read-timing.jsonl'
            if path.exists() and path.stat().st_size>262144:
                lines=path.read_text(encoding='utf8').splitlines()[-128:];path.write_text('\n'.join(lines)+'\n',encoding='utf8')
            with path.open('a',encoding='utf8') as f:f.write(json.dumps(safe,ensure_ascii=False)+'\n')
    except OSError:pass

def tree_children(p,container):
    """(stream, match-name bytes) of a named group kept in an MSVC std::map (AE 26.5): `container` holds the head
    sentinel then the size. Nodes are _Left, _Parent, _Right, _Color, _Isnil (+0x19), key (+0x20), value (+0x30);
    walked in order by successor links, no recursion. Every node visited must add up to the stored size."""
    def node(address):
        b=p.read(address,0x38)
        if b[0x19] not in (0,1):raise RuntimeError('参数树结构不符')
        return b
    u64=lambda b,at:struct.unpack_from('<Q',b,at)[0]
    head=p.u64(container);size=p.u64(container+8);top=node(head)
    if not top[0x19] or size>8192:raise RuntimeError('参数树结构不符')
    seen=set();steps=0;at=u64(top,0)
    while at!=head:
        b=node(at)
        if b[0x19] or at in seen or len(seen)>=8192:raise RuntimeError('参数列表循环或过大，已停止')
        seen.add(at);yield u64(b,0x30),b[0x20:0x30]
        right=u64(b,0x10)
        if not node(right)[0x19]:
            at=right
            while not node(left:=u64(node(at),0))[0x19]:
                at=left;steps+=1
                if steps>65536:raise RuntimeError('参数列表循环或过大，已停止')
        else:
            child,parent=at,u64(b,8)
            while not (up:=node(parent))[0x19] and u64(up,0x10)==child:
                child,parent=parent,u64(up,8);steps+=1
                if steps>65536:raise RuntimeError('参数列表循环或过大，已停止')
            at=parent
    if len(seen)!=size:raise RuntimeError('参数树结构不符')

class ParameterCatalog:
    def __init__(self,p):
        started=time.perf_counter();self.timings={'scanMs':0.0,'scanCount':0};self.p=p;registry=Registry(p);self.profile=registry.profile # independently pins FLT hash/getters
        mods={Path(m['path']).name.lower():m for m in registry.modules};self.flt=mods['flt.dll']['base'];t=mods['tdb.dll'];self.tdb=t['base']
        if module_digest(p,t['path'])!=self.profile.tdb_sha:raise RuntimeError('TDB.dll 构建不匹配，参数汉化已停止')
        for rva,expected in ((self.profile.parent_get,bytes.fromhex('488b4120c3')),(self.profile.stream_match_get,bytes.fromhex('488d4108c3')),(self.profile.count_get,self.profile.count_bytes)):
            if p.read(self.tdb+rva,len(expected))!=expected:raise RuntimeError('参数结构接口不匹配，未执行写入')
        self.timings['modulesMs']=(time.perf_counter()-started)*1000
        started=time.perf_counter();self.names=self.match_pool();self.timings['matchPoolMs']=(time.perf_counter()-started)*1000
    def match_pool(self):
        p=self.p;pool=self.tdb+self.profile.match_pool;count=p.u64(pool+8)
        if not 1<=count<=1048576 or count&(count-1):raise RuntimeError('参数内部标识池结构不匹配')
        buckets=p.read(p.u64(pool+40),count*8);seen=set();names={}
        for bucket in struct.unpack('<'+'Q'*count,buckets):
            node=p.u64(bucket) if bucket else 0
            while node and node not in seen:
                if len(seen)>200000:raise RuntimeError('参数内部标识池过大')
                if len(seen)%256==0:check_read(p)
                seen.add(node);b=p.read(node,80);ptr=struct.unpack_from('<Q',b,16)[0] or node+24
                # A plugin's non-ASCII internal name (Chinese) is left out: its effect / parameters are simply not listed.
                try:names[b[64:80]]=bounded_ascii(p,ptr)
                except UnicodeDecodeError:pass
                node=struct.unpack_from('<Q',b)[0]
        return names
    def _scan_parades(self,full=True):
        from parallel_scan import scan_auto
        return scan_auto(self,full)
    def roots(self,rescan=False,progress=None,_reason=None,full=False):
        """full=False lets a scan cover only AE's default heap (where every effect object was found, 2026-10-21);
        full=True (writes, restores, or a heap scan that came up short) needs a structure from all of AE's memory and
        replaces a cached heap-only one."""
        p=self.p;key=(p.pid,p.creation_time);vt=self.flt+self.profile.root_vtable
        if not hasattr(self,'timings'):self.timings={'scanMs':0.0,'scanCount':0}
        upgrade=full and key in _cache and _scan_kind.get(key)=='heap'
        scan=rescan or key not in _cache or upgrade
        if scan:
            reason=_reason or ('重新扫描' if rescan else '写入前完整扫描' if upgrade else _scan_reason.get(key,'首次扫描'));_scan_reason.pop(key,None)
            if progress:progress(reason+'，正在识别 AE 参数结构……')
            previous=_cache.get(key) if _scan_kind.get(key)=='heap' else None
            started=time.perf_counter();parades=self._scan_parades(full)
            self.timings['scanMs']+=(time.perf_counter()-started)*1000;self.timings['scanCount']+=1;self.timings['mode']=reason
            _cache[key]=set(parades);_scan_kind[key]=self.timings.get('scanTarget','full')
            # Statistics only: structures a full scan found that the earlier heap-only one had not.
            if previous is not None and _scan_kind[key]=='full':self.timings['scanHeapMissed']=len(_cache[key]-previous)
        else:
            parades=set(_cache[key]);self.timings['mode']='读取缓存结构'
            if progress:progress('读取缓存结构，核对当前参数……')
        roots=[];invalid=False
        for parade in parades:
            check_read(p)
            try:
                if self.names.get(p.read(parade+8,16))!='ADBE Effect Parade':invalid=True;continue
                begin,end=struct.unpack('<QQ',p.read(parade+self.profile.group_vector,16))
                if end<begin or (end-begin)%8 or end-begin>8192*8:invalid=True;continue
                for root in struct.unpack('<'+'Q'*((end-begin)//8),p.read(begin,end-begin)):
                    if root and p.u64(root)==vt and p.u64(root+32)==parade:roots.append(root)
                    elif root:
                        # Motion 4 and other pseudo effects share the parade but
                        # are not FLT roots. Never traverse them as PF structures.
                        if p.u64(root+32)==parade and self.names.get(p.read(root+8,16),'').startswith('Pseudo/'):continue
                        invalid=True
            except (OSError,RuntimeError):invalid=True
        # Retry a stale cache once with full coverage. Repeating a fresh scan with the
        # same unsupported sibling used to recurse until the stack ran out.
        if not scan and not full and (invalid or (parades and not roots)):
            if progress:progress('缓存对象失效，重新扫描……')
            result=self.roots(rescan=True,progress=progress,_reason='缓存失效重扫',full=True);self.timings['mode']='缓存失效重扫';return result
        return sorted(set(roots))
    def children(self,root):
        p=self.p
        if self.profile.named_vector:
            begin,end=struct.unpack('<QQ',p.read(root+self.profile.group_vector,16))
            if end<begin or (end-begin)%8 or end-begin>8192*8:raise RuntimeError('参数向量结构不符')
            for address in struct.unpack('<'+'Q'*((end-begin)//8),p.read(begin,end-begin)):
                if address:yield address,p.read(address+8,16)
        elif getattr(self.profile,'named_tree',False):
            yield from tree_children(p,root+self.profile.named_map)
        else:
            head=p.u64(root+getattr(self.profile,'named_map',0x228));node=p.u64(head);seen=set()
            while node!=head:
                if node in seen or len(seen)>8192:raise RuntimeError('参数列表循环或过大，已停止')
                seen.add(node);b=p.read(node,40);yield struct.unpack_from('<Q',b,32)[0],b[16:32];node=struct.unpack_from('<Q',b)[0]
    def rows(self,rescan=False,progress=None,full=False):
        result=[];p=self.p
        for root in self.roots(rescan,progress,full=full):
            check_read(p)
            effect=self.names.get(p.read(root+8,16))
            if not effect:continue
            for address,guid in self.children(root):
                if p.read(address+8,16)!=guid or p.u64(address+32)!=root:raise RuntimeError('参数归属校验失败，已停止')
                param=self.names.get(guid);label=p.read(address+0x40,32)
                if param and b'\0' in label:
                    raw=label.split(b'\0',1)[0]
                    legacy=legacy_pf(self.profile,effect)
                    try:pf_name,ansi=pf_label(raw,self.profile.encoding,legacy)
                    except UnicodeError:continue
                    if pf_name and not pf_name.startswith('\x01'):
                        offset=self.profile.display_cache
                        name=pf_name;cache=p.read(address+offset,32);length,capacity=struct.unpack_from('<QQ',cache,16)
                        if not 0<=length<=capacity<=4096:raise RuntimeError('参数显示缓存结构不匹配')
                        if length:
                            pointer=address+offset if capacity<=7 else struct.unpack_from('<Q',cache)[0]
                            text=p.read(pointer,(length+1)*2)
                            if text[-2:]!=b'\0\0':raise RuntimeError('参数显示缓存未终止')
                            try:name=text[:-2].decode('utf-16le')
                            except UnicodeDecodeError:raise RuntimeError('参数显示名包含非法字符') from None
                        if legacy and length:pf_name,ansi=pf_label(raw,self.profile.encoding,True,name)
                        result.append({'pfAnsi':ansi,'id':identity(effect,param),'effectMatchName':effect,'matchName':param,'name':name,'pfName':pf_name,'address':address,'guid':guid.hex(),'parent':root})
        return result

def _short(rows,actual)->bool:
    """Some effect type has fewer structures in memory than instances AE shows."""
    visible={}
    for key,names in actual.items():
        effect=split_identity(key)[0];visible[effect]=max(visible.get(effect,0),len(names))
    parents={}
    for row in rows:parents.setdefault(row['effectMatchName'],set()).add(row['parent'])
    return any(len(found)<visible.get(effect,0) for effect,found in parents.items())

def public_rows(rows):
    unique={}
    for row in rows:
        if row['id'] not in unique:unique[row['id']]={k:v for k,v in row.items() if k not in ('address','guid','parent','pfName','pfAnsi')};unique[row['id']]['instances']=0
        unique[row['id']]['instances']+=1
    return sorted(unique.values(),key=lambda r:(r['effectMatchName'],r['matchName']))

def read_parameters(rescan=False,progress=None,expected_image=None,scope='project',extra=None,cancel_event=None):
    """extra(p,catalog,actual,info) adds its dict to the report, sharing this read's process, structures and final
    selection check."""
    if scope not in ('selected','project'):raise ValueError('未知参数读取范围')
    started=time.perf_counter();added={}
    with _lock,_process_lock(),(current_process(expected_image=expected_image) if expected_image else current_process()) as p:
        if cancel_event is not None:p.read_cancel=cancel_event
        check_read(p)
        setup_ms=(time.perf_counter()-started)*1000;host_start=time.perf_counter();info={'readScope':scope}
        key=(p.pid,p.creation_time)
        if scope=='selected':
            actual,info=_selected_names(p)
        else:actual=_host_names(p,strict=False)
        # Pseudo effects have no supported FLT parameter objects. They must
        # not trigger coverage retries or enter a translation/write batch.
        pseudo={k for k in actual if split_identity(k)[0].startswith('Pseudo/')}
        if pseudo:
            actual={k:v for k,v in actual.items() if k not in pseudo}
            info['skippedPseudo']=True
            if not actual:info['emptyReason']='pseudoOnly'
        check_read(p)
        if scope=='selected':
            # The structure scan always covers the whole AE process, so a new
            # selection reuses it. Before any scan (no structure yet, or another
            # project) take the project-wide shape too, so writes can trust it.
            if actual and (_project_context.get(key)!=info['projectToken'] or key not in _cache):_host_names(p,only=_effects_of(actual))
        host_ms=(time.perf_counter()-host_start)*1000
        metrics={'event':'read','readId':uuid.uuid4().hex,'readScope':scope,'setupMs':setup_ms,'hostMs':host_ms,'modulesMs':0.0,'matchPoolMs':0.0,'scanMs':0.0,'treeMs':0.0,'scanCount':0,'mode':'空范围' if scope=='selected' else '空工程'}
        if actual:
            catalog=ParameterCatalog(p);tree=time.perf_counter();scanned=bool(rescan)
            try:rows=catalog.rows(rescan,progress)
            except (OSError,RuntimeError):
                if rescan or catalog.timings['scanCount']:raise
                if progress:progress('缓存参数失效，重新扫描……')
                rows=catalog.rows(True,progress);catalog.timings['mode']='缓存失效重扫';scanned=True
            scanned=scanned or bool(catalog.timings.get('scanCount'))
            # Coverage is judged per effect type: all instances of an effect share
            # its parameters, and every effect also has unsupported built-in
            # groups. Once a scan has seen a type, its missing ids are simply
            # unsupported; only a type absent from the structure needs a scan.
            types=lambda ids:{split_identity(i)[0] for i in ids}
            bare=_unsupported.setdefault(key,set()) # effect types with no supported parameter
            missing=types(actual)-{r['effectMatchName'] for r in rows}-bare
            if missing and not scanned:
                # A newly added effect type: record the project shape this scan
                # is trusted for, then scan once.
                if scope=='selected':_host_names(p,only=_effects_of(actual))
                else:_shape_context[key]=_name_signature(actual)
                if progress:progress('出现新的效果类型，重新扫描……')
                rows=catalog.rows(True,progress);catalog.timings['mode']='出现新的效果类型，重新扫描';scanned=True
            # A heap-only scan is trusted for a read only when it covered every effect type and, per type, at least
            # as many structures as AE shows instances (copies only add more); otherwise scan all of AE's memory.
            if scanned and _scan_kind.get(key)=='heap' and (types(actual)-{r['effectMatchName'] for r in rows}-bare or _short(rows,actual)):
                if progress:progress('默认堆里没有找全，完整扫描……')
                rows=catalog.rows(True,progress,full=True);catalog.timings.update(mode='默认堆未找全，完整扫描',scanEscalated=1)
            if scanned:
                if scope=='project':_shape_context[key]=_name_signature(actual)
                # Present before a fresh full scan yet without any supported parameter.
                bare.update(types(actual)-{r['effectMatchName'] for r in rows})
            metrics.update(catalog.timings);metrics['treeMs']=max(0,(time.perf_counter()-tree)*1000-metrics['scanMs'])
            public=public_rows([r for r in rows if r['id'] in actual])
            for row in public:
                row['name']=actual[row['id']][0];row['instances']=len(actual[row['id']]);row['mixedNames']=len(set(actual[row['id']]))>1
            if extra:added=extra(p,catalog,actual,info)
        else:
            if scope=='project':_cache.pop(key,None)
            public=[]
            if progress:progress('当前读取范围没有参数，无需扫描')
        if scope=='selected':
            verify_start=time.perf_counter()
            # Results are discarded if the selection or project moved meanwhile.
            # The whole-process structure stays valid and is kept.
            _,latest=_selected_names(p,action='selection')
            if (latest['projectToken'],latest['selectionSnapshot'])!=(info['projectToken'],info['selectionSnapshot']):raise RuntimeError('读取期间工程或选中图层发生变化，请重新读取参数')
            p.ensure_alive()
            metrics['hostMs']+=(time.perf_counter()-verify_start)*1000
            if not public and not info.get('emptyReason'):info['emptyReason']='noSupportedParameters'
        check_read(p)
        metrics.update(totalMs=(time.perf_counter()-started)*1000,rows=len(public),instances=sum(r['instances'] for r in public))
        record_read_timing(metrics)
        return {'pid':p.pid,'creationTime':p.creation_time,'parameters':public,'timings':metrics,**info,**added}


def bridge_root():
    base=Path(sys.executable).parent if getattr(sys,'frozen',False) else Path(__file__).resolve().parent
    return base/'ae-bridge'

STARTED='started'   # parameter_bridge.jsx writes this into the request folder as soon as AE enters the script
# ...and rewrites it with each step it reaches; a timeout names the last one and what usually holds AE there.
STAGES={'1':('进入脚本',''),'start':('进入脚本',''),'instances':('读取效果实例',''),'collect':('读取参数列表',''),
        'loadHelper':('加载参数辅助模块','安全软件（360、火绒等）可能拦截了这个 DLL 的加载，请留意它们的提示并允许；'),
        'configure':('核对 AE 模块与名称编码','这个 AE 版本可能与参数辅助模块不兼容，请把诊断文件发给开发者；'),
        'labels':('写入参数名称',''),'addEffect':('添加效果',''),'result':('写回结果','')}

# Inside "configure" the helper itself leaves a breadcrumb (native/ae_parameters.c step()), read on a timeout.
NATIVE_STEP='AE-Localizer-native-step.txt'
NATIVE_STEPS={'hashFLT':('读取 FLT.dll 计算哈希','读取 AE 自身模块文件时没有返回，可能被安全软件或其他程序拦截了文件读取；'),
              'hashTDB':('读取 TDB.dll 计算哈希','读取 AE 自身模块文件时没有返回，可能被安全软件或其他程序拦截了文件读取；'),
              'hashU':('读取 U.dll 计算哈希','读取 AE 自身模块文件时没有返回，可能被安全软件或其他程序拦截了文件读取；'),
              'checks':('核对模块结构与指令',''),'codecCall':('调用 AE 的名称编码转换函数','AE 的编码转换函数没有返回，这个 AE 版本暂不兼容；'),
              'codecReturned':('编码核对完成',''),'codecRefused':('编码核对未通过',''),
              'codecMissing':('未找到兼容的 AE 名称编码转换接口','请反馈 AE 完整版本和诊断记录；'),
              'codecUnsupported':('AE 名称编码转换结果或字符串布局不受支持','未开始中文写入，请反馈 AE 完整版本和诊断记录；')}

# Inside a module hash the helper also marks opening, mapping and hashing the file ("hashFLT:map"); "+timeout" after
# it means the helper gave the read up after 10 s instead of holding AE ("hashFLT:hash+timeout"). "read" is 1.1.6's.
NATIVE_SUBSTEPS={'open':'打开文件','map':'映射文件','hash':'计算哈希','read':'读取文件内容'}
NATIVE_TIMEOUT='+timeout'

def _native_step(since:float)->str|None:
    """The helper's last step, when it was written during this request (and is one of the known names)."""
    path=Path(os.environ.get('TEMP') or os.environ.get('TMP') or '.')/NATIVE_STEP
    try:
        if path.stat().st_mtime<since-1:return None
        text=path.read_text(encoding='ascii',errors='replace').strip()
    except OSError:return None
    base,_,sub=text.removesuffix(NATIVE_TIMEOUT).partition(':')
    return text if base in NATIVE_STEPS and (not sub or sub in NATIVE_SUBSTEPS) else None

def _native_detail(step:str)->tuple[str,str]:
    gave_up=step.endswith(NATIVE_TIMEOUT);base,_,sub=step.removesuffix(NATIVE_TIMEOUT).partition(':');detail,hint=NATIVE_STEPS[base]
    notes=[NATIVE_SUBSTEPS[sub]] if sub else []
    if gave_up:notes.append('等待 10 秒后已放弃')
    if notes:detail+='（'+'，'.join(notes)+'）'
    return detail,hint

def module_read_blocked(since:float)->str:
    """A sentence when the helper gave up reading one of AE's own module files during this request, else ''."""
    step=_native_step(since)
    if not step or not step.endswith(NATIVE_TIMEOUT):return ''
    return ('辅助模块在 AE 里'+_native_detail(step)[0]+'：AE 进程里读取它自己的模块文件被拦截了（常见于安全软件或破解补丁），'
            '因此无法核对这个 AE 版本，自动适配不能继续')

def native_codec_failure(since:float)->str:
    """Only explain a fresh codec refusal; never reuse an earlier request's breadcrumb."""
    step=_native_step(since)
    if step not in ('codecMissing','codecUnsupported','codecRefused'):return ''
    detail,hint=_native_detail(step)
    return detail+'，未开始中文写入'+('；请反馈 AE 完整版本和诊断记录' if hint else '')


def _stage(folder)->str|None:
    try:return (folder/STARTED).read_text(encoding='ascii',errors='replace').strip()[:32] or 'start'
    except OSError:return None

def _timeout_message(p,folder,request,timeout,use_bridge,launcher,since=0.0)->str:
    """Why a request timed out, as far as can be told from outside AE, and a diagnostic file beside it (versions,
    route, whether AE entered the script, administrator rights; no paths, projects or names)."""
    import cep_bridge
    from win_process import elevated,elevation_mismatch
    stage=_stage(folder);started=stage is not None;exit_code=launcher.poll() if launcher is not None else None
    step,hint=STAGES.get(stage,('未知步骤',''))
    native=_native_step(since) if stage=='configure' else None
    if native:
        detail,native_hint=_native_detail(native);step+=f'（辅助模块停在：{detail}）';hint=native_hint or hint
    # Stalled while loading or checking the helper: look, from outside, for code in AE that rewrote the file APIs.
    environment=None;found=''
    if stage in ('loadHelper','configure'):
        import ae_environment
        environment=ae_environment.scan(p);found=ae_environment.summary(environment)
        if found:hint=found+'；'+hint
    route='extension' if use_bridge and launcher is None else 'relay'   # the relay runs only when the extension did not take it
    mismatch='' if started else elevation_mismatch(p.pid)
    if started:cause=f'AE 已开始执行脚本，但 {timeout} 秒内没有完成，停在“{step}”这一步：{hint}AE {"也" if hint else ""}可能正忙或显示了对话框，请关闭 AE 中的对话框后重试'
    elif mismatch:cause='AE 没有执行脚本：'+mismatch
    elif route=='extension':cause='后台扩展已接收请求，但 AE 没有开始执行：AE 可能正忙或显示了对话框。请关闭 AE 中的对话框后重试；仍不行可在设置页移除后台连接，改用转交方式'
    else:cause=('AE 没有执行转交的脚本'+('' if launcher is None else '（转交进程仍未退出）' if exit_code is None else f'（转交进程已退出，退出码 {exit_code}）')+
                '。请关闭 AE 中可能弹出的对话框，并确认“编辑 → 首选项 → 脚本和表达式 → 允许脚本写入文件和访问网络”已勾选后重试')
    details={'schemaVersion':1,'kind':'parameter-timeout','action':request.get('action'),'readScope':request.get('readScope'),'aeVersion':request.get('hostVersion'),
             'timeoutSeconds':timeout,'route':route,'extensionStatus':cep_bridge.status(),'extensionClaimed':(folder/'claimed.json').exists(),'scriptStarted':started,'lastStage':stage if stage in STAGES else ('other' if started else None),'nativeStep':native,'environment':environment,
             'relayLaunched':launcher is not None,'relayExitCode':exit_code,'folderPathHasSpace':' ' in str(folder),'aeElevated':elevated(p.pid),'selfElevated':elevated(os.getpid())}
    note=''
    try:write_json_atomic(folder/'timeout-diagnostic.json',details,ensure_ascii=False,indent=1);note='；诊断记录：'+str(folder/'timeout-diagnostic.json')
    except OSError:pass
    return 'AE 参数操作超时，已撤销执行许可。'+cause+note

def native_layout(profile)->str:
    """What the dynamic helper's configure checks and then walks: root vtable, indexed vector, named container,
    its kind (0 list, 1 vector, 2 tree), and the three getters, in hex."""
    kind=2 if getattr(profile,'named_tree',False) else int(profile.named_vector)
    # A vector's +8 end pointer is its count interface, not Profile.named_map (the
    # default of the older map layouts). Built-in 2021 used the static label
    # helper before popups began configuring the dynamic helper on every build.
    named=profile.group_vector+8 if kind==1 else profile.named_map
    return ','.join(format(v,'x') for v in (profile.root_vtable,profile.group_vector,named,kind,profile.parent_get,profile.stream_match_get,profile.count_get))

def safe_unlink(path):
    try:path.unlink(missing_ok=True)
    except OSError:pass

def cleanup_requests(parent):
    """Only expired, old protocol-owned files; never recurse or follow links."""
    import re
    allowed={'request.jsx','result.json','permit','started','owner.json','request.json','claimed.json','withdrawn.json','bridge-error.json','request.json.tmp'}
    try:
        if any(p.is_symlink() or p.is_junction() for p in (parent,*parent.parents)):return
        for folder in parent.iterdir():
            try:
                if not re.fullmatch('[0-9a-f]{32}',folder.name) or not folder.is_dir() or folder.is_symlink() or folder.is_junction():continue
                if time.time()-folder.stat().st_mtime<86400:continue
                owned=list(folder.iterdir())
                if any(p.name not in allowed or not p.is_file() or p.is_symlink() or p.is_junction() for p in owned):continue
                value=json.loads((folder/'owner.json').read_text(encoding='utf-8'))
                if type(value.get('expires')) not in (int,float) or value['expires']>=time.time()*1000:continue
                for p in owned:safe_unlink(p)
                folder.rmdir()
            except (OSError,ValueError,TypeError):continue
    except OSError:pass

CLEANUP_EVERY=300   # seconds; the files it removes are a day old, and looking through them costs about 40 ms
_cleanup_due={}
def cleanup_once(parent):
    now=time.monotonic()
    if now>=_cleanup_due.get(parent,0):_cleanup_due[parent]=now+CLEANUP_EVERY;cleanup_requests(parent)

def run_native(p,operations,timeout=25,action='labels',project_token=None,scope=None,effects=None):
    if scope is not None and (scope not in ('selected','project') or action not in ('catalog','selection')):raise ValueError('读取范围不能用于写入请求')
    # With the background extension loaded in AE (cep_bridge) the request goes through the folder it watches:
    # no second AfterFX.exe, so AE keeps its window state and focus. Otherwise -- or when the extension does not
    # take the request in time -- the AfterFX.exe -r relay runs the same request.
    # The relay must use a directory visible to both the EXE and AE. In the
    # development host AE sees a different LocalAppData view from the executor;
    # a portable-folder IPC directory also avoids that ambiguity in production.
    import cep_bridge
    from host_identity import target,same
    expected=target(p)
    use_bridge=cep_bridge.connected(expected)
    if action=='popups':
        # An old signed extension must not claim the new operation.
        base=cep_bridge.bundled()
        try:capable=base is not None and "request.action==='popups'" in (base/cep_bridge.EXTENSION_ID/'parameter_bridge.jsx').read_text(encoding='utf8')
        except OSError:capable=False
        use_bridge=use_bridge and capable
    parent=cep_bridge.host_root(expected) if use_bridge else bridge_root()
    if time.monotonic()>=_cleanup_due.get('hosts',0):
        _cleanup_due['hosts']=time.monotonic()+CLEANUP_EVERY
        try:
            for old in (cep_bridge.root()/'hosts').iterdir():
                if __import__('re').fullmatch(r'[1-9][0-9]*-[0-9a-f]{16}',old.name):cleanup_once(old)
        except OSError:pass
    cleanup_once(parent)
    folder=parent/uuid.uuid4().hex
    try:folder.mkdir(parents=True)
    except OSError as e:
        if use_bridge:raise RuntimeError('无法写入后台连接目录：'+str(cep_bridge.root())) from e
        raise RuntimeError('软件所在目录不可写，请把完整软件目录放在可写位置后重试') from e
    script=folder/'request.jsx';output=folder/'result.json';permit=folder/'permit';permit.write_text('pending',encoding='ascii')
    # Adding an effect (quick_search) uses only AE's public scripting API: no helper module, no adapted build needed.
    profile=None if action=='addEffect' else profile_for(p,file_version(Path(p.image)))   # the same choice Registry makes for this AE
    helper=None
    if profile is not None:
        helper=asset_root()/'native'/('ae_popup_v2.dll' if action=='popups' else 'ae_parameters_v9.dll' if profile.native_dynamic else 'ae_parameters_v8.dll')
        if any(str(op.get(field,'')).startswith('\x01') for op in operations for field in ('before','afterPf','pfName')):
            helper=asset_root()/'native'/('ae_popup_v3.dll' if action=='popups' else 'ae_parameters_v10.dll')
        if not helper.is_file():raise RuntimeError('参数辅助模块缺失，请保留完整 EXE 目录')
    identity_helper=asset_root()/'native'/'ae_host_identity_v1.dll'
    if not identity_helper.is_file():raise RuntimeError('宿主身份模块缺失，请更新完整软件及后台连接')
    request={'targetHost':expected,'identityHelper':identity_helper.as_posix(),'action':action,'requestId':folder.name,'hostVersion':profile.host_version if profile else None,'projectToken':project_token if project_token is not None else _project_context.get((p.pid,getattr(p,'creation_time',None))),'operations':operations,'output':output.as_posix(),'permit':permit.as_posix(),'expires':int((time.time()+timeout-2)*1000),'helper':helper.as_posix() if helper else ''}
    write_json_atomic(folder/'owner.json',{'expires':request['expires'],'targetHost':expected})
    if scope is not None:request['readScope']=scope
    if effects is not None:request['effects']=sorted(effects)
    if trial_projects():request['qaProjects']=list(trial_projects())
    if profile is not None and (profile.native_dynamic or action=='popups'):
        if action=='popups' and not profile.codec_sha:
            from dataclasses import replace
            modules={Path(m['path']).name.lower():m for m in p.modules()}
            if 'u.dll' not in modules:raise RuntimeError('AE 编码模块缺失，未执行下拉写入')
            profile=replace(profile,codec_sha=module_digest(p,modules['u.dll']['path']))
        request['adapter']={'flt':profile.flt_sha,'tdb':profile.tdb_sha,'codec':profile.codec_sha,'layout':native_layout(profile),'encoding':profile.encoding}
    launcher=keeper=None
    def relay():
        nonlocal launcher,keeper,script
        script=relay_script(folder)   # AE runs nothing from a path with a space
        template=(asset_root()/'scripts'/'parameter_bridge.jsx').read_text(encoding='utf8')
        # AE's command-line script loader otherwise may interpret non-ASCII source
        # using a Windows legacy code page. Escape every non-ASCII
        # source character; all paths/names are JSON literals, never executable text.
        source=template.replace('@@REQUEST@@',json.dumps(request,ensure_ascii=True))
        source=''.join(c if ord(c)<128 else '\\u%04x'%ord(c) for c in source)
        # AE 26.0's -r relay silently ignores the BOM-prefixed file on this host.
        script.write_text(source,encoding='ascii')
        # The hand-over makes AE show its main window again; keep it maximized / minimized as the user left it.
        from ae_ui import WindowKeeper
        keeper=WindowKeeper(p.pid)
        launcher=start_host([p.image,'-r',str(script)],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,creationflags=subprocess.CREATE_NO_WINDOW)
    claim_by=None
    if use_bridge:cep_bridge.submit(folder,request);claim_by=time.monotonic()+cep_bridge.CLAIM_WAIT
    else:relay()
    until=time.monotonic()+timeout;finished=False;submitted=time.time();eager=time.monotonic()+2   # most answers come within this
    try:
        while time.monotonic()<until:
            if action in ('catalog','selection'):check_read(p)
            if keeper:keeper.check()
            if output.exists():
                try:
                    result=json.loads(output.read_text(encoding='utf-8-sig'))
                    if result.get('requestId')!=folder.name or result.get('action')!=action or not same(result.get('hostIdentity'),expected):raise RuntimeError('AE 响应的宿主或请求身份不匹配，未接受结果')
                    if action in ('instanceCatalog','instanceNames','addEffect') and (result.get('requestId')!=folder.name or result.get('action')!=action):raise RuntimeError('效果标题响应身份不匹配')
                    if scope is not None and (result.get('requestId')!=folder.name or result.get('action')!=action or result.get('readScope')!=scope):raise RuntimeError('参数读取范围响应身份不匹配')
                    if action=='addEffect':result['transportRoute']='extension' if use_bridge and launcher is None else 'relay'
                    finished=True;return result
                except ValueError:pass
            if use_bridge:
                reason=cep_bridge.problem(folder)
                if reason:finished=True;raise cep_bridge.Rejected(reason)
                # Not taken in time (AE busy loading, an older extension): take it back and use the relay.
                if claim_by is not None and time.monotonic()>claim_by:
                    claim_by=None
                    if cep_bridge.withdraw(folder):relay()
            time.sleep(.02 if time.monotonic()<eager else .1)
        raise TimeoutError(_timeout_message(p,folder,request,timeout,use_bridge,launcher,submitted))
    finally:
        safe_unlink(permit)
        # Only the secondary CLI relay may be terminated; never the primary AE.
        if launcher is not None and launcher.poll() is None and launcher.pid!=p.pid:
            try:launcher.terminate();launcher.wait(timeout=5)
            except (OSError,subprocess.TimeoutExpired):pass
        if keeper:
            try:keeper.settle()
            except (OSError,RuntimeError):pass
        # A script moved out of the request folder (a path with spaces) has no use once the permit is gone.
        if script.name!='request.jsx':safe_unlink(script)
        if finished or output.exists():
            # Only these task-owned files are removed. Never recurse into a
            # user-selected path or delete the parent portable directory.
            for owned in (script,output,folder/STARTED,folder/'owner.json',*(folder/name for name in cep_bridge.OWNED)):safe_unlink(owned)
            try:folder.rmdir()
            except OSError:pass

class WindowHost:
    """The AE behind a window: all an add request needs (pid for the relay's guards, the exe for -r). Taken from
    the window that was in front, so no process listing (~0.2 s) and no adapted-build check: adding uses only
    AE's public scripting API."""
    def __init__(self,hwnd:int):
        from win_process import window_process
        found=window_process(hwnd)
        if not found or Path(found[1]).name.lower()!='afterfx.exe':raise RuntimeError('前台窗口已不是 AE，请回到 AE 后重试')
        self.pid,self.image=found
        from host_identity import query
        image,self.creation_time=query(self.pid)
        if Path(image)!=Path(self.image) or window_process(hwnd)!=(self.pid,self.image):raise RuntimeError('AE 窗口身份已变化，请重新触发快捷键')
    def __enter__(self):return self
    def __exit__(self,*exc):return False

def add_effect(match_name:str,expected_image=None,timeout=15,ae_window:int=0,title:str='')->dict:
    """Adds one effect (by its internal name) to every selected layer of AE's active composition, in one undo
    step, through the same hand-over as parameter requests (the background extension, else the -r relay).
    With ae_window (the AE window the hotkey came from) that window's process is used directly. title: the name
    AE's effects list shows for it now, given to the new effect where AE kept the plug-in's own name (AE 2021).
    Returns {'changed','skipped','seconds','route'} (route: the extension was connected, else the relay); raises RuntimeError with AE's reason (no composition, no layer)."""
    if not isinstance(match_name,str) or not match_name or len(match_name)>255:raise ValueError('效果标识无效')
    import cep_bridge
    started=time.perf_counter();route='extension' if cep_bridge.connected() else 'relay'
    host=WindowHost(ae_window) if ae_window else current_process(expected_image=expected_image) if expected_image else current_process()
    with _lock,_process_lock(),host as p:
        result=run_native(p,[match_name,title] if title else [match_name],timeout=timeout,action='addEffect')
    if result.get('error'):raise RuntimeError(str(result['error']).removeprefix('Error: '))
    return {'changed':int(result.get('changed',0)),'skipped':int(result.get('skipped',0)),'seconds':time.perf_counter()-started,'route':result.get('transportRoute',route),'hostIdentity':result.get('hostIdentity')}

def _name_signature(names):return tuple(sorted((key,len(value)) for key,value in names.items()))

def _selected_names(p,action='catalog'):
    result=run_native(p,[],action=action,scope='selected')
    if result.get('error'):raise RuntimeError('选中图层参数读取失败：'+result['error'])
    token=result.get('projectToken');snapshot=result.get('selectionSnapshot')
    if result.get('readScope')!='selected' or not isinstance(token,str) or not token or not isinstance(snapshot,dict) or set(snapshot)!= {'compId','layers'}:raise RuntimeError('选中图层响应身份不完整')
    comp=snapshot['compId'];layers=snapshot['layers']
    if (comp is not None and (type(comp) is not int or comp<=0)) or not isinstance(layers,list) or (comp is None and layers):raise RuntimeError('选中图层快照格式错误')
    seen=set()
    for layer in layers:
        if not isinstance(layer,dict) or set(layer)!={'index','id','name'}:raise RuntimeError('图层身份格式错误')
        index=layer['index'];lid=layer['id']
        if type(index) is not int or index<=0 or index in seen or (lid is not None and (type(lid) is not int or lid<=0)) or not isinstance(layer['name'],str):raise RuntimeError('图层身份格式错误')
        seen.add(index)
    info={'readScope':'selected','projectToken':token,'selectionSnapshot':snapshot}
    if comp is None:info['emptyReason']='noActiveComp'
    elif not layers:info['emptyReason']='noSelectedLayers'
    names={}
    for row in result.get('parameters',[]):
        if _unnamed_effect(row['id']):continue
        split_identity(row['id'])
        if not isinstance(row['name'],str):raise RuntimeError('AE 参数名称回读格式错误')
        names.setdefault(row['id'],[]).append(row['name'])
    if names and not layers:raise RuntimeError('空选择返回了参数，已拒绝')
    return names,info

def _effects_of(keys)->set:return {split_identity(k)[0] for k in keys}

def _effect_of(entry):
    try:return split_identity(entry[0])[0]
    except (TypeError,ValueError,IndexError):return None
def _shape_part(signature,effects):return tuple(x for x in signature if _effect_of(x) in effects)

def _host_names(p,strict=True,only=None):
    """Current project-wide names. strict (writes/restores): any instance-count
    change drops the structure cache. Reads pass strict=False and instead check
    that every parameter type is covered (read_parameters).
    only (a set of effect match names): AE lists just these effects' parameters, project-wide. A large project otherwise
    keeps AE busy for a long time (user report: it froze). The shape check then covers only these effects."""
    if only is not None:only=set(only)
    result=run_native(p,[],action='catalog',effects=only)
    if result.get('error'):raise RuntimeError('AE 实际参数名称读取失败：'+result['error'])
    token=result.get('projectToken')
    if not isinstance(token,str) or not token:raise RuntimeError('AE 工程身份回读不完整，未执行写入')
    key=(p.pid,p.creation_time)
    if _project_context.get(key)!=token:
        _cache.pop(key,None);_shape_context.pop(key,None);_scan_reason[key]='工程变化，重新扫描' if key in _project_context else '首次扫描'
    _project_context[key]=token
    names={}
    for row in result.get('parameters',[]):
        if _unnamed_effect(row['id']):continue
        split_identity(row['id'])
        if not isinstance(row['name'],str):raise RuntimeError('AE 参数名称回读格式错误')
        names.setdefault(row['id'],[]).append(row['name'])
    # An older signed extension ignores the filter and lists everything: keep only what was asked for.
    if only is not None:names={k:v for k,v in names.items() if split_identity(k)[0] in only}
    signature=_name_signature(names)
    # _shape_context keeps the shape the cached scan was trusted for; a read
    # that reuses the cache must not move it, or a later write would miss the change.
    if strict or key not in _cache:
        old=_shape_context.get(key)
        if old is not None and (old if only is None else _shape_part(old,only))!=signature:
            _cache.pop(key,None);_scan_reason[key]='参数或实例变化，重新扫描'
        # A filtered look replaces just its own effects in the remembered shape.
        _shape_context[key]=signature if only is None or old is None else tuple(sorted([x for x in old if isinstance(x,tuple) and _effect_of(x) not in only]+list(signature)))
    return names

class FastMiss(RuntimeError):
    """The cached structure did not hold every visible instance (a new layer, an effect copy not cached yet):
    the caller repeats the apply, first with a fresh heap-only scan (when this attempt did not scan), then a full one.
    scanned: this attempt already scanned memory."""
    def __init__(self,message,scanned=False):super().__init__(message);self.scanned=scanned

def _known_labels(entry):
    # Older journals have just one previous label. A timeout can leave
    # different instances at different steps of the same retry sequence.
    return {entry['original'],entry['applied'],*entry.get('pendingLabels',[])} | ({entry['previous']} if 'previous' in entry else set())

def _old_session_ended(journal,p):
    if not journal['entries']:return False
    if journal['pid']==p.pid:return journal['creationTime']!=p.creation_time
    from host_identity import running_pids
    if journal['pid'] in running_pids():raise RuntimeError('另一 AE 仍有参数恢复记录，请先恢复')
    return True

class ParameterSession:
    def __init__(self):self.path=data_root()/'parameter-session.json';self.expected_image=None
    def process(self):return current_process(expected_image=self.expected_image) if self.expected_image else current_process()
    def journal(self):
        try:value=json.loads(self.path.read_text(encoding='utf8'))
        except FileNotFoundError:return {'schemaVersion':1,'entries':{}}
        except (ValueError,OSError) as e:raise RuntimeError('参数恢复记录损坏，已停止并保留原文件') from e
        if not isinstance(value,dict) or type(value.get('schemaVersion')) is not int or value['schemaVersion']!=1 or not isinstance(value.get('entries'),dict):raise RuntimeError('参数恢复记录格式不正确，已停止')
        for key,item in value['entries'].items():
            split_identity(key)
            if not isinstance(item,dict) or not isinstance(item.get('original'),str) or not isinstance(item.get('applied'),str):raise RuntimeError('参数恢复条目格式不正确')
            validate_label(item['original']);validate_label(item['applied'])
            if 'previous' in item:validate_label(item['previous'])
            labels=item.get('pendingLabels',[])
            if not isinstance(labels,list) or len(labels)>64:raise RuntimeError('参数恢复历史格式不正确')
            for label in labels:validate_label(label)
            if 'originalPf' in item:validate_pf_name(item['originalPf'])
            if 'originalPfAnsi' in item and (item['originalPfAnsi'] is not True or 'originalPf' not in item or split_identity(key)[0]!='BCC3Glow'):
                raise RuntimeError('参数恢复记录编码不正确')
        if value['entries'] and (type(value.get('pid')) is not int or type(value.get('creationTime')) is not int):raise RuntimeError('参数恢复会话身份不正确')
        return value
    def apply(self,names,progress=None,fast=False,rescan=False,skip_missing=False,full=None):
        """Writes parameter display names to every instance of each identity. Normally any change in the number of
        instances drops the cached structure and scans all of AE's memory again (copies of an effect are not counted
        by AE, so a count never proves everything was found). fast=True (an effect quick_search just added) first
        tries the cached structure: it writes only when memory holds at least as many instances as AE reports, then
        reads every visible instance back; any shortfall raises FastMiss before or after the write, and the caller
        repeats with a full scan.
        full (default: not fast) needs a structure from all of AE's memory. full=False (the parameter page) may write
        from a heap-only structure with every strict guard kept; no full scan follows, a restore does its own."""
        names={k:validate_label(v) for k,v in names.items()}
        for key in names:split_identity(key)
        if not names:raise ValueError('请先选择参数并填写中文候选')
        with _lock,_process_lock(),self.process() as p:
            catalog=ParameterCatalog(p)
            encoding=getattr(getattr(catalog,'profile',None),'encoding','utf8')
            if encoding!='utf8':
                bad=[('/'.join(split_identity(key)),name) for key,name in names.items() if unencodable(name,encoding)]
                if bad:raise ValueError(encoding_problem(bad,encoding,'参数译名')[0])
            if any(len(name.encode(encoding))>31 for name in names.values()):raise ValueError('译名超过当前 AE 名称缓冲区容量')
            full=not fast if full is None else full
            effects=_effects_of(names);actual=_host_names(p,strict=False,only=effects) if fast else _host_names(p,only=effects);rows=[r for r in catalog.rows(rescan=rescan,progress=progress,full=full) if r['id'] in actual];journal=self.journal()
            scanned=lambda:bool(getattr(catalog,'timings',{}).get('scanCount'))
            if fast and any(sum(1 for r in rows if r['id']==key)<len(actual.get(key,())) for key in names):raise FastMiss('缓存结构里没有找到全部实例',scanned())
            if _old_session_ended(journal,p):journal={'schemaVersion':1,'entries':{}}
            journal.update(pid=p.pid,creationTime=p.creation_time)
            existing={r['id'] for r in rows};missing=set(names)-existing
            # quick_search may bring translations from another AE version: parameters this one lacks are left out.
            if missing and skip_missing:
                names={k:v for k,v in names.items() if k in existing};missing=set()
                if not names:return {'changed':0,'parameters':0}
            if missing:raise ValueError('部分参数已不在当前 AE 中，请重新读取后再应用')
            originals={};mixed=[]
            for key in names:
                entry=journal['entries'].get(key)
                if entry:
                    if any(value not in _known_labels(entry) for value in actual[key]):raise RuntimeError('参数名称已被外部修改，未覆盖')
                    originals[key]=entry['original']
                else:
                    # Some plugins relabel a parameter themselves, leaving copies with different names: no single
                    # original to restore, so that parameter is left alone and the rest of the batch goes on.
                    if len(set(actual[key]))!=1 or len({r.get('pfName',r['name']) for r in rows if r['id']==key})>1:mixed.append(key);continue
                    originals[key]=validate_label(actual[key][0])
                    if originals[key]!=actual[key][0]:raise ValueError('原始参数名称含首尾空白，暂不支持安全恢复')
            if mixed:
                names={k:v for k,v in names.items() if k not in mixed}
                if not names:return {'changed':0,'parameters':0,'mixed':mixed}
            unchanged={key for key in names if key not in journal['entries'] and all(value==names[key] for value in actual[key]) and all(row['name']==names[key] for row in rows if row['id']==key)}
            # AE can report the requested Unicode label even when BCC renders
            # the old UTF-8 bytes as ANSI. Only migrate an exact metadata match.
            for row in rows:
                key=row['id']
                if (key in unchanged and not names[key].isascii() and row.get('pfName')==names[key]
                        and not row.get('pfAnsi') and legacy_pf(getattr(catalog,'profile',None),row['effectMatchName'])):
                    unchanged.remove(key)
            operations=[];pf_originals={};pf_ansi={}
            for row in rows:
                key=row['id']
                if key not in names or key in unchanged:continue
                entry=journal['entries'].get(key)
                if entry and originals[key] not in (entry['original'],entry['applied']):raise RuntimeError('参数名称已被外部修改，未覆盖：'+row['matchName'])
                pf=row.get('pfName',row['name'])
                if entry and pf not in _known_labels(entry) | {entry.get('originalPf')}:raise RuntimeError('参数元数据已被外部修改，未覆盖：'+row['matchName'])
                if entry is None:
                    validate_pf_name(pf)
                    if key in pf_originals and (pf_originals[key]!=pf or pf_ansi[key]!=row.get('pfAnsi',False)):raise RuntimeError('同一参数的底层原名不同，暂不支持统一改名后精确恢复')
                    pf_originals[key]=pf
                    pf_ansi[key]=row.get('pfAnsi',False)
                # Even an equal PF name may have a stale English UI cache after
                # undo/value editing. Re-notify the host instead of skipping it.
                operations.append({'address':hex(row['address']),'guid':row['guid'],'parent':hex(row['parent']),'before':pf_argument(pf,row.get('pfAnsi',False)),'after':names[key],'afterPf':pf_argument(names[key],legacy_pf(getattr(catalog,'profile',None),row['effectMatchName'])),'beforeDisplay':row['name']})
            # Every instance is checked against the journal as it stood before
            # this batch. A planned first instance is not a previous host write:
            # Localized UI names can differ from raw PF labels (including the
            # blank label used by an AE checkbox). Native exact-before checks
            # still protect each operation against changes after this preflight.
            for key in names:
                if key in unchanged:continue
                entry=journal['entries'].get(key)
                if entry is None:journal['entries'][key]={'original':originals[key],'applied':names[key],'originalPf':pf_originals[key],**({'originalPfAnsi':True} if pf_ansi[key] else {})}
                elif entry['applied']!=names[key]:
                    pending=_known_labels(entry)-{entry['original'],names[key]}
                    if len(pending)>64:raise RuntimeError('参数未确认的译名过多，请先恢复原名')
                    entry['pendingLabels']=sorted(pending)
                    entry.pop('previous',None)
                    entry['applied']=names[key]
            # Durable logical identities before any host writes. No process addresses stored here.
            _save(self.path,journal)
            skipped={'mixed':mixed} if mixed else {}
            if not operations:return {'changed':0,'parameters':len(names),'unchanged':len(unchanged),**skipped}
            result=run_native(p,operations)
            if result.get('error'):raise RuntimeError('参数应用未完成，恢复记录已保留：'+result['error'])
            after=_host_names(p,strict=False,only=effects) if fast else _host_names(p,only=effects)
            if any(not after.get(k) or any(v!=name for v in after[k]) for k,name in names.items()):
                if fast:_save(self.path,journal);raise FastMiss('回读仍有实例未改名',scanned())
                raise RuntimeError('参数更名回读不一致，恢复记录已保留')
            # Every instance AE shows was read back renamed: the cached structure is trusted for this shape.
            if fast:_shape_context[(p.pid,p.creation_time)]=_name_signature(after)
            for key in names.keys()-unchanged:
                entry=journal['entries'][key]
                entry.pop('previous',None)
                entry.pop('pendingLabels',None)
            _save(self.path,journal);result={'changed':result.get('changed',0),'parameters':len(names)}
            if fast:   # quick_search: say which way it went
                result['scanned']=scanned()
                if result['scanned']:result['scanTarget']=getattr(catalog,'timings',{}).get('scanTarget','full')
            if unchanged:result['unchanged']=len(unchanged)
            return {**result,**skipped}
    def restore(self,keys=None,progress=None):
        with _lock,_process_lock():
            journal=self.journal();wanted=set(journal['entries']) if keys is None else set(keys)&set(journal['entries'])
            if not wanted:return {'restored':0}
            from runtime import native_probe
            probe=native_probe()
            if not isinstance(probe,dict) or probe.get('error') or not isinstance(probe.get('processes'),list):
                raise RuntimeError('无法核对 AE 宿主，参数恢复记录已保留')
            if not any(x.get('pid')==journal['pid'] for x in probe['processes']):
                from host_identity import running_pids
                if journal['pid'] in running_pids():
                    raise RuntimeError('原 AE 仍在运行，参数恢复记录已保留')
                _save(self.path,{'schemaVersion':1,'entries':{}});return {'restored':0,'oldProcessEnded':True}
            with self.process() as p:
                if _old_session_ended(journal,p):
                    _save(self.path,{'schemaVersion':1,'entries':{}});return {'restored':0,'oldProcessEnded':True}
                catalog=ParameterCatalog(p);actual=_host_names(p,only=_effects_of(wanted));rows=[r for r in catalog.rows(progress=progress,full=True) if r['id'] in actual];operations=[];present=set()
                for row in rows:
                    key=row['id']
                    if key not in wanted:continue
                    entry=journal['entries'][key];present.add(key)
                    if any(name not in _known_labels(entry) for name in actual[key]):raise RuntimeError('参数名称已被外部修改，未强制恢复')
                    if row.get('pfName',row['name']) not in _known_labels(entry) | {entry.get('originalPf')}:raise RuntimeError('参数元数据名称已被外部修改，未强制恢复')
                    if entry.get('originalPfAnsi') and not legacy_pf(getattr(catalog,'profile',None),row['effectMatchName']):
                        raise RuntimeError('BCC 原名编码与当前宿主不符，已保留恢复记录')
                    operations.append({'address':hex(row['address']),'guid':row['guid'],'parent':hex(row['parent']),'before':pf_argument(row.get('pfName',row['name']),row.get('pfAnsi',False)),'after':entry['original'],'afterPf':pf_argument(entry.get('originalPf',entry['original']),entry.get('originalPfAnsi',False)),'beforeDisplay':row['name']})
                if operations:
                    result=run_native(p,operations)
                    if result.get('error'):raise RuntimeError('参数恢复未完成，记录已保留：'+result['error'])
                after=_host_names(p,only=_effects_of(wanted))
                for key in present:
                    if not after.get(key) or any(name!=journal['entries'][key]['original'] for name in after[key]):raise RuntimeError('参数恢复回读不一致，记录已保留')
                # Keep absent effects for later: an undo or a project switch may bring them back.
                for key in present:del journal['entries'][key]
                _save(self.path,journal);return {'restored':len(present),'pending':len(wanted-present)}
