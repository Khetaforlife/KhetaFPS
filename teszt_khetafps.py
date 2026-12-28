"""Tesztek. Csak a HKCU\\Software\\KhetaFPSTeszt kulcsot és ideiglenes fájlokat írják."""
import ast
import re
import collections
import tempfile
import time
import string
import unittest
from unittest import mock
from pathlib import Path

import khetafps as k
from khetafps import Motor

if k.WIN:
    import winreg

T = r"Software\KhetaFPSTeszt"


def fa(ut=T):
    return {a: fa(f"{ut}\\{a}") for a in k.reg_alkulcsok("HKCU", ut)}, k.reg_ertekek("HKCU", ut)


def torol(ut=T):
    for a in k.reg_alkulcsok("HKCU", ut):
        torol(f"{ut}\\{a}")
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, ut)
    except FileNotFoundError:
        pass


@unittest.skipUnless(k.WIN, "Windows")
class MotorTeszt(unittest.TestCase):
    def setUp(self):
        torol()
        self.d = tempfile.TemporaryDirectory()
        self.m = Motor(self.d.name, teszt=True)
        for n, e, t in (("a", 5, winreg.REG_DWORD), ("s", 'x "y" \\z', winreg.REG_SZ),
                        ("e", "%TEMP%", winreg.REG_EXPAND_SZ), ("b", b"\1\2", winreg.REG_BINARY),
                        ("m", ["egy", "kettő"], winreg.REG_MULTI_SZ), ("q", 2**40, winreg.REG_QWORD)):
            k.reg_ir("HKCU", T, n, e, t)

    def tearDown(self):
        torol()
        self.d.cleanup()

    def b(self, az, *muv, **kw):
        return k.Beallitas(az, "x", az, "", list(muv), **kw)

    def test_teljes_kor(self):
        elotte = fa()
        b = self.b("1", *(k.hkcu(T, n, 9) for n in "asebmq"), k.hkcu(T + r"\uj\mely", "", "x", "sz"),
                   k.hkcu(T, "a", None))
        jo, hibak, _ = self.m.alkalmaz([b])
        self.assertEqual((len(jo), hibak), (1, []))
        self.assertNotEqual(fa(), elotte)
        Motor(self.d.name, teszt=True).visszavon("1")       # újraindított program naplójából
        self.assertEqual(fa(), elotte)

    def test_mentofajl_program_nelkul(self):
        elotte = fa()
        self.m.alkalmaz([self.b("1", *(k.hkcu(T, n, 9) for n in "asebmq"), k.hkcu(T, "új", 1))])
        kod, ki = k.futtat(["cmd", "/c", str(Path(self.d.name) / "mindent-visszavon.cmd")])
        self.assertEqual(kod, 0, ki)
        self.assertEqual(fa(), elotte)

    def test_csoport_es_ures_valtozas(self):
        a = self.b("a", k.hkcu(T, "a", 1), csoport="g")
        c = self.b("c", k.hkcu(T, "a", 2), csoport="g")
        self.m.alkalmaz([a])
        self.m.alkalmaz([c])
        self.assertEqual(self.m.alkalmazott(), {"c"})
        self.m.visszavon()
        self.assertEqual(k.reg_olvas("HKCU", T, "a")[0], 5)
        self.m.alkalmaz([self.b("d", k.hkcu(T, "a", 5))])
        self.assertEqual(self.m.naplo, [])                   # ami már úgy volt, nem naplózzuk

    def test_hiba_visszagorget(self):
        elotte = fa()
        jo, hibak, _ = self.m.alkalmaz([self.b("h", k.hkcu(T, "a", 1), {"t": "nincsilyen"})])
        self.assertEqual((jo, len(hibak)), ([], 1))
        self.assertEqual(fa(), elotte)

    def test_jatekfajl(self):
        for kod in ("utf-8", "utf-16"):
            f = Path(self.d.name) / "j.ini"
            f.write_bytes("[A]\r\nbUseVSync=True\r\nmás=1\r\n".encode(kod))
            regi = f.read_bytes()
            m = {"t": "fajl", "fajl": str(f), "minta": r"^(bUseVSync=)(\w+)()", "ertek": "False"}
            self.m.alkalmaz([self.b("f", m)])
            self.assertIn("bUseVSync=False\r\n", f.read_bytes().decode(kod))
            self.m.visszavon("f")
            self.assertEqual(f.read_bytes(), regi)

    def test_megerosites_csak_ujrainditas_utan(self):
        self.m.fuggo_ut.write_text('{"kotet":"x","ido":%f}' % time.time())
        self.assertFalse(self.m.ujraindult())
        with self.assertRaises(k.MotorHiba):
            self.m.alkalmaz([self.b("1", k.hkcu(T, "a", 1))])
        self.m.fuggo_ut.write_text('{"kotet":"x","ido":%f}' % (time.time() - k.uzemido() - 99))
        self.assertTrue(self.m.ujraindult())


