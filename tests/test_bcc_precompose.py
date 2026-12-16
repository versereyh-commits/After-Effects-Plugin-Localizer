import unittest
from types import SimpleNamespace
from unittest.mock import patch
import parameter_names as names

class BccPrecompose(unittest.TestCase):
    def test_only_verified_host_and_effect_use_ansi(self):
        p=SimpleNamespace(version='27.0.0.78',encoding='utf8',native_dynamic=True)
        with patch.object(names.C.windll.kernel32,'GetACP',return_value=936):
            self.assertTrue(names.legacy_pf(p,'BCC3Glow'))
            self.assertFalse(names.legacy_pf(p,'CC Drizzle'))
            p.version='26.5.0.89'
            self.assertFalse(names.legacy_pf(p,'BCC3Glow'))
        p.version='27.0.0.78'
        with patch.object(names.C.windll.kernel32,'GetACP',return_value=1252):
            self.assertFalse(names.legacy_pf(p,'BCC3Glow'))

    def test_old_and_new_copies_keep_exact_bytes(self):
        for text in ('发光通道','发光半径','发光阈值','发光强度','比较','BCC 发光 OBS'):
            for codec,ansi in [('utf8',False),('cp936',True)]:
                raw=text.encode(codec)
                label,flag=names.pf_label(raw,'utf8',True,text)
                self.assertEqual((label,flag),(text,ansi))
                arg=names.pf_argument(label,flag)
                self.assertEqual(arg[1:].encode('cp936') if arg.startswith('\x01') else arg.encode(),raw)
        self.assertEqual(names.pf_argument(' ',True),' ')

    def test_no_lossy_conversion(self):
        with self.assertRaises(ValueError):names.pf_argument('光✨',True)
        with self.assertRaises(UnicodeError):names.pf_label(b'\xff','utf8',True)
        self.assertEqual(names.pf_argument('光✨',False),'光✨')
