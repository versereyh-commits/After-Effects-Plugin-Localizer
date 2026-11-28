"""Offline native symbol and codec regression: no AE process or private DLLs."""
import os,sys,time,tempfile,subprocess,unittest,re
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch
import parameter_names as names

ROOT=Path(__file__).resolve().parents[1]

class CodecTests(unittest.TestCase):
    def test_fresh_failure_details_and_stale_or_unrelated_crumbs(self):
        with tempfile.TemporaryDirectory() as tmp,patch.dict(os.environ,{'TEMP':tmp}):
            path=Path(tmp)/names.NATIVE_STEP;now=time.time()
            for step in ('codecMissing','codecUnsupported','codecRefused'):
                path.write_text(step,encoding='ascii')
                self.assertIn('未开始中文写入',names.native_codec_failure(now))
                self.assertEqual(names.native_codec_failure(now+60),'')
            for step in ('codecReturned','codecCall','hashFLT+timeout','unknown'):
                path.write_text(step,encoding='ascii');self.assertEqual(names.native_codec_failure(now),'')

    def test_validation_reports_the_specific_codec_failure(self):
        import adapter_validation,ae_environment
        run=adapter_validation.ValidationRun.__new__(adapter_validation.ValidationRun)
        run.bridge=SimpleNamespace(version='17.5.0.40')
        with tempfile.TemporaryDirectory() as tmp,patch.dict(os.environ,{'TEMP':tmp}),patch.object(ae_environment,'scan',return_value={'hooks':[]}),patch.object(adapter_validation,'write_diagnostic',return_value=None):
            (Path(tmp)/names.NATIVE_STEP).write_text('codecMissing',encoding='ascii')
            self.assertIn('未找到兼容',run._helper_failure(None,time.time(),{}))

    def test_native_lookup_and_probe_with_fake_host(self):
        source=(ROOT/'native/ae_parameters.c').read_text(encoding='utf-8')
        strings=source[source.index('#define WSTR'):source.index('static const Adapter adapters')]
        probe=source[source.index('static const char *codec_failure'):source.index('static int configure')]
        harness=r"""
#include <windows.h>
#include <stdint.h>
#include <string.h>
#include <wchar.h>
typedef struct {union {wchar_t small[8];wchar_t *pointer;} data;uint64_t length,capacity;} WideString;
static int family,mode,calls,lookups;
static WideString *convert(WideString *v,const char *s){
    calls++;
    if(mode==1){v->capacity=8;return v;}
    if(mode==2){((unsigned char*)v)[40]=0;return v;}
    if(mode==3)return NULL;
    v->length=2;v->capacity=7;v->data.small[0]=v->data.small[1]=0x4e2d;v->data.small[2]=0;return v;
}
static FARPROC fake_proc(HMODULE m,const char *name){
    lookups++;
    const char *key=family==0?"STLAllocator@_W@allocator":family==1?"SmallBlockAllocator":family==2?"SBAAllocator": "no-such-export";
    return strstr(name,key)?(FARPROC)convert:NULL;
}
#define GetProcAddress fake_proc
"""
        # Use the production getter/setter lookup expressions, not copies of their decorated names.
        expressions=re.findall(r'(?:GetName get|SetName set)=\([^)]*\)(host_proc\([^;]+);',source)
        self.assertEqual(len(expressions),2)
        getter_checks='\n'.join('if(!('+e.replace('GetModuleHandleW(L"TDB.dll")','(HMODULE)1')+'))return 5;' for e in expressions)
        main=r"""
int main(void){
    for(family=0;family<3;family++){
        mode=0;calls=lookups=0;
        if(codec_probe((HMODULE)1)!=1||calls!=1||lookups!=family+1)return 1;
        GETTER_CHECKS
        for(mode=1;mode<=3;mode++)if(codec_probe((HMODULE)1)||strcmp(codec_failure,"codecUnsupported"))return 2;
    }
    family=3;calls=0;if(codec_probe((HMODULE)1)||calls||strcmp(codec_failure,"codecMissing"))return 3;
    if(codec_probe(NULL)||strcmp(codec_failure,"codecMissing"))return 4;
    return 0;
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            c=Path(tmp)/'probe.c';exe=Path(tmp)/'probe.exe';c.write_text(harness+strings+probe+main.replace('GETTER_CHECKS',getter_checks),encoding='utf-8')
            subprocess.run([sys.executable,'-m','ziglang','cc','-target','x86_64-windows-gnu','-mcpu=baseline','-O2',str(c),'-o',str(exe)],check=True,capture_output=True)
            result=subprocess.run([str(exe)],timeout=15)
            self.assertEqual(result.returncode,0)

if __name__=='__main__':unittest.main()