@unittest.skipUnless(k.WIN, "Windows")
class KatalogusTeszt(unittest.TestCase):
    def test_egyedi_es_ervenyes(self):
        self.assertEqual(len({b.az for b in k.WIN_BEALLITASOK}), len(k.WIN_BEALLITASOK))
        celok = collections.defaultdict(set)
        for b in k.WIN_BEALLITASOK:
            self.assertIn(b.terulet, k.TERULETEK)
            if b.kock > 2 or b.biz == "n":
                self.assertFalse(b.gyors, b.az)
            for m in b.muveletek():
                if m["t"] == "reg" and m["nev"] != "DirectXUserGlobalSettings":
                    celok[m["gy"], m["ut"].lower(), m["nev"].lower()].add(b.csoport or b.az)
        self.assertEqual({c: s for c, s in celok.items() if len(s) > 1}, {})

    def test_dx_megorzi_a_tobbit(self):
        f = k.dx_opcio(AutoHDREnable="0")[0]["ertek"]
        self.assertEqual(f(("Mas=3;AutoHDREnable=1;", 1)), "Mas=3;AutoHDREnable=0;")


class LinuxTeszt(unittest.TestCase):
    """A Linux-műveletek egy ideiglenes gyökérmappában, bármilyen rendszeren."""

    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.gy = Path(self.d.name) / "gyoker"
        for ut, e in {"proc/sys/vm/swappiness": "60", "proc/sys/vm/max_map_count": "65530",
                      "proc/sys/kernel/split_lock_mitigate": "1",
                      "sys/kernel/mm/transparent_hugepage/enabled": "[always] madvise never",
                      "sys/devices/system/cpu/cpu0/cpufreq/scaling_governor": "powersave",
                      "sys/devices/system/cpu/cpu0/cpufreq/scaling_available_governors": "performance powersave",
                      "sys/devices/system/cpu/cpu1/cpufreq/scaling_governor": "schedutil",
                      "etc/os-release": 'ID=cachyos\nID_LIKE=arch\nPRETTY_NAME="CachyOS"'}.items():
            f = self.gy / ut
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(e + "\n")
        self.egyseg = {"fstrim.timer": False}
        for nev, uj in (("GYOKER", self.gy), ("WIN", False), ("futtat", self.futtat)):
            p = mock.patch.object(k, nev, uj)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.d.cleanup)
        self.m = Motor(Path(self.d.name) / "adat", teszt=True)

    def futtat(self, p, ido=0, ellenoriz=False):
        if p[0] == "systemctl":
            if p[1] == "is-enabled":
                return 0, "enabled" if self.egyseg[p[2]] else "disabled"
            self.egyseg[p[-1]] = p[1] == "enable"
        return 0, ""

    def pillanat(self):
        return {str(f.relative_to(self.gy)): f.read_text().strip()
                for f in self.gy.rglob("*") if f.is_file()} | self.egyseg

    def test_oda_vissza(self):
        elotte = self.pillanat()
        lista = k.elerheto()
        self.assertIn("lx-swappiness", {b.az for b in lista})
        self.assertNotIn("lx-zram", {b.az for b in lista})
        jo, hibak, _ = self.m.alkalmaz(lista)
        self.assertEqual(hibak, [])
        p = self.pillanat()
        self.assertEqual(p[str(Path("sys/devices/system/cpu/cpu1/cpufreq/scaling_governor"))], "performance")
        self.assertIn("vm.max_map_count = 2147483642", (self.gy / k.SYSCTL_CONF).read_text())
        self.assertIn("scaling_governor - - - - performance", (self.gy / k.TMPFILES_CONF).read_text())
        self.assertTrue(self.egyseg["fstrim.timer"])
        sh = (self.m.mappa / "mindent-visszavon.sh").read_text()
        self.assertIn("sysctl -w vm.swappiness=60", sh)
        self.m.visszavon("lx-swappiness")
        self.assertNotIn("swappiness", (self.gy / k.SYSCTL_CONF).read_text())
        self.m.visszavon()
        # a THP választós fájl: a kernel tenné ki a szögletes zárójelet
        thp = str(Path("sys/kernel/mm/transparent_hugepage/enabled"))
        elotte[thp] = "always"
        self.assertEqual(self.pillanat(), elotte)

    def test_disztro(self):
        self.assertEqual(k.linux_disztro(), ("CachyOS", "arch"))


class MeresTeszt(unittest.TestCase):
    def fajl(self, szoveg):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        f = Path(d.name) / "m.csv"
        f.write_text(szoveg)
        return f

    def test_formatumok(self):
        mh = "os,cpu\nArch,i5\nfps,frametime,cpu_load\n" + "100,{},5\n" * 200
        for s in (mh.replace("{}", "10"), mh.replace("{}", "10000"),
                  "Application,MsBetweenPresents\n" + "a,10\n" * 200, "FrameTime\n" + "10\n" * 200):
            self.assertAlmostEqual(k.fps_fajlbol(self.fajl(s))["fps"], 100)
        with self.assertRaises(k.MotorHiba):
            k.fps_fajlbol(self.fajl("a,b\n1,2\n"))

    def test_dontes(self):
        def f(*v):
            return [{"fps": x, "low1": x / 2} for x in v]
        self.assertEqual(k.ab_ertekel(f(100, 101, 99, 100), f(110, 111, 109, 112))["dontes"], "jobb")
        self.assertEqual(k.ab_ertekel(f(100, 101, 99, 100), f(90, 91, 89, 92))["dontes"], "rosszabb")
        self.assertEqual(k.ab_ertekel(f(100, 101, 99, 100), f(100, 99, 101, 102))["dontes"], "nincs")
        self.assertEqual(k.ab_ertekel(f(1, 2, 3), f(4, 5, 6))["dontes"], "keves")


class NyelvTeszt(unittest.TestCase):
    def test_szotar(self):
        def mezok(s):
            return sorted(m[1] for m in string.Formatter().parse(s) if m[1])
        for hu, f in k.szotar().items():
            self.assertEqual(len(f), len(k.NYELVEK) - 1, hu)
            for s in f:
                self.assertTrue(s, hu)
                self.assertEqual(mezok(s), mezok(hu), (hu, s))

    def test_minden_beallitas_leforditva(self):
        for b in k.WIN_BEALLITASOK + k.LINUX_BEALLITASOK:
            for s in filter(None, (b.nev, b.leiras, b.figy, b.terulet)):
                self.assertTrue(s in k.szotar() or s.startswith("DNS: "), s)

    @staticmethod
    def szukseges():
        """Minden szöveg, ami a felületen megjelenhet: a _() hívások és a táblázatok."""
        forras = Path(k.__file__).read_text("utf-8")
        kell = {x for r in re.findall(r"(?:LAPOK|SZAKASZ) = \{(.*?)\}", forras, re.S) for x in re.findall(r': "([^"]+)"', r)}
        for n in ast.walk(ast.parse(forras)):
            if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "_" and isinstance(n.args[0], ast.Constant):
                kell.add(n.args[0].value)
        for b in k.WIN_BEALLITASOK + k.LINUX_BEALLITASOK + (k.jatek_beallitasok("C:\\x\\y.exe") if k.WIN else []):
            kell |= {b.nev, b.leiras, b.figy}
        for r in (*k.APPOK.values(), *k.JATEKMOD_KAPCSOLOK, *k.PROFILOK.items()):
            kell |= {r[-2], r[-1]}
        for amd in ("AMD Ryzen 9 7950X3D", "Intel Core i5"):
            d = {"cpu": amd, "gyarto": "", "lap": "", "bios": "", "datum": "", "uefi": True, "biztonsagos": True, "ram": []}
            kell |= {x[1] for x in k.bios_tanacs(d)[0]}
        kell |= {n for _b, n in k.FEK} | set(k.TERULETEK) | set(k.REGIOK) - {"Frankfurt", "Stockholm", "London", "Virginia",
                                                                              "Oregon", "São Paulo", "Sydney"}
        for r in re.findall(r'\("(?:V-Sync ki|240 FPS|NVIDIA Reflex be)[^)]*\)', forras, re.S):
            kell |= set(re.findall(r'"([^"]*)"', r))
        kell = {x for x in kell if not x.startswith("DNS: ")}            # márkanév, minden nyelven ugyanaz
        return kell - {"", "BIOS", "Game Pass"} - {n for n, _x in k.APPOK.values() if n in k.NEM_FORDUL}

    def test_nev_utani_resz(self):
        """Az „Indulás ki: Discord” eleje lefordul, a program neve marad."""
        self.assertIn("Indulás ki", k.szotar())
        for ny in list(k.NYELVEK)[1:]:
            with mock.patch.object(k, "_nyelv", ny):
                s = k._("Indulás ki: Discord")
            self.assertTrue(s.endswith(": Discord") and not s.startswith("Indulás"), s)

    def test_felulet_leforditva(self):
        self.assertGreater(len(self.szukseges()), 700)
        self.assertEqual(sorted(self.szukseges() - set(k.szotar())), [])


class EszkozTeszt(unittest.TestCase):
    def test_bios_tanacs(self):
        d = {"cpu": "AMD Ryzen 7 7800X3D", "gyarto": "ASUSTeK", "lap": "X", "bios": "1", "datum": "", "uefi": True,
             "biztonsagos": True, "ram": [["6000", "4800", "A", "1"]]}
        teendok, gomb = k.bios_tanacs(d)
        self.assertTrue(gomb)
        self.assertEqual(len({x[0] for x in teendok}), len(teendok))
        self.assertTrue(all(len(x) == 6 and x[5] in (True, False, None) for x in teendok))
        self.assertTrue(k.bios_tanacs({**d, "cpu": "", "gyarto": "", "ram": []})[0])   # hiányos adattal is

    def test_memoria(self):
        hibak, seb, mb = k.memoria_teszt(64, 1)
        self.assertEqual(hibak, 0)
        self.assertGreater(seb, 0)
        self.assertGreaterEqual(mb, 64)

    @unittest.skipUnless(k.WIN, "csak Windowson")
    def test_kozos_olvasas(self):
        """Sok beállítás beolvasása egyetlen driverprofil-menettel és egyetlen bcdedit-futással történik."""
        nyitas, futas = [], []

        class Menet:
            def __enter__(self):
                nyitas.append(1)
                raise k.NvHiba("nincs driver")

            def __exit__(self, *_x):
                pass
        with mock.patch.object(k, "_NvMenet", Menet), \
                mock.patch.object(k, "futtat", lambda p, *a, **e: (futas.append(p[0]), (0, "nx OptIn"))[1]), \
                mock.patch.object(k.Feladatok, "allapot", {}), mock.patch.object(k.Parancsok, "allapot", {}):
            with k.kozos_olvasas():
                self.assertEqual([k.bcd_olvas("nx") for _i in range(3)], ["OptIn"] * 3)
                self.assertFalse(k.nv_van() or k.nv_van())
            self.assertEqual((len(nyitas), futas), (1, ["bcdedit"]))
            k.bcd_olvas("nx")                            # utána megint friss adat kell
            self.assertEqual(len(futas), 2)

    def test_vedett_szolgaltatas(self):
        """Vírusvédelem, hang, hálózat és csalásvédelem ne legyen kikapcsolható."""
        if k.WIN:
            for h in k.hatterszolgaltatasok():
                if h["kulcs"].lower() in ("windefend", "audiosrv", "vgc", "easyanticheat", "beservice"):
                    self.assertTrue(h["vedett"], h["kulcs"])


if __name__ == "__main__":
    unittest.main()
