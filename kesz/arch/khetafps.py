#!/usr/bin/env python3
"""KhetaFPS - játékra hangolja a gépet, és mindent vissza tud vonni.

Windows 10/11, valamint Linux (Arch, Debian és rokonaik). Egyetlen script.
Kell hozzá: Python 3.11+ (Windowson 3.12+), PySide6, psutil.

Használat ablak nélkül:
  khetafps.py --lista                    beállítások és állapotuk
  khetafps.py --alkalmaz AZ [AZ ...]     beállítások alkalmazása
  khetafps.py --visszavon AZ [AZ ...]    visszavonás
  khetafps.py --mindent-vissza           minden visszavonása
"""
import argparse
import csv
import ctypes
import io
import itertools
import json
import locale
import math
import os
import re
import secrets
import shlex
import shutil
import socket
import statistics as st
import struct
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Callable

import psutil

VERZIO = "1.3.0"
WIN = os.name == "nt"
if WIN:
    import winreg

NEV = "KhetaFPS"
FELADAT = "KhetaFPS-orseg"
ADATMAPPA = (Path(os.environ.get("ProgramData", r"C:\ProgramData")) / NEV if WIN
             else Path("/var/lib/khetafps"))
BEALLITAS_MAPPA = (Path(os.environ.get("APPDATA", ".")) / NEV if WIN else
                   Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "khetafps")
MEGEROSITES_PERC = 15
TERV_GUID = "6b686574-6166-7073-8000-706572666f72"
ULTIMATE_GUID = "e9a42b02-d5df-448d-aa00-03f14749eb61"
NAGY_TELJ_GUID = "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c"
KORNYEZET = None if WIN else {**os.environ, "LC_ALL": "C"}

# --- nyelvek: a kulcs mindig a magyar szöveg ------------------------------
NYELVEK = {"hu": "Magyar", "en": "English", "de": "Deutsch", "es": "Español", "fr": "Français",
           "pl": "Polski", "it": "Italiano", "pt": "Português (Brasil)", "ro": "Română", "cs": "Čeština",
           "tr": "Türkçe", "ru": "Русский", "sk": "Slovenčina", "uk": "Українська", "zh": "简体中文"}
_nyelv = "hu"


@lru_cache
def szotar():
    """{magyar: a többi nyelv a NYELVEK sorrendjében}"""
    ki = {}
    for s in SZOVEGEK.strip().splitlines():
        r = [x.strip() for x in s.split(" | ")]
        ki[r[0]] = r[1:]
    return ki


def _(szoveg, **ertekek):
    if _nyelv != "hu":
        f = szotar().get(szoveg)
        eleje, ket, vege = szoveg.partition(": ")
        if not f and ket:                                # pl. „Indulás ki: Discord”: a név maradjon
            f = [x + ket + vege for x in szotar().get(eleje, ())]
        if f:
            szoveg = f[list(NYELVEK).index(_nyelv) - 1]
    return szoveg.format(**ertekek) if ertekek else szoveg


def nyelv():
    return _nyelv


def nyelv_beallit(kod):
    """kod=None: a rendszer nyelve; ismeretlen nyelvnél angol."""
    global _nyelv
    if not kod:
        if WIN:
            kod = locale.windows_locale.get(ctypes.windll.kernel32.GetUserDefaultUILanguage(), "en")
        else:
            kod = os.environ.get("LC_ALL") or os.environ.get("LC_MESSAGES") or os.environ.get("LANG") or "en"
    _nyelv = kod[:2] if kod[:2] in NYELVEK else "en"
    return _nyelv


# ==========================================================================
#  MOTOR: módosítás, napló, visszavonás
# ==========================================================================
if WIN:
    GYOKEREK = {"HKLM": winreg.HKEY_LOCAL_MACHINE, "HKCU": winreg.HKEY_CURRENT_USER}
    TIPUSOK = {"dword": winreg.REG_DWORD, "sz": winreg.REG_SZ, "bin": winreg.REG_BINARY}
LINUX_MUV = {"sysctl", "sysfs", "egyseg", "modul", "irat"}


class MotorHiba(Exception):
    """A felhasználónak is megmutatható hiba."""


def futtat(parancs, ido=120, ellenoriz=False):
    """Parancs ablak nélkül. Visszaad: (kód, kimenet)."""
    try:
        e = subprocess.run(parancs, capture_output=True, timeout=ido,
                           env=KORNYEZET,
                           creationflags=subprocess.CREATE_NO_WINDOW if WIN else 0)
    except (OSError, subprocess.TimeoutExpired) as h:
        if ellenoriz:
            raise MotorHiba(_("Nem futott le: {p}", p=f"{parancs[0]} ({h})")) from h
        return -1, str(h)
    nyers = e.stdout + e.stderr
    try:
        ki = nyers.decode("utf-8")
    except UnicodeDecodeError:
        ki = nyers.decode("oem" if WIN else "latin-1", "replace")
    if ellenoriz and e.returncode:
        raise MotorHiba(_("{p} hibát adott: {h}", p=parancs[0], h=ki.strip()[:300]))
    return e.returncode, ki


def powershell(szoveg, ido=120):
    elo = "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
    return futtat(["powershell", "-NoProfile", "-NonInteractive", "-Command", elo + szoveg], ido)


def rendszergazda():
    if not WIN:
        return os.geteuid() == 0
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except OSError:
        return False


def uzemido():
    if not WIN:
        return float(Path("/proc/uptime").read_text().split()[0])
    f = ctypes.windll.kernel32.GetTickCount64
    f.restype = ctypes.c_ulonglong
    return f() / 1000


def sajat_sid():
    _x, ki = futtat(["whoami", "/user", "/fo", "csv", "/nh"])
    m = re.search(r"S-1-[\d-]+", ki)
    if not m:
        raise MotorHiba(_("Nem sikerült megállapítani a felhasználó azonosítóját."))
    return m[0]


# --- registry -------------------------------------------------------------
def reg_olvas(gyoker, ut, nev):
    """(érték, típus) vagy None, ha nem létezik."""
    try:
        with winreg.OpenKey(GYOKEREK[gyoker], ut, 0,
                            winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as k:
            return winreg.QueryValueEx(k, nev)
    except OSError:
        return None


def reg_kulcs_van(gyoker, ut):
    try:
        with winreg.OpenKey(GYOKEREK[gyoker], ut, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY):
            return True
    except OSError:
        return False


def reg_alkulcsok(gyoker, ut):
    ki = []
    try:
        with winreg.OpenKey(GYOKEREK[gyoker], ut, 0,
                            winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as k:
            for i in range(winreg.QueryInfoKey(k)[0]):
                ki.append(winreg.EnumKey(k, i))
    except OSError:
        pass
    return ki


def reg_ertekek(gyoker, ut):
    ki = {}
    try:
        with winreg.OpenKey(GYOKEREK[gyoker], ut, 0,
                            winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as k:
            for i in range(winreg.QueryInfoKey(k)[1]):
                n, e, t = winreg.EnumValue(k, i)
                ki[n] = (e, t)
    except OSError:
        pass
    return ki


def reg_ir(gyoker, ut, nev, ertek, tipus):
    with winreg.CreateKeyEx(GYOKEREK[gyoker], ut, 0,
                            winreg.KEY_WRITE | winreg.KEY_WOW64_64KEY) as k:
        winreg.SetValueEx(k, nev, 0, tipus, ertek)


def reg_torol(gyoker, ut, nev):
    try:
        with winreg.OpenKey(GYOKEREK[gyoker], ut, 0,
                            winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY) as k:
            winreg.DeleteValue(k, nev)
    except FileNotFoundError:
        pass


def hianyzo_kulcsok(gyoker, ut):
    """Azok a kulcsok, amelyeket az írás létre fog hozni (legmélyebb elöl)."""
    reszek, ki = ut.split("\\"), []
    for i in range(len(reszek), 0, -1):
        r = "\\".join(reszek[:i])
        if reg_kulcs_van(gyoker, r):
            break
        ki.append(r)
    return ki


def ures_kulcs_torles(gyoker, kulcsok):
    for ut in kulcsok:
        try:
            with winreg.OpenKey(GYOKEREK[gyoker], ut, 0,
                                winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as k:
                alk, ert, _x = winreg.QueryInfoKey(k)
            if alk or ert:
                break
            winreg.DeleteKeyEx(GYOKEREK[gyoker], ut, winreg.KEY_WOW64_64KEY, 0)
        except OSError:
            break


def kodol(ertek):
    return {"hex": ertek.hex()} if isinstance(ertek, bytes) else ertek


def dekodol(ertek):
    return bytes.fromhex(ertek["hex"]) if isinstance(ertek, dict) else ertek


def reg_sor(nev, ertek, tipus):
    """Egy érték .reg formában."""
    def esc(s):
        return s.replace("\\", "\\\\").replace('"', '\\"')
    bal = f'"{esc(nev)}"' if nev else "@"
    if ertek is None and tipus is None:
        return f"{bal}=-"
    if tipus == winreg.REG_DWORD:
        return f"{bal}=dword:{ertek or 0:08x}"
    if tipus == winreg.REG_SZ and "\n" not in ertek and "\r" not in ertek:
        return f'{bal}="{esc(ertek)}"'
    if isinstance(ertek, str):
        nyers = (ertek + "\0").encode("utf-16-le")
    elif isinstance(ertek, list):
        nyers = ("".join(s + "\0" for s in ertek) + "\0").encode("utf-16-le")
    elif isinstance(ertek, int):
        nyers = ertek.to_bytes(8, "little")
    else:
        nyers = ertek or b""
    fej = "hex" if tipus == winreg.REG_BINARY else f"hex({tipus:x})"
    return f"{bal}={fej}:" + ",".join(f"{b:02x}" for b in nyers)


# --- energiaséma, rendszerindítás, feladatok ------------------------------
def aktiv_terv():
    _x, ki = futtat(["powercfg", "/getactivescheme"])
    m = re.search(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", ki, re.I)
    return m[0].lower() if m else None


class _Kozos(threading.local):
    be, nv, bcd = False, None, None


_kozos = _Kozos()


@contextmanager
def kozos_olvasas():
    """Sok beállítás egymás utáni olvasásához: a driverprofil és a rendszerindítási adat csak egyszer töltődik be."""
    _kozos.be = True
    try:
        if WIN and Feladatok.allapot is None and Parancsok.allapot is None:
            _x, ki = powershell(Parancsok.kerdes() + "'@@';$ErrorActionPreference='Continue';" + Feladatok.KERDES)
            p, _x, fel = ki.partition("@@")
            Parancsok.betolt(p)
            Feladatok.betolt(fel)
        yield
    finally:
        if isinstance(_kozos.nv, _NvMenet):
            _kozos.nv.__exit__()
        _kozos.be, _kozos.nv, _kozos.bcd = False, None, None


def bcd_olvas(nev):
    """Érték, None ha nincs beállítva. Rendszergazdai jog nélkül hibát dob."""
    kod, ki = _kozos.bcd or futtat(["bcdedit", "/enum", "{current}"])
    if _kozos.be:
        _kozos.bcd = kod, ki
    if kod:
        raise MotorHiba(_("A rendszerindítási beállítások csak rendszergazdaként olvashatók."))
    m = re.search(rf"^{re.escape(nev)}\s+(\S+)", ki, re.M | re.I)
    return m[1] if m else None


class Feladatok:
    """Az ütemezett feladatok állapota egyetlen lekérdezéssel."""
    allapot = None
    KERDES = "Get-ScheduledTask | ForEach-Object { '{0}{1}|{2}' -f $_.TaskPath,$_.TaskName,[int]$_.State }"

    @classmethod
    def betolt(cls, ki=None):
        if ki is None:
            _x, ki = powershell(cls.KERDES)
        cls.allapot, cls.nevek = {}, {}
        for sor in ki.splitlines():
            nev, _x, a = sor.rpartition("|")
            if nev and a.strip().isdigit():
                cls.allapot[nev.lower()] = int(a)
                cls.nevek[nev.lower()] = nev

    @classmethod
    def engedelyezett(cls, nev):
        """True/False, None ha nincs ilyen feladat."""
        if cls.allapot is None:
            cls.betolt()
        a = cls.allapot.get(nev.lower())
        return None if a is None else a != 1


class Parancsok:
    """Beállítások, amelyeknek nincs registry-értékük: a Windows saját parancsai olvassák és írják."""
    LISTA = {
        "memtomor": ("(Get-MMAgent).MemoryCompression", "if('@v' -eq 'True'){Enable-MMAgent -mc}else{Disable-MMAgent -mc}"),
        "lapegy": ("(Get-MMAgent).PageCombining", "if('@v' -eq 'True'){Enable-MMAgent -pc}else{Disable-MMAgent -pc}"),
        "hibernalas": (r"if((gp HKLM:\SYSTEM\CurrentControlSet\Control\Power).HibernateEnabled){'on'}else{'off'}",
                       "powercfg /h @v; if($LASTEXITCODE){throw 'powercfg'}"),
        "teredo": ("(Get-NetTeredoConfiguration).Type", "Set-NetTeredoConfiguration -Type @v"),
        "rsc": ("(Get-NetOffloadGlobalSetting).ReceiveSegmentCoalescing",
                "Set-NetOffloadGlobalSetting -ReceiveSegmentCoalescing @v"),
        "szuro": ("(Get-NetOffloadGlobalSetting).PacketCoalescingFilter",
                  "Set-NetOffloadGlobalSetting -PacketCoalescingFilter @v")}
    allapot = None

    @classmethod
    def kerdes(cls):
        return "$ErrorActionPreference='Stop';" + "".join(
            f"try{{'{n}|'+$({o})}}catch{{}};" for n, (o, _i) in cls.LISTA.items())

    @classmethod
    def betolt(cls, ki):
        cls.allapot = dict(s.strip().split("|", 1) for s in ki.splitlines() if s.count("|") == 1)

    @classmethod
    def olvas(cls, az):
        if az.startswith("dns{"):
            r = reg_olvas("HKLM", rf"SYSTEM\CurrentControlSet\Services\Tcpip\Parameters\Interfaces\{az[3:]}", "NameServer")
            return r[0].replace(" ", ",") if r else ""
        if cls.allapot is None:
            cls.betolt(powershell(cls.kerdes())[1])
        if az not in cls.allapot:
            raise MotorHiba(_("Ehhez rendszergazdaként kell futtatni a programot."))
        return cls.allapot[az]

    @classmethod
    def ps(cls, az, ertek):
        """Az író parancs; az érték csak betű, szám, pont és vessző lehet."""
        if not re.fullmatch(r"[A-Za-z0-9.,]*", ertek or ""):
            raise MotorHiba(f"{az}: {ertek}")
        if az.startswith("dns{"):
            if not re.fullmatch(r"\{[0-9A-Fa-f-]{36}\}", az[3:]):
                raise MotorHiba(az)
            cimek = ",".join(f"'{x}'" for x in (ertek or "").split(",") if x)
            return (f"$i=(Get-NetAdapter -IncludeHidden|?{{$_.InterfaceGuid -eq '{az[3:]}'}}).ifIndex;"
                    "Set-DnsClientServerAddress -InterfaceIndex $i "
                    + (f"-ServerAddresses {cimek}" if cimek else "-ResetServerAddresses") + ";Clear-DnsClientCache")
        return cls.LISTA[az][1].replace("@v", ertek)

    @classmethod
    def ir(cls, az, ertek):
        kod, ki = powershell("$ErrorActionPreference='Stop';" + cls.ps(az, ertek))
        cls.allapot = None
        if kod:
            raise MotorHiba(_("{p} hibát adott: {h}", p=az, h=ki.strip()[:300]))


# --- a motor --------------------------------------------------------------
class Motor:
    def __init__(self, mappa=ADATMAPPA, teszt=False):
        self.mappa = Path(mappa)
        self.teszt = teszt
        self.naplo_ut = self.mappa / "naplo.json"
        self.fuggo_ut = self.mappa / "fuggoben.flag"
        self.orseg_ut = self.mappa / "orseg-futott.flag"
        self.naplo = []
        self.betolt()

    # napló
    def betolt(self):
        if not self.naplo_ut.exists():
            self.naplo = []
            return
        try:
            self.naplo = json.loads(self.naplo_ut.read_text("utf-8"))
        except (OSError, ValueError) as h:
            raise MotorHiba(_("A napló nem olvasható: {h}", h=f"{self.naplo_ut} ({h})")) from h

    def ment(self):
        ideig = self.naplo_ut.with_suffix(".tmp")
        with open(ideig, "w", encoding="utf-8") as f:
            json.dump(self.naplo, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(ideig, self.naplo_ut)

    def alkalmazott(self):
        return {b["beallitas"] for b in self.naplo}

    def elokeszit(self):
        """Adatmappa, amelyet csak rendszergazda írhat."""
        if self.teszt:
            self.mappa.mkdir(parents=True, exist_ok=True)
            return
        if not rendszergazda():
            raise MotorHiba(_("Ehhez rendszergazdaként kell futtatni a programot."))
        self.mappa.mkdir(parents=True, exist_ok=True)
        if not WIN:
            self.mappa.chmod(0o755)
            return
        futtat(["icacls", str(self.mappa), "/setowner", "*S-1-5-32-544"], ellenoriz=True)
        futtat(["icacls", str(self.mappa), "/inheritance:r", "/grant:r",
                "*S-1-5-18:(OI)(CI)F", "*S-1-5-32-544:(OI)(CI)F",
                f"*{sajat_sid()}:(OI)(CI)RX"], ellenoriz=True)

    # mentés
    def registry_mentes(self):
        gyoker = self.mappa / "mentesek"
        gyoker.mkdir(exist_ok=True)
        elso = not (gyoker / "ELSO").exists()
        cel = gyoker / ("ELSO" if elso else time.strftime("%Y%m%d-%H%M%S"))
        munka = gyoker / "folyamatban"
        shutil.rmtree(munka, ignore_errors=True)
        munka.mkdir()
        futtat(["reg", "save", r"HKLM\SYSTEM", str(munka / "SYSTEM.hiv"), "/y"], 300, True)
        futtat(["reg", "save", r"HKLM\SOFTWARE", str(munka / "SOFTWARE.hiv"), "/y"], 300, True)
        futtat(["reg", "export", "HKCU", str(munka / "HKCU.reg"), "/y"], 300, True)
        futtat(["bcdedit", "/export", str(munka / "BCD")], 60, True)
        munka.rename(cel)
        regiek = sorted(m for m in gyoker.iterdir() if m.is_dir() and re.match(r"\d{8}-", m.name))
        for m in regiek[:-3]:
            shutil.rmtree(m, ignore_errors=True)
        return cel

    @staticmethod
    def visszaallitasi_pont():
        """True, ha tényleg keletkezett új pont."""
        _x, ki = powershell(
            "$e=@(Get-ComputerRestorePoint -EA SilentlyContinue).Count;"
            "Checkpoint-Computer -Description 'KhetaFPS' -RestorePointType MODIFY_SETTINGS "
            "-EA SilentlyContinue -WarningAction SilentlyContinue;"
            "$u=@(Get-ComputerRestorePoint -EA SilentlyContinue).Count; if($u -gt $e){'UJ'}", 300)
        return "UJ" in ki

    # alkalmazás
    def alkalmaz(self, beallitasok, jelez=lambda s: None, kihagy_mentes=False):
        """Több beállítás egy kötegben. Visszaad: (sikeres nevek, hibák, figyelmeztetések)."""
        if self.fuggo():
            raise MotorHiba(_("Előbb indítsd újra a gépet, és erősítsd meg az előző módosításokat."))
        self.elokeszit()
        figy, jo, hibak = [], [], []
        if WIN and not self.teszt and not kihagy_mentes:
            jelez(_("Visszaállítási pont készítése…"))
            if not self.visszaallitasi_pont():
                figy.append(_("Nem készült új visszaállítási pont (ki van kapcsolva, vagy 24 órán "
                              "belül már volt). A registry-mentés elkészült."))
            jelez(_("Registry és rendszerindítás mentése…"))
            self.registry_mentes()
        kotet = uuid.uuid4().hex[:12]
        ujraindit = any(b.ujraindit for b in beallitasok)
        if WIN and ujraindit and not self.teszt:
            jelez(_("Automatikus visszavonás élesítése…"))
            self.orseg_elesit(kotet)
        for b in beallitasok:
            jelez(_(b.nev) + "…")
            try:
                if b.csoport:
                    for mas in {n["beallitas"] for n in self.naplo
                                if n.get("csoport") == b.csoport and n["beallitas"] != b.az}:
                        self.visszavon(mas)
                self._egy(b, kotet)
                jo.append(_(b.nev))
            except (OSError, MotorHiba) as h:
                hibak.append(f"{_(b.nev)}: {h}")
                try:
                    self.visszavon(b.az, kotet)
                except (OSError, MotorHiba) as h2:
                    hibak.append(str(h2))
        self.mentofajlok()
        if WIN and ujraindit and not self.teszt and not any(n["kotet"] == kotet for n in self.naplo):
            self.orseg_leszerel()
        return jo, hibak, figy

    def _egy(self, b, kotet):
        for m in b.muveletek():
            if self.egyezik(m):
                continue
            bej = {"beallitas": b.az, "nev": b.nev, "csoport": b.csoport, "kotet": kotet,
                   "ido": time.strftime("%Y-%m-%d %H:%M:%S"), **self.regi_allapot(m)}
            self.naplo.append(bej)
            self.ment()          # előbb a napló, csak utána a módosítás
            self.vegrehajt(m)

    @staticmethod
    def cel_ertek(m):
        return m["ertek"](reg_olvas(m["gy"], m["ut"], m["nev"])) if callable(m["ertek"]) else m["ertek"]

    @classmethod
    def egyezik(cls, m):
        """True ha a művelet célállapota már fennáll."""
        t = m["t"]
        if t in LINUX_MUV:
            return lx_egyezik(m)
        if t == "reg":
            most = reg_olvas(m["gy"], m["ut"], m["nev"])
            cel = cls.cel_ertek(m)
            return most is None if cel is None else most is not None and most[0] == cel
        if t == "bcd":
            most = bcd_olvas(m["nev"])
            return (most or "").lower() == (m["ertek"] or "").lower()
        if t == "feladat":
            return Feladatok.engedelyezett(m["nev"]) is not True
        if t == "parancs":
            return Parancsok.olvas(m["nev"]) == m["ertek"]
        if t == "terv":
            return aktiv_terv() == TERV_GUID
        if t == "fajl":
            s = _fajl_ertek(m)
            return s is None or s == m["ertek"]
        if t == "nv":
            most = nv_olvas(m["id"])
            return most is not None and most == m["ertek"]
        raise MotorHiba(f"Ismeretlen művelet: {t}")

    @staticmethod
    def regi_allapot(m):
        t = m["t"]
        if t in LINUX_MUV:
            return lx_regi(m)
        if t == "reg":
            r = reg_olvas(m["gy"], m["ut"], m["nev"])
            return {"t": t, "gy": m["gy"], "ut": m["ut"], "ertek_nev": m["nev"],
                    "volt": r is not None, "regi": kodol(r[0]) if r else None,
                    "tipus": r[1] if r else None,
                    "uj_kulcsok": hianyzo_kulcsok(m["gy"], m["ut"])}
        if t == "bcd":
            return {"t": t, "ertek_nev": m["nev"], "regi": bcd_olvas(m["nev"])}
        if t == "feladat":
            return {"t": t, "ertek_nev": m["nev"], "regi": True}
        if t == "parancs":
            return {"t": t, "ertek_nev": m["nev"], "regi": Parancsok.olvas(m["nev"])}
        if t == "terv":
            return {"t": t, "ertek_nev": "energiaséma", "regi": aktiv_terv()}
        if t == "fajl":
            return {"t": t, "ertek_nev": m["fajl"], "minta": m["minta"], "regi": _fajl_ertek(m)}
        return {"t": t, "ertek_nev": m["id"], "regi": nv_olvas(m["id"], sajat=True)}

    def vegrehajt(self, m):
        t = m["t"]
        if t in LINUX_MUV:
            lx_vegrehajt(m)
        elif t == "reg":
            cel = self.cel_ertek(m)
            if cel is None:
                reg_torol(m["gy"], m["ut"], m["nev"])
            else:
                reg_ir(m["gy"], m["ut"], m["nev"], cel, TIPUSOK[m["tip"]])
        elif t == "bcd":
            p = (["/set", "{current}", m["nev"], m["ertek"]] if m["ertek"]
                 else ["/deletevalue", "{current}", m["nev"]])
            futtat(["bcdedit", *p], ellenoriz=True)
        elif t == "feladat":
            futtat(["schtasks", "/Change", "/TN", m["nev"], "/Disable"], ellenoriz=True)
            Feladatok.allapot = None
        elif t == "parancs":
            Parancsok.ir(m["nev"], m["ertek"])
        elif t == "terv":
            _terv_letrehoz()
        elif t == "fajl":
            _fajl_ir(m["fajl"], m["minta"], m["ertek"])
        elif t == "nv":
            nv_ir(m["id"], m["ertek"])

    # visszavonás
    def visszavon(self, az=None, kotet=None):
        """Egy beállítás, egy köteg vagy (paraméter nélkül) minden visszavonása."""
        hibak = []
        for b in list(reversed(self.naplo)):
            if (az and b["beallitas"] != az) or (kotet and b["kotet"] != kotet):
                continue
            try:
                self._vissza_egy(b)
            except (OSError, MotorHiba) as h:
                hibak.append(f"{_(b['nev'])}: {h}")
                continue
            self.naplo.remove(b)
            self.ment()
        self.mentofajlok()
        if hibak:
            raise MotorHiba(_("Nem minden állt vissza:") + "\n" + "\n".join(hibak))

    @staticmethod
    def _vissza_egy(b):
        t = b["t"]
        if t in LINUX_MUV:
            lx_vissza(b)
        elif t == "reg":
            if b["volt"]:
                reg_ir(b["gy"], b["ut"], b["ertek_nev"], dekodol(b["regi"]), b["tipus"])
            else:
                reg_torol(b["gy"], b["ut"], b["ertek_nev"])
                ures_kulcs_torles(b["gy"], b.get("uj_kulcsok", []))
        elif t == "bcd":
            if b["regi"]:
                futtat(["bcdedit", "/set", "{current}", b["ertek_nev"], b["regi"]], ellenoriz=True)
            elif bcd_olvas(b["ertek_nev"]):
                futtat(["bcdedit", "/deletevalue", "{current}", b["ertek_nev"]], ellenoriz=True)
        elif t == "feladat":
            futtat(["schtasks", "/Change", "/TN", b["ertek_nev"], "/Enable"], ellenoriz=True)
            Feladatok.allapot = None
        elif t == "parancs":
            Parancsok.ir(b["ertek_nev"], b["regi"])
        elif t == "terv":
            if b["regi"]:
                futtat(["powercfg", "/setactive", b["regi"]], ellenoriz=True)
            futtat(["powercfg", "/delete", TERV_GUID])
        elif t == "fajl":
            if b["regi"] is not None and Path(b["ertek_nev"]).exists():
                _fajl_ir(b["ertek_nev"], b["minta"], b["regi"])
        elif t == "nv":
            nv_ir(b["ertek_nev"], b["regi"])

    # mentőfájl, ami a program nélkül is működik
    def mentofajlok(self):
        if not WIN:
            if any(b["t"] in LINUX_MUV for b in self.naplo) or _lx(SYSCTL_CONF).parent.is_dir():
                lx_allandosit(self.naplo)
            f = self.mappa / "mindent-visszavon.sh"
            f.write_text(lx_mentoscript(self.naplo), "utf-8", newline="\n")
            f.chmod(0o755)
            return
        self._mento("mindent-visszavon", self.naplo)
        f = self.fuggo()
        self._mento("orseg-vissza", [b for b in self.naplo if f and b["kotet"] == f["kotet"]])

    def _mento(self, nev, bejegyzesek):
        sid = None
        reg = ["Windows Registry Editor Version 5.00", ""]
        cmd = ["@echo off", "chcp 65001 >nul", 'cd /d "%~dp0"', f'reg import "{nev}.reg"']
        for b in reversed(bejegyzesek):
            if b["t"] == "reg":
                if b["gy"] == "HKCU":
                    sid = sid or sajat_sid()
                    teljes = f"HKEY_USERS\\{sid}\\{b['ut']}"
                else:
                    teljes = f"HKEY_LOCAL_MACHINE\\{b['ut']}"
                reg += [f"[{teljes}]",
                        reg_sor(b["ertek_nev"], dekodol(b["regi"]) if b["volt"] else None,
                                b["tipus"] if b["volt"] else None), ""]
            elif b["t"] == "bcd":
                cmd.append(f"bcdedit /set {{current}} {b['ertek_nev']} {b['regi']}" if b["regi"]
                           else f"bcdedit /deletevalue {{current}} {b['ertek_nev']}")
            elif b["t"] == "feladat":
                cmd.append(f'schtasks /Change /TN "{b["ertek_nev"]}" /Enable')
            elif b["t"] == "parancs":
                cmd.append(f'powershell -NoProfile -Command "{Parancsok.ps(b["ertek_nev"], b["regi"])}"')
            elif b["t"] == "terv" and b["regi"]:
                cmd.append(f"powercfg /setactive {b['regi']}")
        (self.mappa / f"{nev}.reg").write_text("\r\n".join(reg), "utf-16", newline="")
        (self.mappa / f"{nev}.cmd").write_text("\r\n".join(cmd) + "\r\n", "utf-8", newline="")

    # őrfeladat
    def fuggo(self):
        try:
            return json.loads(self.fuggo_ut.read_text("utf-8"))
        except (OSError, ValueError):
            return None

    def ujraindult(self):
        f = self.fuggo()
        return bool(f) and uzemido() < time.time() - f["ido"]

    def orseg_xml(self):
        cmd = self.mappa / "orseg.cmd"
        return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
 <Triggers><BootTrigger><Enabled>true</Enabled><Delay>PT{MEGEROSITES_PERC}M</Delay></BootTrigger></Triggers>
 <Principals><Principal id="A"><UserId>S-1-5-18</UserId><RunLevel>HighestAvailable</RunLevel></Principal></Principals>
 <Settings><DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
 <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries><Enabled>true</Enabled></Settings>
 <Actions Context="A"><Exec><Command>cmd.exe</Command><Arguments>/c "{cmd}"</Arguments></Exec></Actions>
</Task>"""

    def orseg_elesit(self, kotet):
        (self.mappa / "orseg.cmd").write_text("\r\n".join([
            "@echo off", 'cd /d "%~dp0"', "if not exist fuggoben.flag exit /b 0",
            "call orseg-vissza.cmd", "move /y fuggoben.flag orseg-futott.flag",
            f"schtasks /Delete /TN {FELADAT} /F",
            'shutdown /r /t 10 /c "KhetaFPS: a modositasok visszavonva, ujrainditas"', ""]),
            "ascii", newline="")
        xml = self.mappa / "orseg.xml"
        xml.write_text(self.orseg_xml(), "utf-16")
        futtat(["schtasks", "/Create", "/TN", FELADAT, "/XML", str(xml), "/F"], ellenoriz=True)
        self.fuggo_ut.write_text(json.dumps({"kotet": kotet, "ido": time.time()}), "utf-8")
        self._mento("orseg-vissza", [])

    def orseg_leszerel(self):
        self.fuggo_ut.unlink(missing_ok=True)
        futtat(["schtasks", "/Delete", "/TN", FELADAT, "/F"])

    def megerosit(self):
        if not self.ujraindult():
            raise MotorHiba(_("A megerősítés csak újraindítás után lehetséges."))
        self.orseg_leszerel()

    def orseg_utan(self):
        """Ha az őrfeladat visszavont valamit, a maradékot is rendbe teszi."""
        if not self.orseg_ut.exists():
            return False
        kotet = json.loads(self.orseg_ut.read_text("utf-8"))["kotet"]
        self.visszavon(kotet=kotet)
        self.orseg_ut.unlink()
        return True


def _terv_letrehoz():
    kod, ki = futtat(["powercfg", "/list"])
    if TERV_GUID not in ki.lower():
        kod, _x = futtat(["powercfg", "/duplicatescheme", ULTIMATE_GUID, TERV_GUID])
        if kod:
            futtat(["powercfg", "/duplicatescheme", NAGY_TELJ_GUID, TERV_GUID], ellenoriz=True)
        futtat(["powercfg", "/changename", TERV_GUID, "KhetaFPS"])
    for al, beall, ertek in (("SUB_PROCESSOR", "CPMINCORES", "100"),
                             ("SUB_PCIEXPRESS", "ASPM", "0"),
                             ("2a737441-1930-4402-8d77-b2bebba308a3",
                              "48e6b7a6-50f5-4782-a5d4-53bb8f07e226", "0"),
                             ("2a737441-1930-4402-8d77-b2bebba308a3",      # USB 3 kapcsolat
                              "d4e98f31-5ffe-4ce1-be31-1b38b384c009", "0"),
                             ("SUB_PROCESSOR", "PERFBOOSTMODE", "2"), ("SUB_DISK", "DISKIDLE", "0"),
                             ("19cbb8fa-5279-450e-9fac-8a3d5fedd0c1",      # Wi-Fi
                              "12bbebe6-58d6-4636-95bb-3217ef867c1a", "0")):
        futtat(["powercfg", "/setacvalueindex", TERV_GUID, al, beall, ertek])
    futtat(["powercfg", "/setactive", TERV_GUID], ellenoriz=True)


# --- játékok beállításfájljai: a minta 2. csoportja az érték ---------------
def _fajl_beolvas(ut):
    nyers = Path(ut).read_bytes()
    kod = "utf-16" if nyers[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8"
    try:
        return nyers.decode(kod), kod
    except UnicodeDecodeError:
        return nyers.decode("latin-1"), "latin-1"


def _fajl_ertek(m):
    try:
        s, _x = _fajl_beolvas(m["fajl"])
    except OSError:
        return None
    t = re.search(m["minta"], s, re.M)
    return t[2] if t else None


def _fajl_ir(ut, minta, ertek):
    s, kod = _fajl_beolvas(ut)
    uj, db = re.subn(minta, lambda t: t[1] + ertek + t[3], s, count=1, flags=re.M)
    if not db:
        raise MotorHiba(_("A beállítás nem található ebben a fájlban: {f}", f=ut))
    ideig = Path(str(ut) + ".khetafps")
    ideig.write_bytes(uj.encode(kod))
    os.replace(ideig, ut)


def csv_sorok(szoveg):
    return list(csv.DictReader(io.StringIO(szoveg)))

# ==========================================================================
#  NVIDIA: driverprofil (NVAPI) és hőmérséklet (NVML), külső program nélkül
# ==========================================================================
NV_FV = {"init": 0x0150E828, "uj": 0x0694D52E, "vege": 0xDAD9CFF8, "betolt": 0x375DBD6B,
      "ment": 0xFCBC7E14, "alap": 0xDA8466A0, "olvas": 0x73BF8338, "ir": 0x577DD202,
      "torol": 0xE4A26362}
NINCS_BEALLITAS = -160


class NvHiba(OSError):
    pass


class NvBeallitas(ctypes.Structure):
    _fields_ = [("version", ctypes.c_uint32), ("nev", ctypes.c_uint16 * 2048), ("id", ctypes.c_uint32),
                ("tipus", ctypes.c_uint32), ("hely", ctypes.c_uint32), ("elore", ctypes.c_uint32),
                ("elore_ervenyes", ctypes.c_uint32), ("elore_ertek", ctypes.c_uint8 * 4100),
                ("ertek", ctypes.c_uint8 * 4100)]


def _nvfv(nev, *tipusok):
    try:
        dll = ctypes.CDLL("nvapi64.dll")
    except OSError as h:
        raise NvHiba(_("Nincs NVIDIA driver.")) from h
    dll.nvapi_QueryInterface.restype = ctypes.c_void_p
    dll.nvapi_QueryInterface.argtypes = [ctypes.c_uint32]
    cim = dll.nvapi_QueryInterface(NV_FV[nev])
    if not cim:
        raise NvHiba(f"NVAPI: {nev}")
    return ctypes.CFUNCTYPE(ctypes.c_int, *tipusok)(cim)


def _nvjo(kod, mit):
    if kod:
        raise NvHiba(_("NVIDIA driverprofil, hibakód: {k}", k=f"{mit} {kod}"))


class _NvMenet:
    def __enter__(self):
        _nvjo(_nvfv("init")(), "indítás")
        self.h, self.p = ctypes.c_void_p(), ctypes.c_void_p()
        _nvjo(_nvfv("uj", ctypes.c_void_p)(ctypes.byref(self.h)), "menet")
        try:
            _nvjo(_nvfv("betolt", ctypes.c_void_p)(self.h), "betöltés")
            _nvjo(_nvfv("alap", ctypes.c_void_p, ctypes.c_void_p)(self.h, ctypes.byref(self.p)), "alapprofil")
        except NvHiba:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_x):
        _nvfv("vege", ctypes.c_void_p)(self.h)


def _nv_uj():
    b = NvBeallitas()
    b.version = ctypes.sizeof(NvBeallitas) | (1 << 16)
    return b


def _nv_menet():
    """Új menet, közös olvasás közben az egyetlen megnyitott; a sikertelen nyitást sem ismétli."""
    if not _kozos.be:
        return _NvMenet()
    if _kozos.nv is None:
        try:
            _kozos.nv = _NvMenet().__enter__()
        except OSError as h:
            _kozos.nv = h
    if isinstance(_kozos.nv, OSError):
        raise _kozos.nv
    return nullcontext(_kozos.nv)


def nv_olvas(az, sajat=False):
    """Az alapprofil értéke, None ha nincs. sajat=True: csak ha a felhasználó állította be."""
    with _nv_menet() as m:
        b = _nv_uj()
        kod = _nvfv("olvas", ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p)(m.h, m.p, az, ctypes.byref(b))
        if kod == NINCS_BEALLITAS:
            return None
        _nvjo(kod, "olvasás")
        if sajat and b.elore:
            return None
        return int.from_bytes(bytes(b.ertek[:4]), "little")


def nv_ir(az, ertek):
    """ertek=None: vissza a driver alapértékére."""
    with _NvMenet() as m:
        if ertek is None:
            kod = _nvfv("torol", ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32)(m.h, m.p, az)
            if kod != NINCS_BEALLITAS:
                _nvjo(kod, "törlés")
        else:
            b = _nv_uj()
            b.id, b.tipus = az, 0
            b.ertek[:4] = list(int(ertek).to_bytes(4, "little"))
            _nvjo(_nvfv("ir", ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(m.h, m.p, ctypes.byref(b)), "írás")
        _nvjo(_nvfv("ment", ctypes.c_void_p)(m.h), "mentés")


def nv_van():
    try:
        with _nv_menet():
            return True
    except OSError:
        return False


class Homero:
    """GPU-hőmérséklet és terhelés NVML-lel."""

    class _Terheles(ctypes.Structure):
        _fields_ = [("gpu", ctypes.c_uint), ("mem", ctypes.c_uint)]

    def __init__(self):
        self.h = None
        try:
            self.d = ctypes.CDLL("nvml.dll" if WIN else "libnvidia-ml.so.1")
            if self.d.nvmlInit_v2() == 0:
                h = ctypes.c_void_p()
                if self.d.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(h)) == 0:
                    self.h = h
        except (OSError, AttributeError):
            pass

    def olvas(self):
        """(°C, terhelés %) vagy None."""
        if not self.h:
            return None
        f, t = ctypes.c_uint(), self._Terheles()
        if self.d.nvmlDeviceGetTemperature(self.h, 0, ctypes.byref(f)):
            return None
        self.d.nvmlDeviceGetUtilizationRates(self.h, ctypes.byref(t))
        return f.value, t.gpu

# ==========================================================================
#  WINDOWS: a beállítások katalógusa
# ==========================================================================
# kock: 1 biztonságos, 2 óvatosan, 3 kockázatos
# biz: "d" dokumentált, "k" közösségi tapasztalat, "n" nincs bizonyíték
CCS = r"SYSTEM\CurrentControlSet"
CV = r"Software\Microsoft\Windows\CurrentVersion"
NT = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion"
POL = r"SOFTWARE\Policies\Microsoft"
ADV = CV + r"\Explorer\Advanced"
CDM = CV + r"\ContentDeliveryManager"
HALO_OSZTALY = CCS + r"\Control\Class\{4d36e972-e325-11ce-bfc1-08002be10318}"
GPU_OSZTALY = CCS + r"\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"

TERULETEK = ["Rendszer", "Tálca és Intéző", "Memória és lemez", "Grafika", "Energia",
             "Hálózat", "Szolgáltatások", "Adatvédelem", "AI és reklám", "Böngészők"]


@dataclass
class Beallitas:
    az: str
    terulet: str
    nev: str
    leiras: str
    muv: list | Callable
    kock: int = 1
    biz: str = "k"
    gyors: bool = True
    ujraindit: bool = False
    csoport: str | None = None
    figy: str = ""

    def muveletek(self):
        return self.muv() if callable(self.muv) else self.muv


def hklm(ut, nev, ertek, tip="dword", **k):
    return {"t": "reg", "gy": "HKLM", "ut": ut, "nev": nev, "ertek": ertek, "tip": tip, **k}


def hkcu(ut, nev, ertek, tip="dword", **k):
    return {"t": "reg", "gy": "HKCU", "ut": ut, "nev": nev, "ertek": ertek, "tip": tip, **k}


def bcd(nev, ertek):
    return {"t": "bcd", "nev": nev, "ertek": ertek}


def szolg(*nevek):
    """Csak a gépen létező szolgáltatások letiltása."""
    def lista():
        return [hklm(rf"{CCS}\Services\{n}", "Start", 4) for n in nevek
                if reg_olvas("HKLM", rf"{CCS}\Services\{n}", "Start")]
    return lista


def feladat(*nevek):
    def lista():
        return [{"t": "feladat", "nev": n} for n in nevek
                if Feladatok.engedelyezett(n) is not None]
    return lista


def nv(az, ertek):
    return lambda: [{"t": "nv", "id": az, "ertek": ertek}] if van_nvidia() else []


@lru_cache
def van_nvidia():
    return nv_van()


@lru_cache
def halo_kartyak():
    """Fizikai hálókártyák: (registry-kulcs, interfész GUID)."""
    ki = []
    for k in reg_alkulcsok("HKLM", HALO_OSZTALY):
        ut = f"{HALO_OSZTALY}\\{k}"
        jell = reg_olvas("HKLM", ut, "Characteristics")
        guid = reg_olvas("HKLM", ut, "NetCfgInstanceId")
        if jell and guid and jell[0] & 4:          # NCF_PHYSICAL
            ki.append((ut, guid[0]))
    return ki


def halo_kartya(**ertekek):
    """Hálókártya-tulajdonságok; csak ami a driverben tényleg létezik."""
    def lista():
        ki = []
        for ut, _x in halo_kartyak():
            for nev, ertek in ertekek.items():
                nev = nev.replace("cs_", "*")
                if reg_olvas("HKLM", ut, nev):
                    ki.append(hklm(ut, nev, str(ertek), "sz"))
        return ki
    return lista


def interfesz(**ertekek):
    return lambda: [hklm(rf"{CCS}\Services\Tcpip\Parameters\Interfaces\{g}", n, e)
                    for _x, g in halo_kartyak() for n, e in ertekek.items()]


def gpu_kulcs(nev, ertek):
    def lista():
        return [hklm(f"{GPU_OSZTALY}\\{k}", nev, ertek)
                for k in reg_alkulcsok("HKLM", GPU_OSZTALY)
                if reg_olvas("HKLM", f"{GPU_OSZTALY}\\{k}", nev)]
    return lista


@lru_cache
def gpu_eszkozok():
    gyoker, ki = CCS + r"\Enum\PCI", []
    for e in reg_alkulcsok("HKLM", gyoker):
        for p in reg_alkulcsok("HKLM", f"{gyoker}\\{e}"):
            ut = f"{gyoker}\\{e}\\{p}"
            o = reg_olvas("HKLM", ut, "ClassGUID")
            if o and o[0].lower() == "{4d36e968-e325-11ce-bfc1-08002be10318}":
                ki.append(ut)
    return ki


def gpu_msi():
    return [hklm(ut + r"\Device Parameters\Interrupt Management"
                 r"\MessageSignaledInterruptProperties", "MSISupported", 1)
            for ut in gpu_eszkozok()]


def dx_opcio(**kell):
    """A DirectXUserGlobalSettings többi részét érintetlenül hagyja."""
    def uj(regi):
        d = dict(r.split("=", 1) for r in (regi[0] if regi else "").split(";") if "=" in r)
        d.update(kell)
        return "".join(f"{k}={v};" for k, v in d.items())
    return [hkcu(r"Software\Microsoft\DirectX\UserGpuPreferences",
                 "DirectXUserGlobalSettings", uj, "sz")]


def w32(az, ertek, nev, leiras, gyors=False, biz="k"):
    return Beallitas(az, "Rendszer", nev, leiras,
                     [hklm(CCS + r"\Control\PriorityControl", "Win32PrioritySeparation", ertek)],
                     biz=biz, gyors=gyors, csoport="w32p")


def parancs(az, ertek):
    return {"t": "parancs", "nev": az, "ertek": ertek}


def usb_takarek():
    gyoker, ki = CCS + r"\Enum\USB", []
    for e in reg_alkulcsok("HKLM", gyoker):
        for p in reg_alkulcsok("HKLM", f"{gyoker}\\{e}"):
            ut = f"{gyoker}\\{e}\\{p}\\Device Parameters"
            if reg_olvas("HKLM", ut, "EnhancedPowerManagementEnabled"):
                ki.append(hklm(ut, "EnhancedPowerManagementEnabled", 0))
    return ki


DNS_PAR = {"Cloudflare": "1.1.1.1,1.0.0.1", "Google": "8.8.8.8,8.8.4.4", "Quad9": "9.9.9.9,149.112.112.112",
           "OpenDNS": "208.67.222.222,208.67.220.220"}


def elo_kartyak():
    """A címmel rendelkező fizikai kártyák GUID-ja."""
    ki = []
    for _x, g in halo_kartyak():
        ut = rf"{CCS}\Services\Tcpip\Parameters\Interfaces\{g}"
        cim = reg_olvas("HKLM", ut, "DhcpIPAddress") or reg_olvas("HKLM", ut, "IPAddress")
        if cim and cim[0] and "0.0.0.0" not in cim[0]:
            ki.append(g)
    return ki


B = Beallitas
MM = NT + r"\Multimedia\SystemProfile"

WIN_BEALLITASOK = [
    # --- Rendszer ---
    w32("elsobbseg-2a", 0x2A, "Processzoridő: rövid, egyenletes szeletek",
        "Kiszámítható időosztás a játék és a háttér között (0x2A).", True),
    w32("elsobbseg-26", 0x26, "Processzoridő: előny az aktív ablaknak",
        "Az előtérben lévő program több időt kap (0x26). Ez a Windows „Programok” módja.", biz="d"),
    w32("elsobbseg-16", 0x16, "Processzoridő: hosszú szeletek előnnyel",
        "Ritkább váltás, az aktív ablak előnyével (0x16). Méréssel érdemes ellenőrizni."),
    w32("elsobbseg-18", 0x18, "Processzoridő: hosszú, egyforma szeletek",
        "Ritkább váltás, előny nélkül (0x18). Inkább szerverekre való."),
    B("mmcss-tartalek", "Rendszer", "Kevesebb tartalék a háttérnek",
      "A multimédiás ütemező 20% helyett 10%-ot tart fenn háttérmunkára.",
      [hklm(MM, "SystemResponsiveness", 10)], biz="d", ujraindit=True),
    B("mmcss-jatek", "Rendszer", "Magasabb játékosztály az ütemezőben",
      "Azokra a játékokra hat, amelyek a Windows „Games” osztályát használják.",
      [hklm(MM + r"\Tasks\Games", "GPU Priority", 8), hklm(MM + r"\Tasks\Games", "Priority", 6),
       hklm(MM + r"\Tasks\Games", "Scheduling Category", "High", "sz"),
       hklm(MM + r"\Tasks\Games", "SFIO Priority", "High", "sz")], ujraindit=True),
    B("felvetel-ki", "Rendszer", "Háttérfelvétel ki",
      "A Game Bar nem rögzít folyamatosan a háttérben.",
      [hkcu(r"System\GameConfigStore", "GameDVR_Enabled", 0),
       hkcu(CV + r"\GameDVR", "AppCaptureEnabled", 0),
       hklm(POL + r"\Windows\GameDVR", "AllowGameDVR", 0)], biz="d",
      figy="A Game Bar felvétele és az „előző 30 másodperc” mentése nem működik."),
    B("gamebar-gomb", "Rendszer", "Xbox gomb ne nyissa a Game Bart",
      "Kontrollerrel játszva nem ugrik fel véletlenül.",
      [hkcu(r"Software\Microsoft\GameBar", "UseNexusForGameBarEnabled", 0)], biz="d"),
    B("jatekmod-be", "Rendszer", "Windows Játék mód be",
      "Játék közben a Windows visszafogja a frissítéseket és a háttérmunkát.",
      [hkcu(r"Software\Microsoft\GameBar", "AutoGameModeEnabled", 1)], biz="d"),
    B("eger-gyorsitas", "Rendszer", "Egérgyorsítás ki",
      "Azonos kézmozdulat mindig azonos távolságot ad.",
      [hkcu(r"Control Panel\Mouse", n, "0", "sz")
       for n in ("MouseSpeed", "MouseThreshold1", "MouseThreshold2")], biz="d",
      figy="Új bejelentkezés után él."),
    B("billentyu-gyors", "Rendszer", "Leggyorsabb billentyűismétlés",
      "Rövidebb várakozás és sűrűbb ismétlés nyomva tartáskor.",
      [hkcu(r"Control Panel\Keyboard", "KeyboardDelay", "0", "sz"),
       hkcu(r"Control Panel\Keyboard", "KeyboardSpeed", "31", "sz")], biz="d"),
    B("beragado", "Rendszer", "Beragadó billentyűk ablaka ki",
      "Az öt Shift nem dob ki a játékból.",
      [hkcu(r"Control Panel\Accessibility\StickyKeys", "Flags", "506", "sz"),
       hkcu(r"Control Panel\Accessibility\ToggleKeys", "Flags", "58", "sz"),
       hkcu(r"Control Panel\Accessibility\Keyboard Response", "Flags", "122", "sz")], biz="d"),
    B("menu-kesleltetes", "Rendszer", "Menük késleltetés nélkül",
      "Az almenük azonnal nyílnak.",
      [hkcu(r"Control Panel\Desktop", "MenuShowDelay", "0", "sz")]),
    B("hatteralkalmazas", "Rendszer", "Áruházas appok ne fussanak a háttérben",
      "Bezárás után nem dolgoznak tovább.",
      [hkcu(CV + r"\BackgroundAccessApplications", "GlobalUserDisabled", 1)], kock=2,
      figy="Egyes appok nem küldenek értesítést, amíg nincsenek nyitva."),
    B("fojtas-ki", "Rendszer", "Processzorfojtás ki",
      "A Windows nem lassítja takarékosságból a háttérprogramokat.",
      [hklm(CCS + r"\Control\Power\PowerThrottling", "PowerThrottlingOff", 1)],
      biz="d", gyors=False, ujraindit=True,
      figy="Laptopon fogy az akku. A Játék mód háttér-visszafogása ellen dolgozik."),
    B("idozito-globalis", "Rendszer", "Pontos időzítő minden programnak",
      "Ha egy program pontos időzítőt kér, az az egész rendszerre érvényes. "
      "A Játék mód időzítője csak ezzel hat a játékra.",
      [hklm(CCS + r"\Control\Session Manager\kernel", "GlobalTimerResolutionRequests", 1)],
      ujraindit=True, figy="Kicsivel magasabb üresjárati fogyasztás."),
    B("dinamikus-tick", "Rendszer", "Dinamikus ütemjel ki",
      "Az órajel-megszakítás üresjáratban sem áll le. Nincs rá bizonyíték, hogy segít.",
      [bcd("disabledynamictick", "Yes")], kock=2, biz="n", gyors=False, ujraindit=True),
    B("platformora", "Rendszer", "Kényszerített platformóra törlése",
      "Eltávolítja a régi útmutatókból ismert useplatformclock beállítást, ami lassíthat.",
      [bcd("useplatformclock", None)], ujraindit=True),
    B("regi-inditomenu", "Rendszer", "F8 menü induláskor",
      "Könnyebb csökkentett módba jutni, ha baj van.",
      [bcd("bootmenupolicy", "Legacy")], biz="d", gyors=False, ujraindit=True),
    B("ertesites-ki", "Rendszer", "Felugró értesítések ki",
      "Semmi nem ugrik a játék fölé.",
      [hkcu(CV + r"\PushNotifications", "ToastEnabled", 0)], kock=2, biz="d", gyors=False,
      figy="Egyetlen program értesítése sem jelenik meg."),
    B("karbantartas-ki", "Rendszer", "Automatikus karbantartás ki",
      "Nem indul magától lemez- és rendszerkarbantartás.",
      [hklm(NT + r"\Schedule\Maintenance", "MaintenanceDisabled", 1)], kock=2, gyors=False,
      figy="Az SSD karbantartását (TRIM) néha kézzel kell elindítani."),
    B("leallas-gyors", "Rendszer", "Gyorsabb leállás",
      "Kevesebbet vár a be nem záródó programokra és szolgáltatásokra.",
      [hklm(CCS + r"\Control", "WaitToKillServiceTimeout", "2500", "sz"),
       hkcu(r"Control Panel\Desktop", "WaitToKillAppTimeout", "5000", "sz")], kock=2, gyors=False,
      figy="A nem mentett munka elveszhet."),
    B("hibaturo-heap", "Rendszer", "Hibatűrő memóriakezelés ki",
      "A Windows nem lassítja le azt a programot, amelyik többször összeomlott.",
      [hklm(r"SOFTWARE\Microsoft\FTH", "Enabled", 0)], kock=2, gyors=False, ujraindit=True),
    B("hang-halkitas", "Rendszer", "Hívás közben ne halkítson",
      "Discord-hívásnál a játék hangereje változatlan marad.",
      [hkcu(r"Software\Microsoft\Multimedia\Audio", "UserDuckingPreference", 3)], biz="d"),
    B("dinamikus-feny", "Rendszer", "Windows dinamikus világítás ki",
      "A Windows nem vezérli az RGB-eszközöket, így nem akad össze a saját programjukkal.",
      [hkcu(r"Software\Microsoft\Lighting", "AmbientLightingEnabled", 0)], biz="d"),
    B("reg-mentes", "Rendszer", "Rendszeres registry-mentés",
      "A Windows újra készít biztonsági másolatot a registryről.",
      [hklm(CCS + r"\Control\Session Manager\Configuration Manager",
            "EnablePeriodicBackup", 1)], biz="d", ujraindit=True),
    B("kekhalal-kod", "Rendszer", "Hibakód a kék képernyőn",
      "Összeomláskor látszanak a technikai adatok is.",
      [hklm(CCS + r"\Control\CrashControl", "DisplayParameters", 1)], biz="d"),
    B("ujranyitas-ki", "Rendszer", "Ne nyissa újra az appokat",
      "Frissítés utáni újraindításkor nem lép be magától a fiókba.",
      [hklm(CV + r"\Policies\System", "DisableAutomaticRestartSignOn", 1)], biz="d"),
    B("hosszu-utak", "Rendszer", "Hosszú fájlútvonalak",
      "Engedi a 260 karakternél hosszabb útvonalakat.",
      [hklm(CCS + r"\Control\FileSystem", "LongPathsEnabled", 1)], biz="d"),

    # --- Tálca és Intéző ---
    B("feladat-bezaras", "Tálca és Intéző", "Feladat befejezése a tálcáról",
      "Jobb gombbal kilőhető a lefagyott program.",
      [hkcu(ADV + r"\TaskbarDeveloperSettings", "TaskbarEndTask", 1)], biz="d"),
    B("kiterjesztes", "Tálca és Intéző", "Fájlkiterjesztések látszanak",
      "Könnyebb észrevenni az álcázott programfájlt.", [hkcu(ADV, "HideFileExt", 0)], biz="d"),
    B("inditohang", "Tálca és Intéző", "Indítási hang ki", "Csendes rendszerindítás.",
      [hklm(CV + r"\Authentication\LogonUI\BootAnimation", "DisableStartupSound", 1)], biz="d",
      gyors=False),
    B("autolejatszas", "Tálca és Intéző", "Automatikus lejátszás ki",
      "Pendrive bedugásakor nem indul el semmi.",
      [hkcu(CV + r"\Explorer\AutoplayHandlers", "DisableAutoplay", 1)], biz="d"),
    B("feladatnezet", "Tálca és Intéző", "Feladatnézet gomb ki", "Kevesebb gomb a tálcán.",
      [hkcu(ADV, "ShowTaskViewButton", 0)], biz="d", gyors=False),
    B("indito-kesleltetes", "Tálca és Intéző", "Indulóprogramok várakozás nélkül",
      "Bejelentkezés után hamarabb indul, ami az indítólistán van.",
      [hkcu(CV + r"\Explorer\Serialize", "StartupDelayInMSec", 0)]),
    B("hatterkep", "Tálca és Intéző", "Háttérkép tömörítés nélkül",
      "A beállított JPEG kép teljes minőségben jelenik meg.",
      [hkcu(r"Control Panel\Desktop", "JPEGImportQuality", 100)], gyors=False),
    B("klasszikus-menu", "Tálca és Intéző", "Régi jobb gombos menü",
      "Windows 11-en azonnal a teljes menü nyílik.",
      [hkcu(r"Software\Classes\CLSID\{86ca1aa0-34aa-4e8b-a509-50c905bae2a2}\InprocServer32",
            "", "", "sz")], gyors=False, figy="Új bejelentkezés után él."),
    B("illesztes-sav", "Tálca és Intéző", "Ablakelrendezési ajánlat ki",
      "Nem jelenik meg elrendezés a nagyítás gomb fölött.",
      [hkcu(ADV, "EnableSnapAssistFlyout", 0)], biz="d", gyors=False),
    B("animacio-ki", "Tálca és Intéző", "Ablakanimációk ki",
      "Az ablakok azonnal nyílnak és záródnak.",
      [hkcu(r"Control Panel\Desktop\WindowMetrics", "MinAnimate", "0", "sz"),
       hkcu(ADV, "TaskbarAnimations", 0)], biz="d"),
    B("atlatszosag-ki", "Tálca és Intéző", "Áttetszőség ki",
      "Kevesebb munka a videokártyának az asztalon.",
      [hkcu(CV + r"\Themes\Personalize", "EnableTransparency", 0)], biz="d"),

    # --- Memória és lemez ---
    B("ntfs-hozzaferes", "Memória és lemez", "Utolsó megnyitás ideje ki",
      "Olvasáskor nem ír a lemezre csak azért, hogy feljegyezze az időpontot.",
      [hklm(CCS + r"\Control\FileSystem", "NtfsDisableLastAccessUpdate", 0x80000001)],
      biz="d", ujraindit=True),
    B("kernel-ram", "Memória és lemez", "A kernel maradjon a memóriában",
      "A rendszer magja és a driverek nem kerülnek a lapozófájlba.",
      [hklm(CCS + r"\Control\Session Manager\Memory Management", "DisablePagingExecutive", 1)],
      biz="d", ujraindit=True, gyors=False, figy="Legalább 16 GB memória ajánlott hozzá."),
    B("svchost", "Memória és lemez", "Kevesebb svchost folyamat",
      "Az összetartozó szolgáltatások közös folyamatban futnak.",
      lambda: [hklm(CCS + r"\Control", "SvcHostSplitThresholdInKB",
                    psutil.virtual_memory().total // 1024 + 1)], kock=2, gyors=False,
      ujraindit=True, figy="Ha egy szolgáltatás összeomlik, a társait is magával viheti."),
    B("ntfs-gyorsitar", "Memória és lemez", "Nagyobb NTFS-gyorsítótár",
      "Több memória jut a fájlrendszer adatainak.",
      [hklm(CCS + r"\Control\FileSystem", "NtfsMemoryUsage", 2)], biz="d", gyors=False,
      ujraindit=True),
    B("tarhely-ki", "Memória és lemez", "Tárhelyfigyelő ki",
      "A Windows nem töröl magától a háttérben.",
      [hkcu(CV + r"\StorageSense\Parameters\StoragePolicy", "01", 0)], biz="d"),
    B("elotoltes-ki", "Memória és lemez", "Előtöltés ki",
      "Nem figyeli, milyen programokat indítasz.",
      [hklm(CCS + r"\Control\Session Manager\Memory Management\PrefetchParameters",
            "EnablePrefetcher", 0)], kock=2, gyors=False, ujraindit=True,
      figy="A programok lassabban indulhatnak."),

    # --- Grafika ---
    B("hags", "Grafika", "Hardveres GPU-ütemezés (HAGS)",
      "A videokártya maga ütemezi a munkáját. A képkocka-generáláshoz is kell.",
      [hklm(CCS + r"\Control\GraphicsDrivers", "HwSchMode", 2)], biz="d", ujraindit=True),
    B("tdr", "Grafika", "Türelmesebb driver-újraindítás",
      "2 helyett 10 másodpercet vár, mielőtt újraindítaná a videodrivert.",
      [hklm(CCS + r"\Control\GraphicsDrivers", "TdrDelay", 10)], biz="d", gyors=False,
      ujraindit=True, figy="Valódi lefagyásnál tovább áll a kép."),
    B("ablakos", "Grafika", "Ablakos játékok gyorsítása",
      "A régebbi ablakos játékok is a gyors megjelenítési módot használják, VRR-rel.",
      dx_opcio(SwapEffectUpgradeEnable="1", VRROptimizeEnable="1"), biz="d"),
    B("autohdr-ki", "Grafika", "Auto HDR ki", "SDR játékokat nem alakít át HDR-re.",
      dx_opcio(AutoHDREnable="0"), biz="d", gyors=False),
    B("mpo-ki", "Grafika", "Átfedő rétegek (MPO) ki",
      "Villogás és fekete felvillanás ellen próbáld. FPS-t nem ad.",
      [hklm(r"SOFTWARE\Microsoft\Windows\Dwm", "OverlayTestMode", 5)], kock=2, biz="n",
      gyors=False, ujraindit=True, figy="Több monitornál nőhet a késleltetés."),
    B("fso-ki", "Grafika", "Teljes képernyős optimalizálás ki mindenhol",
      "Régi, valódi teljes képernyős mód. A legtöbb új játéknál nem segít.",
      [hkcu(r"System\GameConfigStore", "GameDVR_FSEBehaviorMode", 2),
       hkcu(r"System\GameConfigStore", "GameDVR_HonorUserFSEBehaviorMode", 1),
       hkcu(r"System\GameConfigStore", "GameDVR_DXGIHonorFSEWindowsCompatible", 1)],
      kock=2, gyors=False, figy="Lassabb Alt+Tab."),
    B("msi", "Grafika", "MSI megszakítás a videokártyán",
      "Korszerűbb jelzési mód. Az új driverek ezt maguktól használják.",
      gpu_msi, kock=3, biz="d", gyors=False, ujraindit=True,
      figy="Ha a kártya nem támogatja, fekete képernyő lehet. Az őrfeladat visszavonja."),
    B("ulps", "Grafika", "AMD: mélyalvás ki (ULPS)", "A Radeon kártya nem alszik el mélyen.",
      gpu_kulcs("EnableUlps", 0), kock=2, gyors=False, ujraindit=True),
    B("nv-energia", "Grafika", "NVIDIA: legnagyobb teljesítmény",
      "A kártya játék közben nem vesz vissza az órajelből.", nv(0x1057EB71, 1), biz="d",
      figy="Magasabb fogyasztás és hőmérséklet, amíg 3D program fut."),
    B("nv-kesleltetes", "Grafika", "NVIDIA: rövid képkockasor",
      "Egyszerre legfeljebb egy előkészített képkocka. Reflexes játékban a Reflex az erősebb.",
      nv(0x007BA09E, 1), biz="d"),
    B("nv-szures", "Grafika", "NVIDIA: textúraszűrés teljesítményre",
      "Alig látható minőségvesztésért kicsit gyorsabb szűrés.", nv(0x00CE2691, 0x14), biz="d"),
    B("nv-telemetria", "Grafika", "NVIDIA telemetria ki", "A driver nem küld használati adatot.",
      lambda: ([hklm(r"SOFTWARE\NVIDIA Corporation\NvControlPanel2\Client",
                     "OptInOrOutPreference", 0)] if van_nvidia() else [])
      + szolg("NvTelemetryContainer")()),

    # --- Energia ---
    B("terv", "Energia", "KhetaFPS energiaséma",
      "Külön séma: minden mag ébren, PCIe- és USB-takarékosság ki. A sajátod megmarad.",
      [{"t": "terv"}], kock=2, figy="Magasabb üresjárati fogyasztás. Laptopon nem ajánlott."),
    B("gyorsinditas-ki", "Energia", "Gyors rendszerindítás ki",
      "Leállításkor a Windows tényleg leáll, így a driverek tisztán indulnak.",
      [hklm(CCS + r"\Control\Session Manager\Power", "HiberbootEnabled", 0)], biz="d",
      figy="Néhány másodperccel lassabb indulás."),

    # --- Hálózat ---
    B("halo-fojtas", "Hálózat", "Csomagfojtás ki",
      "Hang- és videolejátszás közben sem korlátozza a hálózatot. Mérések szerint ronthat is.",
      [hklm(MM, "NetworkThrottlingIndex", 0xFFFFFFFF)], kock=2, gyors=False, ujraindit=True),
    B("nagle", "Hálózat", "Kis csomagok azonnal",
      "A TCP-t használó játékok (pl. LoL, WoW, Minecraft) kis csomagjai nem várnak egymásra.",
      interfesz(TcpAckFrequency=1, TCPNoDelay=1), ujraindit=True,
      figy="Az UDP-s lövöldözős játékokra nem hat."),
    B("llmnr", "Hálózat", "LLMNR névfeloldás ki", "Elavult és támadható helyi névkeresés.",
      [hklm(POL + r"\Windows NT\DNSClient", "EnableMulticast", 0)], biz="d", gyors=False,
      figy="Néhány otthoni eszköz név szerint nem lesz elérhető."),
    B("p2p-frissites", "Hálózat", "Frissítésmegosztás ki",
      "A gép nem tölt fel Windows-frissítést másoknak.",
      [hklm(POL + r"\Windows\DeliveryOptimization", "DODownloadMode", 0)], biz="d"),
    B("udp-gyors", "Hálózat", "Nagyobb UDP-csomagok gyors úton",
      "1024 helyett 1500 bájtig a gyors küldést használja.",
      [hklm(CCS + r"\Services\AFD\Parameters", "FastSendDatagramThreshold", 1500)], biz="d",
      ujraindit=True),
    B("ipv4-elony", "Hálózat", "IPv4 előnyben",
      "Az IPv6 bekapcsolva marad, de előbb az IPv4-et próbálja.",
      [hklm(CCS + r"\Services\Tcpip6\Parameters", "DisabledComponents", 0x20)], biz="d",
      gyors=False, ujraindit=True),
    B("qos-tartalek", "Hálózat", "QoS-tartalék 0%",
      "Ismert tévhit: a Windows a tartalékot enélkül is odaadja, ha nincs rá szükség.",
      [hklm(POL + r"\Windows\Psched", "NonBestEffortLimit", 0)], biz="n", gyors=False),
    B("kartya-takarek", "Hálózat", "Hálókártya takarékossága ki",
      "Kikapcsolja az energiatakarékos Ethernetet, ha a driver ismeri.",
      halo_kartya(cs_EEE=0, EEE=0, AdvancedEEE=0, EnableGreenEthernet=0, GigaLite=0), kock=2,
      ujraindit=True, figy="Újraindításkor él."),
    B("kartya-ebresztes", "Hálózat", "Hálózati ébresztés ki",
      "A gépet nem lehet hálózatról felébreszteni.",
      halo_kartya(cs_WakeOnMagicPacket=0, cs_WakeOnPattern=0), biz="d", gyors=False, ujraindit=True),
    B("kartya-megszakitas", "Hálózat", "Megszakítás-összevonás ki",
      "Minden csomagot azonnal jelez. Kisebb késés, több processzormunka.",
      halo_kartya(cs_InterruptModeration=0), kock=2, gyors=False, ujraindit=True,
      figy="Gyors letöltésnél csökkenhet az FPS."),
    B("kartya-lso", "Hálózat", "Nagy csomagok darabolása a processzoron (LSO ki)",
      "Csak hibás hálózati drivernél érdemes.",
      halo_kartya(cs_LsoV2IPv4=0, cs_LsoV2IPv6=0), kock=2, biz="n", gyors=False, ujraindit=True),

    # --- Szolgáltatások ---
    B("sz-telemetria", "Szolgáltatások", "Telemetria-szolgáltatások ki",
      "Nem gyűjt és küld használati adatot.", szolg("DiagTrack", "dmwappushservice"),
      ujraindit=True),
    B("sz-ritka", "Szolgáltatások", "Ritkán használt szolgáltatások ki",
      "Fax, távoli registry, bolti bemutató mód, offline térképek, Insider.",
      szolg("Fax", "RemoteRegistry", "RetailDemo", "MapsBroker", "wisvc", "WMPNetworkSvc"),
      ujraindit=True),
    B("sz-kereses", "Szolgáltatások", "Fájlindexelés ki",
      "Nem olvassa a lemezt a háttérben.", szolg("WSearch"), kock=2, gyors=False, ujraindit=True,
      figy="A Start menü és az Intéző keresése lassabb lesz."),
    B("sz-sysmain", "Szolgáltatások", "SysMain ki",
      "Nem tölt be előre programokat a memóriába.", szolg("SysMain"), kock=2, gyors=False,
      ujraindit=True, figy="Merevlemezen lassabb programindítás."),
    B("sz-nyomtato", "Szolgáltatások", "Nyomtatás ki", "Ha nincs nyomtatód.",
      szolg("Spooler"), kock=2, gyors=False, ujraindit=True,
      figy="Nem lehet nyomtatni, PDF-be sem."),
    B("sz-bluetooth", "Szolgáltatások", "Bluetooth ki", "Ha semmit nem használsz Bluetoothon.",
      szolg("bthserv", "BTAGService", "BthAvctpSvc"), kock=2, gyors=False, ujraindit=True,
      figy="Bluetooth fejhallgató, egér, kontroller nem fog működni."),
    B("sz-xbox", "Szolgáltatások", "Xbox-szolgáltatások ki", "Ha nem játszol Xbox appból.",
      szolg("XblAuthManager", "XblGameSave", "XboxNetApiSvc"), kock=3, gyors=False,
      ujraindit=True, figy="Game Pass és Xbox-bejelentkezés nem működik."),
    B("sz-tavoli", "Szolgáltatások", "Távoli asztal ki", "Kívülről nem lehet belépni a gépre.",
      szolg("TermService", "UmRdpService"), kock=2, gyors=False, ujraindit=True,
      figy="A Távoli asztallal nem éred el ezt a gépet."),
    B("f-telemetria", "Szolgáltatások", "Telemetria-feladatok ki",
      "Kompatibilitási és élményjavító adatgyűjtés ütemezett feladatai.",
      feladat(*(rf"\Microsoft\Windows\{n}" for n in (
          r"Application Experience\Microsoft Compatibility Appraiser",
          r"Application Experience\ProgramDataUpdater",
          r"Customer Experience Improvement Program\Consolidator",
          r"Customer Experience Improvement Program\UsbCeip",
          r"Autochk\Proxy",
          r"DiskDiagnostic\Microsoft-Windows-DiskDiagnosticDataCollector",
          r"Feedback\Siuf\DmClient", r"Feedback\Siuf\DmClientOnScenarioDownload")))),

    # --- Adatvédelem ---
    B("telemetria-min", "Adatvédelem", "Telemetria a legkisebb szinten",
      "Otthoni Windowson ez a legalacsonyabb engedett szint.",
      [hklm(POL + r"\Windows\DataCollection", "AllowTelemetry", 1),
       hklm(POL + r"\Windows\DataCollection", "DoNotShowFeedbackNotifications", 1)], biz="d"),
    B("reklamazonosito", "Adatvédelem", "Reklámazonosító ki",
      "Az appok nem követhetnek közös azonosítóval.",
      [hkcu(CV + r"\AdvertisingInfo", "Enabled", 0)], biz="d"),
    B("tevekenyseg", "Adatvédelem", "Tevékenységelőzmények ki",
      "Nem gyűjti és nem tölti fel, mit nyitottál meg.",
      [hklm(POL + r"\Windows\System", n, 0)
       for n in ("EnableActivityFeed", "PublishUserActivities", "UploadUserActivities")], biz="d"),
    B("hibajelentes", "Adatvédelem", "Hibajelentés ki",
      "Összeomláskor nem küld jelentést a Microsoftnak.",
      [hklm(POL + r"\Windows\Windows Error Reporting", "Disabled", 1)], biz="d"),
    B("leltar", "Adatvédelem", "Programleltár ki", "Nem készít listát a telepített programokról.",
      [hklm(POL + r"\Windows\AppCompat", "DisableInventory", 1),
       hklm(POL + r"\Windows\AppCompat", "AITEnable", 0)], biz="d"),
    B("gepeles", "Adatvédelem", "Gépelési szokások gyűjtése ki",
      "Nem tanul a beírt szövegekből és a névjegyekből.",
      [hkcu(r"Software\Microsoft\InputPersonalization", "RestrictImplicitTextCollection", 1),
       hkcu(r"Software\Microsoft\InputPersonalization", "RestrictImplicitInkCollection", 1),
       hkcu(r"Software\Microsoft\InputPersonalization\TrainedDataStore", "HarvestContacts", 0)],
      biz="d", figy="A szójavaslatok gyengébbek lehetnek."),
    B("testreszabott", "Adatvédelem", "Személyre szabott ajánlatok ki",
      "A diagnosztikai adatokat nem használja ajánlatokhoz.",
      [hkcu(CV + r"\Privacy", "TailoredExperiencesWithDiagnosticDataEnabled", 0)], biz="d"),
    B("hely", "Adatvédelem", "Helymeghatározás ki", "Egyetlen program sem kérheti le a helyed.",
      [hklm(POL + r"\Windows\LocationAndSensors", "DisableLocation", 1)], kock=2, biz="d",
      gyors=False, figy="Az automatikus időzóna és az időjárás helye nem működik."),
    B("office-telemetria", "Adatvédelem", "Office telemetria ki",
      "Az Office nem küld diagnosztikai adatot.",
      [hkcu(r"Software\Policies\Microsoft\office\common\clienttelemetry", "sendtelemetry", 3)],
      biz="d"),
    B("tavsegitseg", "Adatvédelem", "Távsegítség ki", "Kívülről nem kérhető segítő hozzáférés.",
      [hklm(CCS + r"\Control\Remote Assistance", "fAllowToGetHelp", 0)], biz="d"),
    B("driver-frissites", "Adatvédelem", "Driver ne jöjjön Windows Update-ből",
      "Nem írja felül a kézzel telepített drivereket.",
      [hklm(POL + r"\Windows\WindowsUpdate", "ExcludeWUDriversInQualityUpdate", 1)], biz="d",
      gyors=False, figy="A drivereket neked kell frissítened."),

    # --- AI és reklám ---
    B("copilot", "AI és reklám", "Copilot ki", "A beépített Copilot nem indul el.",
      [hkcu(r"Software\Policies\Microsoft\Windows\WindowsCopilot", "TurnOffWindowsCopilot", 1),
       hklm(POL + r"\Windows\WindowsCopilot", "TurnOffWindowsCopilot", 1)], biz="d"),
    B("recall", "AI és reklám", "Recall és Click to Do ki",
      "Nem készül képernyőkép arról, mit csinálsz.",
      [hklm(POL + r"\Windows\WindowsAI", "DisableAIDataAnalysis", 1),
       hklm(POL + r"\Windows\WindowsAI", "AllowRecallEnablement", 0),
       hklm(POL + r"\Windows\WindowsAI", "DisableClickToDo", 1)], biz="d"),
    B("ai-appok", "AI és reklám", "AI ki a Jegyzettömbben és a Paintben",
      "Eltűnnek az AI-gombok.",
      [hklm(r"SOFTWARE\Policies\WindowsNotepad", "DisableAIFeatures", 1),
       *(hklm(CV + r"\Policies\Paint", n, 1)
         for n in ("DisableCocreator", "DisableGenerativeFill", "DisableImageCreator"))], biz="d"),
    B("widgetek", "AI és reklám", "Widgetek ki", "Nem fut a hírek és időjárás panel.",
      [hklm(POL + r"\Dsh", "AllowNewsAndInterests", 0)], biz="d"),
    B("start-web", "AI és reklám", "Start keresés webes találatok nélkül",
      "Csak a saját programjaid és fájljaid között keres.",
      [hkcu(r"Software\Policies\Microsoft\Windows\Explorer", "DisableSearchBoxSuggestions", 1),
       hkcu(CV + r"\Search", "BingSearchEnabled", 0)], biz="d"),
    B("ajanlott-appok", "AI és reklám", "Ajánlott appok és tippek ki",
      "Nem telepít és nem ajánl magától semmit.",
      [hkcu(CDM, n, 0) for n in (
          "SilentInstalledAppsEnabled", "SystemPaneSuggestionsEnabled", "SoftLandingEnabled",
          "PreInstalledAppsEnabled", "OemPreInstalledAppsEnabled",
          "SubscribedContent-338388Enabled", "SubscribedContent-338389Enabled",
          "SubscribedContent-338393Enabled", "SubscribedContent-353694Enabled",
          "SubscribedContent-353696Enabled")]),
    B("intezo-reklam", "AI és reklám", "Reklám ki az Intézőben és a Startban",
      "Nincs OneDrive-ajánlat és Start-ajánlás.",
      [hkcu(ADV, "ShowSyncProviderNotifications", 0), hkcu(ADV, "Start_IrisRecommendations", 0)],
      biz="d"),
    B("reflektorfeny", "AI és reklám", "Windows Reflektorfény ki",
      "Nincsenek ajánlatok a zárolási képernyőn.",
      [hkcu(r"Software\Policies\Microsoft\Windows\CloudContent",
            "DisableWindowsSpotlightFeatures", 1)], biz="d", gyors=False,
      figy="A naponta változó háttérkép sem működik."),
    B("onedrive", "AI és reklám", "OneDrive szinkron ki", "A OneDrive nem indul és nem szinkronizál.",
      [hklm(POL + r"\Windows\OneDrive", "DisableFileSyncNGSC", 1)], kock=2, biz="d", gyors=False,
      figy="A csak felhőben lévő fájljaid nem nyílnak meg."),

    # --- Böngészők ---
    B("edge-hatter", "Böngészők", "Edge ne fusson a háttérben",
      "Bezárás után nem marad a memóriában, és nem indul előre.",
      [hklm(POL + r"\Edge", "BackgroundModeEnabled", 0),
       hklm(POL + r"\Edge", "StartupBoostEnabled", 0)], biz="d"),
    B("edge-extrak", "Böngészők", "Edge oldalsáv és ajánlatok ki", "Letisztultabb Edge.",
      [hklm(POL + r"\Edge", "HubsSidebarEnabled", 0),
       hklm(POL + r"\Edge", "EdgeShoppingAssistantEnabled", 0),
       hklm(POL + r"\Edge", "PersonalizationReportingEnabled", 0)], biz="d"),
    B("chrome-hatter", "Böngészők", "Chrome ne fusson a háttérben",
      "Az utolsó ablakkal együtt teljesen bezáródik.",
      [hklm(r"SOFTWARE\Policies\Google\Chrome", "BackgroundModeEnabled", 0)], biz="d",
      figy="A Chrome kiírja, hogy szervezet kezeli. Ez a házirend miatt van."),
    B("brave-extrak", "Böngészők", "Brave tárca és jutalmak ki", "Letisztultabb Brave.",
      [hklm(r"SOFTWARE\Policies\BraveSoftware\Brave", "BraveRewardsDisabled", 1),
       hklm(r"SOFTWARE\Policies\BraveSoftware\Brave", "BraveWalletDisabled", 1)], biz="d",
      gyors=False),
    # --- 1.2: további beállítások ---
    B("reszletes-indulas", "Rendszer", "Részletes indulási üzenetek",
      "Leálláskor és induláskor látszik, mire vár a gép.",
      [hklm(CV + r"\Policies\System", "VerboseStatus", 1)], biz="d", gyors=False),
    B("numlock", "Rendszer", "NumLock bekapcsolva induláskor", "",
      [hkcu(r"Control Panel\Keyboard", "InitialKeyboardIndicators", "2", "sz")], biz="d", gyors=False),
    B("nyelvvaltas", "Rendszer", "Alt+Shift ne váltson nyelvet",
      "Játék közben nem vált át véletlenül a billentyűzet. A Win+Szóköz megmarad.",
      [hkcu(r"Keyboard Layout\Toggle", n, "3", "sz")
       for n in ("Hotkey", "Language Hotkey", "Layout Hotkey")], biz="d", gyors=False),
    B("narrator", "Rendszer", "Narrátor gyorsbillentyűje ki", "A Win+Ctrl+Enter nem indítja el.",
      [hkcu(r"Software\Microsoft\Narrator\NoRoam", "WinEnterLaunchEnabled", 0)], biz="d"),
    B("karbantartas-ebresztes", "Rendszer", "Karbantartás ne ébressze fel a gépet", "",
      [hklm(NT + r"\Schedule\Maintenance", "WakeUp", 0)], biz="d"),
    B("pont-korlat", "Rendszer", "Visszaállítási pont bármikor",
      "Nem csak 24 óránként egy készülhet.",
      [hklm(NT + r"\SystemRestore", "SystemRestorePointCreationFrequency", 0)], biz="d"),
    B("kis-dump", "Rendszer", "Kis hibafájl összeomláskor",
      "Több GB helyett néhány száz KB. Hibakereséshez általában elég.",
      [hklm(CCS + r"\Control\CrashControl", "CrashDumpEnabled", 3)], biz="d", gyors=False),
    B("mag-korlat", "Rendszer", "Processzor- és memóriakorlát törlése",
      "Eltávolítja a rendszerindításból a kézzel beállított korlátokat.",
      [bcd("numproc", None), bcd("truncatememory", None), bcd("removememory", None)], biz="d", ujraindit=True),
    B("tsc", "Rendszer", "Szigorúbb órajel-szinkron (TSC)", "Nincs rá bizonyíték, hogy segít.",
      [bcd("tscsyncpolicy", "Enhanced")], kock=2, biz="n", gyors=False, ujraindit=True),
    B("idozito-elosztas", "Rendszer", "Időzítők elosztása a magok között",
      "A rendszer időzítői nem mind az első magon futnak.",
      [hklm(CCS + r"\Control\Session Manager\kernel", "DistributeTimers", 1)], kock=2, gyors=False, ujraindit=True),
    B("szalas-dpc", "Rendszer", "Szálas DPC ki", "Régi trükk. Nincs rá bizonyíték, hogy segít.",
      [hklm(CCS + r"\Control\Session Manager\kernel", "ThreadDpcEnable", 0)], kock=3, biz="n", gyors=False,
      ujraindit=True, figy="Egyes driverek hibázhatnak vele."),
    B("mmcss-lusta", "Rendszer", "Multimédiás ütemező mindig éber", "Régi trükk. Nincs rá bizonyíték, hogy segít.",
      [hklm(MM, "NoLazyMode", 1)], kock=2, biz="n", gyors=False, ujraindit=True),
    B("beviteli-puffer", "Rendszer", "Kisebb egér- és billentyűpuffer",
      "Ismert tévhit: a puffer mérete nem okoz késést, csak ha betelik.",
      [hklm(CCS + r"\Services\mouclass\Parameters", "MouseDataQueueSize", 50),
       hklm(CCS + r"\Services\kbdclass\Parameters", "KeyboardDataQueueSize", 50)], kock=2, biz="n", gyors=False,
      ujraindit=True, figy="Terhelés alatt kimaradhat egérmozgás."),
    B("rovid-nevek", "Memória és lemez", "Régi 8.3-as fájlnevek ki", "Nem készít minden fájlhoz második, rövid nevet.",
      [hklm(CCS + r"\Control\FileSystem", "NtfsDisable8dot3NameCreation", 1)], biz="d",
      figy="Néhány 16 bites kori telepítőnek kell."),
    B("memoria-tomorites", "Memória és lemez", "Memóriatömörítés ki",
      "Kevesebb processzormunka, de hamarabb telik meg a memória.",
      [parancs("memtomor", "False")], kock=2, gyors=False, ujraindit=True, figy="Csak 32 GB memóriától érdemes."),
    B("lapegyesites", "Memória és lemez", "Memórialapok egyesítése ki", "Nem keres a háttérben egyforma lapokat.",
      [parancs("lapegy", "False")], gyors=False, ujraindit=True),
    B("shader-marad", "Memória és lemez", "A játékok shaderei maradjanak meg",
      "A Windows takarítása nem törli őket, így nincs újrafordítás és akadozás.",
      [hklm(CV + r"\Explorer\VolumeCaches\D3D Shader Cache", "Autorun", 0)]),
    B("belyegkep-marad", "Memória és lemez", "Bélyegképek maradjanak meg", "",
      [hklm(CV + r"\Explorer\VolumeCaches\Thumbnail Cache", "Autorun", 0)], gyors=False),

    B("alttab-ful", "Tálca és Intéző", "Alt+Tab csak ablakokkal", "A böngészőfülek nem jelennek meg benne.",
      [hkcu(ADV, "MultiTaskingAltTabFilter", 3)], biz="d"),
    B("peek", "Tálca és Intéző", "Asztal betekintése ki", "",
      [hkcu(r"Software\Microsoft\Windows\DWM", "EnableAeroPeek", 0)], biz="d", gyors=False),
    B("mappatipus", "Tálca és Intéző", "Mappatípus-felismerés ki", "A nagy mappák gyorsabban nyílnak meg.",
      [hkcu(r"Software\Classes\Local Settings\Software\Microsoft\Windows\Shell\Bags\AllFolders\Shell",
            "FolderType", "NotSpecified", "sz")]),
    B("kulon-mappa", "Tálca és Intéző", "Mappaablakok külön folyamatban",
      "Ha egy ablak lefagy, a tálca nem fagy le vele.", [hkcu(ADV, "SeparateProcess", 1)], biz="d", gyors=False),
    B("elozmeny-ki", "Tálca és Intéző", "Legutóbbi fájlok ki", "Az Intéző és a Start nem mutatja, mit nyitottál meg.",
      [hkcu(CV + r"\Explorer", "ShowRecent", 0), hkcu(CV + r"\Explorer", "ShowFrequent", 0),
       hkcu(ADV, "Start_TrackDocs", 0)], biz="d", gyors=False),
    B("ikonok", "Tálca és Intéző", "Ikonok bélyegképek helyett", "Gyorsabb mappák képek és videók között.",
      [hkcu(ADV, "IconsOnly", 1)], biz="d", gyors=False, figy="A képeknek nem lesz előnézete."),
    B("ertesitesi-kozpont", "Tálca és Intéző", "Értesítési központ ki", "",
      [hkcu(r"Software\Policies\Microsoft\Windows\Explorer", "DisableNotificationCenter", 1)], kock=2, biz="d",
      gyors=False, figy="A naptár és a gyorsbeállítások egy része is eltűnhet."),

    B("nv-frissites", "Grafika", "NVIDIA: legnagyobb képfrissítés",
      "Teljes képernyőn a játék kérésétől függetlenül a monitor legjobb Hz-én fut.", nv(0x0064B541, 1), biz="d"),
    B("nv-shader", "Grafika", "NVIDIA: korlátlan shader-gyorsítótár",
      "Nem dobja el a régi shadereket, így ritkább az akadás.", nv(0x00AC8497, 0xFFFFFFFF), biz="d",
      figy="Több GB helyet foglalhat."),
    B("nv-szal", "Grafika", "NVIDIA: többszálas OpenGL", "Régebbi OpenGL-játékoknál segíthet.",
      nv(0x20C1221E, 1), biz="d", gyors=False),
    B("nv-vsync", "Grafika", "NVIDIA: V-Sync mindig ki", "A játék saját beállítását is felülírja.",
      nv(0x00A879CF, 0x08416747), biz="d", gyors=False,
      figy="G-Sync mellé épp a bekapcsolt driveres V-Sync ajánlott."),
    B("nv-dxgi", "Grafika", "NVIDIA: OpenGL és Vulkan DXGI-n át",
      "Ablakos módban is gyors megjelenítés és VRR.", nv(0x20D690F8, 1), biz="d", gyors=False),
    B("nv-ansel", "Grafika", "NVIDIA: Ansel ki", "A képkészítő modul nem töltődik be a játékokba.",
      nv(0x1035DB89, 0), biz="d"),
    B("nv-talca", "Grafika", "NVIDIA ikon ne induljon a tálcán", "",
      lambda: [hkcu(r"Software\NVIDIA Corporation\NvTray", "StartOnLogin", 0)] if van_nvidia() else [], gyors=False),
    B("dlss-jelzo", "Grafika", "DLSS-jelző a képernyőn", "A sarokban látszik, melyik DLSS fut és mekkora felbontásból.",
      lambda: [hklm(r"SOFTWARE\NVIDIA Corporation\Global\NGXCore", "ShowDlssIndicator", 1024)] if van_nvidia() else [],
      biz="d", gyors=False),

    B("hibernalas-ki", "Energia", "Hibernálás ki", "Felszabadul a memória méretének nagyjából 40%-a a lemezen.",
      [parancs("hibernalas", "off")], biz="d", gyors=False, figy="A gyors rendszerindítás sem működik."),
    B("usb-alvas", "Energia", "USB-eszközök ne aludjanak el", "Az egér, a billentyűzet és a headset mindig ébren marad.",
      lambda: [hklm(CCS + r"\Services\USB", "DisableSelectiveSuspend", 1), *usb_takarek()], ujraindit=True),
    B("energianaplo", "Energia", "Energiafogyasztás naplózása ki", "Nem méri és nem jegyzi fel, melyik app mennyit fogyaszt.",
      [hklm(CCS + r"\Control\Power", "EnergyEstimationEnabled", 0),
       hklm(CCS + r"\Control\Session Manager\Power", "SleepStudyDisabled", 1)], ujraindit=True),
    B("modern-keszenlet", "Energia", "Modern készenlét ki", "Alváskor nem dolgozik és nem melegszik tovább a gép.",
      [hklm(CCS + r"\Control\Power", "PlatformAoAcOverride", 0)], kock=3, gyors=False, ujraindit=True,
      figy="Ha a gép nem ismeri a régi alvó módot, alvás egyáltalán nem lesz."),

    B("wpad", "Hálózat", "Proxykeresés ki (WPAD)", "Otthoni hálózaton felesleges, és támadható.",
      [hklm(CV + r"\Internet Settings\WinHttp", "DisableWpad", 1)], biz="d", gyors=False),
    B("netbios", "Hálózat", "NetBIOS ki", "Elavult helyi névkeresés.",
      lambda: [hklm(rf"{CCS}\Services\NetBT\Parameters\Interfaces\Tcpip_{g}", "NetbiosOptions", 2)
               for _x, g in halo_kartyak()], biz="d", gyors=False, ujraindit=True,
      figy="Régi hálózati meghajtók elérhetetlenné válhatnak."),
    B("teredo", "Hálózat", "Teredo ki", "Régi IPv6-alagút.", [parancs("teredo", "Disabled")], biz="d", gyors=False,
      figy="Néhány Xbox-játék többjátékos módjának kell."),
    B("rsc", "Hálózat", "Beérkező csomagok összevárása ki (RSC)", "Kisebb késés, több processzormunka.",
      [parancs("rsc", "Disabled")], kock=2, gyors=False),
    B("csomagszuro", "Hálózat", "Csomagösszevonó szűrő ki", "",
      [parancs("szuro", "Disabled")], kock=2, gyors=False),
    B("smb-fojtas", "Hálózat", "Hálózati másolás korlát nélkül", "Gyorsabb másolás otthoni szerverre vagy NAS-ra.",
      [hklm(CCS + r"\Services\LanmanWorkstation\Parameters", "DisableBandwidthThrottling", 1)], biz="d", gyors=False),
    B("hatter-letoltes", "Hálózat", "Frissítések lassabb letöltése",
      "A háttérben futó Windows-letöltés legfeljebb a vonal 10%-át viszi el.",
      [hklm(POL + r"\Windows\DeliveryOptimization", "DOPercentageMaxBackgroundBandwidth", 10)], biz="d"),
    B("kartya-takarek2", "Hálózat", "Hálókártya mélyebb takarékossága ki", "",
      halo_kartya(AutoPowerSaveModeEnabled=0, ReduceSpeedOnPowerDown=0, PowerSavingMode=0, ULPMode=0, EnablePME=0),
      kock=2, gyors=False, ujraindit=True),
    B("kartya-aramlas", "Hálózat", "Adatfolyam-vezérlés ki", "A kártya nem állíttatja meg a küldést, ha a router kéri.",
      halo_kartya(cs_FlowControl=0), kock=2, gyors=False, ujraindit=True, figy="Gyenge routernél csomagvesztést okozhat."),
    B("kartya-rss", "Hálózat", "Hálózati munka több magon (RSS)", "A csomagokat nem egyetlen mag dolgozza fel.",
      halo_kartya(cs_RSS=1), biz="d", ujraindit=True),
    *(B(f"dns-{n.lower()}", "Hálózat", f"DNS: {n}", "A Hálózat oldalon megmérheted, melyik a leggyorsabb.",
        (lambda c=c: [parancs(f"dns{g}", c) for g in elo_kartyak()]), biz="d", gyors=False, csoport="dns",
        figy="A routered saját nevei és szűrései nem működnek vele.") for n, c in DNS_PAR.items()),

    B("sz-diag", "Szolgáltatások", "Hibaelhárító szolgáltatások ki", "Nem figyeli a háttérben, mi romlott el.",
      szolg("DPS", "WdiServiceHost", "WdiSystemHost"), kock=2, gyors=False, ujraindit=True,
      figy="A Windows hibaelhárítói nem működnek."),
    B("sz-kovetes", "Szolgáltatások", "Hivatkozáskövetés ki", "Nem figyeli az áthelyezett fájlok parancsikonjait.",
      szolg("TrkWks"), ujraindit=True),
    B("sz-szenzor", "Szolgáltatások", "Érzékelők ki", "Fényerő- és mozgásérzékelő, főleg laptopon és tableten van.",
      szolg("SensorService", "SensrSvc", "SensorDataService"), kock=2, gyors=False, ujraindit=True),
    B("sz-telefon", "Szolgáltatások", "Telefonszolgáltatás ki", "", szolg("PhoneSvc"), gyors=False, ujraindit=True),
    B("sz-kartya", "Szolgáltatások", "Intelligens kártya ki", "Ha nem használsz kártyaolvasót.",
      szolg("SCardSvr", "ScDeviceEnum", "SCPolicySvc"), kock=2, gyors=False, ujraindit=True,
      figy="Az e-személyi olvasó sem működik."),
    B("sz-biometria", "Szolgáltatások", "Ujjlenyomat és arcfelismerés ki", "", szolg("WbioSrvc"), kock=2, gyors=False,
      ujraindit=True, figy="A Windows Hello csak PIN-kóddal enged be."),
    B("sz-vegyes", "Szolgáltatások", "Vegyes valóság ki", "",
      szolg("SharedRealitySvc", "MixedRealityOpenXRSvc", "spectrum", "perceptionsimulation"), gyors=False, ujraindit=True),
    B("sz-offline", "Szolgáltatások", "Kapcsolat nélküli fájlok ki", "Céges hálózati mappák helyi másolata.",
      szolg("CscService"), gyors=False, ujraindit=True),
    B("sz-upnp", "Szolgáltatások", "Eszközkeresés ki (UPnP)", "Nem keres tévét és hangszórót a hálózaton.",
      szolg("SSDPSRV", "upnphost"), kock=2, gyors=False, ujraindit=True,
      figy="A Spotify Connect és a tévére vetítés nem talál eszközt."),
    B("sz-ai", "Szolgáltatások", "AI-szolgáltatás csak kérésre", "Nem indul el a géppel együtt.",
      lambda: [hklm(rf"{CCS}\Services\WSAIFabricSvc", "Start", 3)]
      if reg_olvas("HKLM", rf"{CCS}\Services\WSAIFabricSvc", "Start") else [], ujraindit=True),

    B("vagolap", "Adatvédelem", "Vágólapelőzmények ki", "Nem őrzi meg és nem szinkronizálja, amit másolsz.",
      [hklm(POL + r"\Windows\System", "AllowClipboardHistory", 0),
       hklm(POL + r"\Windows\System", "AllowCrossDeviceClipboard", 0)], biz="d", gyors=False,
      figy="A Win+V nem működik."),
    B("beszed", "Adatvédelem", "Online beszédfelismerés ki", "A hangod nem megy a Microsofthoz.",
      [hkcu(r"Software\Microsoft\Speech_OneCore\Settings\OnlineSpeechPrivacy", "HasAccepted", 0)], biz="d",
      figy="A Win+H diktálás nem működik."),
    B("hangaktivalas", "Adatvédelem", "Appok ne figyeljenek hangra", "",
      [hklm(POL + r"\Windows\AppPrivacy", "LetAppsActivateWithVoice", 2)], biz="d"),
    B("app-diag", "Adatvédelem", "Appok ne lássák, mi fut", "",
      [hklm(POL + r"\Windows\AppPrivacy", "LetAppsGetDiagnosticInfo", 2)], biz="d", gyors=False),
    B("insider", "Adatvédelem", "Előzetes Windows-verziók ki", "",
      [hklm(POL + r"\Windows\PreviewBuilds", "AllowBuildPreview", 0)], biz="d", gyors=False),
    B("beall-szinkron", "Adatvédelem", "Beállítások szinkronja ki", "A téma és a jelszavak nem másolódnak a többi gépedre.",
      [hklm(POL + r"\Windows\SettingSync", "DisableSettingSync", 2),
       hklm(POL + r"\Windows\SettingSync", "DisableSettingSyncUserOverride", 1)], biz="d", gyors=False),
    B("eszkozmegosztas", "Adatvédelem", "Megosztás eszközök között ki", "",
      [hkcu(CV + r"\CDP", "RomeSdkChannelUserAuthzPolicy", 0), hkcu(CV + r"\CDP", "CdpSessionUserAuthzPolicy", 0)],
      biz="d"),
    B("weboldal-nyelv", "Adatvédelem", "Weboldalak ne lássák a nyelveidet", "",
      [hkcu(r"Control Panel\International\User Profile", "HttpAcceptLanguageOptOut", 1)], biz="d"),
    B("inditas-kovetes", "Adatvédelem", "Appindítások követése ki", "",
      [hkcu(ADV, "Start_TrackProgs", 0)], biz="d", figy="A Start nem mutatja a gyakran használt programokat."),
    B("visszajelzes", "Adatvédelem", "Visszajelzést kérő ablakok ki", "",
      [hkcu(r"Software\Microsoft\Siuf\Rules", "NumberOfSIUFInPeriod", 0)], biz="d"),
    B("fejleszto-telemetria", "Adatvédelem", "PowerShell és .NET telemetria ki", "",
      [hkcu("Environment", "POWERSHELL_TELEMETRY_OPTOUT", "1", "sz"),
       hkcu("Environment", "DOTNET_CLI_TELEMETRY_OPTOUT", "1", "sz")], biz="d"),
    B("aruhaz-frissites", "Adatvédelem", "Áruház ne frissítsen magától", "",
      [hklm(r"SOFTWARE\Policies\Microsoft\WindowsStore", "AutoDownload", 2)], biz="d", gyors=False,
      figy="Az appokat neked kell frissítened."),

    B("felhos-kereses", "AI és reklám", "Keresés felhő és érdekességek nélkül", "",
      [hklm(POL + r"\Windows\Windows Search", n, 0)
       for n in ("AllowCortana", "AllowCloudSearch", "ConnectedSearchUseWeb", "EnableDynamicContentInWSB")], biz="d"),
    B("beall-ajanlo", "AI és reklám", "„Fejezzük be a beállítást” ablak ki", "",
      [hkcu(CV + r"\UserProfileEngagement", "ScoobeSystemSettingEnabled", 0)], biz="d"),
    B("javasolt-muvelet", "AI és reklám", "Javasolt műveletek másoláskor ki", "",
      [hkcu(CV + r"\SmartActionPlatform\SmartClipboard", "Disabled", 1)], biz="d"),
    B("ink", "AI és reklám", "Windows Ink-munkaterület ki", "Csak tollas kijelzőn hasznos.",
      [hklm(POL + r"\WindowsInkWorkspace", "AllowWindowsInkWorkspace", 0)], biz="d", gyors=False),

    B("edge-ai", "Böngészők", "Edge AI ki", "Nem tölt le több GB-os AI-modellt.",
      [hklm(POL + r"\Edge", "GenAILocalFoundationalModelSettings", 1),
       hklm(POL + r"\Edge", "CopilotPageContext", 0)], biz="d"),
    B("edge-reklam", "Böngészők", "Edge hírek és ajánlások ki", "",
      [hklm(POL + r"\Edge", n, 0) for n in ("SpotlightExperiencesAndRecommendationsEnabled",
                                             "ShowRecommendationsEnabled", "NewTabPageContentEnabled")], biz="d"),
    B("edge-telemetria", "Böngészők", "Edge telemetria ki", "",
      [hklm(POL + r"\Edge", "DiagnosticData", 0)], biz="d"),
    B("chrome-ai", "Böngészők", "Chrome AI ki", "Nem tölt le több GB-os AI-modellt.",
      [hklm(r"SOFTWARE\Policies\Google\Chrome", "GenAILocalFoundationalModelSettings", 1),
       hklm(r"SOFTWARE\Policies\Google\Chrome", "GenAiDefaultSettings", 2)], biz="d", gyors=False),
    B("chrome-telemetria", "Böngészők", "Chrome telemetria ki", "",
      [hklm(r"SOFTWARE\Policies\Google\Chrome", "MetricsReportingEnabled", 0)], biz="d", gyors=False),
    B("firefox-telemetria", "Böngészők", "Firefox telemetria ki", "",
      [hklm(r"SOFTWARE\Policies\Mozilla\Firefox", "DisableTelemetry", 1),
       hklm(r"SOFTWARE\Policies\Mozilla\Firefox", "DisableFirefoxStudies", 1)], biz="d", gyors=False),
    B("bongeszo-gpu", "Böngészők", "Böngészők ne használják a videokártyát",
      "Játék mellett futó böngészőnél szabadul fel videomemória.",
      [hklm(p, "HardwareAccelerationModeEnabled", 0) for p in (
          POL + r"\Edge", r"SOFTWARE\Policies\Google\Chrome", r"SOFTWARE\Policies\BraveSoftware\Brave")],
      kock=2, biz="d", gyors=False, figy="A videók jobban terhelik a processzort."),
]



# --- játékonként -----------------------------------------------------------
def jatek_beallitasok(exe):
    """Egy hozzáadott játék beállításai."""
    nev, kod = Path(exe).stem, re.sub(r"\W+", "-", exe.lower())
    ifeo = rf"{NT}\Image File Execution Options\{Path(exe).name}\PerfOptions"

    def layer(regi):
        r = (regi[0] if regi else "~").split()
        if "DISABLEDXMAXIMIZEDWINDOWEDMODE" not in r:
            r.append("DISABLEDXMAXIMIZEDWINDOWEDMODE")
        return " ".join(r)

    ki = [
        B(f"j-gpu-{kod}", nev, "Erős videokártya", "Mindig a nagy teljesítményű kártyán fut.",
          [hkcu(r"Software\Microsoft\DirectX\UserGpuPreferences", exe, "GpuPreference=2;", "sz")],
          biz="d"),
        B(f"j-fso-{kod}", nev, "Teljes képernyős optimalizálás ki", "Csak ennél a játéknál.",
          [hkcu(r"Software\Microsoft\Windows NT\CurrentVersion\AppCompatFlags\Layers", exe,
                layer, "sz")], gyors=False),
        B(f"j-prio-{kod}", nev, "Magas processzor-elsőbbség",
          "A játék mindig magas elsőbbséggel indul. Nincs rá bizonyíték, hogy segít.",
          [hklm(ifeo, "CpuPriorityClass", 3)], kock=3, biz="n", gyors=False,
          figy="Csalásvédelemmel futó játéknál ne használd."),
        B(f"j-qos-{kod}", nev, "Elsőbbség a hálózaton", "Megjelöli a játék csomagjait (DSCP 46). Csak akkor hat, "
          "ha a router figyeli.", [hklm(rf"{POL}\Windows\QoS\KhetaFPS {Path(exe).name}", n, e, "sz") for n, e in (
              ("Version", "1.0"), ("Application Name", Path(exe).name), ("Protocol", "*"), ("Local Port", "*"),
              ("Local IP", "*"), ("Local IP Prefix Length", "*"), ("Remote Port", "*"), ("Remote IP", "*"),
              ("Remote IP Prefix Length", "*"), ("DSCP Value", "46"), ("Throttle Rate", "-1"))], biz="d", gyors=False),
    ]
    if reg_kulcs_van("HKLM", CCS + r"\Services\amd3dvcache"):
        ut = rf"{CCS}\Services\amd3dvcache\Parameters\Preferences\App\{Path(exe).name}"
        ki.append(B(f"j-x3d-{kod}", nev, "Futás a nagy gyorsítótáras magokon", "Két lapkás Ryzen X3D processzoron segít.",
                    [hklm(ut, "EndsWith", Path(exe).name, "sz"), hklm(ut, "Type", 1)], kock=2, gyors=False))
    return ki


def _steam():
    r = reg_olvas("HKCU", r"Software\Valve\Steam", "SteamPath")
    return Path(r[0]) if r else None


UE_NEV = {"FortniteGame": "Fortnite", "Discovery": "THE FINALS", "PioneerGame": "ARC Raiders", "Marvel": "Marvel Rivals",
          "TslGame": "PUBG", "DeadByDaylight": "Dead by Daylight", "Ride": "RIDE"}


def dokumentumok():
    r = reg_olvas("HKCU", CV + r"\Explorer\User Shell Folders", "Personal")
    return Path(os.path.expandvars(r[0])) if r else Path.home() / "Documents"


def jatekfajl_beallitasok():
    """V-Sync és hasonlók az ismert játékok beállításfájljában; csak a meglévőket adja."""
    otthon, helyi, dok = Path.home(), Path(os.environ.get("LOCALAPPDATA", "")), dokumentumok()
    app = Path(os.environ.get("APPDATA", ""))
    valve = r'^(\s*"{}"\s+")([^"]*)(")'
    vs = ("V-Sync ki", "Kisebb késés. A játék legyen bezárva, amikor módosítod.",
          "Képszakadás látszhat, ha nincs G-Sync vagy FreeSync.")
    jeloltek = [
        ("Minecraft Java", app / r".minecraft\options.txt", r"^(enableVsync:)(\w+)()", "false", vs),
        ("Minecraft Bedrock", helyi / r"Packages\Microsoft.MinecraftUWP_8wekyb3d8bbwe\LocalState\games\com.mojang"
         r"\minecraftpe\options.txt", r"^(gfx_vsync:)(\d+)()", "0", vs),
        ("Apex Legends", otthon / r"Saved Games\Respawn\Apex\local\videoconfig.txt",
         valve.format(r"setting\.mat_vsync_mode"), "0", vs),
        ("GTA V", dok / r"Rockstar Games\GTA V\settings.xml", r'(<VSync value=")(\d+)(")', "0", vs),
        ("Overwatch 2", dok / r"Overwatch\Settings\Settings_v0.ini", r'^(VerticalSyncEnabled = ")(\d+)(")', "0", vs),
        ("Rocket League", dok / r"My Games\Rocket League\TAGame\Config\TASystemSettings.ini",
         r"^(VSync=)(\w+)()", "False", vs),
        ("Assetto Corsa", dok / r"Assetto Corsa\cfg\video.ini", r"^(VSYNC=)(\d+)()", "0", vs),
        ("Escape from Tarkov", app / r"Battlestate Games\Escape from Tarkov\Settings\Graphics.ini",
         r'("VSync":\s*)(\w+)()', "false", vs),
        ("League of Legends", Path(r"C:\Riot Games\League of Legends\Config\game.cfg"),
         r"^(WaitForVerticalSync=)(\d+)()", "0", vs)]
    jeloltek += [("Battlefield 6", f, r"^(GstRender\.VSyncMode )(\d+)()", "0", vs)
                 for f in (dok / r"Battlefield 6\settings").glob("**/PROFSAVE_profile")]
    jeloltek += [("Rainbow Six Siege", f, r"^(VSync=)(\d+)()", "0", vs)
                 for f in (dok / r"My Games\Rainbow Six - Siege").glob("*/GameSettings.ini")]
    jeloltek += [("Roblox", f, r'(<int name="FramerateCap">)(-?\d+)(<)', "240",
                  ("240 FPS-es korlát", "60 helyett. A játék legyen bezárva, amikor módosítod.", ""))
                 for f in (helyi / "Roblox").glob("GlobalBasicSettings_*.xml") if "Studio" not in f.name]
    for f in helyi.glob(r"*/Saved/Config/Windows*/GameUserSettings.ini"):      # minden Unreal-játék
        nev = f.parents[3].name
        jeloltek.append((UE_NEV.get(nev, nev), f, r"^(bUseVSync=)(\w+)()", "False", vs))
    st_ = _steam()
    if st_:
        for f in st_.glob(r"userdata/*/730/local/cfg/cs2_video.txt"):
            nev = f"Counter-Strike 2 ({f.parents[3].name})"
            jeloltek.append((nev, f, valve.format(r"setting\.mat_vsync"), "0", vs))
            jeloltek.append((nev, f, valve.format(r"setting\.r_low_latency"), "1",
                             ("NVIDIA Reflex be", "Hamarabb ér a képernyőre az egérmozgás. A játék legyen bezárva.", "")))
    ki = []
    for nev, f, minta, ertek, (cim, sz, figy) in jeloltek:
        m = {"t": "fajl", "fajl": str(f), "minta": minta, "ertek": ertek}
        if f.is_file() and _fajl_ertek(m) is not None:
            jel = {"V-Sync ki": "vsync", "NVIDIA Reflex be": "reflex"}.get(cim, "fps")
            ki.append(B(f"f-{jel}-{re.sub(chr(92) + 'W+', '-', nev.lower())}", nev, cim, sz, [m], figy=figy))
    return ki


# ==========================================================================
#  LINUX: műveletek és beállítások (Arch, Debian és rokonaik)
# ==========================================================================
GYOKER = Path("/")               # a tesztek átírják
SYSCTL_CONF = "etc/sysctl.d/90-khetafps.conf"
TMPFILES_CONF = "etc/tmpfiles.d/90-khetafps.conf"
MODUL_CONF = "etc/modules-load.d/90-khetafps.conf"


def _lx(ut):
    return GYOKER / str(ut).lstrip("/")


def _lx_olvas(ut):
    """Egysoros kernelérték; a [kiválasztott] formát is érti."""
    try:
        s = _lx(ut).read_text().strip()
    except OSError:
        return None
    m = re.search(r"\[(\S+)\]", s)
    return m[1] if m else re.sub(r"\s+", " ", s)


def _lx_ir(ut, ertek):
    _lx(ut).write_text(str(ertek) + "\n")


def _sysctl_ut(nev):
    return "proc/sys/" + nev.replace(".", "/")


def _sysfs_utak(minta):
    return ["/" + p.relative_to(GYOKER).as_posix() for p in sorted(GYOKER.glob(minta.lstrip("/")))]


def _egyseg_be(nev):
    _x, ki = futtat(["systemctl", "is-enabled", nev], 15)
    s = (ki.split() or [""])[0]
    return True if s in ("enabled", "static", "alias") else False if s in ("disabled", "masked") else None


def lx_egyezik(m):
    t = m["t"]
    if t == "sysctl":
        return _lx_olvas(_sysctl_ut(m["nev"])) == str(m["ertek"])
    if t == "sysfs":
        return all(_lx_olvas(u) == str(m["ertek"]) for u in _sysfs_utak(m["ut"]))
    if t == "egyseg":
        return _egyseg_be(m["nev"]) == m["be"]
    if t == "modul":
        return _lx(f"sys/module/{m['nev']}").exists()
    f = _lx(m["ut"])
    return f.is_file() and f.read_text("utf-8") == m["tartalom"]


def lx_regi(m):
    t = m["t"]
    if t == "sysctl":
        return {"t": t, "ertek_nev": m["nev"], "uj": str(m["ertek"]), "regi": _lx_olvas(_sysctl_ut(m["nev"]))}
    if t == "sysfs":
        return {"t": t, "ertek_nev": m["ut"], "uj": str(m["ertek"]),
                "regi": {u: _lx_olvas(u) for u in _sysfs_utak(m["ut"])}}
    if t == "egyseg":
        return {"t": t, "ertek_nev": m["nev"], "uj": m["be"], "regi": _egyseg_be(m["nev"])}
    if t == "modul":
        return {"t": t, "ertek_nev": m["nev"], "regi": None}
    f = _lx(m["ut"])
    return {"t": t, "ertek_nev": m["ut"], "regi": f.read_text("utf-8") if f.is_file() else None}


def lx_vegrehajt(m):
    t = m["t"]
    if t == "sysctl":
        _lx_ir(_sysctl_ut(m["nev"]), m["ertek"])
    elif t == "sysfs":
        for u in _sysfs_utak(m["ut"]):
            _lx_ir(u, m["ertek"])
    elif t == "egyseg":
        futtat(["systemctl", "enable" if m["be"] else "disable", "--now", m["nev"]], ellenoriz=True)
    elif t == "modul":
        futtat(["modprobe", m["nev"]], ellenoriz=True)
    else:
        f = _lx(m["ut"])
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(m["tartalom"], "utf-8", newline="\n")


def lx_vissza(b):
    t, r = b["t"], b["regi"]
    if t == "sysctl":
        if r is not None:
            _lx_ir(_sysctl_ut(b["ertek_nev"]), r)
    elif t == "sysfs":
        for u, e in r.items():
            if e is not None and _lx(u).exists():
                _lx_ir(u, e)
    elif t == "egyseg":
        futtat(["systemctl", "enable" if r else "disable", "--now", b["ertek_nev"]], ellenoriz=True)
    elif t == "irat":
        if r is None:
            _lx(b["ertek_nev"]).unlink(missing_ok=True)
        else:
            _lx(b["ertek_nev"]).write_text(r, "utf-8", newline="\n")
    # modul: a betöltött modul az újraindításig maradhat, utána nem töltődik be


def lx_allandosit(naplo):
    """Az újraindítás után is érvényes fájlokat mindig a naplóból írja újra."""
    def ir(conf, sorok):
        f = _lx(conf)
        if sorok:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("# KhetaFPS\n" + "\n".join(dict.fromkeys(sorok)) + "\n", "utf-8", newline="\n")
        else:
            f.unlink(missing_ok=True)
    ir(SYSCTL_CONF, [f"{b['ertek_nev']} = {b['uj']}" for b in naplo if b["t"] == "sysctl"])
    ir(TMPFILES_CONF, [f"w {b['ertek_nev']} - - - - {b['uj']}" for b in naplo if b["t"] == "sysfs"])
    ir(MODUL_CONF, [b["ertek_nev"] for b in naplo if b["t"] == "modul"])


def lx_mentoscript(naplo):
    """Önálló visszavonó script, a program nélkül is fut (root joggal)."""
    q = shlex.quote
    s = ["#!/bin/sh", "# KhetaFPS: minden visszavonása"]
    for b in reversed(naplo):
        t, r, n = b["t"], b["regi"], b["ertek_nev"]
        if t == "sysctl" and r is not None:
            s.append(f"sysctl -w {q(n + '=' + r)}")
        elif t == "sysfs":
            s += [f"echo {q(e)} > {q(u)}" for u, e in r.items() if e is not None]
        elif t == "egyseg":
            s.append(f"systemctl {'enable' if r else 'disable'} --now {q(n)}")
        elif t == "irat":
            s.append(f"rm -f {q(n)}" if r is None else f"printf %s {q(r)} > {q(n)}")
    s.append(f"rm -f /{SYSCTL_CONF} /{TMPFILES_CONF} /{MODUL_CONF}")
    return "\n".join(s) + "\n"


def sysctl(**ertekek):
    """Csak a futó kernelben létező kulcsok (a __ pontot jelent)."""
    return lambda: [{"t": "sysctl", "nev": n.replace("__", "."), "ertek": e} for n, e in ertekek.items()
                    if _lx(_sysctl_ut(n.replace("__", "."))).exists()]


def sysfs(ut, ertek, valaszthato=None):
    def lista():
        utak = _sysfs_utak(ut)
        if not utak or valaszthato and ertek not in (_nyers(utak[0], valaszthato)):
            return []
        return [{"t": "sysfs", "ut": ut, "ertek": ertek}]
    return lista


def _nyers(ut, nev):
    """A választható értékek: ugyanabból vagy a megadott testvérfájlból."""
    f = _lx(ut) if nev == "." else _lx(ut).parent / nev
    try:
        return f.read_text().replace("[", "").replace("]", "").split()
    except OSError:
        return []


def egyseg(nev, be):
    return lambda: [{"t": "egyseg", "nev": nev, "be": be}] if _egyseg_be(nev) is not None else []


def van_zram():
    return any(GYOKER.glob("sys/block/zram*"))


def _ntsync():
    kod, _x = futtat(["modinfo", "ntsync"], 15)
    return [{"t": "modul", "nev": "ntsync"}] if kod == 0 else []


def _bbr():
    kod, _x = futtat(["modinfo", "tcp_bbr"], 15)
    return ([{"t": "modul", "nev": "tcp_bbr"}] if kod == 0 else []) + (
        sysctl(net__core__default_qdisc="fq", net__ipv4__tcp_congestion_control="bbr")()
        if kod == 0 or "bbr" in (_lx_olvas("proc/sys/net/ipv4/tcp_available_congestion_control") or "") else [])


LINUX_BEALLITASOK = [
    B("lx-maxmap", "Memória és lemez", "Több memóriaterület a játékoknak",
      "Néhány Proton-játék enélkül összeomlik vagy el sem indul. FPS-t nem ad.",
      sysctl(vm__max_map_count=2147483642), biz="d"),
    B("lx-splitlock", "Rendszer", "Split lock büntetés ki",
      "Egyes Windowsos játékokat a kernel szándékosan lassít. Ez kikapcsolja.",
      sysctl(kernel__split_lock_mitigate=0), biz="d",
      figy="Csak akkor számít, ha a játékod érintett."),
    B("lx-swappiness", "Memória és lemez", "Ritkább lapozás lemezre",
      "Tovább tartja a játékot a memóriában.",
      lambda: [] if van_zram() else sysctl(vm__swappiness=10)(), biz="d"),
    B("lx-zram", "Memória és lemez", "Lapozás hangolása zramhoz",
      "Tömörített memóriánál a bátrabb lapozás a gyorsabb.",
      lambda: sysctl(vm__swappiness=150, vm__page_cluster=0)() if van_zram() else [], biz="d"),
    B("lx-compaction", "Memória és lemez", "Háttér-tömörítés ki",
      "A kernel nem rendezgeti előre a memóriát, ami apró akadást okozhat.",
      sysctl(vm__compaction_proactiveness=0), biz="d"),
    B("lx-thp", "Memória és lemez", "Nagy memórialapok csak kérésre",
      "Csak az a program kap nagy lapokat, amelyik kéri.",
      sysfs("/sys/kernel/mm/transparent_hugepage/enabled", "madvise", "."), gyors=False),
    B("lx-nmi", "Rendszer", "NMI figyelő ki",
      "Kevesebb megszakítás és fogyasztás. Csak kernelhibák kereséséhez kell.",
      sysctl(kernel__nmi_watchdog=0), biz="d"),
    B("lx-ntsync", "Rendszer", "NTSYNC a Wine és Proton alá",
      "Gyorsabb szálkezelés Windowsos játékokhoz. 6.14-es vagy újabb kernel kell.",
      _ntsync, biz="d"),
    B("lx-nofile", "Rendszer", "Több megnyitható fájl",
      "Az esync ezt igényli. Az új rendszereken általában már jó.",
      [{"t": "irat", "ut": "/etc/systemd/system.conf.d/90-khetafps.conf",
        "tartalom": "[Manager]\nDefaultLimitNOFILE=1024:524288\n"}], biz="d", gyors=False,
      ujraindit=True),
    B("lx-governor", "Energia", "Processzor teljesítmény módban",
      "A processzor nem vesz vissza az órajelből.",
      sysfs("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_governor", "performance",
            "scaling_available_governors"), kock=2, biz="d", gyors=False,
      figy="Melegebb gép és több fogyasztás. A Játék mód ugyanezt csak játék közben teszi."),
    B("lx-bbr", "Hálózat", "BBR torlódáskezelés",
      "Egyenletesebb feltöltés és letöltés terhelt vonalon. Az UDP-s játékokra nem hat.",
      _bbr, biz="d", gyors=False),
    B("lx-mtu", "Hálózat", "MTU-felismerés",
      "Segít, ha egyes kapcsolatok indulás után megakadnak.", sysctl(net__ipv4__tcp_mtu_probing=1),
      biz="d", gyors=False),
    B("lx-fstrim", "Szolgáltatások", "Heti SSD-karbantartás",
      "Hetente jelzi az SSD-nek, melyik hely szabad.", egyseg("fstrim.timer", True), biz="d"),
]


def linux_disztro():
    d = {}
    try:
        for s in _lx("etc/os-release").read_text("utf-8").splitlines():
            k, e, v = s.partition("=")
            if e:
                d[k] = v.strip('"')
    except OSError:
        pass
    rokon = f"{d.get('ID', '')} {d.get('ID_LIKE', '')}"
    return d.get("PRETTY_NAME", "Linux"), ("arch" if "arch" in rokon else
                                           "debian" if "debian" in rokon or "ubuntu" in rokon else "")


def elerheto():
    """A gépre illő beállítások; aminek nincs itt célpontja, kimarad."""
    return [b for b in (WIN_BEALLITASOK if WIN else LINUX_BEALLITASOK) if b.muveletek()]


def allapot(b):
    """be / reszben / ki / ismeretlen"""
    try:
        e = [Motor.egyezik(m) for m in b.muveletek()]
    except (OSError, MotorHiba):
        return "ismeretlen"
    return "be" if all(e) else "reszben" if any(e) else "ki"

# ==========================================================================
#  ESZKÖZÖK: játék mód, mérések, ellenőrzés, hálózat, tisztító, indulás
# ==========================================================================
JATEKMOD_KAPCSOLOK = (
    ("figyel", "Induljon el magától, amikor egy játékom fut", "A Játékok oldalon megadott listát figyeli."),
    ("energiasema", "Nagy teljesítményű energiaséma", "A processzor nem vesz vissza."),
    ("hatter", "Háttérprogramok hátrébb sorolása", "A játék előbb kap processzoridőt."),
    ("eco", "Háttérprogramok takarékos módban", "Kevesebb energiát és órajelet kapnak."),
    ("szolgaltatasok", "Háttérszolgáltatások szüneteltetése",
     "Indexelés, előtöltés, telemetria. Rendszergazdai jog kell hozzá."),
    ("idozito", "Pontos időzítő", "A Mérések oldalon kiválasztott értékkel."),
    ("fojto", "Elszabadult háttérprogramok fékezése", "Ami játék közben 15%-nál több processzort visz, háttérbe kerül."),
    ("memoria", "Memória ürítése, ha fogy", "1 GB szabad memória alatt üríti a készenléti gyorsítótárat. "
     "Rendszergazdai jog kell hozzá."),
    ("ebren", "A kijelző ne aludjon el", "Kontrollerrel játszva is ébren marad."))

if WIN:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll")
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.SetProcessInformation.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint]


def takarekos(be):
    """Rejtett ablaknál a program takarékos magokra kerül, és visszaadja a memóriáját a rendszernek."""
    if not WIN:
        return
    a = (ctypes.c_uint32 * 3)(1, 1, 1 if be else 0)      # ProcessPowerThrottling
    k32.SetProcessInformation(ctypes.c_void_p(-1), 4, ctypes.byref(a), ctypes.sizeof(a))
    if be:
        k32.K32EmptyWorkingSet(ctypes.c_void_p(-1))


ALAP = {"jatekok": [], "energiasema": True, "hatter": True, "eco": True, "szolgaltatasok": True,
        "idozito": True, "idozito_ms": 0.5, "ebren": True, "fojto": True, "memoria": False, "bios": [], "ab": None, "figyel": True,
        "nyelv": None, "tema": "rendszer", "meret": "Normál", "talcara": False}


class Beallitasok(dict):
    """A program saját beállításai (játéklista, játék mód kapcsolói)."""

    def __init__(self, ut=BEALLITAS_MAPPA / "beallitasok.json"):
        super().__init__(ALAP, jatekok=[], bios=[])
        self.ut = Path(ut)
        try:
            self.update(json.loads(self.ut.read_text("utf-8")))
        except (OSError, ValueError):
            pass

    def alap(self):
        self.update(ALAP, jatekok=[], bios=[])
        self.ment()

    def ment(self):
        self.ut.parent.mkdir(parents=True, exist_ok=True)
        self.ut.write_text(json.dumps(self, ensure_ascii=False, indent=1), "utf-8")


# --- időzítő --------------------------------------------------------------
def idozito_ker(ms, be=True):
    most = ctypes.c_ulong()
    return ntdll.NtSetTimerResolution(int(ms * 10000), be, ctypes.byref(most)) == 0


def idozito_teszt(ertekek=(0.5, 0.507, 0.75, 1.0), db=400, jelez=lambda s: None):
    """Mennyivel később ébred egy 1 ms-os várakozás. [(ms, átlagos késés, 99%-os késés)]"""
    ki = []
    for ms in ertekek:
        jelez(f"{ms} ms…")
        if not idozito_ker(ms):
            continue
        time.sleep(0.05)
        kes = []
        for _x in range(db):
            t = time.perf_counter()
            k32.Sleep(1)
            kes.append((time.perf_counter() - t) * 1000 - 1)
        idozito_ker(ms, False)
        kes.sort()
        ki.append((ms, st.mean(kes), kes[int(db * .99)]))
    return ki


# --- játék mód ------------------------------------------------------------
SOHA = {  # ezekhez a játék mód nem nyúl
    "system", "registry", "smss.exe", "csrss.exe", "wininit.exe", "winlogon.exe", "services.exe",
    "lsass.exe", "svchost.exe", "dwm.exe", "explorer.exe", "audiodg.exe", "fontdrvhost.exe",
    "msmpeng.exe", "ctfmon.exe", "sihost.exe", "taskmgr.exe", "conhost.exe",
    # csalásvédelem
    "vgc.exe", "vgtray.exe", "easyanticheat.exe", "easyanticheat_eos.exe", "beservice.exe",
    "faceit.exe", "faceitservice.exe", "eaanticheat.gameservice.exe", "steamservice.exe",
    # hang, felvétel
    "discord.exe", "ts3client_win64.exe", "teamspeak.exe", "obs64.exe", "voicemeeter.exe",
    "voicemeeterpro.exe", "steam.exe"}
SZUNETELTETHETO = ["WSearch", "SysMain", "DiagTrack", "MapsBroker", "WerSvc"]


class _EcoAllapot(ctypes.Structure):
    _fields_ = [("ver", ctypes.c_ulong), ("maszk", ctypes.c_ulong), ("allapot", ctypes.c_ulong)]


def eco(pid, be):
    """Windows takarékos végrehajtás (EcoQoS) egy folyamatra."""
    h = k32.OpenProcess(0x0200, False, pid)
    if not h:
        return False
    s = _EcoAllapot(1, 1 if be else 0, 1 if be else 0)
    jo = k32.SetProcessInformation(h, 4, ctypes.byref(s), ctypes.sizeof(s))
    k32.CloseHandle(h)
    return bool(jo)


class JatekMod:
    """Ideiglenes: minden változást állapotfájlba ír, és kilépéskor visszaállít."""

    def __init__(self, beall, allapot_ut=BEALLITAS_MAPPA / "jatekmod.json"):
        self.b, self.ut = beall, Path(allapot_ut)
        self.aktiv = False
        self.a = {}
        self.zar = threading.RLock()

    def _ir(self):
        self.ut.parent.mkdir(parents=True, exist_ok=True)
        self.ut.write_text(json.dumps(self.a), "utf-8")

    def futo_jatek(self):
        keres = {j.lower() for j in self.b["jatekok"]}
        if not keres:
            return None
        nevek = {Path(j).name for j in keres}
        for p in psutil.process_iter(["name"]):
            if (p.info["name"] or "").lower() in nevek:
                try:
                    if p.exe().lower() in keres:
                        return p.info["name"]
                except psutil.Error:
                    pass
        return None

    def _hatter(self):
        """A felhasználó saját háttérfolyamatai, a játék és rokonai nélkül."""
        en = psutil.Process()
        user, win = en.username(), os.environ["SystemRoot"].lower()
        kihagy = {en.pid, *(p.pid for p in en.parents())}
        jatekok = {Path(j).name.lower() for j in self.b["jatekok"]}
        for p in psutil.process_iter(["name", "pid"]):
            n = (p.info["name"] or "").lower()
            if n in SOHA or n in jatekok or p.info["pid"] in kihagy:
                continue
            try:
                if p.username() == user and not p.exe().lower().startswith(win):
                    yield p
            except (psutil.Error, OSError):
                continue

    def be(self):
        with self.zar:
            if self.aktiv:
                return []
            self.vissza_ha_maradt()
            self.a = {"terv": None, "foly": [], "szolg": []}
            self.cpu, self.fekezett = {}, set()
            tett = []
            if not WIN:
                return self._linux_be()
            if self.b["energiasema"]:
                regi = aktiv_terv()
                _x, lista = futtat(["powercfg", "/list"])
                cel = next((g for g in (TERV_GUID, NAGY_TELJ_GUID)
                            if g in lista.lower()), None)
                if cel and regi and regi != cel:
                    self.a["terv"] = regi
                    self._ir()
                    if futtat(["powercfg", "/setactive", cel])[0] == 0:
                        tett.append(_("Nagy teljesítményű energiaséma"))
            if self.b["szolgaltatasok"] and rendszergazda():
                for n in SZUNETELTETHETO:
                    try:
                        if psutil.win_service_get(n).status() != "running":
                            continue
                    except psutil.Error:
                        continue
                    self.a["szolg"].append(n)
                    self._ir()
                    if futtat(["net", "stop", n, "/y"], 30)[0]:
                        self.a["szolg"].remove(n)
                if self.a["szolg"]:
                    tett.append(_("{n} szolgáltatás szünetel", n=len(self.a["szolg"])))
            if self.b["hatter"] or self.b["eco"]:
                db = 0
                for p in list(self._hatter()):
                    try:
                        regi = int(p.nice())
                        halk = self.b["hatter"] and regi == psutil.NORMAL_PRIORITY_CLASS
                        if not halk and not self.b["eco"]:
                            continue
                        self.a["foly"].append([p.pid, p.create_time(), regi])
                        self._ir()
                        if halk:
                            p.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
                        if self.b["eco"]:
                            eco(p.pid, True)
                        db += 1
                    except (psutil.Error, OSError):
                        continue
                tett.append(_("{n} háttérprogram visszafogva", n=db))
            if self.b["idozito"] and idozito_ker(self.b["idozito_ms"]):
                r = reg_olvas("HKLM", CCS + r"\Control\Session Manager\kernel",
                                    "GlobalTimerResolutionRequests")
                tett.append(_("Időzítő: {n} ms", n=self.b["idozito_ms"]) if r and r[0] == 1 else
                            _("Időzítő kérve, de a játékra csak a „Pontos időzítő minden programnak” "
                              "beállítással hat"))
            if self.b["ebren"]:
                k32.SetThreadExecutionState(0x80000003)
                tett.append(_("A kijelző ébren marad"))
            self._ir()
            self.aktiv = True
            return tett

    def oriz(self):
        """Játék közben tízmásodpercenként: elszabadult programok és fogyó memória."""
        if not self.aktiv or not WIN:
            return
        with self.zar:
            if self.b["memoria"] and rendszergazda() and szabad_memoria() < 2**30:
                memoria_urit()
            if not self.b["fojto"]:
                return
            regiek = {pid for pid, _i, _r in self.a.get("foly", [])}
            for p in list(self._hatter()):
                try:
                    most = (time.monotonic(), sum(p.cpu_times()[:2]))
                    volt, self.cpu[p.pid] = self.cpu.get(p.pid), most
                    if not volt or most[0] - volt[0] < 1 or p.pid in self.fekezett:
                        continue
                    if (most[1] - volt[1]) / (most[0] - volt[0]) / (os.cpu_count() or 1) < .15:
                        continue
                    if p.pid not in regiek:
                        self.a["foly"].append([p.pid, p.create_time(), int(p.nice())])
                        self._ir()
                    p.nice(psutil.IDLE_PRIORITY_CLASS)
                    self.fekezett.add(p.pid)
                except (psutil.Error, OSError):
                    continue

    def _linux_be(self):
        tett, self.foly = [], []
        if self.b["energiasema"] and shutil.which("powerprofilesctl"):
            _x, regi = futtat(["powerprofilesctl", "get"], 10)
            if regi.strip() in ("balanced", "power-saver"):
                self.a["terv"] = regi.strip()
                self._ir()
                if futtat(["powerprofilesctl", "set", "performance"], 10)[0] == 0:
                    tett.append(_("Nagy teljesítményű energiaséma"))
        for kell, par, sz in (
                (self.b["energiasema"], ["gamemoded", "-r"], _("GameMode bekapcsolva")),
                (self.b["ebren"], ["systemd-inhibit", "--what=idle:sleep", "--who=KhetaFPS", "--why=game",
                                   "sleep", "infinity"], _("A kijelző ébren marad"))):
            if kell and shutil.which(par[0]):
                self.foly.append(subprocess.Popen(par, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                                  stderr=subprocess.DEVNULL))
                tett.append(sz)
        self.aktiv = True
        return tett or [_("Telepítsd a gamemode csomagot, hogy legyen hatása.")]

    def ki(self):
        with self.zar:
            if self.aktiv and not WIN:
                for f in self.foly:
                    f.terminate()
                    f.wait(5)
            elif self.aktiv:
                idozito_ker(self.b["idozito_ms"], False)
                k32.SetThreadExecutionState(0x80000000)
            self.aktiv = False
            return self.vissza_ha_maradt()

    def vissza_ha_maradt(self):
        """Összeomlás után is ez állít vissza. Visszaadja, ami nem sikerült."""
        try:
            a = json.loads(self.ut.read_text("utf-8"))
        except (OSError, ValueError):
            return []
        hibak = []
        if not WIN:
            if a.get("terv") and futtat(["powerprofilesctl", "set", a["terv"]], 10)[0]:
                return [_("energiaséma")]
            self.ut.unlink(missing_ok=True)
            return []
        if a.get("terv") and futtat(["powercfg", "/setactive", a["terv"]])[0]:
            hibak.append(_("energiaséma"))
        for n in set(a.get("szolg", [])) & set(SZUNETELTETHETO):
            kod, _x = futtat(["net", "start", n], 60)
            try:
                if kod and psutil.win_service_get(n).status() not in ("running", "start_pending"):
                    hibak.append(n)
            except psutil.Error:
                pass
        for pid, ido, regi in a.get("foly", []):
            try:
                p = psutil.Process(pid)
                if abs(p.create_time() - ido) < 1:
                    p.nice(regi)
                    eco(pid, False)
            except (psutil.Error, OSError):
                pass
        if not hibak:
            self.ut.unlink(missing_ok=True)
        return hibak


# --- FPS-mérés és A/B teszt -----------------------------------------------
def presentmon():
    """A PresentMon helye, vagy None."""
    f = ADATMAPPA / "PresentMon.exe"       # ide csak rendszergazda írhat
    return f if f.is_file() else None


def kepkocka_idok(csv_szoveg):
    """Képkockaidők ezredmásodpercben (PresentMon 1.x és 2.x)."""
    sorok = csv_sorok(csv_szoveg)
    if not sorok:
        return []
    fej = {n.lower(): n for n in sorok[0] if n}
    oszlop = next((fej[n] for n in ("frametime", "msbetweenpresents") if n in fej), None)
    if not oszlop:
        raise MotorHiba(_("Ebben a fájlban nincs képkockaidő."))
    ki = []
    for s in sorok:
        try:
            v = float(s[oszlop])
        except (TypeError, ValueError):
            continue
        if v > 0:
            ki.append(v)
    return ki


def fps_osszegzes(idok):
    """Átlag, 1% low, 0.1% low (a leglassabb képkockák átlagából) és akadások."""
    if len(idok) < 100:
        raise MotorHiba(_("Túl kevés képkocka. Futott és mozgott a játék mérés közben?"))
    lassu = sorted(idok, reverse=True)

    def low(resz):
        return 1000 / st.mean(lassu[:max(1, int(len(lassu) * resz))])
    med = st.median(idok)
    return {"fps": 1000 / st.mean(idok), "low1": low(.01), "low01": low(.001),
            "akadas": sum(i > max(2.5 * med, med + 8) for i in idok), "kocka": len(idok)}


def fps_mer(folyamat, mp=40):
    pm = presentmon()
    if not pm:
        raise MotorHiba(_("A méréshez az Intel ingyenes PresentMon programja kell. "
                          "Töltsd le, majd válaszd ki a fájlt."))
    if not rendszergazda():
        raise MotorHiba(_("Ehhez rendszergazdaként kell futtatni a programot."))
    ki = BEALLITAS_MAPPA / f"meres-{secrets.token_hex(4)}.csv"
    ki.parent.mkdir(parents=True, exist_ok=True)
    kod, szoveg = futtat([str(pm), "--process_name", folyamat, "--output_file", str(ki), "--timed",
                          str(mp), "--terminate_after_timed", "--stop_existing_session"], mp + 30)
    try:
        if not ki.exists():
            raise MotorHiba(_("{p} hibát adott: {h}", p="PresentMon", h=f"{kod} {szoveg[:200]}"))
        return fps_osszegzes(kepkocka_idok(ki.read_text("utf-8-sig")))
    finally:
        ki.unlink(missing_ok=True)


def mann_whitney(a, b):
    """Pontos kétoldali p érték, kis mintákra."""
    def u(x, y):
        return sum((i > j) + .5 * (i == j) for i in x for j in y)
    kozep, minden = len(a) * len(b) / 2, a + b
    elteres = abs(u(a, b) - kozep)
    ossz = talal = 0
    for ix in itertools.combinations(range(len(minden)), len(a)):
        x = [minden[i] for i in ix]
        y = [minden[i] for i in range(len(minden)) if i not in ix]
        ossz += 1
        talal += abs(u(x, y) - kozep) >= elteres - 1e-9
    return talal / ossz


def ab_ertekel(elotte, utana, zaj=0.02):
    """Futások összevetése. Dönt az átlag FPS és az 1% low."""
    if min(len(elotte), len(utana)) < 4:
        return {"dontes": "keves", "szoveg": "Legalább 4 futás kell előtte és utána is."}
    ki, jelek = {}, []
    for k in ("fps", "low1"):
        a, b = [f[k] for f in elotte], [f[k] for f in utana]
        valt = st.median(b) / st.median(a) - 1
        p = mann_whitney(a, b)
        ki[k] = {"elotte": st.median(a), "utana": st.median(b), "valtozas": valt, "p": p}
        jelek.append(0 if p > .05 or abs(valt) < zaj else 1 if valt > 0 else -1)
    if 1 in jelek and -1 in jelek:
        ki.update(dontes="vegyes", szoveg="Vegyes: az egyik érték javult, a másik romlott.")
    elif 1 in jelek:
        ki.update(dontes="jobb", szoveg="Jobb lett, és ez több a mérés szórásánál.")
    elif -1 in jelek:
        ki.update(dontes="rosszabb", szoveg="Rosszabb lett. Érdemes visszavonni.")
    else:
        ki.update(dontes="nincs", szoveg="Nincs kimutatható különbség.")
    return ki


# --- gépellenőrzés --------------------------------------------------------
class _DevMode(ctypes.Structure):
    _fields_ = [("nev", ctypes.c_uint16 * 32), ("v", ctypes.c_ushort * 2), ("meret", ctypes.c_ushort),
                ("extra", ctypes.c_ushort), ("mezok", ctypes.c_uint32), ("hely", ctypes.c_int32 * 2),
                ("forgas", ctypes.c_uint32), ("fix", ctypes.c_uint32), ("s", ctypes.c_short * 5),
                ("form", ctypes.c_uint16 * 32), ("lp", ctypes.c_ushort), ("bpp", ctypes.c_uint32),
                ("sz", ctypes.c_uint32), ("m", ctypes.c_uint32), ("fl", ctypes.c_uint32),
                ("hz", ctypes.c_uint32), ("t", ctypes.c_uint32 * 8)]


class _Kijelzo(ctypes.Structure):
    _fields_ = [("cb", ctypes.c_uint32), ("nev", ctypes.c_wchar * 32), ("leiras", ctypes.c_wchar * 128),
                ("fl", ctypes.c_uint32), ("id", ctypes.c_wchar * 128), ("kulcs", ctypes.c_wchar * 128)]


def monitorok():
    """[(név, szélesség, magasság, mostani Hz, legnagyobb Hz ezen a felbontáson)]"""
    ki = []
    if not WIN:
        _x, s = futtat(["xrandr", "--current"], 10)
        for sz, mag, sor in re.findall(r"^\s+(\d+)x(\d+)\S*\s+(.*\*.*)$", s, re.M):
            hz = [float(x) for x in re.findall(r"(\d+\.\d+)", sor)]
            most = re.search(r"(\d+\.\d+)\*", sor)
            if hz and most:
                ki.append(("", int(sz), int(mag), round(float(most[1])), round(max(hz))))
        return ki
    u, i = ctypes.windll.user32, 0
    while True:
        d = _Kijelzo()
        d.cb = ctypes.sizeof(d)
        if not u.EnumDisplayDevicesW(None, i, ctypes.byref(d), 0):
            return ki
        i += 1
        if not d.fl & 1:
            continue
        m = _DevMode()
        m.meret = ctypes.sizeof(m)
        if not u.EnumDisplaySettingsW(d.nev, -1, ctypes.byref(m)):
            continue
        sz, mag, hz, legj, j = m.sz, m.m, m.hz, m.hz, 0
        while u.EnumDisplaySettingsW(d.nev, j, ctypes.byref(m)):
            if (m.sz, m.m) == (sz, mag):
                legj = max(legj, m.hz)
            j += 1
        ki.append((d.nev, sz, mag, hz, legj))


def fps_korlat(hz):
    """Ajánlott FPS-korlát változó képfrissítéshez."""
    return int(hz - hz * hz / 3600)


_PS_GEP = r"""
$o=@{}
$o.ram=@(Get-CimInstance Win32_PhysicalMemory|select Speed,ConfiguredClockSpeed,Capacity,DeviceLocator,PartNumber)
$o.gpu=@(Get-CimInstance Win32_VideoController|select Name,DriverVersion,CurrentRefreshRate,@{n='Datum';e={if($_.DriverDate){$_.DriverDate.ToString('yyyy-MM-dd')}}})
$o.cpu=(Get-CimInstance Win32_Processor|select -First 1).Name.Trim()
$o.alaplap=(Get-CimInstance Win32_BaseBoard).Product
$o.halo=@(Get-NetAdapter -Physical -EA SilentlyContinue|? Status -eq 'Up'|select Name,InterfaceDescription,@{n='Mbit';e={[int64]$_.ReceiveLinkSpeed/1e6}},@{n='Wifi';e={$_.PhysicalMediaType -match '802.11'}})
$t=(Get-Date).AddDays(-30)
function E($f){@(Get-WinEvent -FilterHashtable $f -EA SilentlyContinue).Count}
$o.whea=E @{LogName='System';ProviderName='Microsoft-Windows-WHEA-Logger';StartTime=$t;Level=1,2,3}
$o.tdr=E @{LogName='System';ProviderName='Display';Id=4101;StartTime=$t}
$o.aram=E @{LogName='System';ProviderName='Microsoft-Windows-Kernel-Power';Id=41;StartTime=$t}
$d=Get-CimInstance -Namespace root\Microsoft\Windows\DeviceGuard -ClassName Win32_DeviceGuard -EA SilentlyContinue
$o.vbs=[int]$d.VirtualizationBasedSecurityStatus
$o.lap=@(Get-CimInstance Win32_PageFileUsage).Count
$o.ujraindit=(Test-Path 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\WindowsUpdate\Auto Update\RebootRequired')
$o.smb1=[int]((gp HKLM:\SYSTEM\CurrentControlSet\Services\mrxsmb10 -EA SilentlyContinue).Start)
$o.lemez=@(Get-PhysicalDisk -EA SilentlyContinue|select FriendlyName,@{n='Tipus';e={"$($_.MediaType)"}},@{n='Allapot';e={"$($_.HealthStatus)"}})
$o|ConvertTo-Json -Depth 4 -Compress
"""


def gepadatok():
    if not WIN:
        return linux_gepadatok()
    _k, ki = powershell(_PS_GEP, 180)
    m = re.search(r"\{.*\}", ki, re.S)
    if not m:
        raise MotorHiba(_("A gép adatai nem olvashatók: {h}", h=ki[:200]))
    return json.loads(m[0])


def linux_gepadatok():
    g = {"linux": linux_disztro(), "halo": [], "gpu": []}
    net = GYOKER / "sys/class/net"
    for k in sorted(net.iterdir()) if net.is_dir() else []:
        try:
            if (k / "device").exists() and (k / "operstate").read_text().strip() == "up":
                wifi = (k / "wireless").exists()
                g["halo"].append({"Wifi": wifi, "InterfaceDescription": k.name,
                                  "Mbit": 0 if wifi else int((k / "speed").read_text())})
        except (OSError, ValueError):
            continue
    _k, s = futtat(["lspci"], 10)
    g["gpu"] = [x.split(": ", 1)[1] for x in s.splitlines() if re.search(r"VGA|3D contr|Display contr", x)]
    g["nouveau"] = (GYOKER / "sys/module/nouveau").exists()
    g["csomag"] = {p: bool(shutil.which(p)) for p in ("gamemoded", "mangohud", "vulkaninfo")}
    g["governor"] = _lx_olvas("sys/devices/system/cpu/cpu0/cpufreq/scaling_governor")
    g["kernel"] = os.uname().release if hasattr(os, "uname") else ""
    return g


def gepellenorzes(g=None, mon=None):
    """[(szint, cím, magyarázat)], szint: jo / figyelj / baj / info"""
    g, mon = g or gepadatok(), monitorok() if mon is None else mon
    ki = []

    def ad(szint, cim, sz):
        ki.append((szint, cim, sz))

    ram = [r for r in g.get("ram") or [] if r.get("Capacity")]
    if ram:
        seb = min(r["ConfiguredClockSpeed"] or 0 for r in ram)
        nevl = max(r["Speed"] or 0 for r in ram)
        gb = round(sum(int(r["Capacity"]) for r in ram) / 2**30)
        # A cikkszám gyakran elárulja a gyári sebességet, amit a BIOS nem jelent
        jelzes = [int(x) for r in ram for x in re.findall(
            r"(?<!\d)(2[4-9]\d\d|3[0-9]\d\d|4[0-9]\d\d|[5-8]\d00)(?!\d)", r.get("PartNumber") or "")]
        if seb and nevl > seb + 50:
            ad("baj", _("A memória lassabban jár a névlegesnél"),
               _("{a} MT/s a {b} helyett. Kapcsold be a BIOS-ban az XMP / EXPO profilt.", a=seb, b=nevl))
        elif jelzes and max(jelzes) > seb + 50:
            ad("figyelj", _("A memória talán gyorsabbat is tud"),
               _("Most {a} MT/s, a cikkszám ({c}) {b}-ra utal. Nézd meg a BIOS-ban az XMP / EXPO profilt.",
                 a=seb, b=max(jelzes), c=ram[0]["PartNumber"].strip()))
        else:
            ad("info", _("Memória: {gb} GB, {a} MT/s", gb=gb, a=seb),
               _("Ha a dobozán nagyobb sebesség szerepel, az XMP / EXPO ki van kapcsolva."))
        if len(ram) == 1:
            ad("baj", _("Csak egy memóriamodul van"),
               _("Két egyforma modul kétcsatornás módban jár, ami játékban sokat számít."))
    for _n, sz, mag, hz, legj in mon:
        if legj > hz + 1:
            ad("baj", _("A monitor {a} Hz-en megy, pedig {b} Hz-et tud", a=hz, b=legj),
               _("{r}. Állítsd át a rendszer képernyő-beállításainál.", r=f"{sz}×{mag}"))
        else:
            ad("jo", _("Monitor: {r}, {a} Hz", r=f"{sz}×{mag}", a=hz),
               _("A legnagyobb frissítésen jár. G-Sync / FreeSync mellé ajánlott korlát: {f} FPS.",
                 f=fps_korlat(hz)))
    for h in g.get("halo") or []:
        if h["Wifi"]:
            ad("figyelj", _("Wi-Fi-n vagy"), _("Kábellel egyenletesebb a ping."))
        elif h["Mbit"] < 1000:
            ad("figyelj", _("A hálózati kábel csak {a} Mbit/s", a=round(h["Mbit"])),
               _("Gyakran hibás vagy régi kábel az oka."))
        else:
            ad("jo", _("Kábeles hálózat, {a} Mbit/s", a=round(h["Mbit"])), h["InterfaceDescription"])
    for v in g.get("gpu") or []:
        if isinstance(v, str):
            ad("info", _("Videokártya"), v)
            continue
        kor = None
        if v.get("Datum"):
            kor = (time.time() - time.mktime(time.strptime(v["Datum"], "%Y-%m-%d"))) / 86400
        regi = bool(kor and kor > 270)
        ad("figyelj" if regi else "jo", v["Name"],
           _("Driver: {d}", d=f"{v['DriverVersion']}, {v.get('Datum') or '?'}")
           + (" " + _("Több mint 9 hónapos, érdemes frissíteni.") if regi else ""))
    if "linux" not in g:
        for n, cim, sz in (
                ("whea", _("Hardverhiba"), _("Oka lehet túlhajtás, memória vagy hibás alkatrész.")),
                ("tdr", _("Videodriver-újraindulás"), _("A driver lefagyott és újraindult.")),
                ("aram", _("Váratlan leállás"), _("A gép nem szabályosan állt le."))):
            if g.get(n):
                ad("figyelj", _("{c}: {n} az elmúlt 30 napban", c=cim, n=g[n]), sz)
        if not any(g.get(n) for n in ("whea", "tdr", "aram")):
            ad("jo", _("Nincs hardverhiba az elmúlt 30 napban"), _("A rendszernapló tiszta."))
        ad("info", _("VBS védelem: fut") if g.get("vbs") == 2 else _("VBS védelem: nem fut"),
           _("Néhány százalék FPS-be kerülhet. A program nem kapcsolja ki; a Valorant igényelheti."))
        if not g.get("lap"):
            ad("baj", _("Nincs lapozófájl"), _("Játékok összeomolhatnak nélküle. Állítsd rendszer által kezeltre."))
        if g.get("ujraindit"):
            ad("figyelj", _("Egy frissítés újraindításra vár"), _("Addig a háttérben dolgozhat. Indítsd újra a gépet."))
        if g.get("smb1") in (1, 2, 3):
            ad("figyelj", _("Be van kapcsolva az SMBv1"), _("Elavult és támadható. A Windows-szolgáltatások közt kapcsolható ki."))
        terv = (aktiv_terv() or "").lower()
        if terv == "a1841308-3541-4fab-bc81-f71556f20b4a":
            ad("baj", _("Energiatakarékos séma fut"), _("Visszafogja a processzort. Válassz kiegyensúlyozottat vagy erősebbet."))
        gpu = Gpu().adat()
        if gpu:
            if gpu["bar"] <= 2**29:
                ad("figyelj", _("A Resizable BAR ki van kapcsolva"), _("A BIOS oldalon látod, mit kell átállítani hozzá."))
            else:
                ad("jo", _("A Resizable BAR működik"), f"{gpu['bar'] / 2**30:.0f} GB")
        nap = (time.time() - psutil.boot_time()) / 86400
        if nap > 7:
            ad("info", _("A gép {n} napja nem indult újra", n=int(nap)), _("Játék előtt érdemes újraindítani."))
    else:
        nev, csalad = g["linux"]
        ad("info", nev, _("Kernel: {k}", k=g.get("kernel") or "?"))
        telepit = {"arch": "sudo pacman -S ", "debian": "sudo apt install "}.get(csalad)
        for p, cs, sz in (("gamemoded", "gamemode", _("Játék közben gyorsabb módba teszi a gépet.")),
                          ("mangohud", "mangohud", _("FPS-kijelző és mérés Linuxon.")),
                          ("vulkaninfo", "vulkan-tools", _("A Vulkan ellenőrzéséhez kell."))):
            if not g["csomag"][p]:
                ad("figyelj", _("Hiányzik: {p}", p=cs), sz + (f"  {telepit}{cs}" if telepit else ""))
        if g["nouveau"]:
            ad("baj", _("A nyílt nouveau driver fut"), _("Játékhoz az NVIDIA saját drivere sokkal gyorsabb."))
    for l in g.get("lemez") or []:
        if l["Allapot"] not in ("Healthy", "0"):
            ad("baj", _("Lemezhiba: {n}", n=l["FriendlyName"]), _("Ments róla mindent."))
    for p in psutil.disk_partitions():
        if ("fixed" in p.opts) if WIN else p.mountpoint in ("/", "/home"):
            h = psutil.disk_usage(p.mountpoint)
            if h.percent > 90:
                ad("figyelj", _("Kevés hely: {n}", n=p.mountpoint), _("{n} GB szabad.", n=round(h.free / 2**30)))
    rgb = {"icue.exe": "iCUE", "armourycrate.service.exe": "Armoury Crate", "signalrgb.exe": "SignalRGB",
           "razer synapse 3.exe": "Razer Synapse", "openrgb.exe": "OpenRGB", "openrgb": "OpenRGB",
           "rgbfusion.exe": "RGB Fusion"}
    fut = {rgb[n] for p in psutil.process_iter(["name"]) if (n := (p.info["name"] or "").lower()) in rgb}
    if fut:
        ad("info", _("Fut RGB-program: {n}", n=", ".join(sorted(fut))), _("Akadozásnál próbáld ki nélküle is."))
    a = psutil.sensors_battery()
    if a and not a.power_plugged:
        ad("baj", _("A laptop akkuról megy"), _("Dugd be a töltőt játék előtt."))
    rend = {"baj": 0, "figyelj": 1, "info": 2, "jo": 3}
    return sorted(ki, key=lambda x: rend[x[0]])


# --- tuning: videokártya és memória ---------------------------------------
class _Harom(ctypes.Structure):
    _fields_ = [("a", ctypes.c_ulonglong), ("b", ctypes.c_ulonglong), ("c", ctypes.c_ulonglong)]


# NVML: mi fogja vissza az órajelet
FEK = ((0x4, "Teljesítménykorlát"), (0x80, "Tápellátás"), (0x20, "Hőmérséklet"), (0x40, "Hőmérséklet"),
       (0x8, "Hardveres fék"), (0x1, "Nincs terhelés"))


class Gpu(Homero):
    """Az NVIDIA kártya részletes adatai és teljesítménykorlátja (újraindításkor visszaáll)."""

    def _szam(self, fv, *elo):
        x = ctypes.c_uint()
        try:
            return None if getattr(self.d, fv)(self.h, *elo, ctypes.byref(x)) else x.value
        except AttributeError:
            return None

    def adat(self):
        if not self.h:
            return None
        nev = ctypes.create_string_buffer(96)
        self.d.nvmlDeviceGetName(self.h, nev, 96)
        a, f, mem, bar = ctypes.c_uint(), ctypes.c_uint(), _Harom(), _Harom()
        korlat = self.d.nvmlDeviceGetPowerManagementLimitConstraints(self.h, ctypes.byref(a), ctypes.byref(f)) == 0
        self.d.nvmlDeviceGetMemoryInfo(self.h, ctypes.byref(mem))
        self.d.nvmlDeviceGetBAR1MemoryInfo(self.h, ctypes.byref(bar))
        ok = ctypes.c_ulonglong()
        try:
            self.d.nvmlDeviceGetCurrentClocksThrottleReasons(self.h, ctypes.byref(ok))
        except AttributeError:
            pass
        w = {k: (self._szam(fv) or 0) / 1000 for k, fv in (
            ("fogyaszt", "nvmlDeviceGetPowerUsage"), ("korlat", "nvmlDeviceGetPowerManagementLimit"),
            ("gyari", "nvmlDeviceGetPowerManagementDefaultLimit"))}
        return {"nev": nev.value.decode(errors="replace"), "min": a.value / 1000 if korlat else 0,
                "max": f.value / 1000 if korlat else 0, **w, "ho": self._szam("nvmlDeviceGetTemperature", 0),
                "orajel": self._szam("nvmlDeviceGetClockInfo", 0), "orajel_max": self._szam("nvmlDeviceGetMaxClockInfo", 0),
                "mem": mem.a, "mem_hasznalt": mem.c, "bar": bar.a, "ok": ok.value,
                "terheles": (self.olvas() or (0, 0))[1]}

    def korlatoz(self, watt):
        a = self.adat()
        if not a or not a["min"] <= watt <= a["max"]:
            raise MotorHiba(_("Ezt az értéket a kártya nem engedi."))
        kod = self.d.nvmlDeviceSetPowerManagementLimit(self.h, ctypes.c_uint(int(watt * 1000)))
        if kod:
            raise MotorHiba(_("A driver nem engedte a módosítást (kód: {k}).", k=kod))


def gpu_figyel(gpu, mp=30, jelez=lambda s: None):
    """Mi fogta vissza a kártyát: [(ok, a minták hány %-ában)], és a középértékek."""
    db, mintak = {}, []
    for i in range(mp * 2):
        a = gpu.adat()
        mintak.append(a)
        for nev in {n for bit, n in FEK if a["ok"] & bit}:
            db[nev] = db.get(nev, 0) + 1
        if not i % 2:
            jelez(_("Játssz tovább. Még {n} másodperc.", n=mp - i // 2))
        time.sleep(.5)
    n = len(mintak)
    return {"okok": sorted(((k, 100 * v / n) for k, v in db.items()), key=lambda x: -x[1]),
            **{k: st.mean(m[k] or 0 for m in mintak) for k in ("terheles", "fogyaszt", "ho", "orajel")},
            "korlat": mintak[-1]["korlat"]}


def memoria_urit():
    """A készenléti memória ürítése; a felszabadult bájtok száma."""
    class Luid(ctypes.Structure):
        _fields_ = [("db", ctypes.c_uint), ("also", ctypes.c_uint), ("felso", ctypes.c_int), ("jog", ctypes.c_uint)]
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    tok, l = ctypes.c_void_p(), Luid(1, 0, 0, 2)
    k32.GetCurrentProcess.restype = ctypes.c_void_p
    adv.OpenProcessToken.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p]
    adv.AdjustTokenPrivileges.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint,
                                          ctypes.c_void_p, ctypes.c_void_p]
    if adv.OpenProcessToken(k32.GetCurrentProcess(), 0x28, ctypes.byref(tok)):
        adv.LookupPrivilegeValueW(None, "SeProfileSingleProcessPrivilege", ctypes.byref(l, 4))
        adv.AdjustTokenPrivileges(tok, 0, ctypes.byref(l), 0, None, None)
        k32.CloseHandle(tok)
    elotte = szabad_memoria()
    parancs_ = ctypes.c_int(4)                           # MemoryPurgeStandbyList
    if ntdll.NtSetSystemInformation(80, ctypes.byref(parancs_), 4):
        raise MotorHiba(_("Ehhez rendszergazdaként kell futtatni a programot."))
    return max(0, szabad_memoria() - elotte)


def szabad_memoria():
    """Azonnal kiosztható bájtok, a készenléti gyorsítótár nélkül."""
    if not WIN:
        return psutil.virtual_memory().free
    class Lista(ctypes.Structure):                       # SystemMemoryListInformation
        _fields_ = [(n, ctypes.c_size_t) for n in ("nulla", "szabad", "modositott", "irando", "rossz")] + [
            ("keszenleti", ctypes.c_size_t * 8), ("ujra", ctypes.c_size_t * 8), ("fajl", ctypes.c_size_t)]
    l = Lista()
    if ntdll.NtQuerySystemInformation(80, ctypes.byref(l), ctypes.sizeof(l), None) == 0:
        return (l.nulla + l.szabad) * 4096
    return psutil.virtual_memory().available


def memoria_teszt(mb=1024, korok=2, jelez=lambda s: None):
    """Írás és visszaolvasás négy mintával. (hibás tömbök, másolási sebesség GB/s, vizsgált MB)"""
    memcmp = (ctypes.cdll.msvcrt if WIN else ctypes.CDLL(None)).memcmp
    mb = max(64, min(mb, 8192, int(psutil.virtual_memory().available / 2**20 * .5)))
    tomb, hiba, seb = 2**24, 0, []
    puf = [ctypes.create_string_buffer(tomb) for _x in range(mb // 16)]
    for k in range(korok):
        veletlen = secrets.token_bytes(4096) * (tomb // 4096)
        for i, minta in enumerate((b"\x55" * tomb, b"\xaa" * tomb, b"\0" * tomb, veletlen)):
            jelez(_("Memóriateszt: {n}%", n=round(100 * (k * 4 + i) / (korok * 4))))
            t = time.perf_counter()
            for p in puf:
                ctypes.memmove(p, minta, tomb)
            seb.append(len(puf) * tomb / (time.perf_counter() - t) / 1e9)
            hiba += sum(bool(memcmp(p, minta, ctypes.c_size_t(tomb))) for p in puf)
    return hiba, max(seb), len(puf) * 16


# --- késleltetés ----------------------------------------------------------
def kesleltetes_teszt(mp=10, jelez=lambda s: None):
    """Driverek (DPC, megszakítás) ideje magonként, és a legkésőbbi ébredések ms-ban."""
    allj, kes = threading.Event(), []

    def ebred():
        while not allj.is_set():
            t = time.perf_counter()
            time.sleep(.001)
            kes.append((time.perf_counter() - t) * 1000 - 1)
    psutil.cpu_times_percent(percpu=True)
    s = threading.Thread(target=ebred, daemon=True)
    idozito_ker(.5)
    s.start()
    for i in range(mp):
        jelez(_("Ne indíts most semmit. Még {n} másodperc.", n=mp - i))
        time.sleep(1)
    magok = [(getattr(m, "dpc", 0), getattr(m, "interrupt", 0)) for m in psutil.cpu_times_percent(percpu=True)]
    allj.set()
    s.join(1)
    idozito_ker(.5, False)
    kes.sort()
    return {"magok": magok, "atlag": st.mean(kes), "p99": kes[int(len(kes) * .99)], "max": kes[-1]}


# --- BIOS-tanácsadó: csak olvas ------------------------------------------
BIOS_GYARTO = (("asus", "Del / F2", "DOCP / EXPO"), ("micro-star", "Del", "A-XMP / EXPO"), ("msi", "Del", "A-XMP / EXPO"),
               ("gigabyte", "Del", "XMP / EXPO"), ("asrock", "F2 / Del", "XMP / EXPO"), ("hp", "F10", "XMP"),
               ("dell", "F2", "XMP"), ("lenovo", "F1 / F2", "XMP"), ("acer", "F2", "XMP"))


JEDEC = {1600, 1866, 2133, 2400, 2666, 2933, 3200, 4800, 5200, 5600}   # profil nélküli alapsebességek


def bios_adatok():
    if not WIN:
        d = "sys/class/dmi/id/"
        return {"cpu": next((s.split(":")[1].strip() for s in (_lx_olvas("proc/cpuinfo") or "").splitlines()
                             if s.startswith("model name")), ""),
                "gyarto": _lx_olvas(d + "board_vendor") or "", "lap": _lx_olvas(d + "board_name") or "",
                "bios": _lx_olvas(d + "bios_version") or "", "datum": _lx_olvas(d + "bios_date") or "",
                "uefi": (GYOKER / "sys/firmware/efi").exists(), "biztonsagos": None, "ram": []}
    r = r"HARDWARE\DESCRIPTION\System\BIOS"

    def o(n, ut=r):
        x = reg_olvas("HKLM", ut, n)
        return x[0] if x else ""
    tipus = ctypes.c_int()
    k32.GetFirmwareType(ctypes.byref(tipus))
    _k, ki = powershell("Get-CimInstance Win32_PhysicalMemory|%{'{0}|{1}|{2}|{3}' -f $_.ConfiguredClockSpeed,"
                        "$_.Speed,$_.PartNumber.Trim(),$_.DeviceLocator}")
    return {"cpu": str(o("ProcessorNameString", r"HARDWARE\DESCRIPTION\System\CentralProcessor\0")).strip(),
            "gyarto": o("BaseBoardManufacturer"), "lap": o("BaseBoardProduct"), "bios": o("BIOSVersion"),
            "datum": o("BIOSReleaseDate"), "uefi": tipus.value == 2,
            "biztonsagos": o("UEFISecureBootEnabled", CCS + r"\Control\SecureBoot\State") == 1,
            "ram": [s.split("|") for s in ki.splitlines() if s.count("|") == 3]}


def bios_tanacs(d, gpu=None):
    """(teendők, belépőgomb); egy teendő: (azonosító, csoport, név a BIOS-ban, érték, magyarázat, kész-e)"""
    gy = d["gyarto"].lower()
    gomb, xmp = next(((g, x) for n, g, x in BIOS_GYARTO if n in gy), ("Del / F2", "XMP / EXPO"))
    amd, x3d = "amd" in d["cpu"].lower(), "3d" in d["cpu"].lower()
    seb = [int(r[0]) for r in d["ram"] if r[0].isdigit()]
    bar = None if not gpu else gpu["bar"] > 2**29
    F, K, P = "Több FPS", "Kisebb késés", "Méréssel próbáld ki"
    ki = [("xmp", F, xmp, _("Bekapcsolva"), _("A memória a dobozán lévő sebességen jár. Most {a} MT/s.", a=min(seb))
           if seb else _("A memória a dobozán lévő sebességen jár."), True if seb and min(seb) not in JEDEC else None),
          ("4g", F, "Above 4G Decoding", _("Bekapcsolva"), _("A Resizable BAR-hoz kell."), bar or None),
          ("rebar", F, "Resizable BAR" + (" / SAM" if amd else ""), _("Bekapcsolva"),
           _("A processzor egyben látja a videomemóriát. Néhány játékban 5–10% FPS."), bar),
          ("csm", F, "CSM", _("Kikapcsolva"), _("A Resizable BAR és a Secure Boot csak nélküle működik."), d["uefi"] or None),
          ("boost", F, "PBO / Core Performance Boost" if amd else "Turbo Boost / Enhanced Turbo", _("Bekapcsolva"),
           _("A processzor magasabb órajelre mehet, ha hűvös."), None),
          ("aspm", K, "PCIe ASPM", _("Kikapcsolva"), _("A videokártya és az SSD nem alszik el félúton."), None),
          ("spread", K, "Spread Spectrum", _("Kikapcsolva"), _("Egyenletesebb órajel."), None),
          ("secure", K, "Secure Boot", _("Bekapcsolva"),
           _("Teljesítményre nem hat, de a Valorant és a Battlefield 6 megköveteli."), d["biztonsagos"])]
    if x3d:
        ki.append(("cppc", K, "CPPC Dynamic Preferred Cores", "Auto / Driver",
                   _("Így kerül a játék a nagy gyorsítótáras magokra."), None))
    if not (amd and x3d):
        ki.append(("cstate", P, "Global C-State Control" if amd else "C-States", _("Kikapcsolva"),
                   _("Kisebb ingadozás, de melegebb gép üresjáratban."), None))
    ki += [("smt", P, "SMT" if amd else "Hyper-Threading", _("Kikapcsolva"),
            _("Néhány játékban gyorsabb nélküle, a legtöbben lassabb."), None),
           ("fan", P, "Fan Control", _("Meredekebb görbe"), _("Hűvösebb gép, magasabb órajel, több zaj."), None)]
    if not amd and psutil.cpu_count() not in (psutil.cpu_count(False), 2 * (psutil.cpu_count(False) or 0)):
        ki.append(("ecore", P, "E-Cores", _("Kikapcsolva"), _("Csak akkor, ha egy régi játék rosszul osztja el a magokat."), None))
    return ki, gomb


# --- alkalmazások ---------------------------------------------------------
APPOK = {  # csomagnév: (név, mi vész el vele)
    "Clipchamp.Clipchamp": ("Clipchamp", "Videóvágó"), "Microsoft.BingNews": ("Hírek", ""),
    "Microsoft.BingWeather": ("Időjárás", ""), "Microsoft.BingSearch": ("Bing keresés", ""),
    "Microsoft.GetHelp": ("Segítség kérése", ""), "Microsoft.Getstarted": ("Tippek", ""),
    "Microsoft.MicrosoftOfficeHub": ("Microsoft 365", "Az Office programok maradnak"),
    "Microsoft.MicrosoftSolitaireCollection": ("Solitaire", ""), "Microsoft.People": ("Kapcsolatok", ""),
    "Microsoft.Todos": ("To Do", "Teendőlista"), "Microsoft.PowerAutomateDesktop": ("Power Automate", "Automatizáló"),
    "Microsoft.WindowsFeedbackHub": ("Visszajelzés", ""), "Microsoft.WindowsMaps": ("Térképek", ""),
    "Microsoft.YourPhone": ("Telefonkapcsolat", "Telefon összekötése a géppel"),
    "Microsoft.ZuneMusic": ("Médialejátszó", "Zene és videó lejátszása"), "Microsoft.ZuneVideo": ("Filmek és TV", ""),
    "Microsoft.MixedReality.Portal": ("Vegyes valóság portál", ""), "Microsoft.SkypeApp": ("Skype", ""),
    "Microsoft.MicrosoftStickyNotes": ("Cetlik", "A cetlijeid is"), "Microsoft.Copilot": ("Copilot", ""),
    "Microsoft.OutlookForWindows": ("Outlook (új)", "Levelezés"), "MSTeams": ("Teams", ""),
    "microsoft.windowscommunicationsapps": ("Posta és Naptár", "Levelezés"),
    "Microsoft.Windows.DevHome": ("Dev Home", ""), "MicrosoftCorporationII.QuickAssist": ("Gyorssegély", "Távoli segítség"),
    "Microsoft.WindowsAlarms": ("Óra", "Ébresztő és időzítő"), "Microsoft.WindowsSoundRecorder": ("Hangrögzítő", ""),
    "Microsoft.StartExperiencesApp": ("Start-ajánlások", "Widgetek"), "Microsoft.549981C3F5F10": ("Cortana", ""),
    "Microsoft.XboxGamingOverlay": ("Xbox Game Bar", "Felvétel és a Win+G"),
    "Microsoft.GamingApp": ("Xbox", "Game Pass")}


NEM_FORDUL = {"Clipchamp", "Microsoft 365", "Solitaire", "To Do", "Power Automate", "Skype", "Copilot", "Teams", "Dev Home",
              "Cortana", "Xbox Game Bar", "Xbox"}                # márkanevek


def app_lista():
    """A gépen lévő, eltávolítható beépített appok: [(csomag, családnév, név, mi vész el)]"""
    _k, ki = powershell("Get-AppxPackage|?{!$_.NonRemovable}|%{$_.Name+'|'+$_.PackageFamilyName}")
    d = dict(s.split("|", 1) for s in ki.splitlines() if s.count("|") == 1)
    return [(n, d[n], *APPOK[n]) for n in APPOK if n in d]


def app_torol(csomag):
    if csomag not in APPOK:
        raise MotorHiba(csomag)
    _k, ki = powershell(f"Get-AppxPackage -Name '{csomag}'|Remove-AppxPackage;"
                        f"if(Get-AppxPackage -Name '{csomag}'){{'MARADT'}}", 180)
    if "MARADT" in ki:
        raise MotorHiba(_("Nem sikerült eltávolítani: {n}", n=_(APPOK[csomag][0])))


# --- más programok háttérszolgáltatásai és feladatai ----------------------
VEDETT = re.compile(r"anticheat|vgc|battleye|beservice|faceit|defend|security|firewall|antivir|eset|avast|avg|kasper|"
                    r"bitdefender|malware|norton|mcafee|audio|realtek|display|nvcontainer|amd external|vpn|tailscale|"
                    r"wireguard|khetafps|docker|backup", re.I)


def hatterszolgaltatasok():
    """Nem a Windowshoz tartozó, magától induló szolgáltatások és feladatok, terheléssel."""
    ki, win = [], os.environ["SystemRoot"].lower()
    for s in psutil.win_service_iter():
        try:
            i = s.as_dict()
        except (psutil.Error, OSError):
            continue
        ut = (i.get("binpath") or "").lower().replace('"', "")
        if not ut or ut.startswith((win, "\\systemroot")) or i.get("start_type") != "automatic":
            continue
        cpu = mem = 0
        if i.get("pid"):
            try:
                p = psutil.Process(i["pid"])
                mem, cpu = p.memory_info().rss, sum(p.cpu_times()[:2])
            except (psutil.Error, OSError):
                pass
        pont = 1 + (mem > 30 * 2**20) + (mem > 100 * 2**20) + (cpu > 30) + (cpu > 300)
        ki.append({"tipus": "sz", "kulcs": i["name"], "nev": i["display_name"], "mem": mem, "pont": pont,
                   "vedett": bool(VEDETT.search(f"{i['name']} {i['display_name']} {ut}"))})
    Feladatok.allapot is None and Feladatok.betolt()
    for n in Feladatok.allapot:
        if not n.startswith("\\microsoft\\") and Feladatok.engedelyezett(n):
            ki.append({"tipus": "f", "kulcs": Feladatok.nevek[n], "mem": 0, "pont": 1,
                       "nev": re.sub(r"[-_]?(\{[-\w]+\}|S-1-5-[-\d]+)", "", Feladatok.nevek[n]).strip("\\"), "vedett": bool(VEDETT.search(n))})
    return sorted(ki, key=lambda x: (x["tipus"] != "sz", -x["pont"], x["nev"].lower()))


def hatter_beallitas(h):
    """Kézi indításra állítás (szolgáltatás) vagy letiltás (feladat); visszavonható."""
    muv = ({"t": "feladat", "nev": h["kulcs"]} if h["tipus"] == "f" else
           hklm(rf"{CCS}\Services\{h['kulcs']}", "Start", 3))
    return Beallitas(f"hatter-{h['tipus']}-{h['kulcs']}", "Indulás", h["nev"], "", [muv])


# --- régiók ---------------------------------------------------------------
REGIOK = {"Frankfurt": "eu-central-1", "Stockholm": "eu-north-1", "London": "eu-west-2", "Párizs": "eu-west-3",
          "Milánó": "eu-south-1", "Virginia": "us-east-1", "Oregon": "us-west-2", "São Paulo": "sa-east-1",
          "Bahrein": "me-south-1", "Szingapúr": "ap-southeast-1", "Tokió": "ap-northeast-1", "Sydney": "ap-southeast-2"}


def regio_ido(kod, db=4):
    """Kapcsolódási idő ms-ban egy nyilvános felhőrégióhoz; a legkisebb, None ha nem felel."""
    ki = []
    try:
        cim = socket.getaddrinfo(f"dynamodb.{kod}.amazonaws.com", 443, socket.AF_INET, socket.SOCK_STREAM)[0][4]
        for _x in range(db):
            t = time.perf_counter()
            with socket.create_connection(cim, 2):
                ki.append((time.perf_counter() - t) * 1000)
    except OSError:
        pass
    return min(ki) if ki else None


# --- hálózat --------------------------------------------------------------
def ping(cim, db=20):
    """(átlag, ingadozás, veszteség %) a rendszer pingjével; None ha nem felel."""
    par = (["ping", "-4", "-n", str(db), "-w", "1000", cim] if WIN else
           ["ping", "-4", "-c", str(db), "-W", "1", cim])
    _k, ki = futtat(par, db * 2 + 10)
    idok = [float(x) for x in re.findall(
        r"[=<]\s*(\d+)\s*ms\s+TTL" if WIN else r"time[=<]([\d.]+)\s*ms", ki, re.I)]
    if not idok:
        return None
    ing = st.mean(abs(a - b) for a, b in zip(idok, idok[1:])) if len(idok) > 1 else 0
    return st.mean(idok), ing, 100 * (1 - len(idok) / db)


def mtu(cim="1.1.1.1"):
    """A legnagyobb darabolás nélkül átmenő csomag."""
    def atmegy(m):
        _k, ki = futtat(["ping", "-4", "-n", "1", "-w", "1000", "-f", "-l", str(m - 28), cim] if WIN else
                        ["ping", "-4", "-c", "1", "-W", "1", "-M", "do", "-s", str(m - 28), cim], 5)
        return bool(re.search(r"ttl=", ki, re.I))
    if not atmegy(1200):
        return None
    a, f = 1200, 1500
    while a < f:
        k = (a + f + 1) // 2
        a, f = (k, f) if atmegy(k) else (a, k - 1)
    return a


def ping_terhelve(cim="1.1.1.1"):
    """Ping letöltés közben (bufferbloat) és a letöltés sebessége Mbit/s-ben."""
    allj, bajt = threading.Event(), [0]

    def tolt():
        while not allj.is_set():
            try:
                import urllib.request                  # csak itt kell, induláskor ne terheljen
                k = urllib.request.Request("https://speed.cloudflare.com/__down?bytes=100000000",
                                           headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(k, timeout=10) as v:
                    while not allj.is_set() and (d := v.read(65536)):
                        bajt[0] += len(d)
            except OSError:
                allj.wait(1)
    szalak = [threading.Thread(target=tolt, daemon=True) for _x in range(4)]
    for s in szalak:
        s.start()
    time.sleep(2)
    t, b0 = time.time(), bajt[0]
    p = ping(cim, 10)
    seb = (bajt[0] - b0) * 8 / (time.time() - t) / 1e6
    allj.set()
    return p, seb


DNS = {"Cloudflare": "1.1.1.1", "Google": "8.8.8.8", "Quad9": "9.9.9.9", "OpenDNS": "208.67.222.222"}


def dns_ido(szerver, nevek=("steampowered.com", "epicgames.com", "discord.com", "wikipedia.org")):
    """Középső válaszidő ms-ban, None ha nem felel."""
    ki = []
    for nev in nevek * 2:
        az = secrets.randbelow(65536)
        k = struct.pack(">6H", az, 0x100, 1, 0, 0, 0)
        k += b"".join(bytes([len(r)]) + r.encode() for r in nev.split(".")) + b"\0\0\1\0\1"
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(1)
            try:
                s.connect((szerver, 53))
                t = time.perf_counter()
                s.send(k)
                if s.recv(2048)[:2] == k[:2]:
                    ki.append((time.perf_counter() - t) * 1000)
            except OSError:
                pass
    return st.median(ki) if ki else None


def tisztito_helyek():
    if WIN:
        h, r = Path(os.environ["LOCALAPPDATA"]), Path(os.environ["APPDATA"])
        w = Path(os.environ["SystemRoot"])
        ki = {
            "Ideiglenes fájlok": [Path(os.environ["TEMP"]), w / "Temp"],
            "DirectX shader-gyorsítótár": [h / "D3DSCache"],
            "NVIDIA shader-gyorsítótár": [h / r"NVIDIA\DXCache", h / r"NVIDIA\GLCache",
                                          h.parent / r"LocalLow\NVIDIA\PerDriverVersion\DXCache"],
            "AMD és Intel shader-gyorsítótár": [h / r"AMD\DxCache", h / r"AMD\DxcCache", h.parent / r"LocalLow\Intel\ShaderCache"],
            "Epic böngésző-gyorsítótár": [p for p in (h / r"EpicGamesLauncher\Saved").glob("webcache*")],
            "Összeomlási fájlok": [h / "CrashDumps", w / "Minidump"],
            "Discord-gyorsítótár": [r / rf"discord\{m}" for m in ("Cache", "Code Cache", "GPUCache")],
            "Steam böngésző-gyorsítótár": [h / r"Steam\htmlcache\Cache", h / r"Steam\htmlcache\Default\Cache"]}
    else:
        c, k = Path.home() / ".cache", Path.home() / ".config"
        ki = {
            "Mesa shader-gyorsítótár": [c / "mesa_shader_cache", c / "mesa_shader_cache_db", c / "radv_builtin_shaders"],
            "NVIDIA shader-gyorsítótár": [c / "nvidia/GLCache"],
            "Bélyegképek": [c / "thumbnails"],
            "Discord-gyorsítótár": [k / f"discord/{m}" for m in ("Cache", "Code Cache", "GPUCache")]}
    return {n: [m for m in l if m.is_dir()] for n, l in ki.items() if any(m.is_dir() for m in l)}


# --- MangoHud, CapFrameX, PresentMon naplók -------------------------------
def fps_fajlbol(ut):
    """Összegzés egy elmentett mérésből; a formátumot a fejlécből ismeri fel."""
    sorok = Path(ut).read_text("utf-8-sig", errors="replace").splitlines()
    for i, s in enumerate(sorok):
        fej = [x.strip().lower() for x in s.split(",")]
        if "fps" in fej and "frametime" in fej:                          # MangoHud
            f, t, ki = fej.index("fps"), fej.index("frametime"), []
            for sor in sorok[i + 1:]:
                m = sor.split(",")
                try:
                    fps, ido = float(m[f]), float(m[t])
                except (ValueError, IndexError):
                    continue
                if ido > 0:
                    ki.append(ido / 1000 if fps * ido > 50_000 else ido)  # régen mikroszekundum volt
            return fps_osszegzes(ki)
        if "msbetweenpresents" in fej or "frametime" in fej:
            return fps_osszegzes(kepkocka_idok("\n".join(sorok[i:])))
    raise MotorHiba(_("Ebben a fájlban nincs képkockaidő."))


# --- indítólista Linuxon --------------------------------------------------
def linux_inditolista():
    ki = []
    for f in sorted((Path.home() / ".config/autostart").glob("*.desktop")):
        s = f.read_text("utf-8", errors="replace")
        nev = re.search(r"^Name=(.*)$", s, re.M)
        ki.append({"nev": nev[1] if nev else f.stem, "ut": str(f),
                   "be": not re.search(r"^Hidden=true\s*$", s, re.M | re.I)})
    return ki


def linux_indito_valt(ut, be):
    f = Path(ut)
    s = re.sub(r"^Hidden=.*\n?", "", f.read_text("utf-8"), flags=re.M)
    if not be:
        s = re.sub(r"^\[Desktop Entry\]\s*$", "[Desktop Entry]\nHidden=true", s, count=1, flags=re.M)
    f.write_text(s, "utf-8", newline="\n")


# --- profilok -------------------------------------------------------------
PROFILOK = {
    "Kiegyensúlyozott": "Az ajánlott, jól visszavonható beállítások. Ezzel kezdd.",
    "Verseny": "Az ajánlottak mellé kis késleltetés, több fogyasztásért.",
    "Csendes": "Csak reklám, telemetria és háttérmunka ki. Laptopra is jó."}
_VERSENY = {"idozito-globalis", "nagle", "kartya-ebresztes", "sz-kereses", "ertesites-ki", "terv",
            "lx-governor", "lx-thp"}
_CSENDES = {"Adatvédelem", "AI és reklám", "Böngészők", "Szolgáltatások", "Tálca és Intéző"}


def profil(nev, lista):
    """A profilhoz tartozó beállítások azonosítói."""
    akku = psutil.sensors_battery() is not None
    if nev == "Csendes":
        return {b.az for b in lista if b.gyors and b.terulet in _CSENDES}
    ki = {b.az for b in lista if b.gyors or nev == "Verseny" and b.az in _VERSENY}
    return ki - ({"terv", "nv-energia", "lx-governor"} if akku else set())


def _fajlok(mappa, kor_mp=3600):
    """Fájlok, amelyekhez legalább egy órája nem nyúltak. Hivatkozásokba nem lép be."""
    hatar = time.time() - kor_mp
    for gy, mappak, nevek in os.walk(mappa, followlinks=False):
        mappak[:] = [m for m in mappak if not WIN or not os.path.isjunction(os.path.join(gy, m))]
        for n in nevek:
            ut = os.path.join(gy, n)
            try:
                s = os.lstat(ut)
            except OSError:
                continue
            if max(s.st_mtime, s.st_ctime) < hatar:
                yield ut, s.st_size


def tisztito_meret(mappak):
    return sum(m for ma in mappak for _x, m in _fajlok(ma))


def tisztit(mappak):
    """(felszabadított bájt, kihagyott fájlok). A használatban lévőket kihagyja."""
    jo = kihagyott = 0
    for ma in mappak:
        for ut, m in list(_fajlok(ma)):
            try:
                os.unlink(ut)
                jo += m
            except OSError:
                kihagyott += 1
    return jo, kihagyott


# --- indítólista ----------------------------------------------------------
_RUN = r"Software\Microsoft\Windows\CurrentVersion\Run"
_ENG = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved"


def inditolista():
    """Bejelentkezéskor induló programok. Kikapcsolásuk ugyanúgy megy, mint a Feladatkezelőben."""
    ki = []

    def ad(gy, eng, nev, parancs):
        e = reg_olvas(gy, f"{_ENG}\\{eng}", nev)
        ki.append({"nev": nev, "parancs": parancs, "be": not (e and e[0] and e[0][0] & 1),
                   "gy": gy, "ut": f"{_ENG}\\{eng}"})
    for gy in ("HKCU", "HKLM"):
        for nev, (p, _x) in reg_ertekek(gy, _RUN).items():
            ad(gy, "Run", nev, str(p))
    for nev, (p, _x) in reg_ertekek("HKLM", _RUN.replace("Software", r"SOFTWARE\WOW6432Node")).items():
        ad("HKLM", "Run32", nev, str(p))
    mappa = r"Microsoft\Windows\Start Menu\Programs\Startup"
    for gy, gyoker in (("HKCU", os.environ["APPDATA"]), ("HKLM", os.environ["ProgramData"])):
        for f in (Path(gyoker) / mappa).glob("*"):
            if f.is_file() and f.name.lower() != "desktop.ini":
                ad(gy, "StartupFolder", f.name, str(f))
    return sorted(ki, key=lambda x: x["nev"].lower())


def indito_beallitas(i):
    """Kikapcsolás a motoron át, hogy visszavonható legyen."""
    return Beallitas(f"indulas-{i['gy']}-{i['ut'][-6:]}-{i['nev']}", "Indulás", f"Indulás ki: {i['nev']}", "",
                         [{"t": "reg", "gy": i["gy"], "ut": i["ut"], "nev": i["nev"],
                           "ertek": b"\x03" + bytes(11), "tip": "bin"}])


def folyamatok(mp=1.0):
    """[(név, darab, CPU %, memória MB)] terhelés szerint."""
    ps = list(psutil.process_iter(["name"]))
    for p in ps:
        try:
            p.cpu_percent()
        except psutil.Error:
            pass
    time.sleep(mp)
    d, mag = {}, psutil.cpu_count()
    for p in ps:
        n = p.info["name"]
        if not n or p.pid == 0:
            continue
        try:
            c, m = p.cpu_percent() / mag, p.memory_info().rss / 2**20
        except psutil.Error:
            continue
        a = d.setdefault(n, [0, 0, 0])
        a[0] += 1
        a[1] += c
        a[2] += m
    return sorted(((n, *a) for n, a in d.items()), key=lambda x: (-round(x[2], 1), -x[3]))

# ==========================================================================
#  SZÖVEGEK: egy sor egy szöveg, a nyelvek a NYELVEK sorrendjében, " | " elválasztóval
# ==========================================================================
SZOVEGEK = r"""
Indulás ki | Startup off | Autostart aus | Inicio desactivado | Démarrage désactivé | Autostart wyłączony | Avvio disattivato | Inicialização desativada | Pornire dezactivată | Spouštění vypnuto | Başlangıç kapalı | Автозапуск отключён | Spúšťanie vypnuté | Автозапуск вимкнено | 已关闭启动
Ebben a fájlban nincs képkockaidő. | This file has no frame times. | Diese Datei enthält keine Bildzeiten. | Este archivo no contiene tiempos de fotograma. | Ce fichier ne contient pas de temps d'image. | Ten plik nie zawiera czasów klatek. | Questo file non contiene tempi dei fotogrammi. | Este arquivo não tem tempos de quadro. | Fișierul nu conține timpi de cadru. | Soubor neobsahuje časy snímků. | Bu dosyada kare süreleri yok. | В этом файле нет времени кадров. | V tomto súbore nie sú časy snímok. | У цьому файлі немає часу кадрів. | 此文件中没有帧时间数据。
{p} hibát adott: {h} | {p} returned an error: {h} | {p} meldet einen Fehler: {h} | {p} devolvió un error: {h} | {p} a renvoyé une erreur : {h} | {p} zwrócił błąd: {h} | {p} ha restituito un errore: {h} | {p} retornou um erro: {h} | {p} a returnat o eroare: {h} | {p} vrátil chybu: {h} | {p} hata verdi: {h} | {p} вернул ошибку: {h} | {p} vrátil chybu: {h} | {p} повернула помилку: {h} | {p} 返回错误：{h}
Nem sikerült megállapítani a felhasználó azonosítóját. | Could not determine the user's ID. | Die Benutzer-ID konnte nicht ermittelt werden. | No se pudo obtener el identificador del usuario. | Impossible de déterminer l'identifiant de l'utilisateur. | Nie udało się ustalić identyfikatora użytkownika. | Impossibile determinare l'ID dell'utente. | Não foi possível obter o ID do usuário. | ID-ul utilizatorului nu a putut fi aflat. | Nepodařilo se zjistit ID uživatele. | Kullanıcı kimliği belirlenemedi. | Не удалось определить ID пользователя. | Nepodarilo sa zistiť ID používateľa. | Не вдалося визначити ID користувача. | 无法确定用户 ID。
A rendszerindítási beállítások csak rendszergazdaként olvashatók. | Boot settings can only be read as administrator. | Starteinstellungen sind nur als Administrator lesbar. | Los ajustes de arranque solo se leen como administrador. | Les réglages de démarrage ne sont lisibles qu'en administrateur. | Ustawienia rozruchu można odczytać tylko jako administrator. | Le impostazioni di avvio si leggono solo come amministratore. | As opções de inicialização só podem ser lidas como administrador. | Setările de pornire pot fi citite doar ca administrator. | Nastavení spouštění lze číst jen jako správce. | Önyükleme ayarları yalnızca yönetici olarak okunabilir. | Параметры загрузки видны только администратору. | Nastavenia štartu sa dajú čítať len ako správca. | Параметри запуску можна прочитати лише з правами адміністратора. | 启动设置只有管理员才能读取。
A beállítás nem található ebben a fájlban: {f} | The setting was not found in this file: {f} | Die Einstellung fehlt in dieser Datei: {f} | No se encontró el ajuste en este archivo: {f} | Réglage introuvable dans ce fichier : {f} | Nie znaleziono ustawienia w tym pliku: {f} | Impostazione non trovata in questo file: {f} | Ajuste não encontrado neste arquivo: {f} | Setarea nu a fost găsită în fișierul: {f} | Nastavení v souboru chybí: {f} | Ayar bu dosyada bulunamadı: {f} | Параметр не найден в файле: {f} | Nastavenie sa v tomto súbore nenašlo: {f} | Параметр не знайдено в цьому файлі: {f} | 此文件中找不到该设置：{f}
NVIDIA driverprofil, hibakód: {k} | NVIDIA driver profile, error code: {k} | NVIDIA-Treiberprofil, Fehlercode: {k} | Perfil del controlador NVIDIA, código de error: {k} | Profil du pilote NVIDIA, code d'erreur : {k} | Profil sterownika NVIDIA, kod błędu: {k} | Profilo del driver NVIDIA, codice di errore: {k} | Perfil do driver NVIDIA, código de erro: {k} | Profilul driverului NVIDIA, cod de eroare: {k} | Profil ovladače NVIDIA, kód chyby: {k} | NVIDIA sürücü profili, hata kodu: {k} | Профиль драйвера NVIDIA, код ошибки: {k} | Profil ovládača NVIDIA, kód chyby: {k} | Профіль драйвера NVIDIA, код помилки: {k} | NVIDIA 驱动配置，错误代码：{k}
Túl kevés képkocka. Futott és mozgott a játék mérés közben? | Too few frames. Was the game running and moving during the test? | Zu wenige Bilder. Lief das Spiel während der Messung? | Muy pocos fotogramas. ¿El juego estaba en marcha durante la medición? | Trop peu d'images. Le jeu tournait-il pendant la mesure ? | Za mało klatek. Czy gra działała podczas pomiaru? | Troppo pochi fotogrammi. Il gioco era attivo durante la misura? | Poucos quadros. O jogo estava rodando durante a medição? | Prea puține cadre. Jocul rula în timpul măsurării? | Příliš málo snímků. Běžela hra během měření? | Çok az kare var. Ölçüm sırasında oyun çalışıyor muydu? | Слишком мало кадров. Игра работала во время замера? | Príliš málo snímok. Bežala hra a hýbalo sa v nej niečo počas merania? | Замало кадрів. Чи працювала гра і чи був у ній рух під час вимірювання? | 帧数太少。测试时游戏是否在运行并有画面变化？
A méréshez az Intel ingyenes PresentMon programja kell. Töltsd le, majd válaszd ki a fájlt. | Measuring needs Intel's free PresentMon. Download it, then choose the file. | Zum Messen wird das kostenlose PresentMon von Intel benötigt. Lade es herunter und wähle die Datei aus. | Para medir hace falta PresentMon, gratuito, de Intel. Descárgalo y elige el archivo. | La mesure nécessite PresentMon, l'outil gratuit d'Intel. Téléchargez-le, puis choisissez le fichier. | Do pomiaru potrzebny jest darmowy PresentMon od Intela. Pobierz go i wskaż plik. | Per misurare serve PresentMon, gratuito, di Intel. Scaricalo e scegli il file. | Para medir é preciso o PresentMon, gratuito, da Intel. Baixe e escolha o arquivo. | Pentru măsurare e nevoie de PresentMon, gratuit, de la Intel. Descarcă-l și alege fișierul. | K měření je potřeba bezplatný PresentMon od Intelu. Stáhni ho a vyber soubor. | Ölçüm için Intel'in ücretsiz PresentMon programı gerekir. İndirip dosyayı seç. | Для замера нужна бесплатная программа PresentMon от Intel. Скачайте её и выберите файл. | Na meranie treba bezplatný PresentMon od Intelu. Stiahni ho a potom vyber súbor. | Для вимірювання потрібна безкоштовна PresentMon від Intel. Завантажте її та виберіть файл. | 测试需要 Intel 的免费工具 PresentMon。请先下载，再选择该文件。
Ehhez rendszergazdaként kell futtatni a programot. | This needs the program to run as administrator. | Dafür muss das Programm als Administrator laufen. | Para esto hay que ejecutar el programa como administrador. | Le programme doit être lancé en administrateur. | Do tego program musi działać jako administrator. | Per questo il programma deve essere avviato come amministratore. | Para isso o programa precisa rodar como administrador. | Pentru asta programul trebuie rulat ca administrator. | K tomu musí program běžet jako správce. | Bunun için program yönetici olarak çalışmalı. | Для этого программу нужно запустить от имени администратора. | Na toto musí program bežať ako správca. | Для цього програму треба запустити від імені адміністратора. | 此操作需要以管理员身份运行程序。
A gép adatai nem olvashatók: {h} | Could not read the PC's details: {h} | PC-Daten konnten nicht gelesen werden: {h} | No se pudieron leer los datos del PC: {h} | Impossible de lire les données du PC : {h} | Nie udało się odczytać danych komputera: {h} | Impossibile leggere i dati del PC: {h} | Não foi possível ler os dados do PC: {h} | Datele PC-ului nu au putut fi citite: {h} | Údaje o PC se nepodařilo načíst: {h} | Bilgisayar bilgileri okunamadı: {h} | Не удалось прочитать данные ПК: {h} | Nepodarilo sa načítať údaje počítača: {h} | Не вдалося прочитати дані комп'ютера: {h} | 无法读取电脑信息：{h}
Néhány százalék FPS-be kerülhet. A program nem kapcsolja ki; a Valorant igényelheti. | It can cost a few percent of FPS. The program does not turn it off; Valorant may need it. | Kann einige Prozent FPS kosten. Das Programm schaltet es nicht ab; Valorant kann es benötigen. | Puede costar un pequeño porcentaje de FPS. El programa no lo desactiva; Valorant puede necesitarlo. | Peut coûter quelques pour cent de FPS. Le programme ne la désactive pas ; Valorant peut l'exiger. | Może kosztować kilka procent FPS. Program jej nie wyłącza; Valorant może jej wymagać. | Può costare qualche punto percentuale di FPS. Il programma non la disattiva; Valorant può richiederla. | Pode custar alguns por cento de FPS. O programa não a desativa; o Valorant pode exigir. | Poate costa câteva procente din FPS. Programul nu o oprește; Valorant o poate cere. | Může stát několik procent FPS. Program ji nevypíná; může ji vyžadovat Valorant. | FPS'in yüzde birkaçına mal olabilir. Program bunu kapatmaz; Valorant isteyebilir. | Может стоить нескольких процентов FPS. Программа её не отключает: она может быть нужна Valorant. | Môže stáť pár percent FPS. Program ju nevypne; Valorant ju môže vyžadovať. | Може коштувати кілька відсотків FPS. Програма його не вимикає; він може бути потрібен Valorant. | 可能损失百分之几的 FPS。程序不会关闭它；Valorant 可能需要它。
Kernel: {k} | Kernel: {k} | Kernel: {k} | Kernel: {k} | Noyau : {k} | Jądro: {k} | Kernel: {k} | Kernel: {k} | Nucleu: {k} | Jádro: {k} | Çekirdek: {k} | Ядро: {k} | Jadro: {k} | Ядро: {k} | 内核：{k}
Fut RGB-program: {n} | RGB software is running: {n} | RGB-Programm läuft: {n} | Hay un programa RGB en marcha: {n} | Logiciel RGB en cours : {n} | Działa program RGB: {n} | Programma RGB in esecuzione: {n} | Programa RGB em execução: {n} | Rulează un program RGB: {n} | Běží program RGB: {n} | RGB programı çalışıyor: {n} | Работает программа RGB: {n} | Beží RGB softvér: {n} | Працює програма RGB: {n} | RGB 软件正在运行：{n}
Akadozásnál próbáld ki nélküle is. | If games stutter, try without it. | Bei Rucklern auch einmal ohne testen. | Si hay tirones, prueba sin él. | En cas de saccades, essayez sans. | Jeśli gra się zacina, spróbuj bez niego. | Se i giochi scattano, prova senza. | Se houver travadinhas, teste sem ele. | Dacă apar sacadări, încearcă fără el. | Pokud se hry sekají, zkus to bez něj. | Oyun takılıyorsa onsuz dene. | Если есть рывки, попробуйте без неё. | Ak sa hry sekajú, skús to bez neho. | Якщо ігри смикаються, спробуйте без неї. | 如果游戏卡顿，请试着关掉它。
A laptop akkuról megy | The laptop is running on battery | Der Laptop läuft im Akkubetrieb | El portátil funciona con batería | Le portable est sur batterie | Laptop działa na baterii | Il portatile è alimentato a batteria | O notebook está na bateria | Laptopul rulează pe baterie | Notebook běží na baterii | Dizüstü pille çalışıyor | Ноутбук работает от батареи | Notebook beží na batériu | Ноутбук працює від батареї | 笔记本正在使用电池
Dugd be a töltőt játék előtt. | Plug in the charger before playing. | Schließe vor dem Spielen das Netzteil an. | Conecta el cargador antes de jugar. | Branchez le chargeur avant de jouer. | Podłącz ładowarkę przed graniem. | Collega l'alimentatore prima di giocare. | Conecte o carregador antes de jogar. | Conectează încărcătorul înainte de joc. | Před hraním připoj nabíječku. | Oynamadan önce şarj aletini tak. | Подключите зарядку перед игрой. | Pred hrou pripoj nabíjačku. | Перед грою підключіть зарядку. | 玩游戏前请接上充电器。
{n} beállítás módosul. Bármelyik visszavonható. | {n} settings will change. Each one can be undone. | {n} Einstellungen werden geändert. Jede lässt sich zurücknehmen. | Se cambiarán {n} ajustes. Todos se pueden deshacer. | {n} réglages vont changer. Chacun peut être annulé. | Zmieni się {n} ustawień. Każde można cofnąć. | {n} impostazioni verranno modificate. Ognuna si può annullare. | {n} ajustes serão alterados. Todos podem ser desfeitos. | Se vor modifica {n} setări. Oricare poate fi anulată. | Změní se nastavení: {n}. Každé lze vrátit. | {n} ayar değişecek. Her biri geri alınabilir. | Будет изменено параметров: {n}. Каждый можно вернуть. | Zmení sa {n} nastavení. Každé sa dá vrátiť. | Буде змінено параметрів: {n}. Кожен можна скасувати. | 将更改 {n} 项设置，每一项都可以撤销。
Előbb indítsd újra a gépet, és erősítsd meg az előző módosításokat. | Restart the PC first and confirm the previous changes. | Starte zuerst den PC neu und bestätige die letzten Änderungen. | Primero reinicia el PC y confirma los cambios anteriores. | Redémarrez d'abord le PC et confirmez les changements précédents. | Najpierw uruchom ponownie komputer i potwierdź poprzednie zmiany. | Prima riavvia il PC e conferma le modifiche precedenti. | Primeiro reinicie o PC e confirme as alterações anteriores. | Repornește întâi PC-ul și confirmă modificările anterioare. | Nejdřív restartuj PC a potvrď předchozí změny. | Önce bilgisayarı yeniden başlat ve önceki değişiklikleri onayla. | Сначала перезагрузите ПК и подтвердите прошлые изменения. | Najprv reštartuj počítač a potvrď predošlé zmeny. | Спершу перезавантажте комп'ютер і підтвердьте попередні зміни. | 请先重启电脑并确认之前的更改。
Visszaállítási pont készítése… | Creating a restore point… | Wiederherstellungspunkt wird erstellt… | Creando un punto de restauración… | Création d'un point de restauration… | Tworzenie punktu przywracania… | Creazione di un punto di ripristino… | Criando um ponto de restauração… | Se creează un punct de restaurare… | Vytváření bodu obnovení… | Geri yükleme noktası oluşturuluyor… | Создание точки восстановления… | Vytvára sa bod obnovenia… | Створення точки відновлення… | 正在创建还原点…
Registry és rendszerindítás mentése… | Backing up the registry and boot settings… | Registry und Starteinstellungen werden gesichert… | Guardando copia del registro y del arranque… | Sauvegarde du registre et du démarrage… | Kopia rejestru i ustawień rozruchu… | Backup del registro e delle impostazioni di avvio… | Fazendo backup do registro e da inicialização… | Se salvează registrul și setările de pornire… | Zálohování registru a nastavení spouštění… | Kayıt defteri ve önyükleme ayarları yedekleniyor… | Сохранение реестра и параметров загрузки… | Zálohujú sa registre a nastavenia štartu… | Збереження реєстру та параметрів запуску… | 正在备份注册表和启动设置…
Automatikus visszavonás élesítése… | Arming the automatic undo… | Automatisches Zurücknehmen wird vorbereitet… | Preparando la reversión automática… | Préparation de l'annulation automatique… | Przygotowanie automatycznego cofania… | Preparazione dell'annullamento automatico… | Preparando a reversão automática… | Se pregătește anularea automată… | Příprava automatického vrácení… | Otomatik geri alma hazırlanıyor… | Подготовка автоматического отката… | Pripravuje sa automatické vrátenie… | Підготовка автоматичного скасування… | 正在准备自动撤销…
A megerősítés csak újraindítás után lehetséges. | You can only confirm after a restart. | Bestätigen geht erst nach einem Neustart. | Solo se puede confirmar después de reiniciar. | La confirmation n'est possible qu'après un redémarrage. | Potwierdzić można dopiero po ponownym uruchomieniu. | Puoi confermare solo dopo un riavvio. | Só é possível confirmar após reiniciar. | Poți confirma doar după repornire. | Potvrdit lze až po restartu. | Yalnızca yeniden başlattıktan sonra onaylanabilir. | Подтвердить можно только после перезагрузки. | Potvrdiť môžeš až po reštarte. | Підтвердити можна лише після перезавантаження. | 重启后才能确认。
Nincs NVIDIA driver. | No NVIDIA driver. | Kein NVIDIA-Treiber. | No hay controlador NVIDIA. | Pas de pilote NVIDIA. | Brak sterownika NVIDIA. | Nessun driver NVIDIA. | Sem driver NVIDIA. | Nu există driver NVIDIA. | Chybí ovladač NVIDIA. | NVIDIA sürücüsü yok. | Нет драйвера NVIDIA. | Chýba ovládač NVIDIA. | Немає драйвера NVIDIA. | 没有 NVIDIA 驱动。
GameMode bekapcsolva | GameMode is on | GameMode ist an | GameMode activado | GameMode activé | GameMode włączony | GameMode è attivo | GameMode ativado | GameMode este pornit | GameMode je zapnutý | GameMode açık | GameMode включён | GameMode je zapnutý | GameMode увімкнено | GameMode 已开启
A kijelző ébren marad | The display stays awake | Der Bildschirm bleibt an | La pantalla no se apaga | L'écran reste allumé | Ekran nie zgaśnie | Lo schermo resta acceso | A tela permanece ligada | Ecranul rămâne aprins | Obrazovka zůstane zapnutá | Ekran açık kalır | Экран не гаснет | Obrazovka zostáva zapnutá | Екран не гасне | 屏幕保持常亮
Telepítsd a gamemode csomagot, hogy legyen hatása. | Install the gamemode package for this to have an effect. | Installiere das Paket gamemode, damit es wirkt. | Instala el paquete gamemode para que tenga efecto. | Installez le paquet gamemode pour que cela ait un effet. | Zainstaluj pakiet gamemode, aby to działało. | Installa il pacchetto gamemode perché abbia effetto. | Instale o pacote gamemode para ter efeito. | Instalează pachetul gamemode ca să aibă efect. | Aby to fungovalo, nainstaluj balíček gamemode. | Etkili olması için gamemode paketini kur. | Чтобы это работало, установите пакет gamemode. | Aby to fungovalo, nainštaluj balík gamemode. | Щоб це діяло, встановіть пакет gamemode. | 要使其生效，请安装 gamemode 软件包。
energiaséma | power plan | Energieplan | plan de energía | mode d'alimentation | plan zasilania | combinazione energetica | plano de energia | plan de alimentare | plán napájení | güç planı | схема питания | plán napájania | схема живлення | 电源计划
A memória lassabban jár a névlegesnél | Memory runs below its rated speed | Der Speicher läuft langsamer als angegeben | La memoria va por debajo de su velocidad nominal | La mémoire tourne sous sa vitesse nominale | Pamięć działa poniżej prędkości znamionowej | La memoria va sotto la velocità nominale | A memória está abaixo da velocidade nominal | Memoria rulează sub viteza nominală | Paměť běží pod jmenovitou rychlostí | Bellek nominal hızının altında çalışıyor | Память работает ниже номинальной скорости | Pamäť beží pod svojou menovitou rýchlosťou | Пам'ять працює повільніше за номінал | 内存低于额定速度运行
{a} MT/s a {b} helyett. Kapcsold be a BIOS-ban az XMP / EXPO profilt. | {a} MT/s instead of {b}. Turn on the XMP / EXPO profile in the BIOS. | {a} MT/s statt {b}. Aktiviere im BIOS das XMP-/EXPO-Profil. | {a} MT/s en vez de {b}. Activa el perfil XMP / EXPO en la BIOS. | {a} MT/s au lieu de {b}. Activez le profil XMP / EXPO dans le BIOS. | {a} MT/s zamiast {b}. Włącz w BIOS-ie profil XMP / EXPO. | {a} MT/s invece di {b}. Attiva il profilo XMP / EXPO nel BIOS. | {a} MT/s em vez de {b}. Ative o perfil XMP / EXPO na BIOS. | {a} MT/s în loc de {b}. Activează profilul XMP / EXPO în BIOS. | {a} MT/s místo {b}. Zapni v BIOSu profil XMP / EXPO. | {b} yerine {a} MT/s. BIOS'ta XMP / EXPO profilini aç. | {a} МТ/с вместо {b}. Включите профиль XMP / EXPO в BIOS. | {a} MT/s namiesto {b}. Zapni v BIOSe profil XMP / EXPO. | {a} МТ/с замість {b}. Увімкніть профіль XMP / EXPO у BIOS. | 当前 {a} MT/s，应为 {b}。请在 BIOS 中开启 XMP / EXPO。
Csak egy memóriamodul van | There is only one memory module | Nur ein Speichermodul vorhanden | Solo hay un módulo de memoria | Une seule barrette de mémoire | Jest tylko jeden moduł pamięci | C'è un solo modulo di memoria | Há só um módulo de memória | Există un singur modul de memorie | Je tu jen jeden paměťový modul | Yalnızca bir bellek modülü var | Установлен только один модуль памяти | Je tu len jeden pamäťový modul | Встановлено лише один модуль пам'яті | 只装了一条内存
Két egyforma modul kétcsatornás módban jár, ami játékban sokat számít. | Two matching modules run in dual channel, which matters a lot in games. | Zwei gleiche Module laufen im Dual-Channel, was in Spielen viel ausmacht. | Dos módulos iguales funcionan en doble canal, y en juegos se nota mucho. | Deux barrettes identiques fonctionnent en double canal, ce qui compte beaucoup en jeu. | Dwa jednakowe moduły działają w trybie dwukanałowym, co w grach dużo daje. | Due moduli uguali lavorano in dual channel, e nei giochi conta molto. | Dois módulos iguais funcionam em dual channel, o que faz muita diferença em jogos. | Două module identice merg în dual channel, ceea ce contează mult în jocuri. | Dva stejné moduly běží v režimu dual channel, což je ve hrách hodně znát. | Eş iki modül çift kanalda çalışır, oyunlarda çok fark eder. | Два одинаковых модуля работают в двухканальном режиме, в играх это заметно. | Dva rovnaké moduly bežia dvojkanálovo, v hrách je to veľký rozdiel. | Два однакові модулі працюють у двоканальному режимі, для ігор це дуже важливо. | 两条相同的内存可组成双通道，对游戏影响很大。
A monitor {a} Hz-en megy, pedig {b} Hz-et tud | The monitor runs at {a} Hz but can do {b} Hz | Der Monitor läuft mit {a} Hz, kann aber {b} Hz | El monitor va a {a} Hz, pero admite {b} Hz | L'écran est à {a} Hz mais peut atteindre {b} Hz | Monitor działa w {a} Hz, a potrafi {b} Hz | Il monitor va a {a} Hz ma arriva a {b} Hz | O monitor está em {a} Hz, mas chega a {b} Hz | Monitorul rulează la {a} Hz, dar poate {b} Hz | Monitor běží na {a} Hz, umí ale {b} Hz | Monitör {a} Hz'de, ama {b} Hz yapabiliyor | Монитор работает на {a} Гц, но может {b} Гц | Monitor beží na {a} Hz, zvládne však {b} Hz | Монітор працює на {a} Гц, хоча може {b} Гц | 显示器运行在 {a} Hz，但支持 {b} Hz
{r}. Állítsd át a rendszer képernyő-beállításainál. | {r}. Change it in the system's display settings. | {r}. Ändere es in den Anzeigeeinstellungen. | {r}. Cámbialo en los ajustes de pantalla del sistema. | {r}. Changez-le dans les paramètres d'affichage. | {r}. Zmień to w ustawieniach ekranu. | {r}. Cambialo nelle impostazioni dello schermo. | {r}. Altere nas configurações de vídeo. | {r}. Schimbă în setările de afișare. | {r}. Změň to v nastavení obrazovky. | {r}. Sistemin ekran ayarlarından değiştir. | {r}. Измените в настройках экрана. | {r}. Zmeníš to v nastaveniach obrazovky systému. | {r}. Змінюється в параметрах екрана системи. | {r}。请在系统显示设置中更改。
Monitor: {r}, {a} Hz | Monitor: {r}, {a} Hz | Monitor: {r}, {a} Hz | Monitor: {r}, {a} Hz | Écran : {r}, {a} Hz | Monitor: {r}, {a} Hz | Monitor: {r}, {a} Hz | Monitor: {r}, {a} Hz | Monitor: {r}, {a} Hz | Monitor: {r}, {a} Hz | Monitör: {r}, {a} Hz | Монитор: {r}, {a} Гц | Monitor: {r}, {a} Hz | Монітор: {r}, {a} Гц | 显示器：{r}，{a} Hz
A legnagyobb frissítésen jár. G-Sync / FreeSync mellé ajánlott korlát: {f} FPS. | It runs at its highest refresh rate. Suggested cap with G-Sync / FreeSync: {f} FPS. | Läuft mit der höchsten Bildrate. Empfohlenes Limit mit G-Sync / FreeSync: {f} FPS. | Va a su máxima frecuencia. Límite recomendado con G-Sync / FreeSync: {f} FPS. | Il est à sa fréquence maximale. Limite conseillée avec G-Sync / FreeSync : {f} FPS. | Działa z najwyższym odświeżaniem. Zalecany limit z G-Sync / FreeSync: {f} FPS. | È alla frequenza massima. Limite consigliato con G-Sync / FreeSync: {f} FPS. | Está na frequência máxima. Limite sugerido com G-Sync / FreeSync: {f} FPS. | Rulează la frecvența maximă. Limită recomandată cu G-Sync / FreeSync: {f} FPS. | Běží na nejvyšší frekvenci. Doporučený limit s G-Sync / FreeSync: {f} FPS. | En yüksek yenileme hızında. G-Sync / FreeSync ile önerilen sınır: {f} FPS. | Работает на максимальной частоте. Лимит с G-Sync / FreeSync: {f} FPS. | Beží na najvyššej frekvencii. Odporúčaný limit s G-Sync / FreeSync: {f} FPS. | Працює на найвищій частоті. Радимо обмеження з G-Sync / FreeSync: {f} FPS. | 已是最高刷新率。使用 G-Sync / FreeSync 时建议上限：{f} FPS。
Wi-Fi-n vagy | You are on Wi-Fi | Du nutzt WLAN | Usas Wi-Fi | Vous êtes en Wi-Fi | Używasz Wi-Fi | Sei connesso in Wi-Fi | Você está no Wi-Fi | Ești pe Wi-Fi | Jsi na Wi-Fi | Wi-Fi kullanıyorsun | Вы подключены по Wi-Fi | Používaš Wi-Fi | Ви у Wi-Fi | 正在使用 Wi-Fi
Kábellel egyenletesebb a ping. | A cable gives a steadier ping. | Mit Kabel ist der Ping gleichmäßiger. | Con cable el ping es más estable. | Un câble donne un ping plus stable. | Z kablem ping jest stabilniejszy. | Con il cavo il ping è più stabile. | Com cabo o ping é mais estável. | Cu cablu, pingul e mai stabil. | S kabelem je ping stabilnější. | Kabloyla ping daha kararlı olur. | По кабелю пинг стабильнее. | Kábel dá stabilnejší ping. | Кабель дає стабільніший пінг. | 网线的延迟更稳定。
Videokártya | Graphics card | Grafikkarte | Tarjeta gráfica | Carte graphique | Karta graficzna | Scheda grafica | Placa de vídeo | Placă video | Grafická karta | Ekran kartı | Видеокарта | Grafická karta | Відеокарта | 显卡
Driver: {d} | Driver: {d} | Treiber: {d} | Controlador: {d} | Pilote : {d} | Sterownik: {d} | Driver: {d} | Driver: {d} | Driver: {d} | Ovladač: {d} | Sürücü: {d} | Драйвер: {d} | Ovládač: {d} | Драйвер: {d} | 驱动：{d}
Hardverhiba | Hardware error | Hardwarefehler | Error de hardware | Erreur matérielle | Błąd sprzętu | Errore hardware | Erro de hardware | Eroare hardware | Chyba hardwaru | Donanım hatası | Ошибка оборудования | Hardvérová chyba | Апаратна помилка | 硬件错误
Oka lehet túlhajtás, memória vagy hibás alkatrész. | It can come from overclocking, memory or a faulty part. | Ursache kann Übertaktung, Speicher oder ein defektes Teil sein. | Puede deberse a overclock, memoria o una pieza defectuosa. | Cause possible : overclocking, mémoire ou pièce défectueuse. | Przyczyną może być podkręcanie, pamięć lub uszkodzona część. | Può dipendere da overclock, memoria o un componente difettoso. | Pode vir de overclock, memória ou peça com defeito. | Poate veni de la overclocking, memorie sau o piesă defectă. | Příčinou může být přetaktování, paměť nebo vadný díl. | Hız aşırtma, bellek veya arızalı bir parça neden olabilir. | Причиной может быть разгон, память или неисправная деталь. | Môže ju spôsobiť pretaktovanie, pamäť alebo chybný diel. | Причиною може бути розгін, пам'ять або несправна деталь. | 可能由超频、内存或部件故障引起。
Videodriver-újraindulás | Graphics driver restart | Neustart des Grafiktreibers | Reinicio del controlador gráfico | Redémarrage du pilote graphique | Restart sterownika grafiki | Riavvio del driver grafico | Reinício do driver de vídeo | Repornire a driverului grafic | Restart grafického ovladače | Ekran sürücüsü yeniden başladı | Перезапуск видеодрайвера | Reštart grafického ovládača | Перезапуск відеодрайвера | 显卡驱动重启
A driver lefagyott és újraindult. | The driver froze and restarted. | Der Treiber ist abgestürzt und neu gestartet. | El controlador se bloqueó y se reinició. | Le pilote s'est figé puis a redémarré. | Sterownik zawiesił się i uruchomił ponownie. | Il driver si è bloccato e riavviato. | O driver travou e reiniciou. | Driverul s-a blocat și a repornit. | Ovladač zamrzl a znovu se spustil. | Sürücü dondu ve yeniden başladı. | Драйвер завис и перезапустился. | Ovládač zamrzol a reštartoval sa. | Драйвер завис і перезапустився. | 驱动卡死后重新启动。
Váratlan leállás | Unexpected shutdown | Unerwartetes Herunterfahren | Apagado inesperado | Arrêt inattendu | Nieoczekiwane wyłączenie | Arresto imprevisto | Desligamento inesperado | Oprire neașteptată | Neočekávané vypnutí | Beklenmedik kapanma | Неожиданное выключение | Nečakané vypnutie | Несподіване вимкнення | 意外关机
A gép nem szabályosan állt le. | The PC did not shut down properly. | Der PC wurde nicht richtig heruntergefahren. | El PC no se apagó correctamente. | Le PC ne s'est pas arrêté correctement. | Komputer nie został poprawnie wyłączony. | Il PC non si è spento correttamente. | O PC não foi desligado corretamente. | PC-ul nu s-a oprit corect. | PC se nevypnul správně. | Bilgisayar düzgün kapanmadı. | ПК был выключен некорректно. | Počítač sa nevypol správne. | Комп'ютер вимкнувся неправильно. | 电脑没有正常关机。
Nincs hardverhiba az elmúlt 30 napban | No hardware errors in the last 30 days | Keine Hardwarefehler in den letzten 30 Tagen | Sin errores de hardware en los últimos 30 días | Aucune erreur matérielle ces 30 derniers jours | Brak błędów sprzętu w ostatnich 30 dniach | Nessun errore hardware negli ultimi 30 giorni | Nenhum erro de hardware nos últimos 30 dias | Nicio eroare hardware în ultimele 30 de zile | Žádné chyby hardwaru za posledních 30 dní | Son 30 günde donanım hatası yok | За 30 дней ошибок оборудования нет | Za posledných 30 dní žiadna hardvérová chyba | За останні 30 днів апаратних помилок немає | 最近 30 天没有硬件错误
A rendszernapló tiszta. | The system log is clean. | Das Systemprotokoll ist sauber. | El registro del sistema está limpio. | Le journal système est propre. | Dziennik systemu jest czysty. | Il registro di sistema è pulito. | O log do sistema está limpo. | Jurnalul sistemului este curat. | Systémový protokol je čistý. | Sistem günlüğü temiz. | Системный журнал чист. | Systémový denník je čistý. | Системний журнал чистий. | 系统日志正常。
VBS védelem: fut | VBS protection: running | VBS-Schutz: aktiv | Protección VBS: activa | Protection VBS : active | Ochrona VBS: działa | Protezione VBS: attiva | Proteção VBS: ativa | Protecție VBS: activă | Ochrana VBS: běží | VBS koruması: çalışıyor | Защита VBS: работает | Ochrana VBS: beží | Захист VBS: працює | VBS 保护：运行中
VBS védelem: nem fut | VBS protection: not running | VBS-Schutz: nicht aktiv | Protección VBS: inactiva | Protection VBS : inactive | Ochrona VBS: nie działa | Protezione VBS: non attiva | Proteção VBS: inativa | Protecție VBS: inactivă | Ochrana VBS: neběží | VBS koruması: çalışmıyor | Защита VBS: не работает | Ochrana VBS: nebeží | Захист VBS: не працює | VBS 保护：未运行
Nincs lapozófájl | There is no page file | Keine Auslagerungsdatei | No hay archivo de paginación | Pas de fichier d'échange | Brak pliku stronicowania | Non c'è un file di paging | Não há arquivo de paginação | Nu există fișier de paginare | Chybí stránkovací soubor | Disk belleği dosyası yok | Нет файла подкачки | Chýba stránkovací súbor | Немає файлу підкачки | 没有页面文件
Játékok összeomolhatnak nélküle. Állítsd rendszer által kezeltre. | Games can crash without it. Set it to system managed. | Spiele können ohne sie abstürzen. Lass sie vom System verwalten. | Los juegos pueden cerrarse sin él. Déjalo gestionado por el sistema. | Des jeux peuvent planter sans lui. Laissez le système le gérer. | Bez niego gry mogą się zawieszać. Ustaw zarządzanie przez system. | Senza, i giochi possono bloccarsi. Lascialo gestire al sistema. | Sem ele os jogos podem fechar. Deixe o sistema gerenciar. | Fără el jocurile se pot bloca. Lasă-l gestionat de sistem. | Bez něj mohou hry padat. Nech ho spravovat systémem. | Onsuz oyunlar çökebilir. Sistem yönetimine bırak. | Без него игры могут вылетать. Доверьте управление системе. | Hry bez neho môžu padať. Nastav ho na spravovaný systémom. | Без нього ігри можуть вилітати. Увімкніть керування системою. | 没有它游戏可能崩溃。请设为由系统管理。
Játék közben gyorsabb módba teszi a gépet. | Puts the PC into a faster mode while you play. | Schaltet den PC beim Spielen in einen schnelleren Modus. | Pone el PC en un modo más rápido mientras juegas. | Met le PC dans un mode plus rapide pendant le jeu. | Podczas gry przełącza komputer w szybszy tryb. | Mette il PC in una modalità più veloce mentre giochi. | Coloca o PC em um modo mais rápido enquanto você joga. | Trece PC-ul într-un mod mai rapid cât joci. | Při hraní přepne PC do rychlejšího režimu. | Oynarken bilgisayarı daha hızlı moda alır. | Переводит ПК в более быстрый режим во время игры. | Počas hry prepne počítač do rýchlejšieho režimu. | Під час гри переводить комп'ютер у швидший режим. | 玩游戏时让电脑进入更快的模式。
FPS-kijelző és mérés Linuxon. | FPS display and measuring on Linux. | FPS-Anzeige und Messung unter Linux. | Contador y medición de FPS en Linux. | Affichage et mesure des FPS sous Linux. | Licznik i pomiar FPS w Linuksie. | Contatore e misura degli FPS su Linux. | Contador e medição de FPS no Linux. | Afișare și măsurare FPS pe Linux. | Zobrazení a měření FPS v Linuxu. | Linux'ta FPS göstergesi ve ölçümü. | Счётчик и замер FPS в Linux. | Zobrazenie FPS a meranie v Linuxe. | Показ FPS і вимірювання в Linux. | 在 Linux 上显示 FPS 并测试。
A Vulkan ellenőrzéséhez kell. | Needed to check Vulkan. | Wird zur Vulkan-Prüfung benötigt. | Necesario para comprobar Vulkan. | Nécessaire pour vérifier Vulkan. | Potrzebny do sprawdzenia Vulkana. | Serve per controllare Vulkan. | Necessário para verificar o Vulkan. | Necesar pentru verificarea Vulkan. | Potřebné ke kontrole Vulkanu. | Vulkan denetimi için gerekli. | Нужен для проверки Vulkan. | Treba na kontrolu Vulkanu. | Потрібно для перевірки Vulkan. | 检查 Vulkan 时需要。
A nyílt nouveau driver fut | The open nouveau driver is in use | Der freie Treiber nouveau ist aktiv | Se usa el controlador libre nouveau | Le pilote libre nouveau est utilisé | Działa otwarty sterownik nouveau | È in uso il driver libero nouveau | O driver livre nouveau está em uso | Se folosește driverul liber nouveau | Používá se otevřený ovladač nouveau | Açık nouveau sürücüsü kullanılıyor | Используется открытый драйвер nouveau | Používa sa otvorený ovládač nouveau | Працює відкритий драйвер nouveau | 正在使用开源驱动 nouveau
Játékhoz az NVIDIA saját drivere sokkal gyorsabb. | NVIDIA's own driver is much faster for games. | Für Spiele ist NVIDIAs eigener Treiber viel schneller. | Para jugar, el controlador de NVIDIA es mucho más rápido. | Pour jouer, le pilote de NVIDIA est bien plus rapide. | Do gier własny sterownik NVIDIA jest znacznie szybszy. | Per i giochi il driver NVIDIA è molto più veloce. | Para jogos, o driver da NVIDIA é muito mais rápido. | Pentru jocuri, driverul NVIDIA e mult mai rapid. | Pro hry je ovladač od NVIDIE mnohem rychlejší. | Oyunlarda NVIDIA'nın kendi sürücüsü çok daha hızlıdır. | Для игр собственный драйвер NVIDIA намного быстрее. | Vlastný ovládač NVIDIA je v hrách oveľa rýchlejší. | Власний драйвер NVIDIA для ігор набагато швидший. | 玩游戏时 NVIDIA 官方驱动快得多。
Lemezhiba: {n} | Drive problem: {n} | Laufwerksfehler: {n} | Problema en el disco: {n} | Problème de disque : {n} | Problem z dyskiem: {n} | Problema del disco: {n} | Problema no disco: {n} | Problemă la disc: {n} | Problém s diskem: {n} | Disk sorunu: {n} | Проблема с диском: {n} | Problém s diskom: {n} | Несправність диска: {n} | 硬盘故障：{n}
Ments róla mindent. | Back up everything on it. | Sichere alle Daten davon. | Haz copia de todo su contenido. | Sauvegardez tout son contenu. | Zrób kopię wszystkich danych. | Fai un backup di tutto il contenuto. | Faça backup de tudo o que há nele. | Fă o copie a întregului conținut. | Zálohuj všechno, co na něm je. | İçindeki her şeyi yedekle. | Сделайте копию всех данных. | Zálohuj všetko, čo na ňom je. | Збережіть копію всього, що на ньому є. | 请备份其中的所有内容。
Nem kaptunk rendszergazdai jogot. | Administrator rights were not granted. | Administratorrechte wurden nicht erteilt. | No se concedieron permisos de administrador. | Droits d'administrateur refusés. | Nie przyznano uprawnień administratora. | Diritti di amministratore non concessi. | Permissão de administrador não concedida. | Drepturile de administrator nu au fost acordate. | Práva správce nebyla udělena. | Yönetici izni verilmedi. | Права администратора не получены. | Práva správcu neboli udelené. | Права адміністратора не надано. | 未获得管理员权限。
Beállítások beolvasása… | Reading the settings… | Einstellungen werden gelesen… | Leyendo los ajustes… | Lecture des réglages… | Odczytywanie ustawień… | Lettura delle impostazioni… | Lendo os ajustes… | Se citesc setările… | Načítání nastavení… | Ayarlar okunuyor… | Чтение параметров… | Načítavajú sa nastavenia… | Читання параметрів… | 正在读取设置…
Menü | Menu | Menü | Menú | Menu | Menu | Menu | Menu | Meniu | Nabídka | Menü | Меню | Ponuka | Меню | 菜单
Megnyitás | Open | Öffnen | Abrir | Ouvrir | Otwórz | Apri | Abrir | Deschide | Otevřít | Aç | Открыть | Otvoriť | Відкрити | 打开
Kilépés | Exit | Beenden | Salir | Quitter | Zakończ | Esci | Sair | Ieșire | Ukončit | Çıkış | Выход | Ukončiť | Вийти | 退出
Mégse | Cancel | Abbrechen | Cancelar | Annuler | Anuluj | Annulla | Cancelar | Renunță | Zrušit | Vazgeç | Отмена | Zrušiť | Скасувати | 取消
A gép most újraindul. Mentsd el, amin dolgozol. | The PC will restart now. Save your work. | Der PC startet jetzt neu. Speichere deine Arbeit. | El PC se reiniciará ahora. Guarda tu trabajo. | Le PC va redémarrer. Enregistrez votre travail. | Komputer uruchomi się teraz ponownie. Zapisz swoją pracę. | Il PC si riavvierà ora. Salva il tuo lavoro. | O PC vai reiniciar agora. Salve seu trabalho. | PC-ul repornește acum. Salvează-ți munca. | PC se teď restartuje. Ulož si práci. | Bilgisayar şimdi yeniden başlayacak. Çalışmanı kaydet. | ПК сейчас перезагрузится. Сохраните работу. | Počítač sa teraz reštartuje. Ulož si prácu. | Комп'ютер зараз перезавантажиться. Збережіть роботу. | 电脑即将重启，请保存你的工作。
Újraindítás | Restart | Neu starten | Reiniciar | Redémarrer | Uruchom ponownie | Riavvia | Reiniciar | Repornește | Restartovat | Yeniden başlat | Перезагрузить | Reštartovať | Перезавантажити | 重启
Állapot frissítése… | Refreshing… | Wird aktualisiert… | Actualizando… | Actualisation… | Odświeżanie… | Aggiornamento… | Atualizando… | Se actualizează… | Obnovování… | Yenileniyor… | Обновление… | Obnovuje sa… | Оновлення… | 正在刷新…
{a} ajánlott beállításból {b} már be van állítva. Összesen {c} illik erre a gépre. | {b} of {a} recommended settings are already on. {c} in total fit this PC. | {b} von {a} empfohlenen Einstellungen sind bereits aktiv. Insgesamt passen {c} zu diesem PC. | {b} de {a} ajustes recomendados ya están activos. En total, {c} sirven para este PC. | {b} réglages conseillés sur {a} sont déjà actifs. {c} au total conviennent à ce PC. | {b} z {a} zalecanych ustawień jest już włączonych. Do tego komputera pasuje łącznie {c}. | {b} delle {a} impostazioni consigliate sono già attive. In totale {c} sono adatte a questo PC. | {b} dos {a} ajustes recomendados já estão ativos. No total, {c} servem para este PC. | {b} din {a} setări recomandate sunt deja active. În total {c} se potrivesc acestui PC. | Z doporučených nastavení ({a}) už je zapnuto {b}. K tomuto PC se jich hodí celkem {c}. | Önerilen {a} ayardan {b} tanesi zaten açık. Bu bilgisayara toplam {c} ayar uyuyor. | Из рекомендуемых ({a}) уже включено: {b}. Всего этому ПК подходит: {c}. | Z {a} odporúčaných nastavení je už zapnutých {b}. Na tento počítač ich sedí spolu {c}. | З {a} рекомендованих параметрів уже ввімкнено {b}. Усього для цього комп'ютера підходить {c}. | {a} 项推荐设置中已开启 {b} 项。共有 {c} 项适合这台电脑。
{n} beállításodat egy frissítés vagy más program visszaírta. | {n} of your settings were reset by an update or another program. | {n} deiner Einstellungen wurden durch ein Update oder ein anderes Programm zurückgesetzt. | Una actualización u otro programa restableció {n} de tus ajustes. | {n} de vos réglages ont été réinitialisés par une mise à jour ou un autre programme. | Aktualizacja lub inny program przywrócił {n} twoich ustawień. | {n} delle tue impostazioni sono state ripristinate da un aggiornamento o da un altro programma. | {n} dos seus ajustes foram revertidos por uma atualização ou outro programa. | {n} dintre setările tale au fost resetate de o actualizare sau de alt program. | Aktualizace nebo jiný program vrátil tvá nastavení: {n}. | Bir güncelleme veya başka bir program {n} ayarını geri aldı. | Обновление или другая программа сбросили ваши параметры: {n}. | {n} nastavení vrátila aktualizácia alebo iný program. | Параметрів, які скинуло оновлення або інша програма: {n}. | 有 {n} 项设置被更新或其他程序还原。
Minden terület | All areas | Alle Bereiche | Todas las áreas | Tous les domaines | Wszystkie obszary | Tutte le aree | Todas as áreas | Toate zonele | Všechny oblasti | Tüm alanlar | Все разделы | Všetky oblasti | Усі розділи | 全部类别
Nincs találat. Próbálj más szűrőt. | No results. Try another filter. | Keine Treffer. Versuche einen anderen Filter. | Sin resultados. Prueba otro filtro. | Aucun résultat. Essayez un autre filtre. | Brak wyników. Spróbuj innego filtra. | Nessun risultato. Prova un altro filtro. | Nenhum resultado. Tente outro filtro. | Niciun rezultat. Încearcă alt filtru. | Nic nenalezeno. Zkus jiný filtr. | Sonuç yok. Başka bir filtre dene. | Ничего не найдено. Попробуйте другой фильтр. | Žiadny výsledok. Skús iný filter. | Нічого не знайдено. Спробуйте інший фільтр. | 没有结果，请换一个筛选条件。
Kijelölés mentése | Save selection | Auswahl speichern | Guardar selección | Enregistrer la sélection | Zapisz wybór | Salva selezione | Salvar seleção | Salvează selecția | Uložit výběr | Seçimi kaydet | Сохранить выбор | Uložiť výber | Зберегти вибір | 保存选择
Kijelölés betöltése | Load selection | Auswahl laden | Cargar selección | Charger une sélection | Wczytaj wybór | Carica selezione | Carregar seleção | Încarcă selecția | Načíst výběr | Seçimi yükle | Загрузить выбор | Načítať výber | Завантажити вибір | 载入选择
Alkalmazás… | Applying… | Wird angewendet… | Aplicando… | Application… | Stosowanie… | Applicazione… | Aplicando… | Se aplică… | Použití změn… | Uygulanıyor… | Применение… | Nastavuje sa… | Застосування… | 正在应用…
Visszavonás… | Undoing… | Wird zurückgenommen… | Deshaciendo… | Annulation… | Cofanie… | Annullamento… | Desfazendo… | Se anulează… | Vracení změn… | Geri alınıyor… | Откат… | Vracia sa… | Скасування… | 正在撤销…
A játék programfájlja | The game's program file | Programmdatei des Spiels | Archivo ejecutable del juego | Fichier exécutable du jeu | Plik programu gry | Il file eseguibile del gioco | O executável do jogo | Fișierul executabil al jocului | Spustitelný soubor hry | Oyunun program dosyası | Исполняемый файл игры | Spustiteľný súbor hry | Файл програми гри | 游戏的程序文件
Nincs bekapcsolva. | Not turned on. | Nicht eingeschaltet. | No está activado. | Non activé. | Wyłączony. | Non attiva. | Desativado. | Oprit. | Vypnuto. | Kapalı. | Выключен. | Nie je zapnutý. | Не ввімкнено. | 未开启。
Játék mód leállítása | Stop Game Mode | Spielmodus beenden | Detener el modo juego | Arrêter le mode jeu | Zatrzymaj tryb gry | Ferma la modalità gioco | Parar o modo jogo | Oprește modul joc | Ukončit herní režim | Oyun modunu durdur | Выключить игровой режим | Zastaviť Herný režim | Зупинити ігровий режим | 停止游戏模式
Játék mód indítása | Start Game Mode | Spielmodus starten | Iniciar el modo juego | Lancer le mode jeu | Uruchom tryb gry | Avvia la modalità gioco | Iniciar o modo jogo | Pornește modul joc | Spustit herní režim | Oyun modunu başlat | Включить игровой режим | Spustiť Herný režim | Запустити ігровий режим | 启动游戏模式
Játék mód… | Game Mode… | Spielmodus… | Modo juego… | Mode jeu… | Tryb gry… | Modalità gioco… | Modo jogo… | Mod joc… | Herní režim… | Oyun modu… | Игровой режим… | Herný režim… | Ігровий режим… | 游戏模式…
Előbb adj hozzá játékot a Játékok oldalon | Add a game on the Games page first | Füge zuerst unter Spiele ein Spiel hinzu | Primero añade un juego en la página Juegos | Ajoutez d'abord un jeu dans la page Jeux | Najpierw dodaj grę na stronie Gry | Prima aggiungi un gioco nella pagina Giochi | Primeiro adicione um jogo na página Jogos | Adaugă întâi un joc în pagina Jocuri | Nejdřív přidej hru na stránce Hry | Önce Oyunlar sayfasından bir oyun ekle | Сначала добавьте игру на странице «Игры» | Najprv pridaj hru na stránke Hry | Спершу додайте гру на сторінці «Ігри» | 请先在“游戏”页面添加游戏
Fájl kiválasztása | Choose file | Datei auswählen | Elegir archivo | Choisir un fichier | Wybierz plik | Scegli file | Escolher arquivo | Alege fișierul | Vybrat soubor | Dosya seç | Выбрать файл | Vybrať súbor | Вибрати файл | 选择文件
Fájlok megnyitása | Open files | Dateien öffnen | Abrir archivos | Ouvrir des fichiers | Otwórz pliki | Apri file | Abrir arquivos | Deschide fișiere | Otevřít soubory | Dosyaları aç | Открыть файлы | Otvoriť súbory | Відкрити файли | 打开文件
Eredmény másolása | Copy results | Ergebnis kopieren | Copiar resultado | Copier le résultat | Kopiuj wynik | Copia risultato | Copiar resultado | Copiază rezultatul | Kopírovat výsledek | Sonucu kopyala | Скопировать результат | Kopírovať výsledky | Копіювати результати | 复制结果
A gép ellenőrzése… | Checking the PC… | PC wird geprüft… | Comprobando el PC… | Vérification du PC… | Sprawdzanie komputera… | Controllo del PC… | Verificando o PC… | Se verifică PC-ul… | Kontrola PC… | Bilgisayar denetleniyor… | Проверка ПК… | Kontroluje sa počítač… | Перевірка комп'ютера… | 正在检查电脑…
A vágólapra másolva. | Copied to the clipboard. | In die Zwischenablage kopiert. | Copiado al portapapeles. | Copié dans le presse-papiers. | Skopiowano do schowka. | Copiato negli appunti. | Copiado para a área de transferência. | Copiat în clipboard. | Zkopírováno do schránky. | Panoya kopyalandı. | Скопировано в буфер обмена. | Skopírované do schránky. | Скопійовано в буфер обміну. | 已复制到剪贴板。
Kijelöltek törlése | Delete selected | Ausgewählte löschen | Eliminar seleccionados | Supprimer la sélection | Usuń zaznaczone | Elimina selezionati | Excluir selecionados | Șterge cele selectate | Smazat vybrané | Seçilenleri sil | Удалить выбранное | Vymazať vybrané | Видалити вибране | 删除所选
Minden visszavonása | Undo everything | Alles zurücknehmen | Deshacer todo | Tout annuler | Cofnij wszystko | Annulla tutto | Desfazer tudo | Anulează tot | Vrátit vše | Tümünü geri al | Вернуть всё | Vrátiť všetko | Скасувати все | 全部撤销
Minden módosítás visszaáll az eredeti értékre. Utána indítsd újra a gépet. | Every change goes back to its original value. Restart the PC afterwards. | Alle Änderungen gehen auf den ursprünglichen Wert zurück. Starte den PC danach neu. | Todos los cambios vuelven a su valor original. Después reinicia el PC. | Tous les changements reviennent à leur valeur d'origine. Redémarrez ensuite le PC. | Wszystkie zmiany wrócą do pierwotnych wartości. Potem uruchom ponownie komputer. | Tutte le modifiche tornano al valore originale. Poi riavvia il PC. | Todas as alterações voltam ao valor original. Depois reinicie o PC. | Toate modificările revin la valoarea inițială. Apoi repornește PC-ul. | Všechny změny se vrátí na původní hodnoty. Potom PC restartuj. | Tüm değişiklikler özgün değerine döner. Ardından bilgisayarı yeniden başlat. | Все изменения вернутся к исходным значениям. Затем перезагрузите ПК. | Všetky zmeny sa vrátia na pôvodnú hodnotu. Potom reštartuj počítač. | Усі зміни повернуться до початкових значень. Потім перезавантажте комп'ютер. | 所有更改都会恢复原值。之后请重启电脑。
Bezáráskor maradjon a tálcán | Stay in the tray when closed | Beim Schließen im Infobereich bleiben | Seguir en la bandeja al cerrar | Rester dans la zone de notification à la fermeture | Po zamknięciu pozostań w zasobniku | Resta nell'area di notifica alla chiusura | Continuar na bandeja ao fechar | Rămâne în zona de notificare la închidere | Po zavření zůstat v oznamovací oblasti | Kapatınca bildirim alanında kal | При закрытии оставаться в трее | Po zavretí zostať na lište | Після закриття лишатися в треї | 关闭后留在托盘
Induljon a rendszerrel, a tálcán | Start with the system, in the tray | Mit dem System im Infobereich starten | Iniciar con el sistema, en la bandeja | Démarrer avec le système, dans la zone de notification | Uruchamiaj z systemem, w zasobniku | Avvia con il sistema, nell'area di notifica | Iniciar com o sistema, na bandeja | Pornește cu sistemul, în zona de notificare | Spouštět se systémem v oznamovací oblasti | Sistemle birlikte bildirim alanında başlat | Запускать вместе с системой в трее | Spúšťať so systémom, na lište | Запускати разом із системою, у треї | 随系统启动并留在托盘
A nyelv, a megjelenés, a játéklista és a mérések törlődnek. A rendszer módosításai megmaradnak. | The language, appearance, game list and measurements are cleared. System changes stay. | Sprache, Darstellung, Spieleliste und Messungen werden gelöscht. Systemänderungen bleiben. | Se borran el idioma, la apariencia, la lista de juegos y las mediciones. Los cambios del sistema se mantienen. | La langue, l'apparence, la liste de jeux et les mesures sont effacées. Les changements système restent. | Język, wygląd, lista gier i pomiary zostaną usunięte. Zmiany w systemie zostaną. | Lingua, aspetto, elenco giochi e misure vengono cancellati. Le modifiche al sistema restano. | Idioma, aparência, lista de jogos e medições são apagados. As alterações do sistema ficam. | Limba, aspectul, lista de jocuri și măsurătorile se șterg. Modificările sistemului rămân. | Jazyk, vzhled, seznam her a měření se smažou. Změny systému zůstanou. | Dil, görünüm, oyun listesi ve ölçümler silinir. Sistem değişiklikleri kalır. | Язык, внешний вид, список игр и замеры будут сброшены. Изменения системы останутся. | Jazyk, vzhľad, zoznam hier a merania sa vymažú. Zmeny systému zostanú. | Мову, вигляд, список ігор і вимірювання буде очищено. Зміни в системі залишаться. | 语言、外观、游戏列表和测试结果会被清除，系统更改保留。
Alaphelyzet | Reset | Zurücksetzen | Restablecer | Réinitialiser | Resetuj | Ripristina | Redefinir | Resetează | Obnovit výchozí | Sıfırla | Сбросить | Obnoviť | Скинути | 重置
Nem futott le: {p} | Could not run: {p} | Konnte nicht ausgeführt werden: {p} | No se pudo ejecutar: {p} | Échec de l'exécution : {p} | Nie udało się uruchomić: {p} | Esecuzione non riuscita: {p} | Não foi possível executar: {p} | Nu a putut fi rulat: {p} | Nepodařilo se spustit: {p} | Çalıştırılamadı: {p} | Не удалось запустить: {p} | Nepodarilo sa spustiť: {p} | Не вдалося запустити: {p} | 无法运行：{p}
A napló nem olvasható: {h} | The change log cannot be read: {h} | Das Änderungsprotokoll ist nicht lesbar: {h} | No se puede leer el registro de cambios: {h} | Le journal des changements est illisible : {h} | Nie można odczytać dziennika zmian: {h} | Il registro delle modifiche non è leggibile: {h} | O registro de alterações não pode ser lido: {h} | Jurnalul de modificări nu poate fi citit: {h} | Záznam změn nelze přečíst: {h} | Değişiklik günlüğü okunamıyor: {h} | Журнал изменений не читается: {h} | Denník zmien sa nedá prečítať: {h} | Журнал змін не читається: {h} | 无法读取更改记录：{h}
Nem készült új visszaállítási pont (ki van kapcsolva, vagy 24 órán belül már volt). A registry-mentés elkészült. | No new restore point was made (it is turned off, or there was one within 24 hours). The registry backup is done. | Kein neuer Wiederherstellungspunkt (deaktiviert oder in den letzten 24 Stunden schon erstellt). Die Registry-Sicherung ist fertig. | No se creó un punto de restauración nuevo (está desactivado o ya hubo uno en 24 horas). La copia del registro está hecha. | Aucun nouveau point de restauration (désactivé, ou déjà créé dans les 24 heures). La sauvegarde du registre est faite. | Nie utworzono nowego punktu przywracania (wyłączone lub był w ciągu 24 godzin). Kopia rejestru jest gotowa. | Nessun nuovo punto di ripristino (disattivato o già creato nelle ultime 24 ore). Il backup del registro è pronto. | Nenhum ponto de restauração novo (desativado ou já criado nas últimas 24 horas). O backup do registro está pronto. | Nu s-a creat un punct de restaurare nou (dezactivat sau există unul din ultimele 24 de ore). Copia registrului este gata. | Nový bod obnovení nevznikl (je vypnutý nebo už za posledních 24 hodin byl). Záloha registru je hotová. | Yeni geri yükleme noktası oluşturulmadı (kapalı veya son 24 saatte zaten vardı). Kayıt defteri yedeği hazır. | Новая точка восстановления не создана (отключено или уже была за 24 часа). Копия реестра готова. | Nový bod obnovenia nevznikol (je vypnutý alebo už bol za posledných 24 hodín). Záloha registrov je hotová. | Нової точки відновлення не створено (вимкнено або вже була за останні 24 години). Копія реєстру готова. | 没有创建新的还原点（已关闭，或 24 小时内已有）。注册表备份已完成。
{n} háttérprogram visszafogva | {n} background programs held back | {n} Hintergrundprogramme gebremst | {n} programas en segundo plano frenados | {n} programmes en arrière-plan freinés | Spowolnione programy w tle: {n} | {n} programmi in background rallentati | {n} programas em segundo plano contidos | {n} programe de fundal încetinite | Zpomalené programy na pozadí: {n} | {n} arka plan programı yavaşlatıldı | Замедлено фоновых программ: {n} | Pribrzdené programy na pozadí: {n} | Стримано фонових програм: {n} | 已限制 {n} 个后台程序
A memória talán gyorsabbat is tud | The memory may be able to run faster | Der Speicher kann vielleicht mehr | La memoria quizá pueda ir más rápido | La mémoire peut peut-être aller plus vite | Pamięć być może potrafi więcej | La memoria forse può andare più veloce | A memória talvez possa ser mais rápida | Memoria ar putea merge mai repede | Paměť možná zvládne víc | Bellek daha hızlı çalışabilir | Память, возможно, способна на большее | Pamäť možno zvládne vyššiu rýchlosť | Пам'ять, можливо, здатна на більшу швидкість | 内存也许能跑得更快
Most {a} MT/s, a cikkszám ({c}) {b}-ra utal. Nézd meg a BIOS-ban az XMP / EXPO profilt. | Now {a} MT/s, but the part number ({c}) suggests {b}. Check the XMP / EXPO profile in the BIOS. | Jetzt {a} MT/s, die Teilenummer ({c}) deutet auf {b}. Prüfe im BIOS das XMP-/EXPO-Profil. | Ahora {a} MT/s, pero la referencia ({c}) apunta a {b}. Revisa el perfil XMP / EXPO en la BIOS. | Actuellement {a} MT/s, mais la référence ({c}) indique {b}. Vérifiez le profil XMP / EXPO dans le BIOS. | Teraz {a} MT/s, a numer części ({c}) wskazuje na {b}. Sprawdź w BIOS-ie profil XMP / EXPO. | Ora {a} MT/s, ma il codice ({c}) indica {b}. Controlla il profilo XMP / EXPO nel BIOS. | Agora {a} MT/s, mas o código ({c}) indica {b}. Verifique o perfil XMP / EXPO na BIOS. | Acum {a} MT/s, dar codul ({c}) indică {b}. Verifică profilul XMP / EXPO în BIOS. | Teď {a} MT/s, ale označení ({c}) napovídá {b}. Zkontroluj v BIOSu profil XMP / EXPO. | Şu an {a} MT/s, ancak parça numarası ({c}) {b} diyor. BIOS'ta XMP / EXPO profiline bak. | Сейчас {a} МТ/с, а маркировка ({c}) указывает на {b}. Проверьте профиль XMP / EXPO в BIOS. | Teraz {a} MT/s, no označenie ({c}) ukazuje na {b}. Pozri profil XMP / EXPO v BIOSe. | Зараз {a} МТ/с, але маркування ({c}) вказує на {b}. Перевірте профіль XMP / EXPO у BIOS. | 当前 {a} MT/s，但型号（{c}）显示为 {b}。请检查 BIOS 中的 XMP / EXPO。
Memória: {gb} GB, {a} MT/s | Memory: {gb} GB, {a} MT/s | Speicher: {gb} GB, {a} MT/s | Memoria: {gb} GB, {a} MT/s | Mémoire : {gb} Go, {a} MT/s | Pamięć: {gb} GB, {a} MT/s | Memoria: {gb} GB, {a} MT/s | Memória: {gb} GB, {a} MT/s | Memorie: {gb} GB, {a} MT/s | Paměť: {gb} GB, {a} MT/s | Bellek: {gb} GB, {a} MT/s | Память: {gb} ГБ, {a} МТ/с | Pamäť: {gb} GB, {a} MT/s | Пам'ять: {gb} ГБ, {a} МТ/с | 内存：{gb} GB，{a} MT/s
Ha a dobozán nagyobb sebesség szerepel, az XMP / EXPO ki van kapcsolva. | If the box shows a higher speed, XMP / EXPO is off. | Steht auf der Packung mehr, ist XMP / EXPO aus. | Si la caja indica más velocidad, XMP / EXPO está desactivado. | Si la boîte indique plus, XMP / EXPO est désactivé. | Jeśli na pudełku jest wyższa prędkość, XMP / EXPO jest wyłączone. | Se la confezione indica una velocità maggiore, XMP / EXPO è disattivato. | Se a caixa indicar mais velocidade, o XMP / EXPO está desativado. | Dacă pe cutie scrie o viteză mai mare, XMP / EXPO e oprit. | Pokud krabice uvádí víc, je XMP / EXPO vypnuté. | Kutuda daha yüksek hız yazıyorsa XMP / EXPO kapalıdır. | Если на коробке скорость выше, XMP / EXPO выключен. | Ak je na krabičke vyššia rýchlosť, XMP / EXPO je vypnuté. | Якщо на коробці більша швидкість, XMP / EXPO вимкнено. | 如果包装上的速度更高，说明 XMP / EXPO 未开启。
A hálózati kábel csak {a} Mbit/s | The network cable only runs at {a} Mbit/s | Das Netzwerkkabel schafft nur {a} Mbit/s | El cable de red solo va a {a} Mbit/s | Le câble réseau n'est qu'à {a} Mbit/s | Kabel sieciowy działa tylko z {a} Mbit/s | Il cavo di rete va solo a {a} Mbit/s | O cabo de rede só chega a {a} Mbit/s | Cablul de rețea merge doar la {a} Mbit/s | Síťový kabel běží jen na {a} Mbit/s | Ağ kablosu yalnızca {a} Mbit/s'de çalışıyor | Сетевой кабель работает лишь на {a} Мбит/с | Sieťový kábel beží len na {a} Mbit/s | Мережевий кабель працює лише на {a} Мбіт/с | 网线只有 {a} Mbit/s
Gyakran hibás vagy régi kábel az oka. | Often caused by a bad or old cable. | Oft liegt es an einem defekten oder alten Kabel. | Suele ser por un cable viejo o dañado. | Souvent dû à un câble ancien ou défectueux. | Często winny jest stary lub uszkodzony kabel. | Spesso è colpa di un cavo vecchio o rovinato. | Costuma ser um cabo velho ou com defeito. | Adesea e de vină un cablu vechi sau defect. | Často za to může starý nebo vadný kabel. | Nedeni genelde eski veya bozuk kablodur. | Обычно виноват старый или повреждённый кабель. | Často za to môže zlý alebo starý kábel. | Часто винен пошкоджений або старий кабель. | 通常是网线损坏或太旧。
Kábeles hálózat, {a} Mbit/s | Wired network, {a} Mbit/s | Kabelnetzwerk, {a} Mbit/s | Red por cable, {a} Mbit/s | Réseau filaire, {a} Mbit/s | Sieć przewodowa, {a} Mbit/s | Rete cablata, {a} Mbit/s | Rede com cabo, {a} Mbit/s | Rețea prin cablu, {a} Mbit/s | Kabelová síť, {a} Mbit/s | Kablolu ağ, {a} Mbit/s | Проводная сеть, {a} Мбит/с | Káblová sieť, {a} Mbit/s | Дротова мережа, {a} Мбіт/с | 有线网络，{a} Mbit/s
{c}: {n} az elmúlt 30 napban | {c}: {n} in the last 30 days | {c}: {n} in den letzten 30 Tagen | {c}: {n} en los últimos 30 días | {c} : {n} ces 30 derniers jours | {c}: {n} w ostatnich 30 dniach | {c}: {n} negli ultimi 30 giorni | {c}: {n} nos últimos 30 dias | {c}: {n} în ultimele 30 de zile | {c}: {n} za posledních 30 dní | {c}: son 30 günde {n} | {c}: {n} за последние 30 дней | {c}: {n} za posledných 30 dní | {c}: {n} за останні 30 днів | {c}：最近 30 天 {n} 次
Hiányzik: {p} | Missing: {p} | Fehlt: {p} | Falta: {p} | Manquant : {p} | Brakuje: {p} | Manca: {p} | Falta: {p} | Lipsește: {p} | Chybí: {p} | Eksik: {p} | Не хватает: {p} | Chýba: {p} | Бракує: {p} | 缺少：{p}
Kevés hely: {n} | Low space: {n} | Wenig Platz: {n} | Poco espacio: {n} | Peu d'espace : {n} | Mało miejsca: {n} | Poco spazio: {n} | Pouco espaço: {n} | Spațiu puțin: {n} | Málo místa: {n} | Az yer kaldı: {n} | Мало места: {n} | Málo miesta: {n} | Мало місця: {n} | 空间不足：{n}
{n} GB szabad. | {n} GB free. | {n} GB frei. | {n} GB libres. | {n} Go libres. | Wolne: {n} GB. | {n} GB liberi. | {n} GB livres. | {n} GB liberi. | Volných {n} GB. | {n} GB boş. | Свободно {n} ГБ. | Voľných {n} GB. | Вільно {n} ГБ. | 剩余 {n} GB。
Várd meg, amíg az előző művelet befejeződik. | Wait for the previous task to finish. | Warte, bis der vorige Vorgang fertig ist. | Espera a que termine la tarea anterior. | Attendez la fin de la tâche précédente. | Poczekaj na zakończenie poprzedniego zadania. | Attendi la fine dell'operazione precedente. | Aguarde o término da tarefa anterior. | Așteaptă să se termine operațiunea anterioară. | Počkej, až skončí předchozí úloha. | Önceki işlemin bitmesini bekle. | Дождитесь завершения предыдущей задачи. | Počkaj, kým skončí predošlá úloha. | Дочекайтеся завершення попереднього завдання. | 请等上一个任务完成。
Profilok | Profiles | Profile | Perfiles | Profils | Profile | Profili | Perfis | Profiluri | Profily | Profiller | Профили | Profily | Профілі | 方案
Keresés | Search | Suche | Buscar | Rechercher | Szukaj | Cerca | Buscar | Caută | Hledat | Ara | Поиск | Hľadať | Пошук | 搜索
{n} beállítás alkalmazása | Apply {n} settings | {n} Einstellungen anwenden | Aplicar {n} ajustes | Appliquer {n} réglages | Zastosuj ustawienia: {n} | Applica {n} impostazioni | Aplicar {n} ajustes | Aplică {n} setări | Použít nastavení: {n} | {n} ayarı uygula | Применить параметры: {n} | Použiť {n} nastavení | Застосувати параметри: {n} | 应用 {n} 项设置
Visszavonás | Undo | Zurücknehmen | Deshacer | Rétablir | Cofnij | Annulla modifica | Desfazer | Anulează | Vrátit zpět | Geri al | Откат | Vrátiť zmeny | Скасування змін | 撤销
A végén újra kell indítani a gépet. | You will need to restart the PC at the end. | Am Ende muss der PC neu gestartet werden. | Al final habrá que reiniciar el PC. | Il faudra redémarrer le PC à la fin. | Na koniec trzeba uruchomić ponownie komputer. | Alla fine bisognerà riavviare il PC. | No final será preciso reiniciar o PC. | La final trebuie repornit PC-ul. | Nakonec bude nutné PC restartovat. | Sonunda bilgisayarı yeniden başlatman gerekecek. | В конце потребуется перезагрузка ПК. | Na konci treba počítač reštartovať. | Наприкінці комп'ютер треба перезавантажити. | 最后需要重启电脑。
Alkalmazás | Apply | Anwenden | Aplicar | Appliquer | Zastosuj | Applica | Aplicar | Aplică | Použít | Uygula | Применить | Použiť | Застосувати | 应用
Add hozzá a játékaid programfájlját. A Játék mód is ezt a listát figyeli. | Add your games' program files. Game Mode watches this list too. | Füge die Programmdateien deiner Spiele hinzu. Auch der Spielmodus nutzt diese Liste. | Añade los ejecutables de tus juegos. El modo juego también usa esta lista. | Ajoutez les exécutables de vos jeux. Le mode jeu surveille aussi cette liste. | Dodaj pliki programów swoich gier. Tryb gry też korzysta z tej listy. | Aggiungi gli eseguibili dei tuoi giochi. Anche la modalità gioco usa questo elenco. | Adicione os executáveis dos seus jogos. O modo jogo também usa esta lista. | Adaugă executabilele jocurilor tale. Și modul joc folosește această listă. | Přidej spustitelné soubory svých her. Seznam používá i herní režim. | Oyunlarının program dosyalarını ekle. Oyun modu da bu listeyi izler. | Добавьте исполняемые файлы игр. Игровой режим тоже следит за этим списком. | Pridaj spustiteľné súbory svojich hier. Tento zoznam sleduje aj Herný režim. | Додайте файли своїх ігор. За цим списком стежить і ігровий режим. | 添加你的游戏程序文件。游戏模式也会关注这个列表。
Ideiglenes gyorsítás játék közbenre. Kikapcsoláskor minden visszaáll, és nem kell hozzá újraindítás. | A temporary boost while you play. Turning it off restores everything, and no restart is needed. | Vorübergehender Schub beim Spielen. Beim Ausschalten wird alles zurückgesetzt, ohne Neustart. | Un impulso temporal mientras juegas. Al apagarlo todo vuelve a su estado, sin reiniciar. | Un coup de pouce temporaire pendant le jeu. À l'arrêt, tout est rétabli, sans redémarrage. | Tymczasowe przyspieszenie na czas gry. Po wyłączeniu wszystko wraca, bez ponownego uruchamiania. | Spinta temporanea mentre giochi. Alla disattivazione tutto torna com'era, senza riavvio. | Impulso temporário enquanto você joga. Ao desativar, tudo volta ao normal, sem reiniciar. | Accelerare temporară cât joci. La oprire totul revine, fără repornire. | Dočasné zrychlení při hraní. Po vypnutí se vše vrátí, bez restartu. | Oynarken geçici hızlanma. Kapatınca her şey geri döner, yeniden başlatma gerekmez. | Временное ускорение на время игры. При выключении всё возвращается, перезагрузка не нужна. | Dočasné zrýchlenie počas hry. Po vypnutí sa všetko vráti a reštart netreba. | Тимчасове прискорення на час гри. Після вимкнення все повертається, перезавантаження не потрібне. | 玩游戏时的临时加速。关闭后全部恢复，无需重启。
Mérés | Measurement | Messung | Medición | Mesure | Pomiar | Misura | Medição | Măsurătoare | Měření | Ölçüm | Замер | Meranie | Вимірювання | 测试
Átlag | Average | Durchschnitt | Media | Moyenne | Średnia | Media | Média | Medie | Průměr | Ortalama | Среднее | Priemer | Середнє | 平均
Akadás | Stutters | Ruckler | Tirones | Saccades | Zacięcia | Scatti | Travadas | Sacadări | Záseky | Takılma | Рывки | Seknutia | Ривки | 卡顿
Ehhez a játékhoz még nincs módosítás előtti mérés. | This game has no "before" measurement yet. | Für dieses Spiel gibt es noch keine Messung „vorher“. | Este juego aún no tiene medición «antes». | Ce jeu n'a pas encore de mesure « avant ». | Ta gra nie ma jeszcze pomiaru „przed”. | Per questo gioco non c'è ancora una misura "prima". | Este jogo ainda não tem uma medição "antes". | Jocul nu are încă o măsurătoare „înainte”. | Tato hra zatím nemá měření „před“. | Bu oyunun henüz "önce" ölçümü yok. | Для этой игры ещё нет замера «до». | Táto hra ešte nemá meranie „pred“. | Для цієї гри ще немає вимірювання «до». | 这个游戏还没有“更改前”的测试。
Válts a játékra. A mérés 10 másodperc múlva indul. | Switch to the game. Measuring starts in 10 seconds. | Wechsle zum Spiel. Die Messung beginnt in 10 Sekunden. | Cambia al juego. La medición empieza en 10 segundos. | Passez au jeu. La mesure démarre dans 10 secondes. | Przejdź do gry. Pomiar zacznie się za 10 sekund. | Passa al gioco. La misura inizia tra 10 secondi. | Vá para o jogo. A medição começa em 10 segundos. | Treci la joc. Măsurarea începe în 10 secunde. | Přepni se do hry. Měření začne za 10 sekund. | Oyuna geç. Ölçüm 10 saniye sonra başlar. | Переключитесь на игру. Замер начнётся через 10 секунд. | Prepni sa do hry. Meranie začne o 10 sekúnd. | Перейдіть у гру. Вимірювання почнеться за 10 секунд. | 请切换到游戏，10 秒后开始测试。
{j}: előtte {f} FPS. Jöhet a módosítás, aztán a második mérés. | {j}: {f} FPS before. Make your changes, then measure again. | {j}: vorher {f} FPS. Jetzt ändern, dann erneut messen. | {j}: {f} FPS antes. Haz los cambios y mide otra vez. | {j} : {f} FPS avant. Faites vos changements, puis mesurez à nouveau. | {j}: przed zmianą {f} FPS. Wprowadź zmiany i zmierz ponownie. | {j}: {f} FPS prima. Fai le modifiche, poi misura di nuovo. | {j}: {f} FPS antes. Faça as alterações e meça de novo. | {j}: {f} FPS înainte. Fă modificările, apoi măsoară din nou. | {j}: předtím {f} FPS. Proveď změny a změř to znovu. | {j}: önce {f} FPS. Değişiklikleri yap, sonra yeniden ölç. | {j}: до изменений {f} FPS. Внесите изменения и повторите замер. | {j}: {f} FPS pred zmenou. Urob zmeny a zmeraj to znova. | {j}: {f} FPS до змін. Внесіть зміни та виміряйте знову. | {j}：更改前 {f} FPS。完成更改后再测一次。
Olyan dolgokat keres, amiket egy program nem tud helyetted megjavítani, pedig sok FPS múlhat rajtuk. | Looks for things a program cannot fix for you, though they can cost a lot of FPS. | Sucht Dinge, die kein Programm für dich beheben kann, die aber viel FPS kosten können. | Busca cosas que un programa no puede arreglar por ti, aunque pueden costar muchos FPS. | Cherche ce qu'un programme ne peut pas corriger à votre place, mais qui peut coûter beaucoup de FPS. | Szuka rzeczy, których program nie naprawi za ciebie, a mogą kosztować dużo FPS. | Cerca ciò che un programma non può risolvere per te, ma che può costare molti FPS. | Procura o que um programa não pode corrigir por você, mas que pode custar muitos FPS. | Caută lucruri pe care un program nu le poate repara în locul tău, dar care pot costa mulți FPS. | Hledá věci, které za tebe program neopraví, ale mohou stát hodně FPS. | Bir programın senin yerine düzeltemeyeceği, ama çok FPS'e mal olabilecek şeyleri arar. | Ищет то, что программа не исправит за вас, но что может отнимать много FPS. | Hľadá veci, ktoré program za teba neopraví, hoci môžu stáť veľa FPS. | Шукає те, чого програма не виправить за вас, хоча це може коштувати багато FPS. | 查找程序无法替你解决、却可能损失大量 FPS 的问题。
Eredmény | Result | Ergebnis | Resultado | Résultat | Wynik | Risultato | Resultado | Rezultat | Výsledek | Sonuç | Результат | Výsledok | Результат | 结果
Értékelés | Rating | Bewertung | Valoración | Évaluation | Ocena | Valutazione | Avaliação | Evaluare | Hodnocení | Değerlendirme | Оценка | Hodnotenie | Оцінка | 评价
DNS-kiszolgáló | DNS server | DNS-Server | Servidor DNS | Serveur DNS | Serwer DNS | Server DNS | Servidor DNS | Server DNS | Server DNS | DNS sunucusu | DNS-сервер | Server DNS | DNS-сервер | DNS 服务器
Válaszidő | Response time | Antwortzeit | Tiempo de respuesta | Temps de réponse | Czas odpowiedzi | Tempo di risposta | Tempo de resposta | Timp de răspuns | Doba odezvy | Yanıt süresi | Время ответа | Odozva | Час відповіді | 响应时间
Ping mérése… | Measuring ping… | Ping wird gemessen… | Midiendo el ping… | Mesure du ping… | Pomiar pingu… | Misura del ping… | Medindo o ping… | Se măsoară pingul… | Měření pingu… | Ping ölçülüyor… | Замер пинга… | Meria sa ping… | Вимірювання пінгу… | 正在测试延迟…
Ping mérése letöltés közben… | Measuring ping while downloading… | Ping während eines Downloads wird gemessen… | Midiendo el ping durante una descarga… | Mesure du ping pendant un téléchargement… | Pomiar pingu podczas pobierania… | Misura del ping durante un download… | Medindo o ping durante um download… | Se măsoară pingul în timpul descărcării… | Měření pingu při stahování… | İndirme sırasında ping ölçülüyor… | Замер пинга при загрузке… | Meria sa ping počas sťahovania… | Вимірювання пінгу під час завантаження… | 正在测试下载时的延迟…
Jó | Good | Gut | Bien | Bon | Dobrze | Buono | Bom | Bun | Dobré | İyi | Хорошо | Dobré | Добре | 良好
Csak olyan fájlt töröl, amihez egy órája nem nyúlt senki. A törlés végleges. A shader-gyorsítótár törlése után a játékok első indítása lassabb. | It only deletes files nobody has touched for an hour. Deleting is permanent. After clearing the shader cache, the first start of games is slower. | Löscht nur Dateien, die seit einer Stunde unberührt sind. Das Löschen ist endgültig. Ohne Shader-Cache starten Spiele beim ersten Mal langsamer. | Solo borra archivos sin tocar desde hace una hora. El borrado es definitivo. Sin la caché de shaders, el primer arranque de los juegos es más lento. | Ne supprime que les fichiers inutilisés depuis une heure. La suppression est définitive. Sans cache de shaders, le premier lancement des jeux est plus lent. | Usuwa tylko pliki nieruszane od godziny. Usunięcie jest trwałe. Po wyczyszczeniu pamięci shaderów pierwsze uruchomienie gier trwa dłużej. | Elimina solo file che nessuno tocca da un'ora. L'eliminazione è definitiva. Senza cache degli shader il primo avvio dei giochi è più lento. | Só exclui arquivos sem uso há uma hora. A exclusão é definitiva. Sem o cache de shaders, o primeiro início dos jogos é mais lento. | Șterge doar fișiere neatinse de o oră. Ștergerea e definitivă. Fără memoria de shadere, prima pornire a jocurilor e mai lentă. | Maže jen soubory, na které hodinu nikdo nesáhl. Smazání je trvalé. Bez mezipaměti shaderů je první spuštění her pomalejší. | Yalnızca bir saattir dokunulmamış dosyaları siler. Silme kalıcıdır. Gölgelendirici önbelleği silinince oyunların ilk açılışı yavaşlar. | Удаляет только файлы, которые не трогали час. Удаление необратимо. Без кэша шейдеров первый запуск игр медленнее. | Maže len súbory, ktorých sa hodinu nikto nedotkol. Mazanie je trvalé. Po vymazaní shaderov je prvé spustenie hier pomalšie. | Видаляє лише файли, яких годину ніхто не торкався. Видалення остаточне. Після очищення кешу шейдерів перший запуск ігор повільніший. | 只删除一小时内无人使用的文件。删除后无法恢复。清理着色器缓存后，游戏首次启动会变慢。
{a} MB felszabadult. {b} fájl használatban volt, az megmaradt. | {a} MB freed. {b} files were in use and were kept. | {a} MB freigegeben. {b} Dateien waren in Benutzung und bleiben. | {a} MB liberados. {b} archivos estaban en uso y se conservaron. | {a} Mo libérés. {b} fichiers étaient utilisés et ont été conservés. | Zwolniono {a} MB. Pliki w użyciu, które zostały: {b}. | {a} MB liberati. {b} file erano in uso e sono rimasti. | {a} MB liberados. {b} arquivos estavam em uso e foram mantidos. | {a} MB eliberați. {b} fișiere erau în uz și au rămas. | Uvolněno {a} MB. Používané soubory zůstaly: {b}. | {a} MB boşaltıldı. Kullanımdaki {b} dosya kaldı. | Освобождено {a} МБ. Занятые файлы остались: {b}. | Uvoľnené {a} MB. {b} súborov sa používalo, tie zostali. | Звільнено {a} МБ. Файлів, що використовувалися й залишилися: {b}. | 已释放 {a} MB。{b} 个文件正在使用，已保留。
Bejelentkezéskor indul | Starts at sign-in | Startet bei der Anmeldung | Se inicia al entrar | Démarre à la connexion | Uruchamia się przy logowaniu | Parte all'accesso | Inicia ao entrar | Pornește la autentificare | Spouští se po přihlášení | Oturum açınca başlar | Запускается при входе | Spúšťa sa pri prihlásení | Запускається під час входу | 登录时启动
Állapot | Status | Status | Estado | État | Stan | Stato | Status | Stare | Stav | Durum | Состояние | Stav | Стан | 状态
Most fut | Running now | Läuft gerade | En ejecución | En cours | Teraz działa | In esecuzione | Em execução | Rulează acum | Právě běží | Şu an çalışan | Сейчас работает | Práve beží | Працює зараз | 正在运行
Példány | Instances | Instanzen | Instancias | Instances | Wystąpienia | Istanze | Instâncias | Instanțe | Instance | Örnek | Копии | Inštancie | Копії | 实例
Processzor | Processor | Prozessor | Procesador | Processeur | Procesor | Processore | Processador | Procesor | Procesor | İşlemci | Процессор | Procesor | Процесор | 处理器
Memória | Memory | Speicher | Memoria | Mémoire | Pamięć | Memoria | Memória | Memorie | Paměť | Bellek | Память | Pamäť | Пам'ять | 内存
Minden módosítás itt van a régi értékével együtt. | Every change is here with its old value. | Hier stehen alle Änderungen mit ihrem alten Wert. | Aquí están todos los cambios con su valor anterior. | Tous les changements sont ici avec leur ancienne valeur. | Tu są wszystkie zmiany wraz z dawną wartością. | Ogni modifica è qui con il suo vecchio valore. | Todas as alterações estão aqui com o valor antigo. | Toate modificările sunt aici, cu vechea valoare. | Všechny změny jsou tady i s původní hodnotou. | Her değişiklik eski değeriyle burada. | Здесь все изменения с прежними значениями. | Každá zmena je tu aj so starou hodnotou. | Тут є кожна зміна разом зі старим значенням. | 每项更改及其原值都在这里。
Lépés | Steps | Schritte | Pasos | Étapes | Kroki | Passaggi | Etapas | Pași | Kroky | Adım | Шаги | Kroky | Кроки | 步骤
Ha a rendszer nem indul rendesen | If the system does not start properly | Wenn das System nicht richtig startet | Si el sistema no arranca bien | Si le système ne démarre pas correctement | Jeśli system nie uruchamia się poprawnie | Se il sistema non si avvia correttamente | Se o sistema não iniciar direito | Dacă sistemul nu pornește corect | Když systém správně nenaběhne | Sistem düzgün açılmazsa | Если система не запускается нормально | Ak sa systém nespustí správne | Якщо система не запускається як слід | 如果系统无法正常启动
Kézzel: futtasd rendszergazdaként ezt a fájlt: {f} | By hand: run this file as administrator: {f} | Von Hand: führe diese Datei als Administrator aus: {f} | A mano: ejecuta este archivo como administrador: {f} | À la main : exécutez ce fichier en administrateur : {f} | Ręcznie: uruchom ten plik jako administrator: {f} | A mano: esegui questo file come amministratore: {f} | Manualmente: execute este arquivo como administrador: {f} | Manual: rulează acest fișier ca administrator: {f} | Ručně: spusť tento soubor jako správce: {f} | Elle: bu dosyayı yönetici olarak çalıştır: {f} | Вручную: запустите этот файл от имени администратора: {f} | Ručne: spusti tento súbor ako správca: {f} | Вручну: запустіть цей файл від імені адміністратора: {f} | 手动：以管理员身份运行此文件：{f}
Nem minden állt vissza: | Not everything was restored: | Nicht alles wurde zurückgesetzt: | No se restauró todo: | Tout n'a pas été rétabli : | Nie wszystko przywrócono: | Non tutto è stato ripristinato: | Nem tudo foi restaurado: | Nu totul a fost restaurat: | Něco se neobnovilo: | Her şey geri alınamadı: | Восстановлено не всё: | Nevrátilo sa všetko: | Відновлено не все: | 未能全部恢复：
{n} szolgáltatás szünetel | {n} services paused | {n} Dienste pausiert | {n} servicios en pausa | {n} services en pause | Wstrzymane usługi: {n} | {n} servizi in pausa | {n} serviços pausados | {n} servicii în pauză | Pozastavené služby: {n} | {n} hizmet duraklatıldı | Приостановлено служб: {n} | Pozastavené služby: {n} | Призупинено служб: {n} | 已暂停 {n} 个服务
Időzítő: {n} ms | Timer: {n} ms | Timer: {n} ms | Temporizador: {n} ms | Minuteur : {n} ms | Zegar: {n} ms | Timer: {n} ms | Temporizador: {n} ms | Temporizator: {n} ms | Časovač: {n} ms | Zamanlayıcı: {n} ms | Таймер: {n} мс | Časovač: {n} ms | Таймер: {n} мс | 计时器：{n} ms
Időzítő kérve, de a játékra csak a „Pontos időzítő minden programnak” beállítással hat | Timer requested, but it only affects the game with the "Precise timer for every program" setting | Timer angefordert, er wirkt aber nur mit der Einstellung „Präziser Timer für alle Programme“ auf das Spiel | Temporizador solicitado, pero solo afecta al juego con el ajuste «Temporizador preciso para todos los programas» | Minuteur demandé, mais il n'agit sur le jeu qu'avec le réglage « Minuteur précis pour tous les programmes » | Zegar ustawiony, ale na grę działa tylko z ustawieniem „Dokładny zegar dla każdego programu” | Timer richiesto, ma agisce sul gioco solo con l'impostazione "Timer preciso per tutti i programmi" | Temporizador solicitado, mas só afeta o jogo com o ajuste "Temporizador preciso para todos os programas" | Temporizator cerut, dar afectează jocul doar cu setarea „Temporizator precis pentru toate programele” | Časovač nastaven, na hru ale působí jen s nastavením „Přesný časovač pro všechny programy“ | Zamanlayıcı istendi, ama oyunu yalnızca "Her program için hassas zamanlayıcı" ayarıyla etkiler | Таймер запрошен, но действует на игру только с параметром «Точный таймер для всех программ» | Časovač je vyžiadaný, na hru však pôsobí len s nastavením „Presný časovač pre každý program“ | Таймер запитано, але на гру він діє лише з параметром «Точний таймер для кожної програми» | 已请求计时器，但只有开启“为所有程序使用精确计时器”才对游戏有效
Nagy teljesítményű energiaséma | High performance power plan | Energieplan für Höchstleistung | Plan de alto rendimiento | Mode hautes performances | Plan wysokiej wydajności | Combinazione a prestazioni elevate | Plano de alto desempenho | Plan de performanță ridicată | Plán vysokého výkonu | Yüksek performans güç planı | Схема высокой производительности | Výkonný plán napájania | Схема високої продуктивності | 高性能电源计划
Több mint 9 hónapos, érdemes frissíteni. | More than 9 months old, worth updating. | Über 9 Monate alt, ein Update lohnt sich. | Tiene más de 9 meses, conviene actualizarlo. | Plus de 9 mois, une mise à jour est conseillée. | Ma ponad 9 miesięcy, warto zaktualizować. | Ha più di 9 mesi, conviene aggiornarlo. | Tem mais de 9 meses, vale atualizar. | Are peste 9 luni, merită actualizat. | Je starší než 9 měsíců, vyplatí se aktualizovat. | 9 aydan eski, güncellemeye değer. | Старше 9 месяцев, стоит обновить. | Starší než 9 mesiacov, oplatí sa aktualizovať. | Старший за 9 місяців, варто оновити. | 已超过 9 个月，建议更新。
Ismeretlen beállítás: {n} | Unknown setting: {n} | Unbekannte Einstellung: {n} | Ajuste desconocido: {n} | Réglage inconnu : {n} | Nieznane ustawienie: {n} | Impostazione sconosciuta: {n} | Ajuste desconhecido: {n} | Setare necunoscută: {n} | Neznámé nastavení: {n} | Bilinmeyen ayar: {n} | Неизвестный параметр: {n} | Neznáme nastavenie: {n} | Невідомий параметр: {n} | 未知设置：{n}
Most csak nézelődhetsz. A módosításhoz rendszergazdai jog kell. | You can only look around now. Changes need administrator rights. | Du kannst jetzt nur schauen. Für Änderungen sind Administratorrechte nötig. | Ahora solo puedes mirar. Para cambiar algo hacen falta permisos de administrador. | Lecture seule pour l'instant. Les changements exigent les droits d'administrateur. | Teraz możesz tylko przeglądać. Zmiany wymagają uprawnień administratora. | Ora puoi solo guardare. Per modificare servono i diritti di amministratore. | Agora você só pode ver. Para alterar é preciso ser administrador. | Acum poți doar privi. Pentru modificări e nevoie de drepturi de administrator. | Teď se můžeš jen dívat. Ke změnám jsou potřeba práva správce. | Şimdilik yalnızca bakabilirsin. Değişiklik için yönetici izni gerekir. | Сейчас доступен только просмотр. Для изменений нужны права администратора. | Teraz si môžeš len prezerať. Na zmeny treba práva správcu. | Зараз можна лише переглядати. Для змін потрібні права адміністратора. | 现在只能查看，更改需要管理员权限。
Újraindítás rendszergazdaként | Restart as administrator | Als Administrator neu starten | Reiniciar como administrador | Relancer en administrateur | Uruchom jako administrator | Riavvia come amministratore | Reiniciar como administrador | Repornește ca administrator | Spustit jako správce | Yönetici olarak yeniden başlat | Запустить от администратора | Reštartovať ako správca | Перезапустити як адміністратор | 以管理员身份重启
Kijelölés újra | Select again | Erneut auswählen | Seleccionar de nuevo | Sélectionner à nouveau | Zaznacz ponownie | Seleziona di nuovo | Selecionar de novo | Selectează din nou | Vybrat znovu | Yeniden seç | Выбрать снова | Vybrať znova | Вибрати знову | 重新选择
Kijelölés | Select | Auswählen | Seleccionar | Sélectionner | Zaznacz | Seleziona | Selecionar | Selectează | Vybrat | Seç | Выбрать | Vybrať | Вибрати | 选择
Kijelölés törlése | Clear selection | Auswahl aufheben | Borrar selección | Effacer la sélection | Wyczyść wybór | Azzera selezione | Limpar seleção | Golește selecția | Zrušit výběr | Seçimi temizle | Снять выбор | Zrušiť výber | Скасувати вибір | 清除选择
Ez nem KhetaFPS-kijelölés. | This is not a KhetaFPS selection. | Das ist keine KhetaFPS-Auswahl. | Esto no es una selección de KhetaFPS. | Ce n'est pas une sélection KhetaFPS. | To nie jest wybór KhetaFPS. | Questa non è una selezione di KhetaFPS. | Isto não é uma seleção do KhetaFPS. | Aceasta nu e o selecție KhetaFPS. | Tohle není výběr KhetaFPS. | Bu bir KhetaFPS seçimi değil. | Это не файл выбора KhetaFPS. | Toto nie je výber KhetaFPS. | Це не вибір KhetaFPS. | 这不是 KhetaFPS 的选择文件。
{n} beállítás kész. | {n} settings done. | {n} Einstellungen fertig. | {n} ajustes listos. | {n} réglages terminés. | Gotowe ustawienia: {n}. | {n} impostazioni applicate. | {n} ajustes prontos. | {n} setări gata. | Hotová nastavení: {n}. | {n} ayar tamam. | Готово параметров: {n}. | Hotové nastavenia: {n}. | Готово параметрів: {n}. | 已完成 {n} 项设置。
Játék hozzáadása | Add game | Spiel hinzufügen | Añadir juego | Ajouter un jeu | Dodaj grę | Aggiungi gioco | Adicionar jogo | Adaugă joc | Přidat hru | Oyun ekle | Добавить игру | Pridať hru | Додати гру | 添加游戏
A gépen talált játékbeállítások | Game settings found on this PC | Auf dem PC gefundene Spieleinstellungen | Ajustes de juegos encontrados en el PC | Réglages de jeux trouvés sur ce PC | Ustawienia gier znalezione na komputerze | Impostazioni di giochi trovate sul PC | Ajustes de jogos encontrados no PC | Setări de jocuri găsite pe PC | Nastavení her nalezená v PC | Bilgisayarda bulunan oyun ayarları | Найденные на ПК настройки игр | Nastavenia hier nájdené v tomto počítači | Параметри ігор, знайдені на цьому комп'ютері | 在这台电脑上找到的游戏设置
Már így van | Already set | Schon so | Ya está así | Déjà réglé | Już ustawione | Già impostato | Já está assim | Deja setat | Už nastaveno | Zaten böyle | Уже задано | Už nastavené | Уже встановлено | 已经设好
Bekapcsolás | Turn on | Einschalten | Activar | Activer | Włącz | Attiva | Ativar | Pornește | Zapnout | Aç | Включить | Zapnúť | Увімкнути | 开启
Windows Update, Defender, tűzfal, hang, hálózat és csalásvédelem: ezekhez soha nem nyúl. | Windows Update, Defender, firewall, sound, network and anti-cheat: it never touches these. | Windows Update, Defender, Firewall, Ton, Netzwerk und Anti-Cheat bleiben immer unberührt. | Windows Update, Defender, cortafuegos, sonido, red y antitrampas: nunca los toca. | Windows Update, Defender, pare-feu, son, réseau et anti-triche : il n'y touche jamais. | Windows Update, Defender, zapora, dźwięk, sieć i anti-cheat: tego nigdy nie rusza. | Windows Update, Defender, firewall, audio, rete e anti-cheat: non li tocca mai. | Windows Update, Defender, firewall, som, rede e anti-cheat: nunca são tocados. | Windows Update, Defender, firewall, sunet, rețea și anti-cheat: nu se atinge niciodată de ele. | Windows Update, Defender, brána firewall, zvuk, síť a anti-cheat: na ty nikdy nesahá. | Windows Update, Defender, güvenlik duvarı, ses, ağ ve hile koruması: bunlara asla dokunmaz. | Windows Update, Defender, брандмауэр, звук, сеть и античит: их программа не трогает. | Windows Update, Defender, firewall, zvuk, sieť a anticheat: týchto sa nikdy nedotkne. | Windows Update, Defender, брандмауер, звук, мережа й античит: цього програма ніколи не чіпає. | Windows 更新、Defender、防火墙、声音、网络和反作弊：程序绝不会改动。
Előtte és utána teszt | Before and after test | Vorher-Nachher-Test | Prueba antes y después | Test avant / après | Test przed i po | Test prima e dopo | Teste antes e depois | Test înainte și după | Test před a po | Önce ve sonra testi | Тест до и после | Test pred a po | Тест до і після | 前后对比测试
5 × 40 másodperc ugyanabban a jelenetben. Mérj egyszer, módosíts, indíts újra, majd mérj megint. Indulás után 10 másodperced van visszaváltani a játékra. | 5 × 40 seconds in the same scene. Measure once, change something, restart, then measure again. You have 10 seconds to switch to the game. | 5 × 40 Sekunden in derselben Szene. Miss einmal, ändere etwas, starte neu und miss noch einmal. Du hast 10 Sekunden, um zum Spiel zu wechseln. | 5 × 40 segundos en la misma escena. Mide una vez, cambia algo, reinicia y mide otra vez. Tienes 10 segundos para volver al juego. | 5 × 40 secondes dans la même scène. Mesurez, changez un réglage, redémarrez, puis mesurez à nouveau. Vous avez 10 secondes pour revenir au jeu. | 5 × 40 sekund w tej samej scenie. Zmierz raz, zmień coś, uruchom ponownie i zmierz jeszcze raz. Masz 10 sekund na przejście do gry. | 5 × 40 secondi nella stessa scena. Misura una volta, modifica qualcosa, riavvia e misura di nuovo. Hai 10 secondi per passare al gioco. | 5 × 40 segundos na mesma cena. Meça uma vez, altere algo, reinicie e meça de novo. Você tem 10 segundos para voltar ao jogo. | 5 × 40 de secunde în aceeași scenă. Măsoară o dată, modifică ceva, repornește și măsoară din nou. Ai 10 secunde să treci la joc. | 5 × 40 sekund ve stejné scéně. Změř to jednou, něco změň, restartuj a změř znovu. Na přepnutí do hry máš 10 sekund. | Aynı sahnede 5 × 40 saniye. Bir kez ölç, bir şey değiştir, yeniden başlat ve tekrar ölç. Oyuna geçmek için 10 saniyen var. | 5 × 40 секунд в одной сцене. Сделайте замер, измените что-то, перезагрузитесь и повторите. На переход в игру есть 10 секунд. | 5 × 40 sekúnd v rovnakej scéne. Zmeraj raz, niečo zmeň, reštartuj a zmeraj znova. Na prepnutie do hry máš 10 sekúnd. | 5 × 40 секунд у тій самій сцені. Виміряйте раз, щось змініть, перезавантажте й виміряйте знову. На перехід у гру є 10 секунд. | 在同一场景中测 5 × 40 秒。先测一次，做出更改，重启，再测一次。你有 10 秒切换到游戏。
Elmentett mérések összevetése | Compare saved measurements | Gespeicherte Messungen vergleichen | Comparar mediciones guardadas | Comparer des mesures enregistrées | Porównaj zapisane pomiary | Confronta misure salvate | Comparar medições salvas | Compară măsurători salvate | Porovnat uložená měření | Kayıtlı ölçümleri karşılaştır | Сравнить сохранённые замеры | Porovnať uložené merania | Порівняти збережені вимірювання | 对比已保存的测试
MangoHud, CapFrameX vagy PresentMon CSV fájl. | MangoHud, CapFrameX or PresentMon CSV file. | CSV-Datei von MangoHud, CapFrameX oder PresentMon. | Archivo CSV de MangoHud, CapFrameX o PresentMon. | Fichier CSV de MangoHud, CapFrameX ou PresentMon. | Plik CSV z MangoHud, CapFrameX lub PresentMon. | File CSV di MangoHud, CapFrameX o PresentMon. | Arquivo CSV do MangoHud, CapFrameX ou PresentMon. | Fișier CSV din MangoHud, CapFrameX sau PresentMon. | Soubor CSV z MangoHud, CapFrameX nebo PresentMon. | MangoHud, CapFrameX veya PresentMon CSV dosyası. | CSV-файл MangoHud, CapFrameX или PresentMon. | Súbor CSV z MangoHud, CapFrameX alebo PresentMon. | Файл CSV з MangoHud, CapFrameX або PresentMon. | MangoHud、CapFrameX 或 PresentMon 的 CSV 文件。
Időzítő | Timer | Timer | Temporizador | Minuteur | Zegar | Timer | Temporizador | Temporizator | Časovač | Zamanlayıcı | Таймер | Časovač | Таймер | 计时器
Átlagos késés | Average delay | Mittlere Verzögerung | Retraso medio | Retard moyen | Średnie opóźnienie | Ritardo medio | Atraso médio | Întârziere medie | Průměrné zpoždění | Ortalama gecikme | Средняя задержка | Priemerné oneskorenie | Середня затримка | 平均延迟
Legrosszabb 1% | Worst 1% | Schlechteste 1 % | Peor 1 % | Pire 1 % | Najgorszy 1% | Peggior 1% | Pior 1% | Cel mai slab 1% | Nejhorší 1 % | En kötü %1 | Худший 1% | Najhoršie 1 % | Найгірший 1% | 最差 1%
{i}. mérés az 5-ből. Játssz ugyanúgy. | Run {i} of 5. Play the same way. | Messung {i} von 5. Spiele genauso weiter. | Medición {i} de 5. Juega igual. | Mesure {i} sur 5. Jouez de la même façon. | Pomiar {i} z 5. Graj tak samo. | Misura {i} di 5. Gioca allo stesso modo. | Medição {i} de 5. Jogue do mesmo jeito. | Măsurarea {i} din 5. Joacă la fel. | Měření {i} z 5. Hraj stejně. | Ölçüm {i}/5. Aynı şekilde oyna. | Замер {i} из 5. Играйте так же. | {i}. beh z 5. Hraj rovnako. | Прохід {i} з 5. Грайте так само. | 第 {i} 轮，共 5 轮。请用同样的方式玩。
Gép ellenőrzése | PC check | PC-Prüfung | Revisión del PC | Vérification du PC | Kontrola komputera | Controllo PC | Verificação do PC | Verificare PC | Kontrola PC | Bilgisayar denetimi | Проверка ПК | Kontrola počítača | Перевірка комп'ютера | 电脑检查
Kapcsolat | Connection | Verbindung | Conexión | Connexion | Połączenie | Connessione | Conexão | Conexiune | Připojení | Bağlantı | Соединение | Pripojenie | З'єднання | 连接
Kb. 45 másodperc. A terheléses méréshez közben letölt, ami gyors neten több száz MB lehet. | About 45 seconds. The load test downloads data, which can be several hundred MB on a fast line. | Etwa 45 Sekunden. Der Lasttest lädt Daten herunter, bei schnellem Internet mehrere hundert MB. | Unos 45 segundos. La prueba con carga descarga datos: varios cientos de MB en líneas rápidas. | Environ 45 secondes. Le test en charge télécharge des données : plusieurs centaines de Mo sur une ligne rapide. | Około 45 sekund. Test pod obciążeniem pobiera dane, na szybkim łączu nawet kilkaset MB. | Circa 45 secondi. Il test sotto carico scarica dati, su linee veloci anche centinaia di MB. | Cerca de 45 segundos. O teste com carga baixa dados, centenas de MB em conexões rápidas. | Circa 45 de secunde. Testul sub sarcină descarcă date, sute de MB pe o linie rapidă. | Asi 45 sekund. Zátěžový test stahuje data, na rychlé lince i stovky MB. | Yaklaşık 45 saniye. Yük testi veri indirir, hızlı hatlarda yüzlerce MB olabilir. | Около 45 секунд. Тест под нагрузкой скачивает данные, на быстрой линии сотни МБ. | Asi 45 sekúnd. Test pod záťažou sťahuje dáta, na rýchlej linke to môže byť niekoľko sto MB. | Близько 45 секунд. Тест під навантаженням завантажує дані, на швидкій лінії це може бути кілька сотень МБ. | 约 45 秒。负载测试会下载数据，网速快时可达数百 MB。
A weboldalak és belépések gyorsaságára hat, a játék pingjére nem. | It affects how fast sites and logins open, not the game's ping. | Wirkt auf Webseiten und Anmeldungen, nicht auf den Ping im Spiel. | Afecta a la rapidez de webs e inicios de sesión, no al ping del juego. | Agit sur la vitesse des sites et des connexions, pas sur le ping du jeu. | Wpływa na szybkość stron i logowania, nie na ping w grze. | Influisce sull'apertura di siti e accessi, non sul ping del gioco. | Afeta a rapidez de sites e logins, não o ping do jogo. | Influențează viteza site-urilor și a autentificării, nu pingul din joc. | Ovlivňuje rychlost webů a přihlášení, ne ping ve hře. | Sitelerin ve girişlerin hızını etkiler, oyundaki pingi değil. | Влияет на скорость сайтов и входа, но не на пинг в игре. | Vplýva na rýchlosť webov a prihlásenia, nie na ping v hre. | Впливає на швидкість сайтів і входу, а не на пінг у грі. | 影响网页和登录的速度，不影响游戏延迟。
Letöltés | Download | Download | Descarga | Téléchargement | Pobieranie | Download | Download | Descărcare | Stahování | İndirme | Загрузка | Stiahnuť | Завантаження | 下载
Méretek felmérése | Check sizes | Größen ermitteln | Calcular tamaños | Calculer les tailles | Sprawdź rozmiary | Calcola dimensioni | Calcular tamanhos | Calculează dimensiunile | Zjistit velikosti | Boyutları hesapla | Узнать размеры | Zmerať veľkosť | Виміряти розмір | 查看大小
Törlés | Delete | Löschen | Eliminar | Supprimer | Usuń | Elimina | Excluir | Șterge | Smazat | Sil | Удалить | Vymazať | Видалити | 删除
Lista frissítése | Refresh list | Liste aktualisieren | Actualizar lista | Actualiser la liste | Odśwież listę | Aggiorna elenco | Atualizar lista | Actualizează lista | Obnovit seznam | Listeyi yenile | Обновить список | Obnoviť zoznam | Оновити список | 刷新列表
Várj {p} percet: a program magától visszavonja az utolsó módosításokat, és újraindít. | Wait {p} minutes: the program undoes the last changes by itself and restarts. | Warte {p} Minuten: Das Programm nimmt die letzten Änderungen selbst zurück und startet neu. | Espera {p} minutos: el programa deshace los últimos cambios solo y reinicia. | Attendez {p} minutes : le programme annule seul les derniers changements et redémarre. | Poczekaj {p} minut: program sam cofnie ostatnie zmiany i uruchomi komputer ponownie. | Attendi {p} minuti: il programma annulla da solo le ultime modifiche e riavvia. | Aguarde {p} minutos: o programa desfaz sozinho as últimas alterações e reinicia. | Așteaptă {p} minute: programul anulează singur ultimele modificări și repornește. | Počkej {p} minut: program sám vrátí poslední změny a restartuje. | {p} dakika bekle: program son değişiklikleri kendisi geri alır ve yeniden başlatır. | Подождите {p} минут: программа сама откатит последние изменения и перезагрузит ПК. | Počkaj {p} minút: program sám vráti posledné zmeny a reštartuje. | Зачекайте {p} хв: програма сама скасує останні зміни й перезавантажить комп'ютер. | 请等待 {p} 分钟：程序会自动撤销最近的更改并重启。
Az NVIDIA-profil és a játékok beállításfájljai csak a programból állíthatók vissza. | The NVIDIA profile and game settings files can only be restored from the program. | Das NVIDIA-Profil und die Spieldateien lassen sich nur im Programm zurücksetzen. | El perfil NVIDIA y los archivos de los juegos solo se restauran desde el programa. | Le profil NVIDIA et les fichiers des jeux ne se rétablissent que depuis le programme. | Profil NVIDIA i pliki ustawień gier można przywrócić tylko w programie. | Il profilo NVIDIA e i file dei giochi si ripristinano solo dal programma. | O perfil NVIDIA e os arquivos dos jogos só podem ser restaurados pelo programa. | Profilul NVIDIA și fișierele jocurilor se pot restaura doar din program. | Profil NVIDIA a soubory her lze obnovit jen v programu. | NVIDIA profili ve oyun ayar dosyaları yalnızca programdan geri alınabilir. | Профиль NVIDIA и файлы игр можно вернуть только из программы. | Profil NVIDIA a súbory nastavení hier sa dajú vrátiť len z programu. | Профіль NVIDIA та файли параметрів ігор можна відновити лише з програми. | NVIDIA 配置和游戏设置文件只能在程序中恢复。
Nyelv | Language | Sprache | Idioma | Langue | Język | Lingua | Idioma | Limbă | Jazyk | Dil | Язык | Jazyk | Мова | 语言
Megjelenés | Appearance | Darstellung | Apariencia | Apparence | Wygląd | Aspetto | Aparência | Aspect | Vzhled | Görünüm | Внешний вид | Vzhľad | Вигляд | 外观
Betűméret | Text size | Textgröße | Tamaño del texto | Taille du texte | Rozmiar tekstu | Dimensione testo | Tamanho do texto | Dimensiunea textului | Velikost textu | Metin boyutu | Размер текста | Veľkosť textu | Розмір тексту | 文字大小
Gyorsbillentyűk | Keyboard shortcuts | Tastenkürzel | Atajos de teclado | Raccourcis clavier | Skróty klawiszowe | Scorciatoie da tastiera | Atalhos do teclado | Scurtături de la tastatură | Klávesové zkratky | Klavye kısayolları | Горячие клавиши | Klávesové skratky | Комбінації клавіш | 键盘快捷键
Nem gyűjt és nem küld adatot. Internetet csak a hálózati mérések használnak. | It collects and sends no data. Only the network tests use the internet. | Sammelt und sendet keine Daten. Nur die Netzwerktests nutzen das Internet. | No recopila ni envía datos. Solo las pruebas de red usan internet. | Aucune donnée collectée ni envoyée. Seuls les tests réseau utilisent internet. | Nie zbiera i nie wysyła danych. Z internetu korzystają tylko testy sieci. | Non raccoglie né invia dati. Solo i test di rete usano internet. | Não coleta nem envia dados. Só os testes de rede usam a internet. | Nu colectează și nu trimite date. Doar testele de rețea folosesc internetul. | Nesbírá ani neodesílá data. Internet používají jen testy sítě. | Veri toplamaz ve göndermez. İnterneti yalnızca ağ testleri kullanır. | Не собирает и не отправляет данные. Интернет нужен только тестам сети. | Nezbiera ani neposiela žiadne údaje. Internet používajú len sieťové testy. | Не збирає і не надсилає жодних даних. Інтернет потрібен лише мережевим тестам. | 不收集也不发送任何数据。只有网络测试会使用互联网。
Újraindult a gép a módosítások után. Minden rendben működik? Ha az indulástól {p} percig nem erősíted meg, a program mindet visszavonja, és újraindít. | The PC restarted after the changes. Is everything working? If you do not confirm within {p} minutes of startup, the program undoes them all and restarts. | Der PC wurde nach den Änderungen neu gestartet. Funktioniert alles? Ohne Bestätigung innerhalb von {p} Minuten nach dem Start wird alles zurückgenommen und neu gestartet. | El PC se reinició tras los cambios. ¿Funciona todo? Si no lo confirmas en los {p} minutos siguientes al arranque, el programa lo deshace todo y reinicia. | Le PC a redémarré après les changements. Tout fonctionne ? Sans confirmation dans les {p} minutes suivant le démarrage, le programme annule tout et redémarre. | Komputer uruchomił się po zmianach. Czy wszystko działa? Bez potwierdzenia w ciągu {p} minut od startu program cofnie wszystko i uruchomi komputer ponownie. | Il PC è stato riavviato dopo le modifiche. Funziona tutto? Senza conferma entro {p} minuti dall'avvio, il programma annulla tutto e riavvia. | O PC reiniciou após as alterações. Está tudo funcionando? Sem confirmação em até {p} minutos após iniciar, o programa desfaz tudo e reinicia. | PC-ul a repornit după modificări. Totul funcționează? Dacă nu confirmi în {p} minute de la pornire, programul anulează totul și repornește. | PC se po změnách restartoval. Funguje všechno? Bez potvrzení do {p} minut od startu program vše vrátí a restartuje. | Bilgisayar değişikliklerden sonra yeniden başladı. Her şey çalışıyor mu? Açılıştan sonra {p} dakika içinde onaylamazsan program hepsini geri alır ve yeniden başlatır. | ПК перезагрузился после изменений. Всё работает? Без подтверждения в течение {p} минут после запуска программа всё откатит и перезагрузит ПК. | Počítač sa po zmenách reštartoval. Funguje všetko? Ak to do {p} minút od štartu nepotvrdíš, program všetko vráti a reštartuje. | Комп'ютер перезавантажився після змін. Усе працює? Якщо не підтвердити протягом {p} хв від запуску, програма все скасує і перезавантажить комп'ютер. | 电脑在更改后已重启。一切正常吗？如果启动后 {p} 分钟内未确认，程序会全部撤销并重启。
Minden rendben | Everything works | Alles in Ordnung | Todo funciona | Tout fonctionne | Wszystko działa | Funziona tutto | Está tudo certo | Totul funcționează | Vše funguje | Her şey çalışıyor | Всё работает | Všetko funguje | Усе працює | 一切正常
Ezekre figyelj: | Watch out for these: | Darauf achten: | Atención a estos: | Attention à ceux-ci : | Zwróć uwagę na: | Fai attenzione a queste: | Atenção a estes: | Atenție la acestea: | Na tato si dej pozor: | Bunlara dikkat et: | Обратите внимание: | Na toto si daj pozor: | Зверніть увагу на це: | 请注意：
Steam indítási beállítás | Steam launch option | Steam-Startoption | Opción de lanzamiento de Steam | Option de lancement Steam | Opcja uruchamiania Steam | Opzione di avvio di Steam | Opção de inicialização do Steam | Opțiune de lansare Steam | Možnost spuštění Steamu | Steam başlatma seçeneği | Параметр запуска Steam | Možnosť spustenia v Steame | Параметр запуску Steam | Steam 启动选项
Másold be a játék tulajdonságainál az indítási beállításokhoz. | Paste it into the launch options in the game's properties. | Füge sie in den Eigenschaften des Spiels bei den Startoptionen ein. | Pégala en las opciones de lanzamiento, en las propiedades del juego. | Collez-la dans les options de lancement, dans les propriétés du jeu. | Wklej ją w opcjach uruchamiania we właściwościach gry. | Incollala nelle opzioni di avvio, nelle proprietà del gioco. | Cole nas opções de inicialização, nas propriedades do jogo. | Lipește-o la opțiunile de lansare, în proprietățile jocului. | Vlož ji do možností spuštění ve vlastnostech hry. | Oyunun özelliklerindeki başlatma seçeneklerine yapıştır. | Вставьте в параметры запуска в свойствах игры. | Vlož ju do možností spustenia vo vlastnostiach hry. | Вставте його в параметри запуску у властивостях гри. | 粘贴到游戏属性的启动选项中。
Törlés a listából | Remove from list | Aus der Liste entfernen | Quitar de la lista | Retirer de la liste | Usuń z listy | Rimuovi dall'elenco | Remover da lista | Elimină din listă | Odebrat ze seznamu | Listeden kaldır | Убрать из списка | Odstrániť zo zoznamu | Прибрати зі списку | 从列表移除
Nem állt vissza: {n} | Not restored: {n} | Nicht zurückgesetzt: {n} | No se restauró: {n} | Non rétabli : {n} | Nie przywrócono: {n} | Non ripristinato: {n} | Não restaurado: {n} | Nerestaurat: {n} | Neobnoveno: {n} | Geri alınamadı: {n} | Не восстановлено: {n} | Nevrátilo sa: {n} | Не відновлено: {n} | 未恢复：{n}
Minden visszaállt. | Everything is restored. | Alles ist zurückgesetzt. | Todo se ha restaurado. | Tout est rétabli. | Wszystko przywrócono. | Tutto ripristinato. | Tudo foi restaurado. | Totul a fost restaurat. | Vše je obnoveno. | Her şey geri alındı. | Всё восстановлено. | Všetko je vrátené. | Усе відновлено. | 已全部恢复。
Mérés módosítás előtt | Measure before changes | Vor der Änderung messen | Medir antes del cambio | Mesurer avant | Zmierz przed zmianą | Misura prima delle modifiche | Medir antes da alteração | Măsoară înainte de modificare | Změřit před změnou | Değişiklikten önce ölç | Замер до изменений | Zmerať pred zmenami | Виміряти до змін | 更改前测试
Mérés módosítás után | Measure after changes | Nach der Änderung messen | Medir después del cambio | Mesurer après | Zmierz po zmianie | Misura dopo le modifiche | Medir depois da alteração | Măsoară după modificare | Změřit po změně | Değişiklikten sonra ölç | Замер после изменений | Zmerať po zmenách | Виміряти після змін | 更改后测试
Időzítőteszt | Timer test | Timer-Test | Prueba del temporizador | Test du minuteur | Test zegara | Test del timer | Teste do temporizador | Test de temporizator | Test časovače | Zamanlayıcı testi | Тест таймера | Test časovača | Тест таймера | 计时器测试
Megméri, melyik érték ébreszti a legpontosabban a programokat ezen a gépen. A Játék mód ezt használja. | Measures which value wakes programs most precisely on this PC. Game Mode uses it. | Misst, welcher Wert Programme auf diesem PC am genauesten weckt. Der Spielmodus nutzt ihn. | Mide qué valor despierta los programas con más precisión en este PC. El modo juego lo usa. | Mesure quelle valeur réveille les programmes le plus précisément sur ce PC. Le mode jeu l'utilise. | Mierzy, która wartość najdokładniej budzi programy na tym komputerze. Używa jej tryb gry. | Misura quale valore risveglia i programmi con più precisione su questo PC. Lo usa la modalità gioco. | Mede qual valor acorda os programas com mais precisão neste PC. O modo jogo o utiliza. | Măsoară ce valoare trezește programele cel mai precis pe acest PC. Modul joc o folosește. | Změří, která hodnota na tomto PC budí programy nejpřesněji. Používá ji herní režim. | Bu bilgisayarda programları en hassas hangi değerin uyandırdığını ölçer. Oyun modu bunu kullanır. | Измеряет, какое значение точнее всего будит программы на этом ПК. Его использует игровой режим. | Zmeria, ktorá hodnota na tomto počítači najpresnejšie zobúdza programy. Používa ju Herný režim. | Вимірює, яке значення найточніше будить програми на цьому комп'ютері. Ним користується ігровий режим. | 测出这台电脑上唤醒程序最精确的数值，供游戏模式使用。
Hálózat mérése | Test network | Netzwerk testen | Medir la red | Tester le réseau | Zmierz sieć | Testa la rete | Testar rede | Testează rețeaua | Změřit síť | Ağı ölç | Проверить сеть | Zmerať sieť | Перевірити мережу | 测试网络
DNS-kiszolgálók mérése | Test DNS servers | DNS-Server testen | Medir servidores DNS | Tester les serveurs DNS | Zmierz serwery DNS | Testa i server DNS | Testar servidores DNS | Testează serverele DNS | Změřit servery DNS | DNS sunucularını ölç | Проверить DNS-серверы | Zmerať servery DNS | Перевірити DNS-сервери | 测试 DNS 服务器
Ingadozás | Jitter | Schwankung | Fluctuación | Gigue | Wahania | Variazione | Variação | Variație | Kolísání | Dalgalanma | Колебания | Kolísanie | Коливання | 抖动
Csomagvesztés | Packet loss | Paketverlust | Pérdida de paquetes | Perte de paquets | Utrata pakietów | Pacchetti persi | Perda de pacotes | Pierdere de pachete | Ztráta paketů | Paket kaybı | Потеря пакетов | Strata paketov | Втрата пакетів | 丢包
Ellenőrizd az internetet | Check your internet connection | Prüfe die Internetverbindung | Revisa la conexión a internet | Vérifiez la connexion internet | Sprawdź połączenie z internetem | Controlla la connessione internet | Verifique a internet | Verifică conexiunea la internet | Zkontroluj internet | İnternet bağlantını denetle | Проверьте интернет | Skontroluj pripojenie na internet | Перевірте з'єднання з інтернетом | 请检查网络连接
Ping letöltés közben | Ping while downloading | Ping beim Download | Ping durante la descarga | Ping pendant un téléchargement | Ping podczas pobierania | Ping durante il download | Ping durante o download | Ping în timpul descărcării | Ping při stahování | İndirme sırasında ping | Пинг при загрузке | Ping počas sťahovania | Пінг під час завантаження | 下载时的延迟
Nem indul | Does not start | Startet nicht | No se inicia | Ne démarre pas | Nie uruchamia się | Non parte | Não inicia | Nu pornește | Nespouští se | Başlamaz | Не запускается | Nespúšťa sa | Не запускається | 不启动
Még nincs módosítás. | No changes yet. | Noch keine Änderungen. | Aún no hay cambios. | Aucun changement pour l'instant. | Jeszcze brak zmian. | Ancora nessuna modifica. | Nenhuma alteração ainda. | Nicio modificare încă. | Zatím žádné změny. | Henüz değişiklik yok. | Изменений пока нет. | Zatiaľ žiadne zmeny. | Змін ще немає. | 还没有更改。
Program beállításainak alaphelyzete | Reset the program's own settings | Programmeinstellungen zurücksetzen | Restablecer los ajustes del programa | Réinitialiser les réglages du programme | Resetuj ustawienia programu | Ripristina le impostazioni del programma | Redefinir os ajustes do programa | Resetează setările programului | Obnovit nastavení programu | Programın ayarlarını sıfırla | Сбросить настройки программы | Obnoviť vlastné nastavenia programu | Скинути параметри самої програми | 重置程序自身的设置
A módosításokhoz újraindítás kell. Utána erősítsd meg, hogy minden működik. | The changes need a restart. After that, confirm that everything works. | Die Änderungen brauchen einen Neustart. Bestätige danach, dass alles funktioniert. | Los cambios necesitan un reinicio. Después confirma que todo funciona. | Les changements exigent un redémarrage. Confirmez ensuite que tout fonctionne. | Zmiany wymagają ponownego uruchomienia. Potem potwierdź, że wszystko działa. | Le modifiche richiedono un riavvio. Poi conferma che tutto funziona. | As alterações exigem reinício. Depois confirme que tudo funciona. | Modificările cer o repornire. Apoi confirmă că totul funcționează. | Změny vyžadují restart. Potom potvrď, že vše funguje. | Değişiklikler yeniden başlatma ister. Sonra her şeyin çalıştığını onayla. | Изменениям нужна перезагрузка. После неё подтвердите, что всё работает. | Zmeny potrebujú reštart. Potom potvrď, že všetko funguje. | Змінам потрібне перезавантаження. Потім підтвердьте, що все працює. | 更改需要重启后生效。之后请确认一切正常。
Újraindítás most | Restart now | Jetzt neu starten | Reiniciar ahora | Redémarrer maintenant | Uruchom ponownie teraz | Riavvia ora | Reiniciar agora | Repornește acum | Restartovat teď | Şimdi yeniden başlat | Перезагрузить сейчас | Reštartovať teraz | Перезавантажити зараз | 立即重启
újraindítás kell | needs a restart | Neustart nötig | requiere reinicio | redémarrage requis | wymaga ponownego uruchomienia | richiede riavvio | exige reinício | necesită repornire | vyžaduje restart | yeniden başlatma gerekir | нужна перезагрузка | treba reštart | потрібне перезавантаження | 需要重启
Nem sikerült: | Failed: | Fehlgeschlagen: | Falló: | Échec : | Nie udało się: | Non riuscito: | Falhou: | Nereușit: | Nepodařilo se: | Başarısız: | Не удалось: | Nepodarilo sa: | Не вдалося: | 失败：
Másolás | Copy | Kopieren | Copiar | Copier | Kopiuj | Copia | Copiar | Copiază | Kopírovat | Kopyala | Копировать | Kopírovať | Копіювати | 复制
Letöltési oldal | Download page | Downloadseite | Página de descarga | Page de téléchargement | Strona pobierania | Pagina di download | Página de download | Pagina de descărcare | Stránka ke stažení | İndirme sayfası | Страница загрузки | Stránka na stiahnutie | Сторінка завантаження | 下载页面
Időzítő mérése | Test timer | Timer messen | Medir temporizador | Tester le minuteur | Zmierz zegar | Misura il timer | Medir temporizador | Măsoară temporizatorul | Změřit časovač | Zamanlayıcıyı ölç | Измерить таймер | Zmerať časovač | Виміряти таймер | 测试计时器
Magas | High | Hoch | Alto | Élevé | Wysoki | Alto | Alto | Ridicat | Vysoké | Yüksek | Высоко | Vysoké | Високе | 偏高
Ellenőrizd a kábelt | Check the cable | Prüfe das Kabel | Revisa el cable | Vérifiez le câble | Sprawdź kabel | Controlla il cavo | Verifique o cabo | Verifică cablul | Zkontroluj kabel | Kabloyu denetle | Проверьте кабель | Skontroluj kábel | Перевірте кабель | 检查网线
Letöltés közben akadhat a játék. A routeren kapcsold be a QoS-t | Games may lag during downloads. Turn on QoS in the router | Bei Downloads kann das Spiel haken. Aktiviere QoS im Router | El juego puede ir mal durante descargas. Activa QoS en el router | Le jeu peut ralentir pendant un téléchargement. Activez la QoS du routeur | Podczas pobierania gra może się zacinać. Włącz QoS w routerze | Durante i download il gioco può rallentare. Attiva QoS nel router | O jogo pode travar durante downloads. Ative o QoS no roteador | Jocul poate sacada în timpul descărcărilor. Activează QoS în router | Při stahování se hra může sekat. Zapni v routeru QoS | İndirme sırasında oyun takılabilir. Yönlendiricide QoS'u aç | При загрузках игра может лагать. Включите QoS в роутере | Hry sa pri sťahovaní môžu sekať. Zapni QoS v routeri | Під час завантажень ігри можуть лагати. Увімкніть QoS у роутері | 下载时游戏可能卡顿。请在路由器中开启 QoS
Véglegesen törlődik, nem vonható vissza: | This is deleted for good and cannot be undone: | Wird endgültig gelöscht und lässt sich nicht zurücknehmen: | Se borrará para siempre y no se puede deshacer: | Suppression définitive, sans retour possible : | Zostanie trwale usunięte, bez możliwości cofnięcia: | Verrà eliminato per sempre, senza possibilità di annullare: | Será excluído para sempre, sem como desfazer: | Se șterge definitiv, fără cale de întoarcere: | Bude trvale smazáno, nelze vrátit: | Kalıcı olarak silinir, geri alınamaz: | Будет удалено навсегда, без возможности отката: | Toto sa vymaže natrvalo a nedá sa vrátiť: | Це буде видалено назавжди без можливості повернути: | 以下内容将被永久删除，无法恢复：
Elfogadható | Acceptable | Akzeptabel | Aceptable | Acceptable | Do przyjęcia | Accettabile | Aceitável | Acceptabil | Přijatelné | Kabul edilebilir | Приемлемо | Prijateľné | Прийнятно | 尚可
Rendszer szerint | Same as system | Wie das System | Como el sistema | Comme le système | Jak w systemie | Come il sistema | Como o sistema | Ca sistemul | Podle systému | Sistemle aynı | Как в системе | Podľa systému | Як у системі | 跟随系统
Sötét | Dark | Dunkel | Oscuro | Sombre | Ciemny | Scuro | Escuro | Întunecat | Tmavý | Koyu | Тёмный | Tmavý | Темна | 深色
Világos | Light | Hell | Claro | Clair | Jasny | Chiaro | Claro | Luminos | Světlý | Açık | Светлый | Svetlý | Світла | 浅色
ezt használja | in use | wird verwendet | en uso | utilisé | używany | in uso | em uso | folosit | používá se | kullanılıyor | используется | používa toto | використовується | 正在使用
Processzoridő: rövid, egyenletes szeletek | CPU time: short, even slices | CPU-Zeit: kurze, gleiche Abschnitte | Tiempo de CPU: tramos cortos e iguales | Temps CPU : tranches courtes et égales | Czas procesora: krótkie, równe odcinki | Tempo CPU: intervalli brevi e uguali | Tempo de CPU: fatias curtas e iguais | Timp CPU: felii scurte și egale | Čas procesoru: krátké, stejné úseky | İşlemci süresi: kısa, eşit dilimler | Время ЦП: короткие равные отрезки | Čas procesora: krátke, rovnaké úseky | Час процесора: короткі рівні відрізки | 处理器时间：短而均匀
Kiszámítható időosztás a játék és a háttér között (0x2A). | Predictable time sharing between the game and the background (0x2A). | Berechenbare Aufteilung zwischen Spiel und Hintergrund (0x2A). | Reparto predecible entre el juego y el segundo plano (0x2A). | Partage prévisible entre le jeu et l'arrière-plan (0x2A). | Przewidywalny podział między grę a tło (0x2A). | Suddivisione prevedibile tra gioco e background (0x2A). | Divisão previsível entre o jogo e o segundo plano (0x2A). | Împărțire previzibilă între joc și fundal (0x2A). | Předvídatelné dělení mezi hru a pozadí (0x2A). | Oyun ile arka plan arasında öngörülebilir paylaşım (0x2A). | Предсказуемое деление между игрой и фоном (0x2A). | Predvídateľné delenie času medzi hru a pozadie (0x2A). | Передбачуваний поділ часу між грою та фоном (0x2A). | 在游戏和后台之间稳定分配时间（0x2A）。
Processzoridő: előny az aktív ablaknak | CPU time: boost for the active window | CPU-Zeit: Vorteil für das aktive Fenster | Tiempo de CPU: ventaja para la ventana activa | Temps CPU : avantage à la fenêtre active | Czas procesora: przewaga aktywnego okna | Tempo CPU: vantaggio alla finestra attiva | Tempo de CPU: vantagem para a janela ativa | Timp CPU: avantaj pentru fereastra activă | Čas procesoru: výhoda pro aktivní okno | İşlemci süresi: etkin pencereye öncelik | Время ЦП: преимущество активного окна | Čas procesora: viac pre aktívne okno | Час процесора: перевага активного вікна | 处理器时间：优先当前窗口
Az előtérben lévő program több időt kap (0x26). Ez a Windows „Programok” módja. | The program in front gets more time (0x26). This is the Windows "Programs" mode. | Das vordere Programm bekommt mehr Zeit (0x26). Das ist der Windows-Modus „Programme“. | El programa en primer plano recibe más tiempo (0x26). Es el modo «Programas» de Windows. | Le programme au premier plan reçoit plus de temps (0x26). C'est le mode « Programmes » de Windows. | Program na wierzchu dostaje więcej czasu (0x26). To tryb „Programy” w Windows. | Il programma in primo piano riceve più tempo (0x26). È la modalità "Programmi" di Windows. | O programa em primeiro plano recebe mais tempo (0x26). É o modo "Programas" do Windows. | Programul din față primește mai mult timp (0x26). E modul „Programe” din Windows. | Program v popředí dostává více času (0x26). Je to režim Windows „Programy“. | Öndeki program daha çok süre alır (0x26). Bu, Windows'un "Programlar" modudur. | Программа на переднем плане получает больше времени (0x26). Это режим Windows «Программы». | Program v popredí dostane viac času (0x26). Je to režim Windows „Programy“. | Програма на передньому плані отримує більше часу (0x26). Це режим Windows «Програми». | 前台程序获得更多时间（0x26）。即 Windows 的“程序”模式。
Processzoridő: hosszú szeletek előnnyel | CPU time: long slices with a boost | CPU-Zeit: lange Abschnitte mit Vorteil | Tiempo de CPU: tramos largos con ventaja | Temps CPU : tranches longues avec avantage | Czas procesora: długie odcinki z przewagą | Tempo CPU: intervalli lunghi con vantaggio | Tempo de CPU: fatias longas com vantagem | Timp CPU: felii lungi cu avantaj | Čas procesoru: dlouhé úseky s výhodou | İşlemci süresi: öncelikli uzun dilimler | Время ЦП: длинные отрезки с преимуществом | Čas procesora: dlhé úseky s uprednostnením | Час процесора: довгі відрізки з перевагою | 处理器时间：长时间片并优先
Ritkább váltás, az aktív ablak előnyével (0x16). Méréssel érdemes ellenőrizni. | Fewer switches, with a boost for the active window (0x16). Best checked by measuring. | Seltener Wechsel, mit Vorteil für das aktive Fenster (0x16). Am besten nachmessen. | Menos cambios, con ventaja para la ventana activa (0x16). Conviene medirlo. | Moins de changements, avantage à la fenêtre active (0x16). À vérifier par une mesure. | Rzadsze przełączanie z przewagą aktywnego okna (0x16). Warto zmierzyć. | Meno cambi, con vantaggio alla finestra attiva (0x16). Meglio verificare misurando. | Menos trocas, com vantagem para a janela ativa (0x16). Vale medir. | Mai puține comutări, cu avantaj pentru fereastra activă (0x16). Merită măsurat. | Méně přepínání, s výhodou pro aktivní okno (0x16). Vyplatí se změřit. | Daha az geçiş, etkin pencereye öncelik (0x16). Ölçerek denemek iyi olur. | Меньше переключений, активное окно в приоритете (0x16). Лучше проверить замером. | Menej prepínania, aktívne okno má prednosť (0x16). Najlepšie overiť meraním. | Менше перемикань, перевага активного вікна (0x16). Краще перевірити вимірюванням. | 切换更少，优先当前窗口（0x16）。最好通过测试确认。
Processzoridő: hosszú, egyforma szeletek | CPU time: long, even slices | CPU-Zeit: lange, gleiche Abschnitte | Tiempo de CPU: tramos largos e iguales | Temps CPU : tranches longues et égales | Czas procesora: długie, równe odcinki | Tempo CPU: intervalli lunghi e uguali | Tempo de CPU: fatias longas e iguais | Timp CPU: felii lungi și egale | Čas procesoru: dlouhé, stejné úseky | İşlemci süresi: uzun, eşit dilimler | Время ЦП: длинные равные отрезки | Čas procesora: dlhé, rovnaké úseky | Час процесора: довгі рівні відрізки | 处理器时间：长而均匀
Ritkább váltás, előny nélkül (0x18). Inkább szerverekre való. | Fewer switches, no boost (0x18). Better suited to servers. | Seltener Wechsel, kein Vorteil (0x18). Eher für Server. | Menos cambios, sin ventaja (0x18). Más propio de servidores. | Moins de changements, sans avantage (0x18). Plutôt pour les serveurs. | Rzadsze przełączanie bez przewagi (0x18). Raczej dla serwerów. | Meno cambi, nessun vantaggio (0x18). Più adatto ai server. | Menos trocas, sem vantagem (0x18). Mais indicado para servidores. | Mai puține comutări, fără avantaj (0x18). Mai potrivit pentru servere. | Méně přepínání, bez výhody (0x18). Spíš pro servery. | Daha az geçiş, öncelik yok (0x18). Daha çok sunucular için. | Меньше переключений, без преимущества (0x18). Скорее для серверов. | Menej prepínania, bez uprednostnenia (0x18). Hodí sa skôr na server. | Менше перемикань, без переваги (0x18). Радше для серверів. | 切换更少，无优先（0x18）。更适合服务器。
Kevesebb tartalék a háttérnek | Smaller reserve for the background | Weniger Reserve für den Hintergrund | Menos reserva para el segundo plano | Moins de réserve pour l'arrière-plan | Mniejsza rezerwa dla tła | Meno riserva per il background | Menos reserva para o segundo plano | Rezervă mai mică pentru fundal | Menší rezerva pro pozadí | Arka plana daha az pay | Меньше резерва для фона | Menšia rezerva pre pozadie | Менший запас для фону | 减少后台预留
A multimédiás ütemező 20% helyett 10%-ot tart fenn háttérmunkára. | The multimedia scheduler keeps 10% for background work instead of 20%. | Der Multimedia-Planer reserviert 10 % statt 20 % für den Hintergrund. | El planificador multimedia reserva un 10 % en vez de un 20 %. | Le planificateur multimédia réserve 10 % au lieu de 20 %. | Harmonogram multimediów rezerwuje 10% zamiast 20%. | Lo scheduler multimediale riserva il 10% invece del 20%. | O agendador multimídia reserva 10% em vez de 20%. | Planificatorul multimedia rezervă 10% în loc de 20%. | Multimediální plánovač rezervuje 10 % místo 20 %. | Multimedya zamanlayıcısı arka plana %20 yerine %10 ayırır. | Мультимедийный планировщик оставляет фону 10% вместо 20%. | Multimediálny plánovač necháva pre pozadie 10 % namiesto 20 %. | Планувальник мультимедіа лишає фону 10% замість 20%. | 多媒体调度器为后台预留 10%，而不是 20%。
Magasabb játékosztály az ütemezőben | Higher game class in the scheduler | Höhere Spieleklasse im Planer | Clase de juegos más alta en el planificador | Classe de jeu plus élevée | Wyższa klasa gier w harmonogramie | Classe giochi più alta nello scheduler | Classe de jogos mais alta no agendador | Clasă de jocuri mai înaltă în planificator | Vyšší herní třída v plánovači | Zamanlayıcıda daha yüksek oyun sınıfı | Повышенный класс игр в планировщике | Vyššia herná trieda v plánovači | Вищий ігровий клас у планувальнику | 提高游戏在调度器中的级别
Azokra a játékokra hat, amelyek a Windows „Games” osztályát használják. | Affects games that use the Windows "Games" class. | Wirkt auf Spiele, die die Windows-Klasse „Games“ nutzen. | Afecta a juegos que usan la clase «Games» de Windows. | Agit sur les jeux qui utilisent la classe « Games » de Windows. | Działa na gry używające klasy „Games” w Windows. | Agisce sui giochi che usano la classe "Games" di Windows. | Afeta jogos que usam a classe "Games" do Windows. | Afectează jocurile care folosesc clasa „Games” din Windows. | Působí na hry, které používají třídu Windows „Games“. | Windows'un "Games" sınıfını kullanan oyunları etkiler. | Действует на игры, использующие класс Windows «Games». | Pôsobí na hry, ktoré používajú triedu Windows „Games“. | Діє на ігри, що використовують клас Windows «Games». | 对使用 Windows “Games” 级别的游戏有效。
Háttérfelvétel ki | Background recording off | Hintergrundaufnahme aus | Grabación en segundo plano desactivada | Enregistrement en arrière-plan désactivé | Nagrywanie w tle wyłączone | Registrazione in background disattivata | Gravação em segundo plano desativada | Înregistrare în fundal oprită | Nahrávání na pozadí vypnuto | Arka plan kaydı kapalı | Фоновая запись отключена | Nahrávanie na pozadí vyp. | Фоновий запис вимк. | 关闭后台录制
A Game Bar nem rögzít folyamatosan a háttérben. | The Game Bar does not keep recording in the background. | Die Game Bar nimmt nicht ständig im Hintergrund auf. | La Game Bar no graba continuamente en segundo plano. | La Game Bar n'enregistre plus en continu. | Game Bar nie nagrywa ciągle w tle. | La Game Bar non registra di continuo in background. | A Game Bar não grava o tempo todo em segundo plano. | Game Bar nu mai înregistrează continuu în fundal. | Game Bar na pozadí stále nenahrává. | Game Bar arka planda sürekli kayıt yapmaz. | Game Bar не ведёт постоянную запись в фоне. | Game Bar nenahráva stále na pozadí. | Game Bar не веде постійний запис у фоні. | Game Bar 不再在后台持续录制。
A Game Bar felvétele és az „előző 30 másodperc” mentése nem működik. | Game Bar recording and "save the last 30 seconds" stop working. | Aufnahmen mit der Game Bar und „letzte 30 Sekunden“ funktionieren nicht mehr. | Dejan de funcionar la grabación de la Game Bar y «últimos 30 segundos». | L'enregistrement de la Game Bar et « les 30 dernières secondes » ne marchent plus. | Nagrywanie w Game Bar i „ostatnie 30 sekund” przestaną działać. | La registrazione della Game Bar e gli "ultimi 30 secondi" non funzionano più. | A gravação da Game Bar e os "últimos 30 segundos" deixam de funcionar. | Înregistrarea din Game Bar și „ultimele 30 de secunde” nu mai funcționează. | Nahrávání v Game Baru a „posledních 30 sekund“ přestane fungovat. | Game Bar kaydı ve "son 30 saniye" çalışmaz. | Запись Game Bar и «последние 30 секунд» перестанут работать. | Nahrávanie Game Bar a „uložiť posledných 30 sekúnd“ nefunguje. | Запис Game Bar і «зберегти останні 30 секунд» не працюють. | Game Bar 录制和“保存最近 30 秒”将无法使用。
Xbox gomb ne nyissa a Game Bart | Xbox button does not open the Game Bar | Xbox-Taste öffnet die Game Bar nicht | El botón Xbox no abre la Game Bar | Le bouton Xbox n'ouvre plus la Game Bar | Przycisk Xbox nie otwiera Game Bar | Il tasto Xbox non apre la Game Bar | O botão Xbox não abre a Game Bar | Butonul Xbox nu deschide Game Bar | Tlačítko Xbox neotevírá Game Bar | Xbox düğmesi Game Bar'ı açmaz | Кнопка Xbox не открывает Game Bar | Tlačidlo Xbox neotvorí Game Bar | Кнопка Xbox не відкриває Game Bar | Xbox 键不打开 Game Bar
Kontrollerrel játszva nem ugrik fel véletlenül. | It will not pop up by accident when you play with a controller. | Sie erscheint beim Spielen mit Controller nicht versehentlich. | No aparece por accidente al jugar con mando. | Elle n'apparaît plus par accident à la manette. | Nie wyskoczy przypadkiem podczas gry na padzie. | Non compare per sbaglio quando giochi con il controller. | Não aparece sem querer ao jogar com controle. | Nu apare din greșeală când joci cu controllerul. | Při hraní s ovladačem nevyskočí omylem. | Kontrolcüyle oynarken yanlışlıkla açılmaz. | Не всплывёт случайно при игре с геймпадом. | Pri hraní s ovládačom nevyskočí omylom. | Не вискочить випадково під час гри з контролером. | 用手柄玩时不会误触弹出。
Windows Játék mód be | Windows Game Mode on | Windows-Spielmodus an | Modo Juego de Windows activado | Mode Jeu de Windows activé | Tryb gry Windows włączony | Modalità gioco di Windows attiva | Modo de Jogo do Windows ativado | Mod joc Windows pornit | Herní režim Windows zapnutý | Windows Oyun Modu açık | Игровой режим Windows включён | Herný režim Windows zap. | Ігровий режим Windows увімк. | 开启 Windows 游戏模式
Játék közben a Windows visszafogja a frissítéseket és a háttérmunkát. | Windows holds back updates and background work while you play. | Windows bremst beim Spielen Updates und Hintergrundarbeit. | Windows frena actualizaciones y tareas de fondo mientras juegas. | Windows freine les mises à jour et les tâches de fond pendant le jeu. | Podczas gry Windows wstrzymuje aktualizacje i pracę w tle. | Windows frena aggiornamenti e attività di fondo mentre giochi. | O Windows segura atualizações e tarefas de fundo enquanto você joga. | Windows amână actualizările și activitatea de fundal cât joci. | Windows při hraní brzdí aktualizace a práci na pozadí. | Oynarken Windows güncellemeleri ve arka plan işlerini kısar. | Во время игры Windows сдерживает обновления и фоновую работу. | Windows počas hry brzdí aktualizácie a prácu na pozadí. | Windows стримує оновлення та фонову роботу під час гри. | 玩游戏时 Windows 会限制更新和后台工作。
Egérgyorsítás ki | Mouse acceleration off | Mausbeschleunigung aus | Aceleración del ratón desactivada | Accélération de la souris désactivée | Przyspieszenie myszy wyłączone | Accelerazione del mouse disattivata | Aceleração do mouse desativada | Accelerarea mouse-ului oprită | Akcelerace myši vypnuta | Fare hızlandırması kapalı | Ускорение мыши отключено | Zrýchlenie myši vyp. | Прискорення миші вимк. | 关闭鼠标加速
Azonos kézmozdulat mindig azonos távolságot ad. | The same hand movement always gives the same distance. | Gleiche Handbewegung ergibt immer gleiche Strecke. | El mismo gesto recorre siempre la misma distancia. | Le même geste donne toujours la même distance. | Ten sam ruch ręki zawsze daje tę samą odległość. | Lo stesso gesto copre sempre la stessa distanza. | O mesmo movimento sempre dá a mesma distância. | Aceeași mișcare dă mereu aceeași distanță. | Stejný pohyb ruky dá vždy stejnou vzdálenost. | Aynı el hareketi hep aynı mesafeyi verir. | Одинаковое движение руки всегда даёт одинаковый путь. | Rovnaký pohyb ruky dá vždy rovnakú vzdialenosť. | Однаковий рух руки завжди дає однакову відстань. | 同样的手部动作总是移动同样的距离。
Új bejelentkezés után él. | Takes effect after signing in again. | Wirkt nach erneuter Anmeldung. | Se aplica al volver a iniciar sesión. | Prend effet à la prochaine connexion. | Działa po ponownym zalogowaniu. | Ha effetto al prossimo accesso. | Vale após entrar de novo na conta. | Are efect după o nouă autentificare. | Projeví se po novém přihlášení. | Yeniden oturum açınca geçerli olur. | Вступит в силу после повторного входа. | Prejaví sa po novom prihlásení. | Діє після повторного входу. | 重新登录后生效。
Leggyorsabb billentyűismétlés | Fastest key repeat | Schnellste Tastenwiederholung | Repetición de teclas más rápida | Répétition des touches la plus rapide | Najszybsze powtarzanie klawiszy | Ripetizione tasti più veloce | Repetição de teclas mais rápida | Repetare rapidă a tastelor | Nejrychlejší opakování kláves | En hızlı tuş tekrarı | Самый быстрый повтор клавиш | Najrýchlejšie opakovanie klávesov | Найшвидший повтор клавіш | 最快的按键重复
Rövidebb várakozás és sűrűbb ismétlés nyomva tartáskor. | Shorter delay and faster repeat when a key is held. | Kürzere Verzögerung und schnellere Wiederholung beim Halten. | Menos espera y repetición más rápida al mantener una tecla. | Délai plus court et répétition plus rapide touche maintenue. | Krótsze opóźnienie i szybsze powtarzanie przy przytrzymaniu. | Attesa più breve e ripetizione più rapida tenendo premuto. | Espera menor e repetição mais rápida ao segurar a tecla. | Întârziere mai mică și repetare mai rapidă la apăsare lungă. | Kratší prodleva a rychlejší opakování při držení. | Tuşa basılı tutunca daha kısa bekleme, daha hızlı tekrar. | Короче задержка и быстрее повтор при удержании. | Kratšie čakanie a rýchlejšie opakovanie pri podržaní. | Коротша пауза й частіший повтор під час утримання. | 按住按键时等待更短、重复更快。
Beragadó billentyűk ablaka ki | Sticky Keys prompt off | Abfrage für Einrastfunktion aus | Aviso de teclas especiales desactivado | Invite des touches rémanentes désactivée | Okno klawiszy trwałych wyłączone | Avviso tasti permanenti disattivato | Aviso das teclas de aderência desativado | Fereastra Taste adezive oprită | Okno jedním prstem vypnuto | Yapışkan tuşlar penceresi kapalı | Окно залипания клавиш отключено | Okno lepkavých klávesov vyp. | Вікно залипання клавіш вимк. | 关闭粘滞键提示
Az öt Shift nem dob ki a játékból. | Pressing Shift five times does not throw you out of the game. | Fünfmal Umschalt wirft dich nicht aus dem Spiel. | Pulsar Mayús cinco veces no te saca del juego. | Cinq appuis sur Maj ne vous sortent plus du jeu. | Pięć razy Shift nie wyrzuci cię z gry. | Premere Shift cinque volte non ti butta fuori dal gioco. | Apertar Shift cinco vezes não tira você do jogo. | Cinci apăsări pe Shift nu te scot din joc. | Pět stisků Shiftu tě nevyhodí ze hry. | Beş kez Shift seni oyundan atmaz. | Пять нажатий Shift не выбросят из игры. | Päťkrát Shift ťa nevyhodí z hry. | П'ять натискань Shift не викинуть вас із гри. | 连按五次 Shift 不会把你弹出游戏。
Menük késleltetés nélkül | Menus without delay | Menüs ohne Verzögerung | Menús sin retraso | Menus sans délai | Menu bez opóźnienia | Menu senza ritardo | Menus sem atraso | Meniuri fără întârziere | Nabídky bez prodlevy | Gecikmesiz menüler | Меню без задержки | Ponuky bez oneskorenia | Меню без затримки | 菜单无延迟
Az almenük azonnal nyílnak. | Submenus open at once. | Untermenüs öffnen sofort. | Los submenús se abren al instante. | Les sous-menus s'ouvrent aussitôt. | Podmenu otwierają się od razu. | I sottomenu si aprono subito. | Os submenus abrem na hora. | Submeniurile se deschid imediat. | Podnabídky se otevřou hned. | Alt menüler hemen açılır. | Подменю открываются сразу. | Podponuky sa otvoria hneď. | Підменю відкриваються одразу. | 子菜单立即打开。
Áruházas appok ne fussanak a háttérben | Store apps do not run in the background | Store-Apps nicht im Hintergrund | Apps de la Tienda sin segundo plano | Applis du Store sans arrière-plan | Aplikacje ze Sklepu nie działają w tle | App dello Store non in background | Apps da Loja sem segundo plano | Aplicațiile din Store nu rulează în fundal | Aplikace ze Storu neběží na pozadí | Mağaza uygulamaları arka planda çalışmaz | Приложения из Store не работают в фоне | Aplikácie z Obchodu nebežia na pozadí | Програми з Магазину не працюють у фоні | 商店应用不在后台运行
Bezárás után nem dolgoznak tovább. | They stop working once closed. | Nach dem Schließen arbeiten sie nicht weiter. | Al cerrarlas dejan de trabajar. | Une fois fermées, elles s'arrêtent. | Po zamknięciu przestają działać. | Una volta chiuse smettono di lavorare. | Ao fechar, param de trabalhar. | După închidere nu mai lucrează. | Po zavření přestanou pracovat. | Kapatılınca çalışmayı bırakırlar. | После закрытия они прекращают работу. | Po zavretí nepracujú ďalej. | Після закриття вони не працюють далі. | 关闭后不再继续工作。
Egyes appok nem küldenek értesítést, amíg nincsenek nyitva. | Some apps send no notifications until opened. | Manche Apps melden sich erst, wenn sie offen sind. | Algunas apps no avisan hasta que las abres. | Certaines applis ne notifient plus tant qu'elles sont fermées. | Niektóre aplikacje nie wyślą powiadomień, dopóki ich nie otworzysz. | Alcune app non inviano notifiche finché non le apri. | Alguns apps só notificam depois de abertos. | Unele aplicații nu trimit notificări până nu le deschizi. | Některé aplikace nepošlou oznámení, dokud je neotevřeš. | Bazı uygulamalar açılana kadar bildirim göndermez. | Некоторые приложения не присылают уведомления, пока не открыты. | Niektoré aplikácie neposielajú upozornenia, kým ich neotvoríš. | Деякі програми не надсилають сповіщень, доки їх не відкрити. | 有些应用在打开之前不会发送通知。
Processzorfojtás ki | Power throttling off | Energiedrosselung aus | Limitación de energía desactivada | Bridage énergétique désactivé | Ograniczanie mocy wyłączone | Limitazione energetica disattivata | Limitação de energia desativada | Limitarea energiei oprită | Omezování výkonu vypnuto | Güç kısıtlaması kapalı | Ограничение мощности отключено | Úsporné brzdenie vyp. | Обмеження живлення вимк. | 关闭电源节流
A Windows nem lassítja takarékosságból a háttérprogramokat. | Windows does not slow background programs to save power. | Windows bremst Hintergrundprogramme nicht zum Stromsparen. | Windows no frena programas de fondo para ahorrar energía. | Windows ne ralentit plus les programmes de fond par économie. | Windows nie spowalnia programów w tle dla oszczędności. | Windows non rallenta i programmi in background per risparmiare. | O Windows não desacelera programas de fundo para poupar energia. | Windows nu încetinește programele de fundal ca să economisească. | Windows kvůli úspoře nezpomaluje programy na pozadí. | Windows güç tasarrufu için arka plan programlarını yavaşlatmaz. | Windows не замедляет фоновые программы ради экономии. | Windows nespomaľuje programy na pozadí kvôli úspore. | Windows не сповільнює фонові програми заради економії. | Windows 不会为省电而拖慢后台程序。
Laptopon fogy az akku. A Játék mód háttér-visszafogása ellen dolgozik. | Drains laptop batteries. Works against Game Mode holding back the background. | Kostet Akku am Laptop. Arbeitet gegen die Hintergrundbremse des Spielmodus. | Gasta batería en portátiles. Va en contra del freno de fondo del modo juego. | Use la batterie des portables. S'oppose au freinage de fond du mode jeu. | Zużywa baterię laptopa. Działa przeciw spowalnianiu tła w trybie gry. | Consuma la batteria dei portatili. Va contro il freno al background della modalità gioco. | Gasta bateria do notebook. Vai contra a contenção de fundo do modo jogo. | Consumă bateria laptopului. Se opune frânării fundalului din modul joc. | Vybíjí baterii notebooku. Jde proti brzdění pozadí v herním režimu. | Dizüstü pilini tüketir. Oyun modunun arka plan kısıtlamasına ters düşer. | Расходует батарею ноутбука. Мешает сдерживанию фона в игровом режиме. | Vybíja batériu notebooku. Pôsobí proti brzdeniu pozadia v Hernom režime. | Розряджає батарею ноутбука. Діє проти стримування фону в ігровому режимі. | 会消耗笔记本电池，并抵消游戏模式对后台的限制。
Pontos időzítő minden programnak | Precise timer for every program | Präziser Timer für alle Programme | Temporizador preciso para todos los programas | Minuteur précis pour tous les programmes | Dokładny zegar dla każdego programu | Timer preciso per tutti i programmi | Temporizador preciso para todos os programas | Temporizator precis pentru toate programele | Přesný časovač pro všechny programy | Her program için hassas zamanlayıcı | Точный таймер для всех программ | Presný časovač pre každý program | Точний таймер для кожної програми | 为所有程序使用精确计时器
Ha egy program pontos időzítőt kér, az az egész rendszerre érvényes. A Játék mód időzítője csak ezzel hat a játékra. | If one program asks for a precise timer, the whole system gets it. Game Mode's timer only affects the game with this on. | Fordert ein Programm einen präzisen Timer an, gilt er systemweit. Nur so wirkt der Timer des Spielmodus auf das Spiel. | Si un programa pide un temporizador preciso, vale para todo el sistema. Solo así el del modo juego afecta al juego. | Si un programme demande un minuteur précis, tout le système en profite. Sans cela, celui du mode jeu n'agit pas sur le jeu. | Gdy program poprosi o dokładny zegar, dostaje go cały system. Tylko wtedy zegar trybu gry działa na grę. | Se un programma chiede un timer preciso, vale per tutto il sistema. Solo così quello della modalità gioco agisce sul gioco. | Se um programa pede um temporizador preciso, ele vale para todo o sistema. Só assim o do modo jogo afeta o jogo. | Dacă un program cere un temporizator precis, îl primește tot sistemul. Doar așa cel din modul joc afectează jocul. | Když si program vyžádá přesný časovač, dostane ho celý systém. Jen tak časovač herního režimu působí na hru. | Bir program hassas zamanlayıcı isterse tüm sistem alır. Oyun modunun zamanlayıcısı oyunu ancak böyle etkiler. | Если программа запросит точный таймер, его получит вся система. Только так таймер игрового режима действует на игру. | Keď si presný časovač vyžiada jeden program, platí pre celý systém. Časovač Herného režimu pôsobí na hru len s týmto. | Якщо одна програма просить точний таймер, його отримує вся система. Таймер ігрового режиму діє на гру лише з цим. | 只要有一个程序请求精确计时器，整个系统都会使用。游戏模式的计时器只有开启此项才对游戏有效。
Kicsivel magasabb üresjárati fogyasztás. | Slightly higher idle power use. | Etwas höherer Verbrauch im Leerlauf. | Consumo en reposo algo mayor. | Consommation au repos un peu plus élevée. | Nieco większy pobór mocy w spoczynku. | Consumo a riposo leggermente maggiore. | Consumo ocioso um pouco maior. | Consum puțin mai mare în repaus. | O něco vyšší spotřeba v klidu. | Boştayken biraz daha fazla güç tüketir. | Чуть выше расход энергии в простое. | O niečo vyššia spotreba v pokoji. | Трохи більше споживання у спокої. | 空闲功耗略高。
Dinamikus ütemjel ki | Dynamic tick off | Dynamischer Takt aus | Tick dinámico desactivado | Tick dynamique désactivé | Dynamiczny takt wyłączony | Tick dinamico disattivato | Tick dinâmico desativado | Tick dinamic oprit | Dynamický tik vypnut | Dinamik tik kapalı | Динамический тик отключён | Dynamický takt vyp. | Динамічний такт вимк. | 关闭动态时钟
Az órajel-megszakítás üresjáratban sem áll le. Nincs rá bizonyíték, hogy segít. | The clock interrupt keeps running when idle. There is no evidence that it helps. | Der Takt-Interrupt läuft auch im Leerlauf. Ein Nutzen ist nicht belegt. | La interrupción del reloj sigue en reposo. No hay pruebas de que ayude. | L'interruption d'horloge continue au repos. Rien ne prouve que cela aide. | Przerwanie zegara działa też w spoczynku. Brak dowodów, że pomaga. | L'interrupt dell'orologio continua a riposo. Nessuna prova che aiuti. | A interrupção do relógio continua em repouso. Não há provas de que ajude. | Întreruperea ceasului continuă în repaus. Nu există dovezi că ajută. | Přerušení hodin běží i v klidu. Není doloženo, že pomáhá. | Saat kesmesi boştayken de sürer. İşe yaradığına dair kanıt yok. | Прерывание часов работает и в простое. Доказательств пользы нет. | Hodinové prerušenie beží aj v pokoji. Nie je dôkaz, že to pomáha. | Переривання годинника працює і в спокої. Немає доказів, що це допомагає. | 空闲时时钟中断也继续运行。没有证据表明有帮助。
Kényszerített platformóra törlése | Remove the forced platform clock | Erzwungene Plattformuhr entfernen | Quitar el reloj de plataforma forzado | Retirer l'horloge de plateforme forcée | Usuń wymuszony zegar platformy | Rimuovi l'orologio di piattaforma forzato | Remover o relógio de plataforma forçado | Elimină ceasul de platformă forțat | Odebrat vynucené hodiny platformy | Zorunlu platform saatini kaldır | Убрать принудительные часы платформы | Zrušiť vynútené hodiny platformy | Прибрати примусовий годинник платформи | 移除强制平台时钟
Eltávolítja a régi útmutatókból ismert useplatformclock beállítást, ami lassíthat. | Removes the useplatformclock setting known from old guides, which can slow things down. | Entfernt useplatformclock aus alten Anleitungen, was bremsen kann. | Quita useplatformclock, de guías antiguas, que puede ralentizar. | Supprime useplatformclock, issu de vieux guides, qui peut ralentir. | Usuwa znane ze starych poradników useplatformclock, które może spowalniać. | Rimuove useplatformclock, consigliato da vecchie guide, che può rallentare. | Remove o useplatformclock de guias antigos, que pode causar lentidão. | Elimină useplatformclock din ghiduri vechi, care poate încetini. | Odstraní useplatformclock ze starých návodů, které může zpomalovat. | Eski rehberlerdeki, yavaşlatabilen useplatformclock ayarını kaldırır. | Удаляет useplatformclock из старых руководств, который может замедлять. | Odstráni nastavenie useplatformclock známe zo starých návodov, ktoré môže spomaľovať. | Прибирає параметр useplatformclock зі старих порад, який може сповільнювати. | 移除旧教程中的 useplatformclock 设置，它可能拖慢系统。
F8 menü induláskor | F8 menu at startup | F8-Menü beim Start | Menú F8 al arrancar | Menu F8 au démarrage | Menu F8 przy starcie | Menu F8 all'avvio | Menu F8 na inicialização | Meniul F8 la pornire | Nabídka F8 při startu | Açılışta F8 menüsü | Меню F8 при запуске | Ponuka F8 pri štarte | Меню F8 під час запуску | 启动时的 F8 菜单
Könnyebb csökkentett módba jutni, ha baj van. | Easier to reach safe mode when something goes wrong. | Bei Problemen kommst du leichter in den abgesicherten Modus. | Más fácil entrar en modo seguro si algo falla. | Accès plus simple au mode sans échec en cas de souci. | Łatwiej wejść w tryb awaryjny, gdy coś pójdzie źle. | Più facile entrare in modalità provvisoria se qualcosa va storto. | Mais fácil entrar no modo de segurança se algo der errado. | Mai ușor de intrat în modul sigur dacă ceva nu merge. | Snazší přístup do nouzového režimu, když se něco pokazí. | Sorun çıkarsa güvenli moda girmek kolaylaşır. | Проще войти в безопасный режим при сбое. | Do núdzového režimu sa dostaneš ľahšie, keď sa niečo pokazí. | Легше потрапити в безпечний режим, коли щось зламалося. | 出问题时更容易进入安全模式。
Felugró értesítések ki | Pop-up notifications off | Benachrichtigungen aus | Notificaciones emergentes desactivadas | Notifications désactivées | Wyskakujące powiadomienia wyłączone | Notifiche a comparsa disattivate | Notificações pop-up desativadas | Notificări pop-up oprite | Vyskakovací oznámení vypnuta | Açılır bildirimler kapalı | Всплывающие уведомления отключены | Vyskakovacie upozornenia vyp. | Спливні сповіщення вимк. | 关闭弹出通知
Semmi nem ugrik a játék fölé. | Nothing pops up over the game. | Nichts erscheint über dem Spiel. | Nada aparece encima del juego. | Rien ne s'affiche par-dessus le jeu. | Nic nie wyskoczy nad grą. | Niente compare sopra il gioco. | Nada aparece por cima do jogo. | Nimic nu apare peste joc. | Nad hrou nic nevyskočí. | Oyunun üstüne bir şey çıkmaz. | Ничего не появится поверх игры. | Nad hrou nič nevyskočí. | Ніщо не вискакує поверх гри. | 游戏上方不会弹出任何内容。
Egyetlen program értesítése sem jelenik meg. | No program's notifications are shown. | Benachrichtigungen aller Programme bleiben aus. | No se muestran avisos de ningún programa. | Aucune notification d'aucun programme. | Nie zobaczysz powiadomień żadnego programu. | Non si vedono le notifiche di nessun programma. | Nenhum programa mostra notificações. | Nu apar notificările niciunui program. | Nezobrazí se oznámení žádného programu. | Hiçbir programın bildirimi görünmez. | Не показываются уведомления ни одной программы. | Neuvidíš upozornenia žiadneho programu. | Не видно сповіщень жодної програми. | 所有程序的通知都不显示。
Automatikus karbantartás ki | Automatic maintenance off | Automatische Wartung aus | Mantenimiento automático desactivado | Maintenance automatique désactivée | Automatyczna konserwacja wyłączona | Manutenzione automatica disattivata | Manutenção automática desativada | Întreținere automată oprită | Automatická údržba vypnuta | Otomatik bakım kapalı | Автоматическое обслуживание отключено | Automatická údržba vyp. | Автоматичне обслуговування вимк. | 关闭自动维护
Nem indul magától lemez- és rendszerkarbantartás. | Disk and system maintenance does not start by itself. | Laufwerks- und Systemwartung startet nicht von selbst. | El mantenimiento del disco y del sistema no arranca solo. | La maintenance du disque et du système ne démarre plus seule. | Konserwacja dysku i systemu nie rusza sama. | La manutenzione di disco e sistema non parte da sola. | A manutenção do disco e do sistema não começa sozinha. | Întreținerea discului și a sistemului nu pornește singură. | Údržba disku a systému se nespouští sama. | Disk ve sistem bakımı kendiliğinden başlamaz. | Обслуживание диска и системы не запускается само. | Údržba disku a systému sa nespustí sama. | Обслуговування диска та системи не запускається саме. | 磁盘和系统维护不会自行启动。
Az SSD karbantartását (TRIM) néha kézzel kell elindítani. | You need to run SSD maintenance (TRIM) by hand now and then. | Die SSD-Wartung (TRIM) musst du ab und zu selbst starten. | De vez en cuando hay que lanzar a mano el mantenimiento del SSD (TRIM). | Il faut lancer soi-même la maintenance du SSD (TRIM) de temps en temps. | Konserwację SSD (TRIM) trzeba czasem uruchomić ręcznie. | Ogni tanto devi avviare a mano la manutenzione dell'SSD (TRIM). | De vez em quando, faça a manutenção do SSD (TRIM) manualmente. | Din când în când trebuie pornită manual întreținerea SSD-ului (TRIM). | Údržbu SSD (TRIM) je třeba občas spustit ručně. | SSD bakımını (TRIM) ara sıra elle çalıştırman gerekir. | Обслуживание SSD (TRIM) нужно иногда запускать вручную. | Údržbu SSD (TRIM) treba občas spustiť ručne. | Обслуговування SSD (TRIM) треба іноді запускати вручну. | 需要偶尔手动运行 SSD 维护（TRIM）。
Gyorsabb leállás | Faster shutdown | Schnelleres Herunterfahren | Apagado más rápido | Arrêt plus rapide | Szybsze zamykanie | Spegnimento più rapido | Desligamento mais rápido | Oprire mai rapidă | Rychlejší vypínání | Daha hızlı kapanma | Быстрое выключение | Rýchlejšie vypnutie | Швидше вимкнення | 更快关机
Kevesebbet vár a be nem záródó programokra és szolgáltatásokra. | Waits less for programs and services that do not close. | Wartet kürzer auf Programme und Dienste, die nicht schließen. | Espera menos a programas y servicios que no se cierran. | Attend moins les programmes et services qui ne se ferment pas. | Krócej czeka na programy i usługi, które się nie zamykają. | Aspetta meno i programmi e i servizi che non si chiudono. | Espera menos por programas e serviços que não fecham. | Așteaptă mai puțin programele și serviciile care nu se închid. | Kratší čekání na programy a služby, které se nezavírají. | Kapanmayan program ve hizmetleri daha az bekler. | Меньше ждёт программы и службы, которые не закрываются. | Kratšie čaká na programy a služby, ktoré sa nezavrú. | Менше чекає на програми та служби, які не закриваються. | 减少对不肯关闭的程序和服务的等待。
A nem mentett munka elveszhet. | Unsaved work can be lost. | Ungespeicherte Arbeit kann verloren gehen. | Se puede perder el trabajo sin guardar. | Le travail non enregistré peut être perdu. | Można stracić niezapisaną pracę. | Il lavoro non salvato può andare perso. | Trabalho não salvo pode ser perdido. | Munca nesalvată se poate pierde. | Neuložená práce se může ztratit. | Kaydedilmemiş çalışmalar kaybolabilir. | Несохранённая работа может быть потеряна. | Neuložená práca sa môže stratiť. | Незбережена робота може зникнути. | 未保存的工作可能丢失。
Hibatűrő memóriakezelés ki | Fault tolerant heap off | Fehlertoleranter Heap aus | Montón tolerante a fallos desactivado | Tas tolérant aux pannes désactivé | Sterta odporna na błędy wyłączona | Heap a tolleranza d'errore disattivato | Heap tolerante a falhas desativado | Heap tolerant la erori oprit | Halda odolná proti chybám vypnuta | Hataya dayanıklı yığın kapalı | Отказоустойчивая куча отключена | Halda odolná voči chybám vyp. | Стійка до збоїв купа вимк. | 关闭容错堆
A Windows nem lassítja le azt a programot, amelyik többször összeomlott. | Windows does not slow down a program that crashed several times. | Windows bremst Programme nicht, die mehrfach abgestürzt sind. | Windows no frena un programa que falló varias veces. | Windows ne ralentit plus un programme ayant planté plusieurs fois. | Windows nie spowalnia programu, który kilka razy się zawiesił. | Windows non rallenta un programma andato in crash più volte. | O Windows não desacelera um programa que travou várias vezes. | Windows nu încetinește un program care s-a blocat de mai multe ori. | Windows nezpomaluje program, který několikrát spadl. | Windows birkaç kez çöken programı yavaşlatmaz. | Windows не замедляет программу, которая несколько раз вылетала. | Windows nespomalí program, ktorý viackrát spadol. | Windows не сповільнює програму, яка кілька разів вилітала. | Windows 不会拖慢多次崩溃的程序。
Hívás közben ne halkítson | Do not lower volume during calls | Bei Anrufen nicht leiser machen | No bajar el volumen en llamadas | Ne pas baisser le son pendant les appels | Nie ściszaj podczas rozmów | Non abbassare il volume durante le chiamate | Não baixar o volume em chamadas | Nu reduce volumul în apeluri | Neztlumovat při hovorech | Görüşmelerde sesi kısma | Не снижать громкость при звонках | Neznižovať hlasitosť pri hovore | Не стишувати звук під час дзвінка | 通话时不降低音量
Discord-hívásnál a játék hangereje változatlan marad. | Game volume stays the same during a Discord call. | Die Spiellautstärke bleibt bei Discord-Anrufen gleich. | El volumen del juego no cambia en una llamada de Discord. | Le volume du jeu reste identique pendant un appel Discord. | Głośność gry nie zmienia się podczas rozmowy na Discordzie. | Il volume del gioco non cambia durante una chiamata Discord. | O volume do jogo não muda em chamadas do Discord. | Volumul jocului nu se schimbă într-un apel Discord. | Hlasitost hry se při hovoru na Discordu nemění. | Discord görüşmesinde oyun sesi değişmez. | Громкость игры не меняется во время звонка в Discord. | Pri hovore cez Discord ostane hra rovnako hlasná. | Під час дзвінка в Discord гучність гри не змінюється. | Discord 通话时游戏音量不变。
Windows dinamikus világítás ki | Windows dynamic lighting off | Dynamische Windows-Beleuchtung aus | Iluminación dinámica de Windows desactivada | Éclairage dynamique de Windows désactivé | Dynamiczne oświetlenie Windows wyłączone | Illuminazione dinamica di Windows disattivata | Iluminação dinâmica do Windows desativada | Iluminare dinamică Windows oprită | Dynamické osvětlení Windows vypnuto | Windows dinamik aydınlatma kapalı | Динамическая подсветка Windows отключена | Dynamické osvetlenie Windows vyp. | Динамічне підсвічування Windows вимк. | 关闭 Windows 动态灯光
A Windows nem vezérli az RGB-eszközöket, így nem akad össze a saját programjukkal. | Windows does not control RGB devices, so it does not clash with their own software. | Windows steuert keine RGB-Geräte und stört deren Software nicht. | Windows no controla los dispositivos RGB y no choca con su programa. | Windows ne pilote plus les appareils RGB, donc pas de conflit avec leur logiciel. | Windows nie steruje urządzeniami RGB, więc nie gryzie się z ich programem. | Windows non controlla i dispositivi RGB e non interferisce con il loro software. | O Windows não controla dispositivos RGB nem conflita com o software deles. | Windows nu controlează dispozitivele RGB și nu intră în conflict cu programul lor. | Windows neovládá RGB zařízení, takže nekoliduje s jejich programem. | Windows RGB aygıtlarını yönetmez, kendi yazılımlarıyla çakışmaz. | Windows не управляет RGB-устройствами и не конфликтует с их программами. | Windows neriadi RGB zariadenia, takže sa nebije s ich softvérom. | Windows не керує RGB-пристроями, тож не заважає їхнім програмам. | Windows 不控制 RGB 设备，避免与其软件冲突。
Rendszeres registry-mentés | Regular registry backup | Regelmäßige Registry-Sicherung | Copia periódica del registro | Sauvegarde régulière du registre | Regularna kopia rejestru | Backup regolare del registro | Backup regular do registro | Copie regulată a registrului | Pravidelná záloha registru | Düzenli kayıt defteri yedeği | Регулярная копия реестра | Pravidelná záloha registrov | Регулярна копія реєстру | 定期备份注册表
A Windows újra készít biztonsági másolatot a registryről. | Windows makes safety copies of the registry again. | Windows sichert die Registry wieder regelmäßig. | Windows vuelve a hacer copias del registro. | Windows sauvegarde à nouveau le registre. | Windows znów robi kopie rejestru. | Windows torna a fare copie di sicurezza del registro. | O Windows volta a fazer cópias do registro. | Windows face din nou copii ale registrului. | Windows znovu zálohuje registr. | Windows kayıt defterini yeniden yedekler. | Windows снова сохраняет копии реестра. | Windows znova robí bezpečnostnú kópiu registrov. | Windows знову робить резервні копії реєстру. | Windows 重新为注册表制作安全副本。
Hibakód a kék képernyőn | Error code on the blue screen | Fehlercode im Bluescreen | Código de error en la pantalla azul | Code d'erreur sur l'écran bleu | Kod błędu na niebieskim ekranie | Codice di errore nella schermata blu | Código de erro na tela azul | Cod de eroare pe ecranul albastru | Kód chyby na modré obrazovce | Mavi ekranda hata kodu | Код ошибки на синем экране | Kód chyby na modrej obrazovke | Код помилки на синьому екрані | 蓝屏显示错误代码
Összeomláskor látszanak a technikai adatok is. | Technical details are shown after a crash. | Bei Abstürzen erscheinen auch technische Daten. | Tras un fallo se ven los datos técnicos. | Les détails techniques s'affichent après un plantage. | Po awarii widać szczegóły techniczne. | Dopo un crash mostra i dettagli tecnici. | Mostra detalhes técnicos após uma falha. | După o cădere se văd detaliile tehnice. | Po pádu se zobrazí technické údaje. | Çökmeden sonra teknik ayrıntılar görünür. | После сбоя видны технические данные. | Po páde vidno technické údaje. | Після збою видно технічні дані. | 崩溃后显示技术信息。
Ne nyissa újra az appokat | Do not reopen apps | Apps nicht erneut öffnen | No reabrir aplicaciones | Ne pas rouvrir les applis | Nie otwieraj ponownie aplikacji | Non riaprire le app | Não reabrir apps | Nu redeschide aplicațiile | Neotvírat znovu aplikace | Uygulamaları yeniden açma | Не открывать приложения снова | Neotvárať aplikácie znova | Не відкривати програми знову | 不重新打开应用
Frissítés utáni újraindításkor nem lép be magától a fiókba. | It does not sign in by itself after an update restart. | Nach einem Update-Neustart meldet es sich nicht selbst an. | Tras reiniciar por una actualización no inicia sesión solo. | Pas de connexion automatique après un redémarrage de mise à jour. | Po restarcie z aktualizacją nie loguje się samo. | Dopo un riavvio per aggiornamento non accede da solo. | Não entra sozinho após reiniciar por atualização. | După o repornire pentru actualizare nu se autentifică singur. | Po restartu kvůli aktualizaci se nepřihlásí sám. | Güncelleme sonrası yeniden başlayınca kendiliğinden oturum açmaz. | После перезагрузки из-за обновления вход не выполняется сам. | Po reštarte kvôli aktualizácii sa neprihlási sám. | Після перезавантаження для оновлення не входить сам. | 更新重启后不会自动登录。
Hosszú fájlútvonalak | Long file paths | Lange Dateipfade | Rutas de archivo largas | Chemins de fichiers longs | Długie ścieżki plików | Percorsi di file lunghi | Caminhos de arquivo longos | Căi lungi de fișiere | Dlouhé cesty k souborům | Uzun dosya yolları | Длинные пути к файлам | Dlhé cesty k súborom | Довгі шляхи до файлів | 长文件路径
Engedi a 260 karakternél hosszabb útvonalakat. | Allows paths longer than 260 characters. | Erlaubt Pfade mit mehr als 260 Zeichen. | Permite rutas de más de 260 caracteres. | Autorise les chemins de plus de 260 caractères. | Pozwala na ścieżki dłuższe niż 260 znaków. | Consente percorsi oltre 260 caratteri. | Permite caminhos com mais de 260 caracteres. | Permite căi de peste 260 de caractere. | Povolí cesty delší než 260 znaků. | 260 karakterden uzun yollara izin verir. | Разрешает пути длиннее 260 символов. | Povolí cesty dlhšie než 260 znakov. | Дозволяє шляхи, довші за 260 символів. | 允许超过 260 个字符的路径。
Feladat befejezése a tálcáról | End task from the taskbar | Task über die Taskleiste beenden | Finalizar tarea desde la barra | Fin de tâche depuis la barre des tâches | Zakończ zadanie z paska | Termina attività dalla barra | Finalizar tarefa pela barra | Încheie activitatea din bara de activități | Ukončit úlohu z hlavního panelu | Görev çubuğundan görevi sonlandır | Снять задачу с панели задач | Ukončiť úlohu z panela úloh | Завершення завдання з панелі завдань | 从任务栏结束任务
Jobb gombbal kilőhető a lefagyott program. | Close a frozen program with a right click. | Eingefrorene Programme per Rechtsklick beenden. | Cierra un programa bloqueado con el botón derecho. | Fermez un programme figé d'un clic droit. | Zamknij zawieszony program prawym przyciskiem. | Chiudi un programma bloccato con il tasto destro. | Feche um programa travado com o botão direito. | Închide un program blocat cu clic dreapta. | Zamrzlý program zavřeš pravým tlačítkem. | Donan programı sağ tıkla kapat. | Закрывайте зависшую программу правой кнопкой. | Zamrznutý program zavrieš pravým tlačidlom. | Завислу програму можна закрити правою кнопкою. | 右键即可关闭卡死的程序。
Fájlkiterjesztések látszanak | Show file extensions | Dateiendungen anzeigen | Mostrar extensiones de archivo | Afficher les extensions | Pokaż rozszerzenia plików | Mostra le estensioni dei file | Mostrar extensões de arquivo | Arată extensiile fișierelor | Zobrazit přípony souborů | Dosya uzantılarını göster | Показывать расширения файлов | Zobraziť prípony súborov | Показувати розширення файлів | 显示文件扩展名
Könnyebb észrevenni az álcázott programfájlt. | Makes disguised program files easier to spot. | Getarnte Programmdateien fallen leichter auf. | Es más fácil ver ejecutables disfrazados. | Repère plus facilement les programmes déguisés. | Łatwiej zauważyć zamaskowany plik programu. | Aiuta a notare i programmi camuffati. | Facilita notar executáveis disfarçados. | Programele deghizate se observă mai ușor. | Snáz si všimneš maskovaného programu. | Gizlenmiş program dosyaları daha kolay fark edilir. | Проще заметить замаскированную программу. | Ľahšie odhalíš zamaskované programy. | Легше помітити замасковані програми. | 更容易识别伪装的程序文件。
Indítási hang ki | Startup sound off | Startton aus | Sonido de inicio desactivado | Son de démarrage désactivé | Dźwięk startu wyłączony | Suono di avvio disattivato | Som de inicialização desativado | Sunet de pornire oprit | Zvuk při spuštění vypnut | Açılış sesi kapalı | Звук запуска отключён | Zvuk pri štarte vyp. | Звук запуску вимк. | 关闭启动声音
Csendes rendszerindítás. | Silent startup. | Leiser Systemstart. | Arranque silencioso. | Démarrage silencieux. | Cichy start systemu. | Avvio silenzioso. | Inicialização silenciosa. | Pornire silențioasă. | Tichý start. | Sessiz açılış. | Тихий запуск. | Tichý štart. | Тихий запуск. | 安静启动。
Automatikus lejátszás ki | AutoPlay off | Automatische Wiedergabe aus | Reproducción automática desactivada | Exécution automatique désactivée | Autoodtwarzanie wyłączone | AutoPlay disattivato | Reprodução automática desativada | Redare automată oprită | Automatické přehrávání vypnuto | Otomatik kullan kapalı | Автозапуск носителей отключён | Automatické prehrávanie vyp. | Автозапуск вимк. | 关闭自动播放
Pendrive bedugásakor nem indul el semmi. | Nothing starts when you plug in a USB stick. | Beim Einstecken eines USB-Sticks startet nichts. | No se inicia nada al conectar un USB. | Rien ne se lance au branchement d'une clé USB. | Po włożeniu pendrive'a nic się nie uruchamia. | Non parte nulla quando colleghi una chiavetta USB. | Nada inicia ao conectar um pendrive. | Nimic nu pornește la conectarea unui stick USB. | Po připojení USB disku se nic nespustí. | USB bellek takınca hiçbir şey başlamaz. | При подключении флешки ничего не запускается. | Po pripojení USB kľúča sa nič nespustí. | Після підключення флешки нічого не запускається. | 插入 U 盘时不会启动任何内容。
Feladatnézet gomb ki | Task View button off | Taskansicht-Schaltfläche aus | Botón Vista de tareas oculto | Bouton Vue des tâches masqué | Przycisk widoku zadań ukryty | Pulsante Visualizzazione attività nascosto | Botão Visão de Tarefas oculto | Butonul Vizualizare activități ascuns | Tlačítko Zobrazení úloh skryto | Görev Görünümü düğmesi gizli | Кнопка представления задач скрыта | Tlačidlo zobrazenia úloh vyp. | Кнопка подання завдань вимк. | 关闭任务视图按钮
Kevesebb gomb a tálcán. | Fewer buttons on the taskbar. | Weniger Schaltflächen in der Taskleiste. | Menos botones en la barra. | Moins de boutons dans la barre. | Mniej przycisków na pasku. | Meno pulsanti sulla barra. | Menos botões na barra. | Mai puține butoane pe bară. | Méně tlačítek na panelu. | Görev çubuğunda daha az düğme. | Меньше кнопок на панели. | Menej tlačidiel na paneli úloh. | Менше кнопок на панелі завдань. | 任务栏按钮更少。
Indulóprogramok várakozás nélkül | Startup programs without waiting | Autostart ohne Wartezeit | Programas de inicio sin espera | Programmes au démarrage sans attente | Programy startowe bez czekania | Programmi all'avvio senza attesa | Programas de inicialização sem espera | Programe de pornire fără așteptare | Programy po spuštění bez čekání | Başlangıç programları beklemeden | Автозагрузка без ожидания | Programy po štarte bez čakania | Автозапуск програм без очікування | 启动程序无需等待
Bejelentkezés után hamarabb indul, ami az indítólistán van. | Programs on the startup list start sooner after sign-in. | Autostart-Programme starten nach der Anmeldung früher. | Los programas de inicio arrancan antes. | Les programmes de démarrage se lancent plus tôt. | Programy z listy startowej ruszają szybciej po zalogowaniu. | I programmi in avvio automatico partono prima dopo l'accesso. | Os programas de inicialização abrem mais cedo. | Programele din lista de pornire se lansează mai repede. | Programy ze seznamu se po přihlášení spustí dřív. | Listedeki programlar oturum açınca daha erken başlar. | Программы автозагрузки стартуют раньше после входа. | Programy zo zoznamu štartu sa po prihlásení spustia skôr. | Програми зі списку запуску стартують раніше після входу. | 登录后启动列表中的程序更早运行。
Háttérkép tömörítés nélkül | Wallpaper without compression | Hintergrundbild ohne Komprimierung | Fondo sin compresión | Fond d'écran sans compression | Tapeta bez kompresji | Sfondo senza compressione | Papel de parede sem compressão | Fundal fără compresie | Tapeta bez komprese | Sıkıştırmasız duvar kağıdı | Обои без сжатия | Tapeta bez kompresie | Шпалери без стиснення | 壁纸不压缩
A beállított JPEG kép teljes minőségben jelenik meg. | Your JPEG wallpaper is shown in full quality. | Das JPEG-Bild erscheint in voller Qualität. | La imagen JPEG se muestra con toda su calidad. | L'image JPEG s'affiche en pleine qualité. | Tapeta JPEG jest pokazywana w pełnej jakości. | L'immagine JPEG appare in piena qualità. | A imagem JPEG aparece com qualidade total. | Imaginea JPEG apare la calitate maximă. | Obrázek JPEG se zobrazí v plné kvalitě. | JPEG görüntüsü tam kalitede görünür. | JPEG-изображение показывается в полном качестве. | Tapeta JPEG sa zobrazí v plnej kvalite. | Шпалери JPEG показуються в повній якості. | JPEG 壁纸以完整画质显示。
Régi jobb gombos menü | Classic right-click menu | Klassisches Kontextmenü | Menú contextual clásico | Menu contextuel classique | Klasyczne menu kontekstowe | Menu contestuale classico | Menu de contexto clássico | Meniu contextual clasic | Klasická místní nabídka | Klasik sağ tık menüsü | Классическое контекстное меню | Klasická ponuka pravého tlačidla | Класичне контекстне меню | 经典右键菜单
Windows 11-en azonnal a teljes menü nyílik. | On Windows 11 the full menu opens at once. | Unter Windows 11 öffnet sofort das ganze Menü. | En Windows 11 se abre directamente el menú completo. | Sous Windows 11, le menu complet s'ouvre aussitôt. | W Windows 11 od razu otwiera się pełne menu. | In Windows 11 si apre subito il menu completo. | No Windows 11, o menu completo abre direto. | În Windows 11 se deschide direct meniul complet. | Ve Windows 11 se hned otevře celá nabídka. | Windows 11'de tam menü hemen açılır. | В Windows 11 сразу открывается полное меню. | Vo Windows 11 sa hneď otvorí celá ponuka. | У Windows 11 одразу відкривається повне меню. | 在 Windows 11 中直接打开完整菜单。
Ablakelrendezési ajánlat ki | Snap layout hints off | Fensterlayout-Vorschläge aus | Sugerencias de diseño de ventanas desactivadas | Suggestions d'ancrage désactivées | Podpowiedzi układu okien wyłączone | Suggerimenti di layout disattivati | Sugestões de layout desativadas | Sugestii de aranjare a ferestrelor oprite | Návrhy rozložení oken vypnuty | Pencere düzeni önerileri kapalı | Подсказки раскладки окон отключены | Návrhy rozloženia okien vyp. | Підказки розташування вікон вимк. | 关闭窗口布局提示
Nem jelenik meg elrendezés a nagyítás gomb fölött. | No layout appears over the maximize button. | Über „Maximieren“ erscheint kein Layout. | No aparece el diseño sobre el botón de maximizar. | Aucune disposition n'apparaît au-dessus du bouton agrandir. | Nad przyciskiem maksymalizacji nic się nie pojawia. | Nessun layout compare sopra il pulsante Ingrandisci. | Nenhum layout aparece sobre o botão maximizar. | Nu apare nimic peste butonul de maximizare. | Nad tlačítkem maximalizace se nic neobjeví. | Büyüt düğmesinin üstünde düzen çıkmaz. | Над кнопкой «Развернуть» ничего не появляется. | Nad tlačidlom maximalizovania sa nič neukáže. | Над кнопкою розгортання нічого не з'являється. | 最大化按钮上方不再出现布局。
Ablakanimációk ki | Window animations off | Fensteranimationen aus | Animaciones de ventanas desactivadas | Animations des fenêtres désactivées | Animacje okien wyłączone | Animazioni delle finestre disattivate | Animações de janelas desativadas | Animațiile ferestrelor oprite | Animace oken vypnuty | Pencere animasyonları kapalı | Анимация окон отключена | Animácie okien vyp. | Анімація вікон вимк. | 关闭窗口动画
Az ablakok azonnal nyílnak és záródnak. | Windows open and close at once. | Fenster öffnen und schließen sofort. | Las ventanas se abren y cierran al instante. | Les fenêtres s'ouvrent et se ferment aussitôt. | Okna otwierają się i zamykają od razu. | Le finestre si aprono e chiudono subito. | As janelas abrem e fecham na hora. | Ferestrele se deschid și se închid imediat. | Okna se otevírají a zavírají hned. | Pencereler anında açılıp kapanır. | Окна открываются и закрываются мгновенно. | Okná sa otvoria a zavrú hneď. | Вікна відкриваються й закриваються одразу. | 窗口立即打开和关闭。
Áttetszőség ki | Transparency off | Transparenz aus | Transparencia desactivada | Transparence désactivée | Przezroczystość wyłączona | Trasparenza disattivata | Transparência desativada | Transparență oprită | Průhlednost vypnuta | Saydamlık kapalı | Прозрачность отключена | Priehľadnosť vyp. | Прозорість вимк. | 关闭透明效果
Kevesebb munka a videokártyának az asztalon. | Less work for the graphics card on the desktop. | Weniger Arbeit für die Grafikkarte am Desktop. | Menos trabajo para la gráfica en el escritorio. | Moins de travail pour la carte graphique sur le bureau. | Mniej pracy dla karty graficznej na pulpicie. | Meno lavoro per la scheda grafica sul desktop. | Menos trabalho para a placa de vídeo na área de trabalho. | Mai puțină muncă pentru placa video pe desktop. | Méně práce pro grafickou kartu na ploše. | Masaüstünde ekran kartına daha az iş düşer. | Меньше работы для видеокарты на рабочем столе. | Menej práce pre grafickú kartu na ploche. | Менше роботи для відеокарти на робочому столі. | 减轻显卡在桌面上的负担。
Utolsó megnyitás ideje ki | Last access time off | Letzter Zugriff wird nicht notiert | Hora de último acceso desactivada | Date de dernier accès désactivée | Czas ostatniego dostępu wyłączony | Ora di ultimo accesso disattivata | Hora do último acesso desativada | Ora ultimei accesări oprită | Čas posledního přístupu vypnut | Son erişim zamanı kapalı | Время последнего доступа отключено | Čas posledného prístupu vyp. | Час останнього доступу вимк. | 关闭上次访问时间
Olvasáskor nem ír a lemezre csak azért, hogy feljegyezze az időpontot. | Reading a file does not write to the disk just to note the time. | Beim Lesen wird nicht extra der Zeitpunkt auf die Platte geschrieben. | Al leer no se escribe en el disco solo para anotar la hora. | Lire un fichier n'écrit plus sur le disque pour noter l'heure. | Odczyt pliku nie zapisuje na dysku samej godziny. | Leggere un file non scrive sul disco solo per annotare l'ora. | Ler um arquivo não grava no disco só para anotar a hora. | Citirea unui fișier nu scrie pe disc doar ca să noteze ora. | Čtení souboru nezapisuje na disk jen kvůli času. | Dosya okumak, yalnızca saati yazmak için diske yazmaz. | При чтении файла время не записывается на диск. | Čítanie súboru nezapisuje na disk len kvôli času. | Читання файлу не пише на диск лише заради часу. | 读取文件时不会仅为记录时间而写盘。
A kernel maradjon a memóriában | Keep the kernel in memory | Kernel im Speicher halten | Mantener el kernel en memoria | Garder le noyau en mémoire | Jądro zostaje w pamięci | Mantieni il kernel in memoria | Manter o kernel na memória | Păstrează nucleul în memorie | Nechat jádro v paměti | Çekirdeği bellekte tut | Держать ядро в памяти | Jadro ostane v pamäti | Ядро лишається в пам'яті | 内核保留在内存中
A rendszer magja és a driverek nem kerülnek a lapozófájlba. | The system core and drivers are not moved to the page file. | Systemkern und Treiber werden nicht ausgelagert. | El núcleo y los controladores no van al archivo de paginación. | Le noyau et les pilotes ne vont pas dans le fichier d'échange. | Rdzeń systemu i sterowniki nie trafiają do pliku stronicowania. | Il nucleo del sistema e i driver non finiscono nel file di paging. | O núcleo do sistema e os drivers não vão para o arquivo de paginação. | Nucleul și driverele nu ajung în fișierul de paginare. | Jádro systému a ovladače se neodkládají do stránkovacího souboru. | Sistem çekirdeği ve sürücüler disk belleğine taşınmaz. | Ядро системы и драйверы не попадают в файл подкачки. | Jadro systému a ovládače sa nepresunú do stránkovacieho súboru. | Ядро системи та драйвери не йдуть у файл підкачки. | 系统内核和驱动不会移到页面文件。
Legalább 16 GB memória ajánlott hozzá. | At least 16 GB of memory is recommended. | Mindestens 16 GB Speicher empfohlen. | Se recomiendan al menos 16 GB de memoria. | Au moins 16 Go de mémoire conseillés. | Zalecane co najmniej 16 GB pamięci. | Consigliati almeno 16 GB di memoria. | Recomendado ter ao menos 16 GB de memória. | Se recomandă cel puțin 16 GB de memorie. | Doporučeno alespoň 16 GB paměti. | En az 16 GB bellek önerilir. | Рекомендуется не менее 16 ГБ памяти. | Odporúča sa aspoň 16 GB pamäte. | Радимо щонайменше 16 ГБ пам'яті. | 建议至少 16 GB 内存。
Kevesebb svchost folyamat | Fewer svchost processes | Weniger svchost-Prozesse | Menos procesos svchost | Moins de processus svchost | Mniej procesów svchost | Meno processi svchost | Menos processos svchost | Mai puține procese svchost | Méně procesů svchost | Daha az svchost işlemi | Меньше процессов svchost | Menej procesov svchost | Менше процесів svchost | 减少 svchost 进程
Az összetartozó szolgáltatások közös folyamatban futnak. | Related services share a process. | Zusammengehörige Dienste teilen sich einen Prozess. | Los servicios afines comparten proceso. | Les services liés partagent un processus. | Powiązane usługi działają we wspólnym procesie. | I servizi affini condividono un processo. | Serviços relacionados dividem um processo. | Serviciile înrudite împart un proces. | Související služby sdílejí proces. | İlgili hizmetler bir işlemi paylaşır. | Связанные службы делят один процесс. | Súvisiace služby zdieľajú jeden proces. | Споріднені служби ділять один процес. | 相关服务共用一个进程。
Ha egy szolgáltatás összeomlik, a társait is magával viheti. | If one service crashes, it can take the others with it. | Stürzt ein Dienst ab, kann er andere mitreißen. | Si un servicio falla, puede arrastrar a otros. | Si un service plante, il peut entraîner les autres. | Awaria jednej usługi może pociągnąć inne. | Se un servizio si blocca, può trascinare gli altri. | Se um serviço falhar, pode derrubar outros. | Dacă un serviciu cade, le poate trage și pe altele. | Pád jedné služby může strhnout ostatní. | Bir hizmet çökerse diğerlerini de götürebilir. | Сбой одной службы может затронуть другие. | Keď jedna služba spadne, môže strhnúť ostatné. | Якщо одна служба вилетить, може потягти й інші. | 一个服务崩溃可能连带其他服务。
Nagyobb NTFS-gyorsítótár | Larger NTFS cache | Größerer NTFS-Cache | Caché NTFS mayor | Cache NTFS plus grand | Większa pamięć podręczna NTFS | Cache NTFS più grande | Cache NTFS maior | Memorie cache NTFS mai mare | Větší mezipaměť NTFS | Daha büyük NTFS önbelleği | Увеличенный кэш NTFS | Väčšia vyrovnávacia pamäť NTFS | Більший кеш NTFS | 更大的 NTFS 缓存
Több memória jut a fájlrendszer adatainak. | More memory for file system data. | Mehr Speicher für Daten des Dateisystems. | Más memoria para datos del sistema de archivos. | Plus de mémoire pour les données du système de fichiers. | Więcej pamięci na dane systemu plików. | Più memoria per i dati del file system. | Mais memória para dados do sistema de arquivos. | Mai multă memorie pentru datele sistemului de fișiere. | Více paměti pro data souborového systému. | Dosya sistemi verilerine daha çok bellek. | Больше памяти для данных файловой системы. | Viac pamäte pre údaje súborového systému. | Більше пам'яті для даних файлової системи. | 为文件系统数据提供更多内存。
Tárhelyfigyelő ki | Storage Sense off | Speicheroptimierung aus | Sensor de almacenamiento desactivado | Assistant de stockage désactivé | Czujnik pamięci wyłączony | Sensore memoria disattivato | Sensor de Armazenamento desativado | Senzor stocare oprit | Senzor úložiště vypnut | Depolama Algılayıcısı kapalı | Контроль памяти отключён | Senzor úložiska vyp. | Контроль сховища вимк. | 关闭存储感知
A Windows nem töröl magától a háttérben. | Windows does not delete things by itself in the background. | Windows löscht im Hintergrund nichts von selbst. | Windows no borra nada por su cuenta. | Windows ne supprime plus rien tout seul. | Windows nie usuwa niczego samo w tle. | Windows non elimina nulla da solo in background. | O Windows não apaga nada sozinho em segundo plano. | Windows nu șterge nimic singur în fundal. | Windows na pozadí sám nic nemaže. | Windows arka planda kendiliğinden bir şey silmez. | Windows ничего не удаляет сама в фоне. | Windows nič nemaže sám na pozadí. | Windows нічого не видаляє сам у фоні. | Windows 不会在后台自行删除内容。
Előtöltés ki | Prefetch off | Prefetch aus | Precarga desactivada | Préchargement désactivé | Wstępne ładowanie wyłączone | Prefetch disattivato | Prefetch desativado | Prefetch oprit | Prefetch vypnut | Prefetch kapalı | Prefetch отключён | Prednačítanie vyp. | Попереднє завантаження вимк. | 关闭预取
Nem figyeli, milyen programokat indítasz. | It does not track which programs you start. | Es wird nicht verfolgt, welche Programme du startest. | No registra qué programas abres. | Ne suit plus les programmes que vous lancez. | Nie śledzi, jakie programy uruchamiasz. | Non tiene traccia dei programmi che avvii. | Não registra quais programas você abre. | Nu urmărește ce programe pornești. | Nesleduje, které programy spouštíš. | Hangi programları açtığını izlemez. | Не отслеживает, какие программы вы запускаете. | Nesleduje, ktoré programy spúšťaš. | Не стежить, які програми ви запускаєте. | 不记录你启动了哪些程序。
A programok lassabban indulhatnak. | Programs may start more slowly. | Programme starten eventuell langsamer. | Los programas pueden tardar más en abrir. | Les programmes peuvent démarrer plus lentement. | Programy mogą uruchamiać się wolniej. | I programmi possono avviarsi più lentamente. | Os programas podem abrir mais devagar. | Programele pot porni mai lent. | Programy se mohou spouštět pomaleji. | Programlar daha yavaş açılabilir. | Программы могут запускаться медленнее. | Programy sa môžu spúšťať pomalšie. | Програми можуть запускатися повільніше. | 程序启动可能变慢。
Hardveres GPU-ütemezés (HAGS) | Hardware GPU scheduling (HAGS) | Hardware-GPU-Planung (HAGS) | Programación de GPU por hardware (HAGS) | Planification GPU matérielle (HAGS) | Sprzętowe planowanie GPU (HAGS) | Pianificazione GPU hardware (HAGS) | Agendamento de GPU por hardware (HAGS) | Planificare GPU hardware (HAGS) | Hardwarové plánování GPU (HAGS) | Donanımsal GPU zamanlama (HAGS) | Аппаратное планирование GPU (HAGS) | Hardvérové plánovanie GPU (HAGS) | Апаратне планування GPU (HAGS) | 硬件 GPU 调度（HAGS）
A videokártya maga ütemezi a munkáját. A képkocka-generáláshoz is kell. | The graphics card schedules its own work. Frame generation needs it. | Die Grafikkarte plant ihre Arbeit selbst. Für Frame Generation nötig. | La gráfica organiza su propio trabajo. La generación de fotogramas lo necesita. | La carte graphique planifie son travail. Requis pour la génération d'images. | Karta sama planuje swoją pracę. Wymaga tego generowanie klatek. | La scheda organizza da sola il proprio lavoro. Serve per la generazione di fotogrammi. | A placa organiza o próprio trabalho. Necessário para geração de quadros. | Placa își planifică singură munca. Necesar pentru generarea de cadre. | Karta si plánuje práci sama. Vyžaduje to generování snímků. | Kart kendi işini kendi planlar. Kare üretimi için gereklidir. | Видеокарта сама планирует свою работу. Нужно для генерации кадров. | Grafická karta si prácu plánuje sama. Treba na generovanie snímok. | Відеокарта сама планує свою роботу. Потрібне для генерації кадрів. | 显卡自行安排工作。帧生成需要它。
Türelmesebb driver-újraindítás | More patient driver restart | Geduldigerer Treiberneustart | Reinicio del controlador más paciente | Redémarrage du pilote plus patient | Cierpliwszy restart sterownika | Riavvio del driver più paziente | Reinício do driver mais paciente | Repornire mai răbdătoare a driverului | Trpělivější restart ovladače | Daha sabırlı sürücü yeniden başlatma | Более терпеливый перезапуск драйвера | Trpezlivejší reštart ovládača | Терплячіший перезапуск драйвера | 更耐心的驱动重启
2 helyett 10 másodpercet vár, mielőtt újraindítaná a videodrivert. | Waits 10 seconds instead of 2 before restarting the graphics driver. | Wartet 10 statt 2 Sekunden, bevor der Grafiktreiber neu startet. | Espera 10 segundos en vez de 2 antes de reiniciar el controlador gráfico. | Attend 10 secondes au lieu de 2 avant de relancer le pilote graphique. | Czeka 10 zamiast 2 sekund, zanim uruchomi sterownik ponownie. | Aspetta 10 secondi invece di 2 prima di riavviare il driver grafico. | Espera 10 segundos em vez de 2 antes de reiniciar o driver de vídeo. | Așteaptă 10 secunde în loc de 2 înainte de a reporni driverul grafic. | Před restartem grafického ovladače čeká 10 sekund místo 2. | Ekran sürücüsünü yeniden başlatmadan önce 2 yerine 10 saniye bekler. | Ждёт 10 секунд вместо 2 перед перезапуском видеодрайвера. | Grafický ovládač reštartuje po 10 sekundách namiesto 2. | Чекає 10 секунд замість 2 перед перезапуском відеодрайвера. | 等待 10 秒而不是 2 秒再重启显卡驱动。
Valódi lefagyásnál tovább áll a kép. | In a real freeze the picture stays stuck longer. | Bei echtem Einfrieren steht das Bild länger. | En un bloqueo real, la imagen queda parada más tiempo. | En cas de vrai blocage, l'image reste figée plus longtemps. | Przy prawdziwym zawieszeniu obraz dłużej stoi. | In un vero blocco l'immagine resta ferma più a lungo. | Em um travamento real, a imagem fica parada por mais tempo. | La o blocare reală imaginea stă înghețată mai mult. | Při skutečném zamrznutí obraz stojí déle. | Gerçek bir donmada görüntü daha uzun takılı kalır. | При настоящем зависании картинка стоит дольше. | Pri skutočnom zamrznutí stojí obraz dlhšie. | За справжнього зависання картинка стоїть довше. | 真正卡死时画面会停留更久。
Ablakos játékok gyorsítása | Speed up windowed games | Fensterspiele beschleunigen | Acelerar juegos en ventana | Accélérer les jeux fenêtrés | Przyspiesz gry w oknie | Accelera i giochi in finestra | Acelerar jogos em janela | Accelerează jocurile în fereastră | Zrychlit hry v okně | Pencereli oyunları hızlandır | Ускорить игры в окне | Zrýchliť hry v okne | Прискорити ігри у вікні | 加速窗口化游戏
A régebbi ablakos játékok is a gyors megjelenítési módot használják, VRR-rel. | Older windowed games also use the fast display mode, with VRR. | Auch ältere Fensterspiele nutzen den schnellen Anzeigemodus, mit VRR. | Los juegos antiguos en ventana también usan el modo rápido, con VRR. | Les anciens jeux fenêtrés utilisent aussi l'affichage rapide, avec VRR. | Starsze gry w oknie też używają szybkiego trybu wyświetlania, z VRR. | Anche i vecchi giochi in finestra usano la modalità rapida, con VRR. | Jogos antigos em janela também usam o modo rápido, com VRR. | Și jocurile vechi în fereastră folosesc modul rapid, cu VRR. | I starší hry v okně použijí rychlý režim zobrazení, s VRR. | Eski pencereli oyunlar da hızlı görüntü modunu kullanır, VRR ile. | Старые оконные игры тоже используют быстрый вывод, с VRR. | Rýchle zobrazenie s VRR dostanú aj staršie hry v okne. | Швидкий показ і VRR отримують і старі ігри у вікні. | 较旧的窗口化游戏也能使用快速显示和 VRR。
Auto HDR ki | Auto HDR off | Auto HDR aus | Auto HDR desactivado | Auto HDR désactivé | Auto HDR wyłączone | Auto HDR disattivato | Auto HDR desativado | Auto HDR oprit | Auto HDR vypnuto | Auto HDR kapalı | Auto HDR отключён | Auto HDR vyp. | Auto HDR вимк. | 关闭自动 HDR
SDR játékokat nem alakít át HDR-re. | SDR games are not converted to HDR. | SDR-Spiele werden nicht in HDR umgewandelt. | No convierte juegos SDR a HDR. | Les jeux SDR ne sont plus convertis en HDR. | Gry SDR nie są zamieniane na HDR. | I giochi SDR non vengono convertiti in HDR. | Jogos SDR não são convertidos para HDR. | Jocurile SDR nu sunt convertite în HDR. | Hry v SDR se nepřevádějí na HDR. | SDR oyunlar HDR'ye dönüştürülmez. | SDR-игры не преобразуются в HDR. | Hry SDR sa neprevádzajú na HDR. | SDR-ігри не перетворюються на HDR. | SDR 游戏不会转换为 HDR。
Átfedő rétegek (MPO) ki | Overlay planes (MPO) off | Overlay-Ebenen (MPO) aus | Planos superpuestos (MPO) desactivados | Plans superposés (MPO) désactivés | Nakładki (MPO) wyłączone | Piani sovrapposti (MPO) disattivati | Planos de sobreposição (MPO) desativados | Planuri suprapuse (MPO) oprite | Překryvné vrstvy (MPO) vypnuty | Kaplama düzlemleri (MPO) kapalı | Оверлейные плоскости (MPO) отключены | Prekryvné roviny (MPO) vyp. | Накладені площини (MPO) вимк. | 关闭覆盖平面（MPO）
Villogás és fekete felvillanás ellen próbáld. FPS-t nem ad. | Try it against flicker and black flashes. It does not add FPS. | Gegen Flackern und schwarzes Aufblitzen. Bringt keine FPS. | Pruébalo contra parpadeos y destellos negros. No da FPS. | À essayer contre le scintillement et les flashs noirs. N'ajoute pas de FPS. | Wypróbuj na migotanie i czarne błyski. Nie dodaje FPS. | Provalo contro sfarfallii e lampi neri. Non aumenta gli FPS. | Tente contra tremulação e flashes pretos. Não aumenta o FPS. | Încearcă-l contra pâlpâirii și a flash-urilor negre. Nu crește FPS. | Zkus proti blikání a černým zábleskům. FPS nepřidá. | Titreme ve siyah parlamalara karşı dene. FPS artırmaz. | Попробуйте против мерцания и чёрных вспышек. FPS не добавляет. | Skús to proti blikaniu a čiernym zábleskom. FPS nepridá. | Спробуйте проти мерехтіння й чорних спалахів. FPS не додає. | 遇到闪烁和黑屏闪动时可以试试。不会增加 FPS。
Több monitornál nőhet a késleltetés. | Latency can rise with several monitors. | Bei mehreren Monitoren kann die Verzögerung steigen. | Con varios monitores puede aumentar la latencia. | La latence peut augmenter avec plusieurs écrans. | Przy kilku monitorach opóźnienie może wzrosnąć. | Con più monitor la latenza può aumentare. | A latência pode aumentar com vários monitores. | Cu mai multe monitoare latența poate crește. | S více monitory může vzrůst latence. | Birden çok monitörde gecikme artabilir. | С несколькими мониторами задержка может вырасти. | Pri viacerých monitoroch môže vzrásť oneskorenie. | З кількома моніторами затримка може зрости. | 多显示器时延迟可能上升。
Teljes képernyős optimalizálás ki mindenhol | Fullscreen optimizations off everywhere | Vollbildoptimierung überall aus | Optimización de pantalla completa desactivada en todo | Optimisations plein écran désactivées partout | Optymalizacje pełnego ekranu wyłączone wszędzie | Ottimizzazioni a schermo intero disattivate ovunque | Otimizações de tela cheia desativadas em tudo | Optimizări ecran complet oprite peste tot | Optimalizace celé obrazovky vypnuty všude | Tam ekran iyileştirmeleri her yerde kapalı | Оптимизация во весь экран отключена везде | Optimalizácie celej obrazovky všade vyp. | Оптимізації повного екрана вимк. всюди | 全局关闭全屏优化
Régi, valódi teljes képernyős mód. A legtöbb új játéknál nem segít. | The old, true fullscreen mode. It does not help most new games. | Der alte, echte Vollbildmodus. Hilft den meisten neuen Spielen nicht. | El modo antiguo de pantalla completa real. No ayuda a la mayoría de juegos nuevos. | L'ancien vrai plein écran. N'aide pas la plupart des jeux récents. | Stary, prawdziwy pełny ekran. Większości nowych gier nie pomaga. | Il vecchio schermo intero vero. Non aiuta la maggior parte dei giochi nuovi. | O antigo modo de tela cheia real. Não ajuda a maioria dos jogos novos. | Vechiul ecran complet real. Nu ajută majoritatea jocurilor noi. | Starý, pravý režim celé obrazovky. Většině nových her nepomůže. | Eski, gerçek tam ekran modu. Yeni oyunların çoğuna faydası yok. | Старый настоящий полноэкранный режим. Большинству новых игр не помогает. | Starý, skutočný režim celej obrazovky. Väčšine nových hier nepomôže. | Старий, справжній повноекранний режим. Більшості нових ігор не допомагає. | 旧式的真正全屏模式。对多数新游戏没有帮助。
Lassabb Alt+Tab. | Slower Alt+Tab. | Langsameres Alt+Tab. | Alt+Tab más lento. | Alt+Tab plus lent. | Wolniejszy Alt+Tab. | Alt+Tab più lento. | Alt+Tab mais lento. | Alt+Tab mai lent. | Pomalejší Alt+Tab. | Daha yavaş Alt+Tab. | Alt+Tab медленнее. | Pomalší Alt+Tab. | Повільніший Alt+Tab. | Alt+Tab 变慢。
MSI megszakítás a videokártyán | MSI interrupts on the graphics card | MSI-Interrupts für die Grafikkarte | Interrupciones MSI en la gráfica | Interruptions MSI pour la carte graphique | Przerwania MSI dla karty graficznej | Interrupt MSI sulla scheda grafica | Interrupções MSI na placa de vídeo | Întreruperi MSI pe placa video | Přerušení MSI u grafické karty | Ekran kartında MSI kesmeleri | Прерывания MSI для видеокарты | Prerušenia MSI na grafickej karte | Переривання MSI на відеокарті | 显卡使用 MSI 中断
Korszerűbb jelzési mód. Az új driverek ezt maguktól használják. | A more modern signalling mode. New drivers use it on their own. | Modernerer Signalmodus. Neue Treiber nutzen ihn von selbst. | Un modo de aviso más moderno. Los controladores nuevos ya lo usan. | Mode de signalisation plus moderne. Les pilotes récents l'utilisent déjà. | Nowocześniejszy tryb sygnalizacji. Nowe sterowniki używają go same. | Una modalità di segnalazione più moderna. I driver recenti la usano già. | Um modo de sinalização mais moderno. Drivers novos já o usam. | Un mod de semnalizare mai modern. Driverele noi îl folosesc deja. | Modernější způsob signalizace. Nové ovladače ho používají samy. | Daha modern bir sinyal modu. Yeni sürücüler zaten kullanır. | Более современный режим сигналов. Новые драйверы используют его сами. | Modernejší spôsob signalizácie. Nové ovládače ho používajú samy. | Сучасніший спосіб сигналів. Нові драйвери використовують його самі. | 更现代的信号方式，新驱动会自动使用。
Ha a kártya nem támogatja, fekete képernyő lehet. Az őrfeladat visszavonja. | If the card does not support it, the screen can stay black. The automatic undo reverts it. | Ohne Unterstützung kann der Bildschirm schwarz bleiben. Es wird automatisch zurückgenommen. | Si la gráfica no lo admite, la pantalla puede quedar negra. Se revierte automáticamente. | Si la carte ne le gère pas, écran noir possible. L'annulation automatique le rétablit. | Jeśli karta tego nie obsługuje, ekran może być czarny. Zmiana cofnie się automatycznie. | Se la scheda non lo supporta, lo schermo può restare nero. L'annullamento automatico lo ripristina. | Se a placa não suportar, a tela pode ficar preta. A reversão automática desfaz. | Dacă placa nu îl suportă, ecranul poate rămâne negru. Anularea automată îl revine. | Pokud to karta neumí, obrazovka může zůstat černá. Automatické vrácení to opraví. | Kart desteklemiyorsa ekran siyah kalabilir. Otomatik geri alma düzeltir. | Если карта не поддерживает, экран может остаться чёрным. Автооткат это вернёт. | Ak ho karta nepodporuje, obraz môže ostať čierny. Automatické vrátenie to napraví. | Якщо карта його не підтримує, екран може лишитися чорним. Автоматичне скасування це поверне. | 如果显卡不支持，屏幕可能保持黑屏。自动撤销会恢复。
AMD: mélyalvás ki (ULPS) | AMD: deep sleep off (ULPS) | AMD: Tiefschlaf aus (ULPS) | AMD: reposo profundo desactivado (ULPS) | AMD : veille profonde désactivée (ULPS) | AMD: głębokie uśpienie wyłączone (ULPS) | AMD: sospensione profonda disattivata (ULPS) | AMD: suspensão profunda desativada (ULPS) | AMD: somn profund oprit (ULPS) | AMD: hluboký spánek vypnut (ULPS) | AMD: derin uyku kapalı (ULPS) | AMD: глубокий сон отключён (ULPS) | AMD: hlboký spánok vyp. (ULPS) | AMD: глибокий сон вимк. (ULPS) | AMD：关闭深度睡眠（ULPS）
A Radeon kártya nem alszik el mélyen. | The Radeon card does not go into deep sleep. | Die Radeon-Karte geht nicht in den Tiefschlaf. | La Radeon no entra en reposo profundo. | La carte Radeon ne passe plus en veille profonde. | Karta Radeon nie przechodzi w głębokie uśpienie. | La scheda Radeon non entra in sospensione profonda. | A placa Radeon não entra em suspensão profunda. | Placa Radeon nu intră în somn profund. | Karta Radeon nepřechází do hlubokého spánku. | Radeon kart derin uykuya geçmez. | Карта Radeon не уходит в глубокий сон. | Karta Radeon neprejde do hlbokého spánku. | Карта Radeon не переходить у глибокий сон. | Radeon 显卡不会进入深度睡眠。
NVIDIA: legnagyobb teljesítmény | NVIDIA: maximum performance | NVIDIA: maximale Leistung | NVIDIA: máximo rendimiento | NVIDIA : performances maximales | NVIDIA: maksymalna wydajność | NVIDIA: prestazioni massime | NVIDIA: desempenho máximo | NVIDIA: performanță maximă | NVIDIA: maximální výkon | NVIDIA: en yüksek performans | NVIDIA: максимальная производительность | NVIDIA: maximálny výkon | NVIDIA: максимальна продуктивність | NVIDIA：最高性能
A kártya játék közben nem vesz vissza az órajelből. | The card does not lower its clock while you play. | Die Karte senkt beim Spielen den Takt nicht. | La gráfica no baja su frecuencia al jugar. | La carte ne baisse plus sa fréquence en jeu. | Karta nie obniża taktowania podczas gry. | La scheda non abbassa la frequenza mentre giochi. | A placa não reduz a frequência enquanto você joga. | Placa nu își scade frecvența cât joci. | Karta při hraní nesnižuje takt. | Oynarken kart hızını düşürmez. | Карта не снижает частоту во время игры. | Karta počas hry neznižuje takt. | Карта не знижує частоту під час гри. | 玩游戏时显卡不降频。
Magasabb fogyasztás és hőmérséklet, amíg 3D program fut. | More power and heat while a 3D program runs. | Mehr Verbrauch und Wärme, solange ein 3D-Programm läuft. | Más consumo y calor mientras corre un programa 3D. | Plus de consommation et de chaleur tant qu'un programme 3D tourne. | Większy pobór mocy i ciepło, gdy działa program 3D. | Più consumo e calore mentre gira un programma 3D. | Mais consumo e calor enquanto um programa 3D roda. | Consum și căldură mai mari cât rulează un program 3D. | Vyšší spotřeba a teplo, když běží 3D program. | 3B program çalışırken daha çok güç ve ısı. | Больше расход и нагрев, пока работает 3D-программа. | Vyššia spotreba a teplo, kým beží 3D program. | Більше споживання й тепла, поки працює 3D-програма. | 运行 3D 程序时功耗和发热更高。
NVIDIA: rövid képkockasor | NVIDIA: short frame queue | NVIDIA: kurze Bildwarteschlange | NVIDIA: cola de fotogramas corta | NVIDIA : file d'images courte | NVIDIA: krótka kolejka klatek | NVIDIA: coda di fotogrammi corta | NVIDIA: fila de quadros curta | NVIDIA: coadă scurtă de cadre | NVIDIA: krátká fronta snímků | NVIDIA: kısa kare kuyruğu | NVIDIA: короткая очередь кадров | NVIDIA: krátky rad snímok | NVIDIA: коротка черга кадрів | NVIDIA：短帧队列
Egyszerre legfeljebb egy előkészített képkocka. Reflexes játékban a Reflex az erősebb. | At most one frame is prepared ahead. In games with Reflex, Reflex takes over. | Höchstens ein Bild wird vorbereitet. In Spielen mit Reflex hat Reflex Vorrang. | Como máximo un fotograma preparado. En juegos con Reflex, manda Reflex. | Une seule image préparée d'avance. Dans les jeux avec Reflex, Reflex prime. | Najwyżej jedna klatka na zapas. W grach z Reflex ważniejszy jest Reflex. | Al massimo un fotogramma preparato in anticipo. Nei giochi con Reflex prevale Reflex. | No máximo um quadro preparado antes. Em jogos com Reflex, vale o Reflex. | Cel mult un cadru pregătit dinainte. În jocurile cu Reflex, Reflex are prioritate. | Předem se připraví nejvýš jeden snímek. Ve hrách s Reflexem má přednost Reflex. | Önceden en çok bir kare hazırlanır. Reflex'li oyunlarda Reflex geçerlidir. | Заранее готовится не более одного кадра. В играх с Reflex приоритет у Reflex. | Vopred sa pripraví najviac jedna snímka. V hrách s Reflexom to riadi Reflex. | Наперед готується щонайбільше один кадр. В іграх із Reflex цим керує Reflex. | 最多提前准备一帧。支持 Reflex 的游戏由 Reflex 接管。
NVIDIA: textúraszűrés teljesítményre | NVIDIA: texture filtering for speed | NVIDIA: Texturfilterung auf Leistung | NVIDIA: filtrado de texturas para rendimiento | NVIDIA : filtrage des textures pour la vitesse | NVIDIA: filtrowanie tekstur na wydajność | NVIDIA: filtro texture per le prestazioni | NVIDIA: filtragem de texturas para desempenho | NVIDIA: filtrare texturi pentru viteză | NVIDIA: filtrování textur na výkon | NVIDIA: hız için doku filtreleme | NVIDIA: фильтрация текстур на скорость | NVIDIA: rýchle filtrovanie textúr | NVIDIA: швидка фільтрація текстур | NVIDIA：高速纹理过滤
Alig látható minőségvesztésért kicsit gyorsabb szűrés. | Slightly faster filtering for a barely visible loss of quality. | Etwas schnellere Filterung bei kaum sichtbarem Qualitätsverlust. | Filtrado algo más rápido con una pérdida apenas visible. | Filtrage un peu plus rapide pour une perte à peine visible. | Nieco szybsze filtrowanie za ledwo widoczną stratę jakości. | Filtro un po' più veloce con una perdita quasi invisibile. | Filtragem um pouco mais rápida com perda quase invisível. | Filtrare puțin mai rapidă, cu o pierdere abia vizibilă. | O něco rychlejší filtrování za sotva viditelnou ztrátu. | Zar zor görülen kalite kaybıyla biraz daha hızlı filtreleme. | Чуть быстрее фильтрация при едва заметной потере качества. | O niečo rýchlejšie za sotva viditeľnú stratu kvality. | Трохи швидше за майже непомітну втрату якості. | 速度略快，画质损失几乎看不出。
NVIDIA telemetria ki | NVIDIA telemetry off | NVIDIA-Telemetrie aus | Telemetría de NVIDIA desactivada | Télémétrie NVIDIA désactivée | Telemetria NVIDIA wyłączona | Telemetria NVIDIA disattivata | Telemetria da NVIDIA desativada | Telemetrie NVIDIA oprită | Telemetrie NVIDIA vypnuta | NVIDIA telemetrisi kapalı | Телеметрия NVIDIA отключена | Telemetria NVIDIA vyp. | Телеметрія NVIDIA вимк. | 关闭 NVIDIA 遥测
A driver nem küld használati adatot. | The driver sends no usage data. | Der Treiber sendet keine Nutzungsdaten. | El controlador no envía datos de uso. | Le pilote n'envoie plus de données d'usage. | Sterownik nie wysyła danych o użyciu. | Il driver non invia dati di utilizzo. | O driver não envia dados de uso. | Driverul nu trimite date de utilizare. | Ovladač neodesílá údaje o používání. | Sürücü kullanım verisi göndermez. | Драйвер не отправляет данные об использовании. | Ovládač neposiela údaje o používaní. | Драйвер не надсилає даних про використання. | 驱动不发送使用数据。
KhetaFPS energiaséma | KhetaFPS power plan | KhetaFPS-Energieplan | Plan de energía KhetaFPS | Mode d'alimentation KhetaFPS | Plan zasilania KhetaFPS | Combinazione energetica KhetaFPS | Plano de energia KhetaFPS | Plan de alimentare KhetaFPS | Plán napájení KhetaFPS | KhetaFPS güç planı | Схема питания KhetaFPS | Plán napájania KhetaFPS | Схема живлення KhetaFPS | KhetaFPS 电源计划
Külön séma: minden mag ébren, PCIe- és USB-takarékosság ki. A sajátod megmarad. | A separate plan: all cores awake, PCIe and USB power saving off. Your own plan stays. | Eigener Plan: alle Kerne wach, PCIe- und USB-Sparen aus. Dein Plan bleibt erhalten. | Plan aparte: todos los núcleos despiertos, sin ahorro en PCIe y USB. El tuyo se conserva. | Mode séparé : tous les cœurs actifs, économies PCIe et USB coupées. Le vôtre est conservé. | Osobny plan: wszystkie rdzenie aktywne, bez oszczędzania PCIe i USB. Twój plan zostaje. | Schema separato: tutti i core attivi, risparmio PCIe e USB disattivato. Il tuo resta. | Plano separado: todos os núcleos ativos, sem economia em PCIe e USB. O seu é mantido. | Plan separat: toate nucleele active, fără economisire PCIe și USB. Al tău rămâne. | Samostatný plán: všechna jádra aktivní, bez úspor PCIe a USB. Tvůj plán zůstane. | Ayrı plan: tüm çekirdekler uyanık, PCIe ve USB tasarrufu kapalı. Kendi planın kalır. | Отдельная схема: все ядра активны, экономия PCIe и USB выключена. Ваша схема остаётся. | Samostatný plán: jadrá sú hore, úspora PCIe a USB vypnutá. Tvoj plán ostáva. | Окрема схема: усі ядра активні, економія PCIe та USB вимкнена. Ваша схема лишається. | 独立计划：所有核心保持唤醒，关闭 PCIe 和 USB 节能。你原来的计划保留。
Magasabb üresjárati fogyasztás. Laptopon nem ajánlott. | Higher idle power use. Not recommended on laptops. | Höherer Verbrauch im Leerlauf. Für Laptops nicht empfohlen. | Más consumo en reposo. No recomendado en portátiles. | Consommation au repos plus élevée. Déconseillé sur portable. | Większy pobór mocy w spoczynku. Niezalecane na laptopach. | Consumo a riposo maggiore. Sconsigliato sui portatili. | Maior consumo ocioso. Não recomendado em notebooks. | Consum mai mare în repaus. Nerecomandat pe laptop. | Vyšší spotřeba v klidu. Nevhodné pro notebooky. | Boşta daha çok güç tüketir. Dizüstünde önerilmez. | Выше расход в простое. Не рекомендуется для ноутбуков. | Vyššia spotreba v pokoji. Na notebooku sa neodporúča. | Більше споживання у спокої. Не радимо для ноутбука. | 空闲功耗更高。不建议用于笔记本。
Gyors rendszerindítás ki | Fast Startup off | Schnellstart aus | Inicio rápido desactivado | Démarrage rapide désactivé | Szybkie uruchamianie wyłączone | Avvio rapido disattivato | Inicialização Rápida desativada | Pornire rapidă oprită | Rychlé spuštění vypnuto | Hızlı Başlatma kapalı | Быстрый запуск отключён | Rýchle spustenie vyp. | Швидкий запуск вимк. | 关闭快速启动
Leállításkor a Windows tényleg leáll, így a driverek tisztán indulnak. | Windows really shuts down, so drivers start clean. | Windows fährt wirklich herunter, Treiber starten sauber. | Windows se apaga de verdad y los controladores arrancan limpios. | Windows s'arrête vraiment, les pilotes repartent proprement. | Windows naprawdę się wyłącza, więc sterowniki startują na czysto. | Windows si spegne davvero e i driver ripartono puliti. | O Windows desliga de verdade e os drivers iniciam limpos. | Windows se oprește cu adevărat, iar driverele pornesc curat. | Windows se opravdu vypne, takže ovladače startují čistě. | Windows gerçekten kapanır, sürücüler temiz başlar. | Windows выключается полностью, и драйверы стартуют начисто. | Windows sa naozaj vypne, ovládače štartujú načisto. | Windows справді вимикається, драйвери стартують начисто. | Windows 真正关机，驱动干净启动。
Néhány másodperccel lassabb indulás. | Startup takes a few seconds longer. | Der Start dauert einige Sekunden länger. | El arranque tarda unos segundos más. | Démarrage plus long de quelques secondes. | Start trwa kilka sekund dłużej. | L'avvio dura qualche secondo in più. | A inicialização leva alguns segundos a mais. | Pornirea durează câteva secunde în plus. | Start trvá o pár sekund déle. | Açılış birkaç saniye uzar. | Запуск дольше на несколько секунд. | Štart trvá o pár sekúnd dlhšie. | Запуск триває на кілька секунд довше. | 启动会多花几秒。
Csomagfojtás ki | Packet throttling off | Paketdrosselung aus | Limitación de paquetes desactivada | Limitation des paquets désactivée | Ograniczanie pakietów wyłączone | Limitazione dei pacchetti disattivata | Limitação de pacotes desativada | Limitarea pachetelor oprită | Omezování paketů vypnuto | Paket kısıtlaması kapalı | Ограничение пакетов отключено | Brzdenie paketov vyp. | Обмеження пакетів вимк. | 关闭数据包节流
Hang- és videolejátszás közben sem korlátozza a hálózatot. Mérések szerint ronthat is. | The network is not limited while sound or video plays. Measurements show it can also make things worse. | Das Netzwerk wird bei Ton und Video nicht gebremst. Laut Messungen kann es auch schaden. | No limita la red al reproducir audio o vídeo. Según mediciones, también puede empeorar. | Le réseau n'est plus bridé pendant le son ou la vidéo. Des mesures montrent que cela peut aussi nuire. | Sieć nie jest ograniczana przy dźwięku i wideo. Według pomiarów może też zaszkodzić. | La rete non viene limitata durante audio o video. Secondo le misure può anche peggiorare. | A rede não é limitada durante som ou vídeo. Medições mostram que também pode piorar. | Rețeaua nu e limitată la redarea de sunet sau video. Conform măsurătorilor poate și înrăutăți. | Síť se při zvuku a videu neomezuje. Podle měření to může i uškodit. | Ses veya video oynarken ağ kısıtlanmaz. Ölçümlere göre kötüleştirebilir de. | Сеть не ограничивается при звуке и видео. По замерам может стать и хуже. | Sieť sa neobmedzuje počas zvuku či videa. Podľa meraní to môže aj uškodiť. | Мережа не обмежується під час звуку чи відео. За вимірами, може й зашкодити. | 播放声音或视频时不限制网络。测试显示也可能变差。
Kis csomagok azonnal | Send small packets at once | Kleine Pakete sofort senden | Enviar paquetes pequeños al instante | Envoi immédiat des petits paquets | Małe pakiety od razu | Invia subito i pacchetti piccoli | Enviar pacotes pequenos na hora | Trimite imediat pachetele mici | Malé pakety odesílat hned | Küçük paketleri hemen gönder | Отправлять малые пакеты сразу | Malé pakety poslať hneď | Малі пакети надсилати одразу | 立即发送小数据包
A TCP-t használó játékok (pl. LoL, WoW, Minecraft) kis csomagjai nem várnak egymásra. | Small packets of TCP games (such as LoL, WoW, Minecraft) do not wait for each other. | Kleine Pakete von TCP-Spielen (z. B. LoL, WoW, Minecraft) warten nicht aufeinander. | Los paquetes pequeños de juegos TCP (LoL, WoW, Minecraft) no se esperan entre sí. | Les petits paquets des jeux TCP (LoL, WoW, Minecraft) ne s'attendent plus. | Małe pakiety gier TCP (np. LoL, WoW, Minecraft) nie czekają na siebie. | I pacchetti piccoli dei giochi TCP (LoL, WoW, Minecraft) non si aspettano tra loro. | Pacotes pequenos de jogos TCP (LoL, WoW, Minecraft) não esperam uns pelos outros. | Pachetele mici ale jocurilor TCP (LoL, WoW, Minecraft) nu se mai așteaptă. | Malé pakety her přes TCP (LoL, WoW, Minecraft) na sebe nečekají. | TCP oyunlarının (LoL, WoW, Minecraft) küçük paketleri birbirini beklemez. | Малые пакеты TCP-игр (LoL, WoW, Minecraft) не ждут друг друга. | Malé pakety hier s TCP (napríklad LoL, WoW, Minecraft) na seba nečakajú. | Малі пакети ігор на TCP (LoL, WoW, Minecraft) не чекають один одного. | TCP 游戏（如 LoL、WoW、Minecraft）的小数据包不再互相等待。
Az UDP-s lövöldözős játékokra nem hat. | It does not affect shooters that use UDP. | Wirkt nicht auf Shooter, die UDP nutzen. | No afecta a los shooters que usan UDP. | Sans effet sur les jeux de tir en UDP. | Nie działa na strzelanki używające UDP. | Non agisce sugli sparatutto che usano UDP. | Não afeta jogos de tiro que usam UDP. | Nu afectează shooterele care folosesc UDP. | Neovlivní střílečky, které používají UDP. | UDP kullanan nişancı oyunlarını etkilemez. | Не влияет на шутеры с UDP. | Na strieľačky s UDP nemá vplyv. | На шутери з UDP не впливає. | 对使用 UDP 的射击游戏没有影响。
LLMNR névfeloldás ki | LLMNR name lookup off | LLMNR-Namensauflösung aus | Resolución de nombres LLMNR desactivada | Résolution de noms LLMNR désactivée | Rozpoznawanie nazw LLMNR wyłączone | Ricerca nomi LLMNR disattivata | Resolução de nomes LLMNR desativada | Căutarea de nume LLMNR oprită | Vyhledávání názvů LLMNR vypnuto | LLMNR ad çözümleme kapalı | Поиск имён LLMNR отключён | Hľadanie názvov LLMNR vyp. | Пошук імен LLMNR вимк. | 关闭 LLMNR 名称查找
Elavult és támadható helyi névkeresés. | An outdated local name lookup that can be attacked. | Veraltete, angreifbare lokale Namenssuche. | Búsqueda local de nombres obsoleta y vulnerable. | Recherche de noms locale obsolète et vulnérable. | Przestarzałe, podatne na atak lokalne wyszukiwanie nazw. | Ricerca locale dei nomi obsoleta e attaccabile. | Busca local de nomes obsoleta e vulnerável. | Căutare locală de nume învechită și vulnerabilă. | Zastaralé a napadnutelné místní vyhledávání názvů. | Eski ve saldırıya açık yerel ad arama. | Устаревший и уязвимый локальный поиск имён. | Zastarané a zneužiteľné hľadanie názvov v sieti. | Застарілий пошук імен у мережі, вразливий до атак. | 过时且可被攻击的本地名称查找。
Néhány otthoni eszköz név szerint nem lesz elérhető. | Some home devices will not be reachable by name. | Manche Heimgeräte sind nicht mehr per Name erreichbar. | Algunos dispositivos de casa no serán accesibles por nombre. | Certains appareils de la maison ne seront plus joignables par nom. | Niektóre domowe urządzenia nie będą dostępne po nazwie. | Alcuni dispositivi di casa non saranno raggiungibili per nome. | Alguns aparelhos da casa não serão acessíveis pelo nome. | Unele dispozitive din casă nu vor mai fi accesibile după nume. | Některá domácí zařízení nebudou dostupná podle názvu. | Evdeki bazı aygıtlara adıyla ulaşılamaz. | Некоторые домашние устройства не будут доступны по имени. | Niektoré domáce zariadenia nebudú dostupné podľa názvu. | Деякі домашні пристрої не будуть доступні за іменем. | 部分家用设备将无法通过名称访问。
Frissítésmegosztás ki | Update sharing off | Update-Verteilung aus | Compartir actualizaciones desactivado | Partage des mises à jour désactivé | Udostępnianie aktualizacji wyłączone | Condivisione aggiornamenti disattivata | Compartilhamento de atualizações desativado | Partajarea actualizărilor oprită | Sdílení aktualizací vypnuto | Güncelleme paylaşımı kapalı | Раздача обновлений отключена | Zdieľanie aktualizácií vyp. | Поширення оновлень вимк. | 关闭更新共享
A gép nem tölt fel Windows-frissítést másoknak. | The PC does not upload Windows updates to others. | Der PC lädt keine Windows-Updates für andere hoch. | El PC no sube actualizaciones de Windows a otros. | Le PC n'envoie plus de mises à jour Windows à d'autres. | Komputer nie wysyła aktualizacji Windows innym. | Il PC non invia aggiornamenti di Windows ad altri. | O PC não envia atualizações do Windows a outros. | PC-ul nu trimite actualizări Windows altora. | PC neodesílá aktualizace Windows ostatním. | Bilgisayar başkalarına Windows güncellemesi göndermez. | ПК не раздаёт обновления Windows другим. | Počítač neodosiela aktualizácie Windows iným. | Комп'ютер не роздає оновлення Windows іншим. | 电脑不会向他人上传 Windows 更新。
Nagyobb UDP-csomagok gyors úton | Fast path for larger UDP packets | Schneller Weg für größere UDP-Pakete | Vía rápida para paquetes UDP grandes | Voie rapide pour les gros paquets UDP | Szybka ścieżka dla większych pakietów UDP | Via rapida per pacchetti UDP più grandi | Caminho rápido para pacotes UDP maiores | Cale rapidă pentru pachete UDP mai mari | Rychlá cesta pro větší pakety UDP | Büyük UDP paketleri için hızlı yol | Быстрый путь для крупных пакетов UDP | Rýchla cesta pre väčšie pakety UDP | Швидкий шлях для більших пакетів UDP | 较大 UDP 数据包走快速通道
1024 helyett 1500 bájtig a gyors küldést használja. | Uses fast sending up to 1500 bytes instead of 1024. | Schnelles Senden bis 1500 statt 1024 Byte. | Usa el envío rápido hasta 1500 bytes en vez de 1024. | Envoi rapide jusqu'à 1500 octets au lieu de 1024. | Szybkie wysyłanie do 1500 zamiast 1024 bajtów. | Invio rapido fino a 1500 byte invece di 1024. | Envio rápido até 1500 bytes em vez de 1024. | Trimitere rapidă până la 1500 de octeți în loc de 1024. | Rychlé odesílání do 1500 bajtů místo 1024. | 1024 yerine 1500 bayta kadar hızlı gönderim. | Быстрая отправка до 1500 байт вместо 1024. | Rýchle odosielanie do 1500 bajtov namiesto 1024. | Швидке надсилання до 1500 байтів замість 1024. | 快速发送上限从 1024 字节提高到 1500 字节。
IPv4 előnyben | Prefer IPv4 | IPv4 bevorzugen | Preferir IPv4 | Préférer IPv4 | Preferuj IPv4 | Preferisci IPv4 | Preferir IPv4 | Preferă IPv4 | Upřednostnit IPv4 | IPv4'ü tercih et | Предпочитать IPv4 | Uprednostniť IPv4 | Перевага IPv4 | 优先 IPv4
Az IPv6 bekapcsolva marad, de előbb az IPv4-et próbálja. | IPv6 stays on, but IPv4 is tried first. | IPv6 bleibt an, IPv4 wird aber zuerst versucht. | IPv6 sigue activo, pero se prueba antes IPv4. | IPv6 reste actif, mais IPv4 est essayé d'abord. | IPv6 zostaje, ale najpierw próbowane jest IPv4. | IPv6 resta attivo, ma prima si prova IPv4. | O IPv6 continua ativo, mas o IPv4 é tentado antes. | IPv6 rămâne activ, dar IPv4 e încercat primul. | IPv6 zůstane, ale nejdřív se zkusí IPv4. | IPv6 açık kalır, ama önce IPv4 denenir. | IPv6 остаётся, но сначала пробуется IPv4. | IPv6 ostáva zapnuté, no najprv skúsi IPv4. | IPv6 лишається, але спершу пробує IPv4. | IPv6 保持开启，但先尝试 IPv4。
QoS-tartalék 0% | QoS reserve 0% | QoS-Reserve 0 % | Reserva QoS 0 % | Réserve QoS 0 % | Rezerwa QoS 0% | Riserva QoS 0% | Reserva de QoS 0% | Rezervă QoS 0% | Rezerva QoS 0 % | QoS payı %0 | Резерв QoS 0% | Rezerva QoS 0 % | Резерв QoS 0% | QoS 预留 0%
Ismert tévhit: a Windows a tartalékot enélkül is odaadja, ha nincs rá szükség. | A known myth: Windows gives the reserve away anyway when it is not needed. | Bekannter Mythos: Windows gibt die Reserve ohnehin frei, wenn sie nicht gebraucht wird. | Mito conocido: Windows ya cede la reserva cuando no hace falta. | Mythe connu : Windows libère déjà la réserve quand elle ne sert pas. | Znany mit: Windows i tak oddaje rezerwę, gdy nie jest potrzebna. | Un mito noto: Windows cede comunque la riserva quando non serve. | Mito conhecido: o Windows já libera a reserva quando ela não é usada. | Un mit cunoscut: Windows cedează oricum rezerva când nu e nevoie de ea. | Známý mýtus: Windows rezervu stejně uvolní, když není potřeba. | Bilinen bir efsane: Windows gerekmeyince payı zaten bırakır. | Известный миф: Windows и так отдаёт резерв, если он не нужен. | Známy mýtus: Windows rezervu aj tak uvoľní, keď ju netreba. | Відомий міф: Windows і так віддає резерв, коли він не потрібен. | 常见误区：不需要时 Windows 本来就会让出预留带宽。
Hálókártya takarékossága ki | Network card power saving off | Stromsparen der Netzwerkkarte aus | Ahorro de la tarjeta de red desactivado | Économie d'énergie de la carte réseau désactivée | Oszczędzanie karty sieciowej wyłączone | Risparmio energetico della scheda di rete disattivato | Economia de energia da placa de rede desativada | Economisirea energiei la placa de rețea oprită | Úspora energie síťové karty vypnuta | Ağ kartı güç tasarrufu kapalı | Энергосбережение сетевой карты отключено | Úspora sieťovej karty vyp. | Економія мережевої карти вимк. | 关闭网卡节能
Kikapcsolja az energiatakarékos Ethernetet, ha a driver ismeri. | Turns off energy-efficient Ethernet if the driver supports it. | Schaltet energiesparendes Ethernet ab, falls der Treiber es kennt. | Desactiva Ethernet de bajo consumo si el controlador lo admite. | Coupe l'Ethernet économe si le pilote le gère. | Wyłącza energooszczędny Ethernet, jeśli sterownik go obsługuje. | Disattiva l'Ethernet a basso consumo, se il driver lo supporta. | Desativa a Ethernet econômica, se o driver suportar. | Oprește Ethernetul economic, dacă driverul îl suportă. | Vypne úsporný Ethernet, pokud ho ovladač umí. | Sürücü destekliyorsa enerji tasarruflu Ethernet'i kapatır. | Отключает энергоэффективный Ethernet, если драйвер это умеет. | Vypne energeticky úsporný Ethernet, ak ho ovládač pozná. | Вимикає енергоощадний Ethernet, якщо драйвер його знає. | 如果驱动支持，则关闭节能以太网。
Újraindításkor él. | Takes effect after a restart. | Wirkt nach einem Neustart. | Se aplica al reiniciar. | Prend effet au redémarrage. | Działa po ponownym uruchomieniu. | Ha effetto dopo il riavvio. | Vale após reiniciar. | Are efect după repornire. | Projeví se po restartu. | Yeniden başlatınca geçerli olur. | Вступит в силу после перезагрузки. | Prejaví sa po reštarte. | Діє після перезавантаження. | 重启后生效。
Hálózati ébresztés ki | Wake on LAN off | Wake-on-LAN aus | Encendido por red desactivado | Réveil par le réseau désactivé | Wybudzanie przez sieć wyłączone | Wake on LAN disattivato | Wake on LAN desativado | Wake on LAN oprit | Wake on LAN vypnuto | Wake on LAN kapalı | Wake on LAN отключён | Prebudenie po sieti vyp. | Пробудження через мережу вимк. | 关闭网络唤醒
A gépet nem lehet hálózatról felébreszteni. | The PC cannot be woken over the network. | Der PC lässt sich nicht über das Netzwerk wecken. | El PC no se puede despertar por la red. | Le PC ne peut plus être réveillé par le réseau. | Komputera nie da się wybudzić przez sieć. | Il PC non può essere riattivato dalla rete. | O PC não pode ser ligado pela rede. | PC-ul nu poate fi trezit prin rețea. | PC nelze probudit přes síť. | Bilgisayar ağ üzerinden uyandırılamaz. | ПК нельзя разбудить по сети. | Počítač sa nedá zobudiť cez sieť. | Комп'ютер не можна розбудити через мережу. | 无法通过网络唤醒电脑。
Megszakítás-összevonás ki | Interrupt moderation off | Interrupt-Drosselung aus | Moderación de interrupciones desactivada | Modération des interruptions désactivée | Łączenie przerwań wyłączone | Moderazione degli interrupt disattivata | Moderação de interrupções desativada | Moderarea întreruperilor oprită | Slučování přerušení vypnuto | Kesme denetimi kapalı | Модерация прерываний отключена | Zlučovanie prerušení vyp. | Об'єднання переривань вимк. | 关闭中断合并
Minden csomagot azonnal jelez. Kisebb késés, több processzormunka. | Every packet is signalled at once. Less delay, more CPU work. | Jedes Paket wird sofort gemeldet. Weniger Verzögerung, mehr CPU-Last. | Avisa de cada paquete al instante. Menos retraso, más trabajo de CPU. | Chaque paquet est signalé aussitôt. Moins de délai, plus de travail CPU. | Każdy pakiet jest zgłaszany od razu. Mniejsze opóźnienie, więcej pracy procesora. | Ogni pacchetto viene segnalato subito. Meno ritardo, più lavoro per la CPU. | Cada pacote é avisado na hora. Menos atraso, mais trabalho para a CPU. | Fiecare pachet e semnalat imediat. Mai puțină întârziere, mai multă muncă pentru CPU. | Každý paket se hlásí hned. Menší zpoždění, víc práce pro procesor. | Her paket hemen bildirilir. Daha az gecikme, işlemciye daha çok iş. | О каждом пакете сообщается сразу. Меньше задержка, больше нагрузка на ЦП. | Každý paket sa hlási hneď. Menšie oneskorenie, viac práce procesora. | Про кожен пакет сигнал іде одразу. Менша затримка, більше роботи процесору. | 每个数据包立即通知。延迟更低，处理器负担更大。
Gyors letöltésnél csökkenhet az FPS. | FPS can drop during fast downloads. | Bei schnellen Downloads können die FPS sinken. | Los FPS pueden bajar en descargas rápidas. | Les FPS peuvent baisser pendant un téléchargement rapide. | Przy szybkim pobieraniu FPS może spaść. | Durante download veloci gli FPS possono calare. | O FPS pode cair em downloads rápidos. | FPS poate scădea la descărcări rapide. | Při rychlém stahování mohou klesnout FPS. | Hızlı indirmelerde FPS düşebilir. | При быстрых загрузках FPS может упасть. | Pri rýchlom sťahovaní môže klesnúť FPS. | Під час швидкого завантаження FPS може впасти. | 高速下载时 FPS 可能下降。
Nagy csomagok darabolása a processzoron (LSO ki) | Split large packets on the CPU (LSO off) | Große Pakete per CPU teilen (LSO aus) | Dividir paquetes grandes en la CPU (LSO desactivado) | Découpage des gros paquets par le CPU (LSO désactivé) | Dzielenie dużych pakietów przez procesor (LSO wyłączone) | Divisione dei pacchetti grandi dalla CPU (LSO disattivato) | Dividir pacotes grandes na CPU (LSO desativado) | Împărțirea pachetelor mari pe CPU (LSO oprit) | Dělení velkých paketů procesorem (LSO vypnuto) | Büyük paketleri işlemci bölsün (LSO kapalı) | Делить крупные пакеты на ЦП (LSO отключён) | Veľké pakety delí procesor (LSO vyp.) | Великі пакети ділить процесор (LSO вимк.) | 由处理器拆分大数据包（关闭 LSO）
Csak hibás hálózati drivernél érdemes. | Only worth it with a faulty network driver. | Nur bei fehlerhaftem Netzwerktreiber sinnvoll. | Solo merece la pena con un controlador de red defectuoso. | Utile seulement avec un pilote réseau défectueux. | Warto tylko przy wadliwym sterowniku sieci. | Utile solo con un driver di rete difettoso. | Só vale com driver de rede defeituoso. | Merită doar cu un driver de rețea defect. | Má smysl jen u vadného síťového ovladače. | Yalnızca hatalı ağ sürücüsünde işe yarar. | Полезно только при сбойном сетевом драйвере. | Oplatí sa len pri chybnom sieťovom ovládači. | Варто лише з несправним мережевим драйвером. | 只有网卡驱动有问题时才值得。
Telemetria-szolgáltatások ki | Telemetry services off | Telemetriedienste aus | Servicios de telemetría desactivados | Services de télémétrie désactivés | Usługi telemetrii wyłączone | Servizi di telemetria disattivati | Serviços de telemetria desativados | Servicii de telemetrie oprite | Služby telemetrie vypnuty | Telemetri hizmetleri kapalı | Службы телеметрии отключены | Služby telemetrie vyp. | Служби телеметрії вимк. | 关闭遥测服务
Nem gyűjt és küld használati adatot. | It does not collect and send usage data. | Sammelt und sendet keine Nutzungsdaten. | No recopila ni envía datos de uso. | Plus de collecte ni d'envoi de données d'usage. | Nie zbiera i nie wysyła danych o użyciu. | Non raccoglie né invia dati di utilizzo. | Não coleta nem envia dados de uso. | Nu colectează și nu trimite date de utilizare. | Nesbírá a neodesílá údaje o používání. | Kullanım verisi toplamaz ve göndermez. | Не собирает и не отправляет данные об использовании. | Nezbiera a neposiela údaje o používaní. | Не збирає і не надсилає дані про використання. | 不收集也不发送使用数据。
Ritkán használt szolgáltatások ki | Rarely used services off | Selten genutzte Dienste aus | Servicios poco usados desactivados | Services rarement utilisés désactivés | Rzadko używane usługi wyłączone | Servizi poco usati disattivati | Serviços pouco usados desativados | Servicii rar folosite oprite | Málo používané služby vypnuty | Az kullanılan hizmetler kapalı | Редко используемые службы отключены | Málo používané služby vyp. | Рідко вживані служби вимк. | 关闭少用的服务
Fax, távoli registry, bolti bemutató mód, offline térképek, Insider. | Fax, remote registry, shop demo mode, offline maps, Insider. | Fax, Remote-Registry, Vorführmodus, Offline-Karten, Insider. | Fax, registro remoto, modo demo, mapas sin conexión, Insider. | Fax, registre à distance, mode démo, cartes hors ligne, Insider. | Faks, zdalny rejestr, tryb sklepowy, mapy offline, Insider. | Fax, registro remoto, modalità demo, mappe offline, Insider. | Fax, registro remoto, modo demonstração, mapas offline, Insider. | Fax, registru la distanță, mod demo, hărți offline, Insider. | Fax, vzdálený registr, předváděcí režim, offline mapy, Insider. | Faks, uzak kayıt defteri, mağaza demo modu, çevrimdışı haritalar, Insider. | Факс, удалённый реестр, демо-режим, офлайн-карты, Insider. | Fax, vzdialené registre, predajné demo, offline mapy, Insider. | Факс, віддалений реєстр, демо для магазинів, офлайн-карти, Insider. | 传真、远程注册表、商店演示、离线地图、Insider。
Fájlindexelés ki | File indexing off | Dateiindizierung aus | Indexación de archivos desactivada | Indexation des fichiers désactivée | Indeksowanie plików wyłączone | Indicizzazione dei file disattivata | Indexação de arquivos desativada | Indexarea fișierelor oprită | Indexování souborů vypnuto | Dosya dizinleme kapalı | Индексирование файлов отключено | Indexovanie súborov vyp. | Індексування файлів вимк. | 关闭文件索引
Nem olvassa a lemezt a háttérben. | It does not read the disk in the background. | Liest nicht im Hintergrund auf der Platte. | No lee el disco en segundo plano. | Ne lit plus le disque en arrière-plan. | Nie czyta dysku w tle. | Non legge il disco in background. | Não lê o disco em segundo plano. | Nu citește discul în fundal. | Nečte disk na pozadí. | Arka planda diski okumaz. | Не читает диск в фоне. | Nečíta disk na pozadí. | Не читає диск у фоні. | 不在后台读取硬盘。
A Start menü és az Intéző keresése lassabb lesz. | Search in Start and File Explorer gets slower. | Die Suche in Start und Explorer wird langsamer. | La búsqueda en Inicio y el Explorador será más lenta. | La recherche dans Démarrer et l'Explorateur sera plus lente. | Wyszukiwanie w Starcie i Eksploratorze będzie wolniejsze. | La ricerca in Start ed Esplora file diventa più lenta. | A busca no Iniciar e no Explorador fica mais lenta. | Căutarea din Start și Explorer devine mai lentă. | Hledání ve Startu a Průzkumníku bude pomalejší. | Başlat ve Dosya Gezgini'nde arama yavaşlar. | Поиск в «Пуске» и Проводнике станет медленнее. | Hľadanie v Štarte a Prieskumníkovi bude pomalšie. | Пошук у меню «Пуск» і Провіднику повільніший. | “开始”和资源管理器中的搜索会变慢。
SysMain ki | SysMain off | SysMain aus | SysMain desactivado | SysMain désactivé | SysMain wyłączony | SysMain disattivato | SysMain desativado | SysMain oprit | SysMain vypnut | SysMain kapalı | SysMain отключена | SysMain vyp. | SysMain вимк. | 关闭 SysMain
Nem tölt be előre programokat a memóriába. | It does not load programs into memory in advance. | Lädt Programme nicht vorab in den Speicher. | No carga programas en memoria por adelantado. | Ne charge plus les programmes en mémoire à l'avance. | Nie ładuje programów do pamięci na zapas. | Non carica programmi in memoria in anticipo. | Não carrega programas na memória antes da hora. | Nu încarcă programe în memorie din timp. | Nenačítá programy do paměti předem. | Programları önceden belleğe yüklemez. | Не загружает программы в память заранее. | Nenačítava programy do pamäte vopred. | Не завантажує програми в пам'ять наперед. | 不提前把程序载入内存。
Merevlemezen lassabb programindítás. | Programs start more slowly from a hard drive. | Programme starten von Festplatten langsamer. | En discos duros los programas abren más lento. | Démarrage plus lent depuis un disque dur. | Z dysku twardego programy startują wolniej. | Da un disco rigido i programmi partono più lentamente. | Em HDs os programas abrem mais devagar. | De pe hard disk programele pornesc mai lent. | Z pevného disku se programy spouštějí pomaleji. | Sabit diskten programlar daha yavaş açılır. | С жёсткого диска программы запускаются медленнее. | Z pevného disku sa programy spúšťajú pomalšie. | З жорсткого диска програми запускаються повільніше. | 使用机械硬盘时程序启动更慢。
Nyomtatás ki | Printing off | Drucken aus | Impresión desactivada | Impression désactivée | Drukowanie wyłączone | Stampa disattivata | Impressão desativada | Imprimare oprită | Tisk vypnut | Yazdırma kapalı | Печать отключена | Tlač vyp. | Друк вимк. | 关闭打印
Ha nincs nyomtatód. | If you have no printer. | Wenn du keinen Drucker hast. | Si no tienes impresora. | Si vous n'avez pas d'imprimante. | Jeśli nie masz drukarki. | Se non hai una stampante. | Se você não tem impressora. | Dacă nu ai imprimantă. | Pokud nemáš tiskárnu. | Yazıcın yoksa. | Если у вас нет принтера. | Ak nemáš tlačiareň. | Якщо у вас немає принтера. | 如果你没有打印机。
Nem lehet nyomtatni, PDF-be sem. | You cannot print, not even to PDF. | Drucken geht nicht mehr, auch nicht als PDF. | No se puede imprimir, ni siquiera a PDF. | Plus d'impression, même en PDF. | Nie da się drukować, nawet do PDF. | Non puoi stampare, nemmeno in PDF. | Não dá para imprimir, nem em PDF. | Nu poți imprima, nici măcar în PDF. | Nepůjde tisknout, ani do PDF. | PDF'ye bile yazdıramazsın. | Печатать нельзя, даже в PDF. | Nebudeš môcť tlačiť, ani do PDF. | Друкувати не можна, навіть у PDF. | 无法打印，包括打印到 PDF。
Bluetooth ki | Bluetooth off | Bluetooth aus | Bluetooth desactivado | Bluetooth désactivé | Bluetooth wyłączony | Bluetooth disattivato | Bluetooth desativado | Bluetooth oprit | Bluetooth vypnut | Bluetooth kapalı | Bluetooth отключён | Bluetooth vyp. | Bluetooth вимк. | 关闭蓝牙
Ha semmit nem használsz Bluetoothon. | If you use nothing over Bluetooth. | Wenn du kein Bluetooth-Gerät nutzt. | Si no usas nada por Bluetooth. | Si vous n'utilisez aucun appareil Bluetooth. | Jeśli nie używasz niczego przez Bluetooth. | Se non usi nulla via Bluetooth. | Se você não usa nada por Bluetooth. | Dacă nu folosești nimic prin Bluetooth. | Pokud přes Bluetooth nic nepoužíváš. | Bluetooth ile bir şey kullanmıyorsan. | Если вы не пользуетесь Bluetooth. | Ak cez Bluetooth nič nepoužívaš. | Якщо ви нічого не використовуєте через Bluetooth. | 如果你不使用蓝牙设备。
Bluetooth fejhallgató, egér, kontroller nem fog működni. | Bluetooth headphones, mice and controllers will not work. | Bluetooth-Kopfhörer, -Mäuse und -Controller funktionieren nicht. | No funcionarán auriculares, ratones ni mandos Bluetooth. | Casques, souris et manettes Bluetooth ne marcheront plus. | Słuchawki, myszy i pady Bluetooth nie będą działać. | Cuffie, mouse e controller Bluetooth non funzioneranno. | Fones, mouses e controles Bluetooth não vão funcionar. | Căștile, mouse-ul și controllerele Bluetooth nu vor funcționa. | Sluchátka, myši a ovladače přes Bluetooth nebudou fungovat. | Bluetooth kulaklık, fare ve kontrolcüler çalışmaz. | Наушники, мыши и геймпады Bluetooth не будут работать. | Slúchadlá, myš a ovládač cez Bluetooth nebudú fungovať. | Навушники, миша й контролер через Bluetooth не працюватимуть. | 蓝牙耳机、鼠标和手柄将无法使用。
Xbox-szolgáltatások ki | Xbox services off | Xbox-Dienste aus | Servicios de Xbox desactivados | Services Xbox désactivés | Usługi Xbox wyłączone | Servizi Xbox disattivati | Serviços do Xbox desativados | Servicii Xbox oprite | Služby Xbox vypnuty | Xbox hizmetleri kapalı | Службы Xbox отключены | Služby Xbox vyp. | Служби Xbox вимк. | 关闭 Xbox 服务
Ha nem játszol Xbox appból. | If you do not play from the Xbox app. | Wenn du nicht über die Xbox-App spielst. | Si no juegas desde la app Xbox. | Si vous ne jouez pas via l'appli Xbox. | Jeśli nie grasz z aplikacji Xbox. | Se non giochi dall'app Xbox. | Se você não joga pelo app Xbox. | Dacă nu joci din aplicația Xbox. | Pokud nehraješ z aplikace Xbox. | Xbox uygulamasından oynamıyorsan. | Если вы не играете через приложение Xbox. | Ak nehráš z aplikácie Xbox. | Якщо ви не граєте з програми Xbox. | 如果你不从 Xbox 应用玩游戏。
Game Pass és Xbox-bejelentkezés nem működik. | Game Pass and Xbox sign-in stop working. | Game Pass und Xbox-Anmeldung funktionieren nicht. | Dejan de funcionar Game Pass y el inicio de sesión Xbox. | Le Game Pass et la connexion Xbox ne marchent plus. | Game Pass i logowanie Xbox przestaną działać. | Game Pass e accesso Xbox non funzionano più. | O Game Pass e o login do Xbox param de funcionar. | Game Pass și autentificarea Xbox nu mai funcționează. | Game Pass a přihlášení k Xboxu přestanou fungovat. | Game Pass ve Xbox oturumu çalışmaz. | Game Pass и вход в Xbox перестанут работать. | Game Pass a prihlásenie Xbox nefungujú. | Game Pass і вхід Xbox не працюють. | Game Pass 和 Xbox 登录将无法使用。
Távoli asztal ki | Remote Desktop off | Remotedesktop aus | Escritorio remoto desactivado | Bureau à distance désactivé | Pulpit zdalny wyłączony | Desktop remoto disattivato | Área de Trabalho Remota desativada | Desktop la distanță oprit | Vzdálená plocha vypnuta | Uzak Masaüstü kapalı | Удалённый рабочий стол отключён | Vzdialená plocha vyp. | Віддалений робочий стіл вимк. | 关闭远程桌面
Kívülről nem lehet belépni a gépre. | Nobody can sign in to the PC from outside. | Niemand kann sich von außen anmelden. | Nadie puede entrar al PC desde fuera. | Personne ne peut se connecter de l'extérieur. | Nikt nie zaloguje się z zewnątrz. | Nessuno può accedere al PC dall'esterno. | Ninguém pode entrar no PC de fora. | Nimeni nu se poate conecta din afară. | Zvenku se k PC nikdo nepřihlásí. | Kimse dışarıdan bilgisayara giremez. | Никто не сможет войти на ПК извне. | Zvonka sa nikto neprihlási do počítača. | Ззовні ніхто не ввійде в комп'ютер. | 外部无法登录这台电脑。
A Távoli asztallal nem éred el ezt a gépet. | You cannot reach this PC with Remote Desktop. | Dieser PC ist per Remotedesktop nicht erreichbar. | No podrás acceder a este PC por Escritorio remoto. | Ce PC n'est plus joignable par Bureau à distance. | Nie połączysz się z tym komputerem przez Pulpit zdalny. | Non puoi raggiungere questo PC con Desktop remoto. | Você não acessa este PC pela Área de Trabalho Remota. | Nu poți accesa acest PC prin Desktop la distanță. | K tomuto PC se nedostaneš přes Vzdálenou plochu. | Bu bilgisayara Uzak Masaüstü ile ulaşamazsın. | К этому ПК нельзя подключиться по удалённому рабочему столу. | Na tento počítač sa cez Vzdialenú plochu nedostaneš. | До цього комп'ютера не підключитися через віддалений стіл. | 你将无法用远程桌面访问这台电脑。
Telemetria-feladatok ki | Telemetry tasks off | Telemetrieaufgaben aus | Tareas de telemetría desactivadas | Tâches de télémétrie désactivées | Zadania telemetrii wyłączone | Attività di telemetria disattivate | Tarefas de telemetria desativadas | Sarcini de telemetrie oprite | Úlohy telemetrie vypnuty | Telemetri görevleri kapalı | Задачи телеметрии отключены | Úlohy telemetrie vyp. | Завдання телеметрії вимк. | 关闭遥测任务
Kompatibilitási és élményjavító adatgyűjtés ütemezett feladatai. | Scheduled tasks that collect compatibility and experience data. | Geplante Aufgaben, die Kompatibilitäts- und Nutzungsdaten sammeln. | Tareas programadas que recogen datos de compatibilidad y uso. | Tâches planifiées qui collectent des données de compatibilité et d'usage. | Zaplanowane zadania zbierające dane o zgodności i użyciu. | Attività pianificate che raccolgono dati di compatibilità e utilizzo. | Tarefas agendadas que coletam dados de compatibilidade e uso. | Sarcini programate care colectează date de compatibilitate și utilizare. | Naplánované úlohy, které sbírají údaje o kompatibilitě a používání. | Uyumluluk ve kullanım verisi toplayan zamanlanmış görevler. | Запланированные задачи, собирающие данные о совместимости и использовании. | Plánované úlohy, ktoré zbierajú údaje o kompatibilite a používaní. | Заплановані завдання, що збирають дані про сумісність і використання. | 收集兼容性和体验数据的计划任务。
Telemetria a legkisebb szinten | Telemetry at the lowest level | Telemetrie auf niedrigster Stufe | Telemetría al mínimo | Télémétrie au minimum | Telemetria na najniższym poziomie | Telemetria al livello minimo | Telemetria no nível mínimo | Telemetrie la nivel minim | Telemetrie na nejnižší úrovni | Telemetri en düşük düzeyde | Телеметрия на минимуме | Telemetria na najnižšej úrovni | Телеметрія на найнижчому рівні | 遥测降到最低级别
Otthoni Windowson ez a legalacsonyabb engedett szint. | This is the lowest level allowed on home editions of Windows. | Die niedrigste erlaubte Stufe in Windows Home. | Es el nivel más bajo permitido en Windows doméstico. | C'est le niveau minimal permis sur Windows familial. | To najniższy dozwolony poziom w domowym Windows. | È il livello minimo consentito nelle edizioni Home di Windows. | É o nível mais baixo permitido no Windows doméstico. | E cel mai mic nivel permis în Windows Home. | Nejnižší povolená úroveň v domácích Windows. | Ev sürümlerinde izin verilen en düşük düzey. | Минимальный уровень, разрешённый в домашней Windows. | V domácich vydaniach Windows je toto najnižšia povolená úroveň. | У домашніх випусках Windows це найнижчий дозволений рівень. | 这是 Windows 家庭版允许的最低级别。
Reklámazonosító ki | Advertising ID off | Werbe-ID aus | ID de publicidad desactivado | Identifiant publicitaire désactivé | Identyfikator reklamowy wyłączony | ID pubblicitario disattivato | ID de anúncio desativado | ID de publicitate oprit | Reklamní ID vypnuto | Reklam kimliği kapalı | Рекламный ID отключён | Reklamné ID vyp. | Рекламний ID вимк. | 关闭广告 ID
Az appok nem követhetnek közös azonosítóval. | Apps cannot track you with a shared ID. | Apps können dich nicht über eine gemeinsame ID verfolgen. | Las apps no pueden seguirte con un ID común. | Les applis ne peuvent plus vous suivre avec un identifiant commun. | Aplikacje nie mogą cię śledzić wspólnym identyfikatorem. | Le app non possono seguirti con un ID comune. | Os apps não podem rastrear você com um ID comum. | Aplicațiile nu te pot urmări cu un ID comun. | Aplikace tě nemohou sledovat společným ID. | Uygulamalar seni ortak bir kimlikle izleyemez. | Приложения не могут следить за вами по общему ID. | Aplikácie ťa nesledujú spoločným ID. | Програми не стежать за вами за спільним ID. | 应用无法用共同 ID 跟踪你。
Tevékenységelőzmények ki | Activity history off | Aktivitätsverlauf aus | Historial de actividad desactivado | Historique des activités désactivé | Historia aktywności wyłączona | Cronologia attività disattivata | Histórico de atividades desativado | Istoricul activităților oprit | Historie aktivit vypnuta | Etkinlik geçmişi kapalı | Журнал действий отключён | História aktivít vyp. | Журнал дій вимк. | 关闭活动历史
Nem gyűjti és nem tölti fel, mit nyitottál meg. | It does not collect or upload what you opened. | Sammelt und lädt nicht hoch, was du geöffnet hast. | No recopila ni sube lo que abriste. | Ne collecte ni n'envoie ce que vous ouvrez. | Nie zbiera i nie wysyła tego, co otwierasz. | Non raccoglie né invia ciò che hai aperto. | Não coleta nem envia o que você abriu. | Nu colectează și nu trimite ce ai deschis. | Nesbírá a neodesílá, co jsi otevřel. | Açtıklarını toplamaz ve göndermez. | Не собирает и не отправляет то, что вы открывали. | Nezbiera a neodosiela, čo otváraš. | Не збирає і не передає, що ви відкривали. | 不收集也不上传你打开的内容。
Hibajelentés ki | Error reporting off | Fehlerberichte aus | Informes de errores desactivados | Rapports d'erreurs désactivés | Raportowanie błędów wyłączone | Segnalazione errori disattivata | Relatório de erros desativado | Raportarea erorilor oprită | Hlášení chyb vypnuto | Hata bildirimi kapalı | Отчёты об ошибках отключены | Hlásenie chýb vyp. | Звіти про помилки вимк. | 关闭错误报告
Összeomláskor nem küld jelentést a Microsoftnak. | No report is sent to Microsoft after a crash. | Nach Abstürzen geht kein Bericht an Microsoft. | Tras un fallo no se envía informe a Microsoft. | Aucun rapport envoyé à Microsoft après un plantage. | Po awarii nie wysyła raportu do Microsoftu. | Dopo un crash non invia rapporti a Microsoft. | Nenhum relatório vai para a Microsoft após uma falha. | După o cădere nu se trimite raport la Microsoft. | Po pádu se Microsoftu nic neposílá. | Çökmeden sonra Microsoft'a rapor gitmez. | После сбоя отчёт в Microsoft не отправляется. | Po páde sa Microsoftu nič nepošle. | Після збою в Microsoft нічого не надсилається. | 崩溃后不向 Microsoft 发送报告。
Programleltár ki | Program inventory off | Programminventar aus | Inventario de programas desactivado | Inventaire des programmes désactivé | Spis programów wyłączony | Inventario programmi disattivato | Inventário de programas desativado | Inventarul programelor oprit | Soupis programů vypnut | Program envanteri kapalı | Инвентаризация программ отключена | Súpis programov vyp. | Перелік програм вимк. | 关闭程序清单
Nem készít listát a telepített programokról. | It does not list the installed programs. | Erstellt keine Liste installierter Programme. | No hace una lista de los programas instalados. | Ne dresse plus la liste des programmes installés. | Nie tworzy listy zainstalowanych programów. | Non elenca i programmi installati. | Não lista os programas instalados. | Nu listează programele instalate. | Nevytváří seznam nainstalovaných programů. | Kurulu programları listelemez. | Не составляет список установленных программ. | Nezapisuje nainštalované programy. | Не записує встановлені програми. | 不记录已安装的程序。
Gépelési szokások gyűjtése ki | Typing data collection off | Erfassung des Tippverhaltens aus | Recogida de hábitos de escritura desactivada | Collecte des habitudes de frappe désactivée | Zbieranie nawyków pisania wyłączone | Raccolta abitudini di scrittura disattivata | Coleta de hábitos de digitação desativada | Colectarea obiceiurilor de tastare oprită | Sběr návyků při psaní vypnut | Yazma alışkanlığı toplama kapalı | Сбор данных о наборе отключён | Zber údajov o písaní vyp. | Збір даних про введення вимк. | 关闭输入数据收集
Nem tanul a beírt szövegekből és a névjegyekből. | It does not learn from your text and contacts. | Lernt nicht aus deinen Texten und Kontakten. | No aprende de tus textos ni contactos. | N'apprend plus de vos textes et contacts. | Nie uczy się z twoich tekstów i kontaktów. | Non impara dai tuoi testi e contatti. | Não aprende com seus textos e contatos. | Nu învață din textele și contactele tale. | Neučí se z tvých textů a kontaktů. | Metinlerinden ve kişilerinden öğrenmez. | Не учится на ваших текстах и контактах. | Neučí sa z tvojich textov a kontaktov. | Не вчиться з ваших текстів і контактів. | 不从你的文字和联系人中学习。
A szójavaslatok gyengébbek lehetnek. | Word suggestions may get worse. | Wortvorschläge können schlechter werden. | Las sugerencias de palabras pueden empeorar. | Les suggestions de mots peuvent être moins bonnes. | Podpowiedzi słów mogą być gorsze. | I suggerimenti di parole possono peggiorare. | As sugestões de palavras podem piorar. | Sugestiile de cuvinte pot fi mai slabe. | Návrhy slov mohou být horší. | Sözcük önerileri kötüleşebilir. | Подсказки слов могут стать хуже. | Návrhy slov môžu byť horšie. | Підказки слів можуть погіршитися. | 词语建议可能变差。
Személyre szabott ajánlatok ki | Personalised offers off | Personalisierte Angebote aus | Ofertas personalizadas desactivadas | Offres personnalisées désactivées | Spersonalizowane oferty wyłączone | Offerte personalizzate disattivate | Ofertas personalizadas desativadas | Oferte personalizate oprite | Přizpůsobené nabídky vypnuty | Kişisel teklifler kapalı | Персональные предложения отключены | Ponuky na mieru vyp. | Персональні пропозиції вимк. | 关闭个性化推荐
A diagnosztikai adatokat nem használja ajánlatokhoz. | Diagnostic data is not used for suggestions. | Diagnosedaten werden nicht für Vorschläge genutzt. | Los datos de diagnóstico no se usan para sugerencias. | Les données de diagnostic ne servent plus aux suggestions. | Dane diagnostyczne nie służą do sugestii. | I dati diagnostici non vengono usati per i suggerimenti. | Dados de diagnóstico não são usados para sugestões. | Datele de diagnostic nu sunt folosite pentru sugestii. | Diagnostická data se nepoužívají k návrhům. | Tanılama verileri öneriler için kullanılmaz. | Диагностические данные не используются для советов. | Diagnostické údaje sa nepoužijú na odporúčania. | Дані діагностики не йдуть на рекомендації. | 诊断数据不用于推荐。
Helymeghatározás ki | Location off | Standort aus | Ubicación desactivada | Localisation désactivée | Lokalizacja wyłączona | Posizione disattivata | Localização desativada | Locație oprită | Poloha vypnuta | Konum kapalı | Местоположение отключено | Poloha vyp. | Розташування вимк. | 关闭定位
Egyetlen program sem kérheti le a helyed. | No program can ask for your location. | Kein Programm kann deinen Standort abfragen. | Ningún programa puede pedir tu ubicación. | Aucun programme ne peut demander votre position. | Żaden program nie pobierze twojej lokalizacji. | Nessun programma può chiedere la tua posizione. | Nenhum programa pode pedir sua localização. | Niciun program nu îți poate cere locația. | Žádný program nezjistí tvou polohu. | Hiçbir program konumunu isteyemez. | Ни одна программа не запросит ваше местоположение. | Žiadny program sa nemôže pýtať na polohu. | Жодна програма не може запитати ваше місце. | 任何程序都不能请求你的位置。
Az automatikus időzóna és az időjárás helye nem működik. | Automatic time zone and weather location stop working. | Automatische Zeitzone und Wetterort funktionieren nicht. | Dejan de funcionar la zona horaria automática y el lugar del tiempo. | Le fuseau automatique et le lieu météo ne marchent plus. | Automatyczna strefa czasowa i miejsce pogody nie działają. | Fuso orario automatico e luogo del meteo non funzionano più. | O fuso horário automático e o local do clima param de funcionar. | Fusul orar automat și locația vremii nu mai funcționează. | Automatické časové pásmo a místo počasí přestanou fungovat. | Otomatik saat dilimi ve hava durumu konumu çalışmaz. | Автоматический часовой пояс и место погоды не будут работать. | Automatické časové pásmo a poloha počasia nefungujú. | Автоматичний часовий пояс і місце для погоди не працюють. | 自动时区和天气定位将停止工作。
Office telemetria ki | Office telemetry off | Office-Telemetrie aus | Telemetría de Office desactivada | Télémétrie d'Office désactivée | Telemetria Office wyłączona | Telemetria di Office disattivata | Telemetria do Office desativada | Telemetrie Office oprită | Telemetrie Office vypnuta | Office telemetrisi kapalı | Телеметрия Office отключена | Telemetria Office vyp. | Телеметрія Office вимк. | 关闭 Office 遥测
Az Office nem küld diagnosztikai adatot. | Office sends no diagnostic data. | Office sendet keine Diagnosedaten. | Office no envía datos de diagnóstico. | Office n'envoie plus de données de diagnostic. | Office nie wysyła danych diagnostycznych. | Office non invia dati diagnostici. | O Office não envia dados de diagnóstico. | Office nu trimite date de diagnostic. | Office neodesílá diagnostická data. | Office tanılama verisi göndermez. | Office не отправляет диагностические данные. | Office neposiela diagnostické údaje. | Office не надсилає даних діагностики. | Office 不发送诊断数据。
Távsegítség ki | Remote Assistance off | Remoteunterstützung aus | Asistencia remota desactivada | Assistance à distance désactivée | Pomoc zdalna wyłączona | Assistenza remota disattivata | Assistência Remota desativada | Asistență la distanță oprită | Vzdálená pomoc vypnuta | Uzaktan Yardım kapalı | Удалённый помощник отключён | Vzdialená pomoc vyp. | Віддалена допомога вимк. | 关闭远程协助
Kívülről nem kérhető segítő hozzáférés. | No helper access can be requested from outside. | Von außen kann kein Hilfszugriff angefordert werden. | No se puede pedir acceso de ayuda desde fuera. | Aucun accès d'aide possible depuis l'extérieur. | Z zewnątrz nie można poprosić o dostęp pomocniczy. | Nessun accesso di assistenza dall'esterno. | Ninguém pode pedir acesso de ajuda de fora. | Nu se poate cere acces de ajutor din afară. | Zvenku nelze požádat o přístup pro pomoc. | Dışarıdan yardım erişimi istenemez. | Извне нельзя запросить доступ для помощи. | Zvonka sa nedá žiadať o prístup pomocníka. | Ззовні не можна просити доступ помічника. | 外部无法请求协助访问。
Driver ne jöjjön Windows Update-ből | No drivers from Windows Update | Keine Treiber über Windows Update | Sin controladores de Windows Update | Pas de pilotes via Windows Update | Bez sterowników z Windows Update | Niente driver da Windows Update | Sem drivers do Windows Update | Fără drivere din Windows Update | Bez ovladačů z Windows Update | Windows Update'ten sürücü yok | Без драйверов из Windows Update | Bez ovládačov z Windows Update | Без драйверів із Windows Update | 不从 Windows 更新获取驱动
Nem írja felül a kézzel telepített drivereket. | It does not replace drivers you installed yourself. | Ersetzt keine selbst installierten Treiber. | No reemplaza controladores que instalaste tú. | Ne remplace plus vos pilotes installés à la main. | Nie nadpisuje ręcznie zainstalowanych sterowników. | Non sostituisce i driver installati da te. | Não substitui drivers que você instalou. | Nu înlocuiește driverele instalate de tine. | Nepřepisuje ručně nainstalované ovladače. | Elle kurduğun sürücüleri değiştirmez. | Не заменяет драйверы, установленные вами. | Neprepíše ovládače, ktoré máš nainštalované ručne. | Не замінює драйвери, які ви встановили самі. | 不会替换你自己安装的驱动。
A drivereket neked kell frissítened. | You have to update the drivers yourself. | Treiber musst du selbst aktualisieren. | Tienes que actualizar los controladores tú. | Vous devez mettre à jour les pilotes vous-même. | Sterowniki musisz aktualizować samodzielnie. | Devi aggiornare i driver da solo. | Você mesmo precisa atualizar os drivers. | Trebuie să actualizezi singur driverele. | Ovladače musíš aktualizovat sám. | Sürücüleri kendin güncellemelisin. | Драйверы нужно обновлять самостоятельно. | Ovládače musíš aktualizovať sám/sama. | Драйвери доведеться оновлювати самостійно. | 你需要自己更新驱动。
Copilot ki | Copilot off | Copilot aus | Copilot desactivado | Copilot désactivé | Copilot wyłączony | Copilot disattivato | Copilot desativado | Copilot oprit | Copilot vypnut | Copilot kapalı | Copilot отключён | Copilot vyp. | Copilot вимк. | 关闭 Copilot
A beépített Copilot nem indul el. | The built-in Copilot does not start. | Der eingebaute Copilot startet nicht. | El Copilot integrado no se inicia. | Le Copilot intégré ne démarre plus. | Wbudowany Copilot się nie uruchamia. | Il Copilot integrato non si avvia. | O Copilot integrado não inicia. | Copilotul integrat nu pornește. | Vestavěný Copilot se nespustí. | Yerleşik Copilot başlamaz. | Встроенный Copilot не запускается. | Vstavaný Copilot sa nespustí. | Вбудований Copilot не запускається. | 内置的 Copilot 不会启动。
Recall és Click to Do ki | Recall and Click to Do off | Recall und Click to Do aus | Recall y Click to Do desactivados | Recall et Click to Do désactivés | Recall i Click to Do wyłączone | Recall e Click to Do disattivati | Recall e Click to Do desativados | Recall și Click to Do oprite | Recall a Click to Do vypnuty | Recall ve Click to Do kapalı | Recall и Click to Do отключены | Recall a Click to Do vyp. | Recall і Click to Do вимк. | 关闭 Recall 和 Click to Do
Nem készül képernyőkép arról, mit csinálsz. | No screenshots are taken of what you do. | Es entstehen keine Bildschirmfotos deiner Tätigkeit. | No se hacen capturas de lo que haces. | Aucune capture de ce que vous faites. | Nie powstają zrzuty tego, co robisz. | Non vengono fatte schermate di ciò che fai. | Não são feitas capturas do que você faz. | Nu se fac capturi cu ce faci. | Nevznikají snímky toho, co děláš. | Yaptıklarının ekran görüntüsü alınmaz. | Снимки ваших действий не делаются. | Nerobia sa snímky toho, čo robíš. | Не робляться знімки того, що ви робите. | 不会截取你的操作画面。
AI ki a Jegyzettömbben és a Paintben | AI off in Notepad and Paint | KI in Editor und Paint aus | IA desactivada en Bloc de notas y Paint | IA désactivée dans le Bloc-notes et Paint | AI wyłączone w Notatniku i Paincie | IA disattivata in Blocco note e Paint | IA desativada no Bloco de Notas e no Paint | AI oprit în Notepad și Paint | AI vypnuta v Poznámkovém bloku a Malování | Not Defteri ve Paint'te yapay zeka kapalı | ИИ отключён в Блокноте и Paint | AI v Poznámkovom bloku a Skicári vyp. | ШІ в Блокноті та Paint вимк. | 关闭记事本和画图中的 AI
Eltűnnek az AI-gombok. | The AI buttons disappear. | Die KI-Schaltflächen verschwinden. | Desaparecen los botones de IA. | Les boutons d'IA disparaissent. | Znikają przyciski AI. | I pulsanti IA spariscono. | Os botões de IA somem. | Butoanele AI dispar. | Tlačítka AI zmizí. | Yapay zeka düğmeleri kaybolur. | Кнопки ИИ исчезают. | Tlačidlá AI zmiznú. | Кнопки ШІ зникнуть. | AI 按钮会消失。
Widgetek ki | Widgets off | Widgets aus | Widgets desactivados | Widgets désactivés | Widżety wyłączone | Widget disattivati | Widgets desativados | Widgeturi oprite | Widgety vypnuty | Pencere öğeleri kapalı | Виджеты отключены | Widgety vyp. | Віджети вимк. | 关闭小组件
Nem fut a hírek és időjárás panel. | The news and weather panel does not run. | Die Leiste mit Nachrichten und Wetter läuft nicht. | No se ejecuta el panel de noticias y tiempo. | Le panneau actualités et météo ne tourne plus. | Panel wiadomości i pogody nie działa. | Il pannello notizie e meteo non è attivo. | O painel de notícias e clima não roda. | Panoul cu știri și vreme nu rulează. | Panel zpráv a počasí neběží. | Haber ve hava durumu paneli çalışmaz. | Панель новостей и погоды не работает. | Panel správ a počasia nebeží. | Панель новин і погоди не працює. | 新闻和天气面板不再运行。
Start keresés webes találatok nélkül | Start search without web results | Startsuche ohne Webergebnisse | Búsqueda de Inicio sin resultados web | Recherche Démarrer sans résultats web | Wyszukiwanie w Starcie bez wyników z sieci | Ricerca Start senza risultati web | Busca do Iniciar sem resultados da web | Căutare Start fără rezultate web | Hledání ve Startu bez webových výsledků | Web sonuçsuz Başlat araması | Поиск в «Пуске» без веб-результатов | Hľadanie v Štarte bez webu | Пошук у «Пуску» без вебрезультатів | “开始”搜索不含网页结果
Csak a saját programjaid és fájljaid között keres. | It only searches your own programs and files. | Sucht nur in deinen Programmen und Dateien. | Solo busca en tus programas y archivos. | Ne cherche que dans vos programmes et fichiers. | Szuka tylko w twoich programach i plikach. | Cerca solo tra i tuoi programmi e file. | Busca só nos seus programas e arquivos. | Caută doar în programele și fișierele tale. | Hledá jen ve tvých programech a souborech. | Yalnızca kendi programlarında ve dosyalarında arar. | Ищет только в ваших программах и файлах. | Hľadá len v tvojich programoch a súboroch. | Шукає лише у ваших програмах і файлах. | 只搜索你自己的程序和文件。
Ajánlott appok és tippek ki | Suggested apps and tips off | Vorgeschlagene Apps und Tipps aus | Apps sugeridas y consejos desactivados | Applis suggérées et conseils désactivés | Sugerowane aplikacje i porady wyłączone | App suggerite e consigli disattivati | Apps sugeridos e dicas desativados | Aplicații sugerate și sfaturi oprite | Navrhované aplikace a tipy vypnuty | Önerilen uygulamalar ve ipuçları kapalı | Советы и предлагаемые приложения отключены | Navrhované aplikácie a tipy vyp. | Запропоновані програми й поради вимк. | 关闭推荐应用和提示
Nem telepít és nem ajánl magától semmit. | Nothing is installed or suggested by itself. | Nichts wird von selbst installiert oder vorgeschlagen. | No instala ni sugiere nada por su cuenta. | Rien n'est installé ni suggéré automatiquement. | Nic nie instaluje się ani nie poleca samo. | Nulla viene installato o suggerito da solo. | Nada é instalado ou sugerido sozinho. | Nimic nu se instalează sau sugerează singur. | Nic se samo neinstaluje ani nenabízí. | Hiçbir şey kendiliğinden kurulmaz veya önerilmez. | Ничего не устанавливается и не предлагается само. | Nič sa samo neinštaluje ani neponúka. | Ніщо не встановлюється і не пропонується саме. | 不会自行安装或推荐任何内容。
Reklám ki az Intézőben és a Startban | Ads off in File Explorer and Start | Werbung in Explorer und Start aus | Publicidad desactivada en Explorador e Inicio | Publicités désactivées dans l'Explorateur et Démarrer | Reklamy wyłączone w Eksploratorze i Starcie | Pubblicità disattivata in Esplora file e Start | Anúncios desativados no Explorador e no Iniciar | Reclame oprite în Explorer și Start | Reklamy vypnuty v Průzkumníku a Startu | Dosya Gezgini ve Başlat'ta reklamlar kapalı | Реклама отключена в Проводнике и «Пуске» | Reklamy v Prieskumníkovi a Štarte vyp. | Реклама у Провіднику та «Пуску» вимк. | 关闭资源管理器和“开始”中的广告
Nincs OneDrive-ajánlat és Start-ajánlás. | No OneDrive offers and Start suggestions. | Keine OneDrive-Angebote und Startvorschläge. | Sin ofertas de OneDrive ni sugerencias en Inicio. | Plus d'offres OneDrive ni de suggestions Démarrer. | Bez ofert OneDrive i sugestii w Starcie. | Niente offerte OneDrive né suggerimenti in Start. | Sem ofertas do OneDrive nem sugestões no Iniciar. | Fără oferte OneDrive și sugestii în Start. | Bez nabídek OneDrivu a návrhů ve Startu. | OneDrive teklifi ve Başlat önerisi yok. | Без предложений OneDrive и советов в «Пуске». | Žiadne ponuky OneDrive a návrhy v Štarte. | Без пропозицій OneDrive і порад у «Пуску». | 没有 OneDrive 推广和“开始”推荐。
Windows Reflektorfény ki | Windows Spotlight off | Windows-Blickpunkt aus | Contenido destacado de Windows desactivado | Windows à la une désactivé | W centrum uwagi Windows wyłączone | Contenuti in evidenza di Windows disattivati | Destaques do Windows desativados | Windows Spotlight oprit | Windows Spotlight vypnut | Windows Spotlight kapalı | Windows: интересное отключено | Zaujímavosti Windows vyp. | Цікаве від Windows вимк. | 关闭 Windows 聚焦
Nincsenek ajánlatok a zárolási képernyőn. | No suggestions on the lock screen. | Keine Vorschläge auf dem Sperrbildschirm. | Sin sugerencias en la pantalla de bloqueo. | Plus de suggestions sur l'écran de verrouillage. | Bez sugestii na ekranie blokady. | Nessun suggerimento nella schermata di blocco. | Sem sugestões na tela de bloqueio. | Fără sugestii pe ecranul de blocare. | Bez návrhů na zamykací obrazovce. | Kilit ekranında öneri yok. | Без советов на экране блокировки. | Žiadne návrhy na zamknutej obrazovke. | Без порад на екрані блокування. | 锁屏上没有推荐内容。
A naponta változó háttérkép sem működik. | The daily changing wallpaper stops too. | Auch das täglich wechselnde Hintergrundbild entfällt. | Tampoco funciona el fondo que cambia a diario. | Le fond d'écran quotidien s'arrête aussi. | Codziennie zmieniana tapeta też nie działa. | Si ferma anche lo sfondo che cambia ogni giorno. | O papel de parede diário também para. | Se oprește și fundalul schimbat zilnic. | Přestane i denně se měnící tapeta. | Her gün değişen duvar kağıdı da durur. | Ежедневная смена обоев тоже прекратится. | Zmizne aj denne iná tapeta. | Щоденна зміна шпалер теж зникне. | 每日更换的壁纸也会停止。
OneDrive szinkron ki | OneDrive sync off | OneDrive-Synchronisierung aus | Sincronización de OneDrive desactivada | Synchronisation OneDrive désactivée | Synchronizacja OneDrive wyłączona | Sincronizzazione OneDrive disattivata | Sincronização do OneDrive desativada | Sincronizare OneDrive oprită | Synchronizace OneDrivu vypnuta | OneDrive eşitlemesi kapalı | Синхронизация OneDrive отключена | Synchronizácia OneDrive vyp. | Синхронізація OneDrive вимк. | 关闭 OneDrive 同步
A OneDrive nem indul és nem szinkronizál. | OneDrive does not start or sync. | OneDrive startet und synchronisiert nicht. | OneDrive no se inicia ni sincroniza. | OneDrive ne démarre plus et ne synchronise plus. | OneDrive nie uruchamia się i nie synchronizuje. | OneDrive non si avvia e non sincronizza. | O OneDrive não inicia nem sincroniza. | OneDrive nu pornește și nu sincronizează. | OneDrive se nespouští a nesynchronizuje. | OneDrive başlamaz ve eşitlemez. | OneDrive не запускается и не синхронизирует. | OneDrive sa nespúšťa a nesynchronizuje. | OneDrive не запускається і не синхронізує. | OneDrive 不启动也不同步。
A csak felhőben lévő fájljaid nem nyílnak meg. | Files that are only in the cloud will not open. | Dateien, die nur in der Cloud liegen, öffnen sich nicht. | No se abren los archivos que solo están en la nube. | Les fichiers uniquement dans le cloud ne s'ouvrent plus. | Pliki będące tylko w chmurze nie otworzą się. | I file presenti solo nel cloud non si apriranno. | Arquivos que estão só na nuvem não abrem. | Fișierele aflate doar în cloud nu se vor deschide. | Soubory uložené jen v cloudu nepůjdou otevřít. | Yalnızca bulutta olan dosyalar açılmaz. | Файлы, которые есть только в облаке, не откроются. | Súbory, ktoré sú len v cloude, sa neotvoria. | Файли, що є лише в хмарі, не відкриються. | 仅存于云端的文件将无法打开。
Edge ne fusson a háttérben | Edge does not run in the background | Edge nicht im Hintergrund | Edge no se ejecuta en segundo plano | Edge ne tourne plus en arrière-plan | Edge nie działa w tle | Edge non resta in background | O Edge não roda em segundo plano | Edge nu rulează în fundal | Edge neběží na pozadí | Edge arka planda çalışmaz | Edge не работает в фоне | Edge nebeží na pozadí | Edge не працює у фоні | Edge 不在后台运行
Bezárás után nem marad a memóriában, és nem indul előre. | It does not stay in memory after closing or start in advance. | Bleibt nach dem Schließen nicht im Speicher und startet nicht vorab. | Al cerrarlo no queda en memoria ni se precarga. | Ne reste plus en mémoire après fermeture et ne se précharge plus. | Po zamknięciu nie zostaje w pamięci i nie startuje na zapas. | Dopo la chiusura non resta in memoria e non si precarica. | Não fica na memória ao fechar nem é pré-carregado. | După închidere nu rămâne în memorie și nu se preîncarcă. | Po zavření nezůstává v paměti a nespouští se předem. | Kapanınca bellekte kalmaz, önceden yüklenmez. | После закрытия не остаётся в памяти и не загружается заранее. | Po zavretí neostane v pamäti a nespúšťa sa vopred. | Після закриття не лишається в пам'яті й не стартує наперед. | 关闭后不留在内存中，也不提前启动。
Edge oldalsáv és ajánlatok ki | Edge sidebar and offers off | Edge-Seitenleiste und Angebote aus | Barra lateral y ofertas de Edge desactivadas | Barre latérale et offres d'Edge désactivées | Pasek boczny i oferty Edge wyłączone | Barra laterale e offerte di Edge disattivate | Barra lateral e ofertas do Edge desativadas | Bara laterală și ofertele Edge oprite | Postranní panel a nabídky Edge vypnuty | Edge kenar çubuğu ve teklifleri kapalı | Боковая панель и предложения Edge отключены | Bočný panel a ponuky Edge vyp. | Бічна панель і пропозиції Edge вимк. | 关闭 Edge 侧边栏和推荐
Letisztultabb Edge. | A cleaner Edge. | Ein aufgeräumteres Edge. | Un Edge más limpio. | Un Edge plus épuré. | Czystszy Edge. | Un Edge più pulito. | Um Edge mais limpo. | Un Edge mai curat. | Čistší Edge. | Daha sade bir Edge. | Edge без лишнего. | Čistejší Edge. | Чистіший Edge. | 更清爽的 Edge。
Chrome ne fusson a háttérben | Chrome does not run in the background | Chrome nicht im Hintergrund | Chrome no se ejecuta en segundo plano | Chrome ne tourne plus en arrière-plan | Chrome nie działa w tle | Chrome non resta in background | O Chrome não roda em segundo plano | Chrome nu rulează în fundal | Chrome neběží na pozadí | Chrome arka planda çalışmaz | Chrome не работает в фоне | Chrome nebeží na pozadí | Chrome не працює у фоні | Chrome 不在后台运行
Az utolsó ablakkal együtt teljesen bezáródik. | It closes fully with the last window. | Schließt mit dem letzten Fenster vollständig. | Se cierra del todo con la última ventana. | Se ferme complètement avec la dernière fenêtre. | Zamyka się całkowicie z ostatnim oknem. | Si chiude del tutto con l'ultima finestra. | Fecha por completo com a última janela. | Se închide complet cu ultima fereastră. | S posledním oknem se úplně zavře. | Son pencereyle tamamen kapanır. | Полностью закрывается с последним окном. | S posledným oknom sa úplne zavrie. | З останнім вікном закривається повністю. | 关闭最后一个窗口时完全退出。
A Chrome kiírja, hogy szervezet kezeli. Ez a házirend miatt van. | Chrome says it is managed by an organisation. That is because of the policy. | Chrome meldet, es werde von einer Organisation verwaltet. Das liegt an der Richtlinie. | Chrome dirá que lo gestiona una organización. Es por la directiva. | Chrome indique être géré par une organisation. C'est dû à la stratégie. | Chrome napisze, że zarządza nim organizacja. To przez zasady grupy. | Chrome dirà di essere gestito da un'organizzazione. È per via del criterio. | O Chrome dirá que é gerenciado por uma organização. É por causa da política. | Chrome va spune că e gestionat de o organizație. E din cauza politicii. | Chrome napíše, že ho spravuje organizace. Je to kvůli zásadě. | Chrome bir kuruluşça yönetildiğini yazar. Nedeni ilkedir. | Chrome напишет, что им управляет организация. Это из-за политики. | Chrome napíše, že ho spravuje organizácia. Je to pre túto politiku. | Chrome напише, що ним керує організація. Це через цю політику. | Chrome 会显示由组织管理，这是该策略造成的。
Brave tárca és jutalmak ki | Brave wallet and rewards off | Brave-Wallet und Rewards aus | Cartera y recompensas de Brave desactivadas | Portefeuille et récompenses Brave désactivés | Portfel i nagrody Brave wyłączone | Wallet e premi di Brave disattivati | Carteira e recompensas do Brave desativadas | Portofelul și recompensele Brave oprite | Peněženka a odměny Brave vypnuty | Brave cüzdanı ve ödülleri kapalı | Кошелёк и награды Brave отключены | Peňaženka a odmeny Brave vyp. | Гаманець і винагороди Brave вимк. | 关闭 Brave 钱包和奖励
Letisztultabb Brave. | A cleaner Brave. | Ein aufgeräumteres Brave. | Un Brave más limpio. | Un Brave plus épuré. | Czystszy Brave. | Un Brave più pulito. | Um Brave mais limpo. | Un Brave mai curat. | Čistší Brave. | Daha sade bir Brave. | Brave без лишнего. | Čistejší Brave. | Чистіший Brave. | 更清爽的 Brave。
Több memóriaterület a játékoknak | More memory areas for games | Mehr Speicherbereiche für Spiele | Más áreas de memoria para juegos | Plus de zones mémoire pour les jeux | Więcej obszarów pamięci dla gier | Più aree di memoria per i giochi | Mais áreas de memória para jogos | Mai multe zone de memorie pentru jocuri | Více paměťových oblastí pro hry | Oyunlara daha çok bellek alanı | Больше областей памяти для игр | Viac oblastí pamäte pre hry | Більше ділянок пам'яті для ігор | 为游戏提供更多内存区域
Néhány Proton-játék enélkül összeomlik vagy el sem indul. FPS-t nem ad. | Some Proton games crash or do not start without it. It does not add FPS. | Manche Proton-Spiele stürzen sonst ab oder starten nicht. Bringt keine FPS. | Sin esto algunos juegos de Proton fallan o no arrancan. No da FPS. | Sans cela, certains jeux Proton plantent ou ne démarrent pas. N'ajoute pas de FPS. | Bez tego niektóre gry Proton padają lub nie startują. Nie dodaje FPS. | Senza, alcuni giochi Proton si bloccano o non partono. Non aumenta gli FPS. | Sem isso, alguns jogos do Proton travam ou não abrem. Não aumenta o FPS. | Fără asta unele jocuri Proton cad sau nu pornesc. Nu crește FPS. | Bez toho některé hry v Protonu padají nebo nenaběhnou. FPS nepřidá. | Onsuz bazı Proton oyunları çöker veya açılmaz. FPS artırmaz. | Без этого некоторые игры Proton вылетают или не запускаются. FPS не добавляет. | Niektoré hry cez Proton bez toho padnú alebo nenaštartujú. FPS nepridá. | Без цього деякі ігри на Proton вилітають або не стартують. FPS не додає. | 没有它，部分 Proton 游戏会崩溃或无法启动。不增加 FPS。
Split lock büntetés ki | Split lock penalty off | Split-Lock-Strafe aus | Penalización split lock desactivada | Pénalité split lock désactivée | Kara za split lock wyłączona | Penalità split lock disattivata | Penalidade de split lock desativada | Penalizare split lock oprită | Postih za split lock vypnut | Split lock cezası kapalı | Штраф за split lock отключён | Trest za split lock vyp. | Покарання split lock вимк. | 关闭 split lock 惩罚
Egyes Windowsos játékokat a kernel szándékosan lassít. Ez kikapcsolja. | The kernel slows some Windows games on purpose. This turns that off. | Der Kernel bremst manche Windows-Spiele absichtlich. Das schaltet es ab. | El kernel frena a propósito algunos juegos de Windows. Esto lo desactiva. | Le noyau ralentit exprès certains jeux Windows. Ceci le désactive. | Jądro celowo spowalnia niektóre gry Windows. To wyłącza spowalnianie. | Il kernel rallenta apposta alcuni giochi Windows. Questo lo disattiva. | O kernel desacelera alguns jogos do Windows de propósito. Isto desativa. | Nucleul încetinește intenționat unele jocuri Windows. Aceasta oprește frânarea. | Jádro některé hry pro Windows záměrně brzdí. Tohle to vypne. | Çekirdek bazı Windows oyunlarını bilerek yavaşlatır. Bu, onu kapatır. | Ядро намеренно замедляет некоторые Windows-игры. Это отключает замедление. | Jadro niektoré hry pre Windows úmyselne spomaľuje. Toto to vypne. | Ядро навмисно сповільнює деякі ігри Windows. Це вимикає сповільнення. | 内核会故意拖慢某些 Windows 游戏，此项将其关闭。
Csak akkor számít, ha a játékod érintett. | It only matters if your game is affected. | Zählt nur, wenn dein Spiel betroffen ist. | Solo importa si tu juego está afectado. | Utile seulement si votre jeu est concerné. | Ma znaczenie tylko, gdy dotyczy twojej gry. | Conta solo se il tuo gioco è interessato. | Só importa se o seu jogo for afetado. | Contează doar dacă jocul tău e afectat. | Má význam, jen když se týká tvé hry. | Yalnızca oyunun etkileniyorsa önemlidir. | Важно, только если это касается вашей игры. | Má zmysel, len ak sa to týka tvojej hry. | Має сенс, лише якщо це стосується вашої гри. | 只有你的游戏受影响时才有意义。
Ritkább lapozás lemezre | Swap to disk less often | Seltener auf die Platte auslagern | Menos intercambio a disco | Moins d'échange sur disque | Rzadsza wymiana na dysk | Meno scambio su disco | Menos troca para o disco | Mai puțin swap pe disc | Méně odkládání na disk | Diske daha az takas | Реже выгружать на диск | Menej odkladania na disk | Рідше вивантажувати на диск | 减少换出到硬盘
Tovább tartja a játékot a memóriában. | Keeps the game in memory longer. | Hält das Spiel länger im Speicher. | Mantiene más tiempo el juego en memoria. | Garde le jeu plus longtemps en mémoire. | Dłużej trzyma grę w pamięci. | Tiene il gioco in memoria più a lungo. | Mantém o jogo na memória por mais tempo. | Ține jocul mai mult în memorie. | Udrží hru déle v paměti. | Oyunu bellekte daha uzun tutar. | Дольше держит игру в памяти. | Hra ostane dlhšie v pamäti. | Гра довше лишається в пам'яті. | 让游戏更久地留在内存中。
Lapozás hangolása zramhoz | Swap tuning for zram | Auslagerung für zram abstimmen | Ajuste de intercambio para zram | Réglage de l'échange pour zram | Dostrojenie wymiany pod zram | Regolazione dello swap per zram | Ajuste de swap para zram | Reglaj swap pentru zram | Ladění odkládání pro zram | zram için takas ayarı | Настройка подкачки для zram | Ladenie swapu pre zram | Налаштування swap для zram | 为 zram 调整交换
Tömörített memóriánál a bátrabb lapozás a gyorsabb. | With compressed memory, swapping more is faster. | Bei komprimiertem Speicher ist mutigeres Auslagern schneller. | Con memoria comprimida, intercambiar más es más rápido. | Avec la mémoire compressée, échanger davantage est plus rapide. | Przy kompresowanej pamięci śmielsza wymiana jest szybsza. | Con la memoria compressa, scambiare di più è più veloce. | Com memória comprimida, trocar mais é mais rápido. | Cu memorie comprimată, un swap mai curajos e mai rapid. | S komprimovanou pamětí je smělejší odkládání rychlejší. | Sıkıştırılmış bellekte daha çok takas daha hızlıdır. | При сжатой памяти активная подкачка быстрее. | Pri komprimovanej pamäti je častejšie odkladanie rýchlejšie. | Зі стисненою пам'яттю частіше вивантаження швидше. | 使用压缩内存时，多换出反而更快。
Háttér-tömörítés ki | Background compaction off | Hintergrund-Verdichtung aus | Compactación en segundo plano desactivada | Compactage en arrière-plan désactivé | Kompaktowanie w tle wyłączone | Compattazione in background disattivata | Compactação em segundo plano desativada | Compactare în fundal oprită | Kompakce na pozadí vypnuta | Arka plan sıkıştırması kapalı | Фоновое уплотнение памяти отключено | Upratovanie pamäte na pozadí vyp. | Фонове ущільнення вимк. | 关闭后台内存整理
A kernel nem rendezgeti előre a memóriát, ami apró akadást okozhat. | The kernel does not tidy memory in advance, which can cause small stutters. | Der Kernel ordnet den Speicher nicht vorab, was kleine Ruckler auslösen kann. | El kernel no reordena la memoria por adelantado, algo que puede causar tirones. | Le noyau ne réorganise plus la mémoire à l'avance, ce qui peut causer de petites saccades. | Jądro nie porządkuje pamięci na zapas, co może powodować drobne zacięcia. | Il kernel non riordina la memoria in anticipo, cosa che può causare piccoli scatti. | O kernel não reorganiza a memória antes da hora, o que pode causar travadinhas. | Nucleul nu mai ordonează memoria din timp, ceea ce poate provoca mici sacadări. | Jádro předem neuspořádává paměť, což může způsobovat drobné záseky. | Çekirdek belleği önceden düzenlemez; bu küçük takılmalara yol açabilir. | Ядро не упорядочивает память заранее, что может вызывать мелкие рывки. | Jadro neupratuje pamäť vopred, čo môže spôsobiť malé seknutia. | Ядро не впорядковує пам'ять наперед, що може давати дрібні ривки. | 内核不提前整理内存，避免由此引起的小卡顿。
Nagy memórialapok csak kérésre | Huge pages only on request | Große Speicherseiten nur auf Wunsch | Páginas grandes solo a petición | Grandes pages sur demande uniquement | Duże strony tylko na żądanie | Pagine grandi solo su richiesta | Páginas grandes só sob pedido | Pagini mari doar la cerere | Velké stránky jen na vyžádání | Büyük sayfalar yalnızca istenince | Большие страницы только по запросу | Veľké stránky len na žiadosť | Великі сторінки лише на запит | 仅按需使用大页
Csak az a program kap nagy lapokat, amelyik kéri. | Only programs that ask for huge pages get them. | Nur Programme, die sie anfordern, bekommen große Seiten. | Solo las reciben los programas que las piden. | Seuls les programmes qui les demandent en reçoivent. | Dostają je tylko programy, które o nie proszą. | Le ricevono solo i programmi che le chiedono. | Só recebem os programas que pedem. | Le primesc doar programele care le cer. | Dostanou je jen programy, které si o ně řeknou. | Yalnızca isteyen programlar alır. | Их получают только программы, которые попросили. | Veľké stránky pamäte dostanú len programy, ktoré o ne žiadajú. | Великі сторінки пам'яті отримують лише програми, які їх просять. | 只有主动请求的程序才获得大内存页。
NMI figyelő ki | NMI watchdog off | NMI-Watchdog aus | Vigilante NMI desactivado | Surveillance NMI désactivée | Strażnik NMI wyłączony | Watchdog NMI disattivato | Watchdog NMI desativado | Watchdog NMI oprit | Hlídač NMI vypnut | NMI gözcüsü kapalı | Сторож NMI отключён | Strážca NMI vyp. | Сторож NMI вимк. | 关闭 NMI 看门狗
Kevesebb megszakítás és fogyasztás. Csak kernelhibák kereséséhez kell. | Fewer interrupts and less power. It is only needed to debug the kernel. | Weniger Interrupts und Verbrauch. Nur zur Kernel-Fehlersuche nötig. | Menos interrupciones y consumo. Solo sirve para depurar el kernel. | Moins d'interruptions et de consommation. Ne sert qu'au débogage du noyau. | Mniej przerwań i poboru mocy. Potrzebny tylko do debugowania jądra. | Meno interrupt e consumo. Serve solo per il debug del kernel. | Menos interrupções e consumo. Só serve para depurar o kernel. | Mai puține întreruperi și consum. E necesar doar pentru depanarea nucleului. | Méně přerušení a spotřeby. Potřebný jen k ladění jádra. | Daha az kesme ve güç. Yalnızca çekirdek hata ayıklaması için gerekir. | Меньше прерываний и расхода. Нужен только для отладки ядра. | Menej prerušení a spotreby. Treba ho len na ladenie jadra. | Менше переривань і споживання. Потрібен лише для налагодження ядра. | 中断和功耗更少。只有调试内核时才需要。
NTSYNC a Wine és Proton alá | NTSYNC for Wine and Proton | NTSYNC für Wine und Proton | NTSYNC para Wine y Proton | NTSYNC pour Wine et Proton | NTSYNC dla Wine i Protona | NTSYNC per Wine e Proton | NTSYNC para Wine e Proton | NTSYNC pentru Wine și Proton | NTSYNC pro Wine a Proton | Wine ve Proton için NTSYNC | NTSYNC для Wine и Proton | NTSYNC pre Wine a Proton | NTSYNC для Wine і Proton | 用于 Wine 和 Proton 的 NTSYNC
Gyorsabb szálkezelés Windowsos játékokhoz. 6.14-es vagy újabb kernel kell. | Faster thread handling for Windows games. Needs kernel 6.14 or newer. | Schnellere Thread-Verwaltung für Windows-Spiele. Benötigt Kernel 6.14 oder neuer. | Gestión de hilos más rápida para juegos de Windows. Requiere kernel 6.14 o posterior. | Gestion des threads plus rapide pour les jeux Windows. Noyau 6.14 ou plus récent requis. | Szybsza obsługa wątków w grach Windows. Wymaga jądra 6.14 lub nowszego. | Gestione dei thread più veloce per i giochi Windows. Richiede kernel 6.14 o successivo. | Gerência de threads mais rápida para jogos do Windows. Requer kernel 6.14 ou mais novo. | Gestionare mai rapidă a firelor pentru jocuri Windows. Necesită nucleu 6.14 sau mai nou. | Rychlejší správa vláken pro hry z Windows. Vyžaduje jádro 6.14 nebo novější. | Windows oyunlarında daha hızlı iş parçacığı yönetimi. Çekirdek 6.14 veya üstü gerekir. | Быстрее работа с потоками в Windows-играх. Нужно ядро 6.14 или новее. | Rýchlejšia práca s vláknami v hrách pre Windows. Treba jadro 6.14 alebo novšie. | Швидша робота з потоками в іграх Windows. Потрібне ядро 6.14 або новіше. | 加快 Windows 游戏的线程处理。需要 6.14 或更新的内核。
Több megnyitható fájl | More open files | Mehr offene Dateien | Más archivos abiertos | Plus de fichiers ouverts | Więcej otwartych plików | Più file aperti | Mais arquivos abertos | Mai multe fișiere deschise | Více otevřených souborů | Daha çok açık dosya | Больше открытых файлов | Viac otvorených súborov | Більше відкритих файлів | 允许打开更多文件
Az esync ezt igényli. Az új rendszereken általában már jó. | Esync needs it. New systems usually have it right already. | Esync braucht das. Neue Systeme sind meist schon richtig eingestellt. | Esync lo necesita. Los sistemas nuevos suelen tenerlo bien. | Esync en a besoin. Les systèmes récents sont en général déjà bons. | Wymaga tego esync. Nowe systemy zwykle mają to już dobrze. | Serve a esync. I sistemi nuovi di solito sono già a posto. | O esync precisa disso. Sistemas novos geralmente já estão certos. | Necesar pentru esync. Sistemele noi sunt de obicei deja setate bine. | Potřebuje to esync. Nové systémy to obvykle už mají správně. | Esync için gerekir. Yeni sistemlerde genelde zaten doğrudur. | Нужно для esync. В новых системах обычно уже настроено. | Treba pre esync. Nové systémy to väčšinou majú dobre. | Потрібно для esync. У нових системах зазвичай уже гаразд. | esync 需要它。新系统通常已设置好。
Processzor teljesítmény módban | CPU in performance mode | CPU im Leistungsmodus | CPU en modo rendimiento | CPU en mode performance | Procesor w trybie wydajności | CPU in modalità prestazioni | CPU em modo desempenho | CPU în mod performanță | Procesor v režimu výkonu | İşlemci performans modunda | ЦП в режиме производительности | Procesor na výkon | Процесор на продуктивність | 处理器性能模式
A processzor nem vesz vissza az órajelből. | The CPU does not lower its clock. | Die CPU senkt den Takt nicht. | La CPU no baja su frecuencia. | Le CPU ne baisse plus sa fréquence. | Procesor nie obniża taktowania. | La CPU non abbassa la frequenza. | A CPU não reduz a frequência. | CPU nu își scade frecvența. | Procesor nesnižuje takt. | İşlemci hızını düşürmez. | ЦП не снижает частоту. | Procesor neznižuje takt. | Процесор не знижує частоту. | 处理器不降频。
Melegebb gép és több fogyasztás. A Játék mód ugyanezt csak játék közben teszi. | More heat and power. Game Mode does the same only while you play. | Mehr Wärme und Verbrauch. Der Spielmodus macht das nur beim Spielen. | Más calor y consumo. El modo juego lo hace solo mientras juegas. | Plus de chaleur et de consommation. Le mode jeu le fait seulement pendant le jeu. | Więcej ciepła i poboru mocy. Tryb gry robi to tylko podczas gry. | Più calore e consumo. La modalità gioco fa lo stesso solo mentre giochi. | Mais calor e consumo. O modo jogo faz isso só enquanto você joga. | Mai multă căldură și consum. Modul joc face asta doar cât joci. | Více tepla a spotřeby. Herní režim to dělá jen při hraní. | Daha çok ısı ve güç. Oyun modu bunu yalnızca oynarken yapar. | Больше тепла и расхода. Игровой режим делает это только во время игры. | Viac tepla a spotreby. Herný režim to robí len počas hry. | Більше тепла й споживання. Ігровий режим робить це лише під час гри. | 发热和功耗更高。游戏模式只在玩游戏时这样做。
BBR torlódáskezelés | BBR congestion control | BBR-Staukontrolle | Control de congestión BBR | Contrôle de congestion BBR | Kontrola przeciążenia BBR | Controllo della congestione BBR | Controle de congestionamento BBR | Control al congestiei BBR | Řízení zahlcení BBR | BBR tıkanıklık denetimi | Контроль перегрузки BBR | Riadenie zahltenia BBR | Керування перевантаженням BBR | BBR 拥塞控制
Egyenletesebb feltöltés és letöltés terhelt vonalon. Az UDP-s játékokra nem hat. | Steadier uploads and downloads on a busy line. It does not affect UDP games. | Gleichmäßigere Übertragung auf ausgelasteter Leitung. Wirkt nicht auf UDP-Spiele. | Subidas y bajadas más estables con la línea cargada. No afecta a juegos UDP. | Débits plus réguliers sur une ligne chargée. Sans effet sur les jeux UDP. | Równiejsze pobieranie i wysyłanie na obciążonym łączu. Nie działa na gry UDP. | Upload e download più stabili su linee cariche. Non agisce sui giochi UDP. | Uploads e downloads mais estáveis em linha cheia. Não afeta jogos UDP. | Transfer mai stabil pe o linie încărcată. Nu afectează jocurile UDP. | Stabilnější přenosy na vytížené lince. Hry přes UDP neovlivní. | Yoğun hatta daha dengeli aktarım. UDP oyunlarını etkilemez. | Ровнее передача на загруженной линии. На UDP-игры не влияет. | Stabilnejšie sťahovanie a odosielanie na vyťaženej linke. Hry s UDP neovplyvní. | Стабільніше завантаження на зайнятій лінії. На ігри з UDP не впливає. | 线路繁忙时上传和下载更稳定。不影响 UDP 游戏。
MTU-felismerés | MTU detection | MTU-Erkennung | Detección de MTU | Détection du MTU | Wykrywanie MTU | Rilevamento MTU | Detecção de MTU | Detectare MTU | Zjišťování MTU | MTU algılama | Определение MTU | Zisťovanie MTU | Визначення MTU | MTU 探测
Segít, ha egyes kapcsolatok indulás után megakadnak. | Helps when some connections stall after starting. | Hilft, wenn Verbindungen nach dem Start hängen bleiben. | Ayuda si algunas conexiones se atascan al empezar. | Aide quand certaines connexions se bloquent après le départ. | Pomaga, gdy niektóre połączenia zacinają się po starcie. | Aiuta quando alcune connessioni si bloccano dopo l'inizio. | Ajuda quando conexões param logo após começar. | Ajută când unele conexiuni se blochează după pornire. | Pomáhá, když se některá spojení po začátku zaseknou. | Bazı bağlantılar başladıktan sonra takılıyorsa yardımcı olur. | Помогает, если соединения зависают после начала. | Pomáha, keď sa niektoré spojenia po začiatku zaseknú. | Допомагає, коли деякі з'єднання завмирають після початку. | 部分连接开始后卡住时有帮助。
Heti SSD-karbantartás | Weekly SSD maintenance | Wöchentliche SSD-Wartung | Mantenimiento semanal del SSD | Maintenance hebdomadaire du SSD | Cotygodniowa konserwacja SSD | Manutenzione settimanale dell'SSD | Manutenção semanal do SSD | Întreținere săptămânală SSD | Týdenní údržba SSD | Haftalık SSD bakımı | Еженедельное обслуживание SSD | Týždenná údržba SSD | Щотижневе обслуговування SSD | 每周 SSD 维护
Hetente jelzi az SSD-nek, melyik hely szabad. | Tells the SSD every week which space is free. | Teilt der SSD wöchentlich mit, welcher Platz frei ist. | Cada semana indica al SSD qué espacio está libre. | Indique chaque semaine au SSD l'espace libre. | Co tydzień mówi dyskowi SSD, które miejsce jest wolne. | Ogni settimana comunica all'SSD lo spazio libero. | Toda semana informa ao SSD qual espaço está livre. | Săptămânal îi spune SSD-ului ce spațiu e liber. | Každý týden řekne SSD, které místo je volné. | Her hafta SSD'ye hangi alanın boş olduğunu bildirir. | Раз в неделю сообщает SSD о свободном месте. | Každý týždeň oznámi SSD, ktoré miesto je voľné. | Щотижня повідомляє SSD, яке місце вільне. | 每周告诉 SSD 哪些空间是空闲的。
Erős videokártya | Fast graphics card | Starke Grafikkarte | Gráfica potente | Carte graphique puissante | Mocna karta graficzna | Scheda grafica potente | Placa de vídeo potente | Placă video puternică | Výkonná grafická karta | Güçlü ekran kartı | Мощная видеокарта | Rýchla grafická karta | Швидка відеокарта | 使用高性能显卡
Mindig a nagy teljesítményű kártyán fut. | Always runs on the high performance card. | Läuft immer auf der leistungsstarken Karte. | Siempre se ejecuta en la tarjeta de alto rendimiento. | Tourne toujours sur la carte la plus performante. | Zawsze działa na wydajnej karcie. | Usa sempre la scheda ad alte prestazioni. | Sempre roda na placa de alto desempenho. | Rulează mereu pe placa performantă. | Vždy běží na výkonné kartě. | Her zaman yüksek performanslı kartta çalışır. | Всегда работает на производительной карте. | Vždy beží na výkonnej karte. | Завжди працює на продуктивній карті. | 始终在高性能显卡上运行。
Teljes képernyős optimalizálás ki | Fullscreen optimizations off | Vollbildoptimierung aus | Optimización de pantalla completa desactivada | Optimisations plein écran désactivées | Optymalizacje pełnego ekranu wyłączone | Ottimizzazioni a schermo intero disattivate | Otimizações de tela cheia desativadas | Optimizări ecran complet oprite | Optimalizace celé obrazovky vypnuty | Tam ekran iyileştirmeleri kapalı | Оптимизация во весь экран отключена | Optimalizácie celej obrazovky vyp. | Оптимізації повного екрана вимк. | 关闭全屏优化
Csak ennél a játéknál. | Only for this game. | Nur für dieses Spiel. | Solo para este juego. | Pour ce jeu uniquement. | Tylko dla tej gry. | Solo per questo gioco. | Só para este jogo. | Doar pentru acest joc. | Jen pro tuto hru. | Yalnızca bu oyun için. | Только для этой игры. | Len pre túto hru. | Лише для цієї гри. | 仅对这个游戏。
Magas processzor-elsőbbség | High CPU priority | Hohe CPU-Priorität | Prioridad de CPU alta | Priorité CPU élevée | Wysoki priorytet procesora | Priorità CPU alta | Prioridade alta de CPU | Prioritate CPU ridicată | Vysoká priorita procesoru | Yüksek işlemci önceliği | Высокий приоритет ЦП | Vysoká priorita procesora | Високий пріоритет процесора | 处理器高优先级
A játék mindig magas elsőbbséggel indul. Nincs rá bizonyíték, hogy segít. | The game always starts with high priority. There is no evidence that it helps. | Das Spiel startet immer mit hoher Priorität. Ein Nutzen ist nicht belegt. | El juego arranca siempre con prioridad alta. No hay pruebas de que ayude. | Le jeu démarre toujours en priorité élevée. Rien ne prouve que cela aide. | Gra zawsze startuje z wysokim priorytetem. Brak dowodów, że pomaga. | Il gioco parte sempre con priorità alta. Nessuna prova che aiuti. | O jogo sempre inicia com prioridade alta. Não há provas de que ajude. | Jocul pornește mereu cu prioritate ridicată. Nu există dovezi că ajută. | Hra se vždy spustí s vysokou prioritou. Není doloženo, že pomáhá. | Oyun hep yüksek öncelikle başlar. İşe yaradığına dair kanıt yok. | Игра всегда запускается с высоким приоритетом. Доказательств пользы нет. | Hra vždy štartuje s vysokou prioritou. Nie je dôkaz, že to pomáha. | Гра завжди стартує з високим пріоритетом. Немає доказів, що це допомагає. | 游戏总以高优先级启动。没有证据表明有帮助。
Csalásvédelemmel futó játéknál ne használd. | Do not use it with anti-cheat games. | Nicht bei Spielen mit Anti-Cheat verwenden. | No lo uses en juegos con antitrampas. | À éviter avec les jeux à anti-triche. | Nie używaj w grach z anti-cheatem. | Non usarlo con giochi con anti-cheat. | Não use em jogos com anti-cheat. | Nu folosi la jocuri cu anti-cheat. | Nepoužívej u her s anti-cheatem. | Hile korumalı oyunlarda kullanma. | Не используйте в играх с античитом. | Nepoužívaj pri hrách s anticheatom. | Не використовуйте з іграми з античитом. | 不要用于带反作弊的游戏。
Rendszer | System | System | Sistema | Système | System | Sistema | Sistema | Sistem | Systém | Sistem | Система | Systém | Система | 系统
Tálca és Intéző | Taskbar and Explorer | Taskleiste und Explorer | Barra y Explorador | Barre et Explorateur | Pasek i Eksplorator | Barra ed Esplora file | Barra e Explorador | Bară și Explorer | Panel a Průzkumník | Görev çubuğu ve Gezgin | Панель и Проводник | Panel úloh a Prieskumník | Панель завдань і Провідник | 任务栏和资源管理器
Memória és lemez | Memory and storage | Speicher und Laufwerke | Memoria y discos | Mémoire et disques | Pamięć i dyski | Memoria e dischi | Memória e disco | Memorie și disc | Paměť a disk | Bellek ve disk | Память и диск | Pamäť a disk | Пам'ять і диск | 内存和存储
Grafika | Graphics | Grafik | Gráficos | Graphismes | Grafika | Grafica | Vídeo | Grafică | Grafika | Grafik | Графика | Grafika | Графіка | 图形
Energia | Power | Energie | Energía | Énergie | Zasilanie | Energia | Energia | Energie | Napájení | Güç | Питание | Napájanie | Живлення | 电源
Hálózat | Network | Netzwerk | Red | Réseau | Sieć | Rete | Rede | Rețea | Síť | Ağ | Сеть | Sieť | Мережа | 网络
Szolgáltatások | Services | Dienste | Servicios | Services | Usługi | Servizi | Serviços | Servicii | Služby | Hizmetler | Службы | Služby | Служби | 服务
Adatvédelem | Privacy | Datenschutz | Privacidad | Confidentialité | Prywatność | Privacy | Privacidade | Confidențialitate | Soukromí | Gizlilik | Конфиденциальность | Súkromie | Конфіденційність | 隐私
AI és reklám | AI and ads | KI und Werbung | IA y publicidad | IA et publicité | AI i reklamy | IA e pubblicità | IA e anúncios | AI și reclame | AI a reklamy | Yapay zeka ve reklam | ИИ и реклама | AI a reklamy | ШІ та реклама | AI 和广告
Böngészők | Browsers | Browser | Navegadores | Navigateurs | Przeglądarki | Browser | Navegadores | Browsere | Prohlížeče | Tarayıcılar | Браузеры | Prehliadače | Браузери | 浏览器
Kiegyensúlyozott | Balanced | Ausgewogen | Equilibrado | Équilibré | Zrównoważony | Bilanciato | Equilibrado | Echilibrat | Vyvážený | Dengeli | Сбалансированный | Vyvážený | Збалансований | 均衡
Verseny | Competitive | Wettkampf | Competitivo | Compétitif | Turniejowy | Competitivo | Competitivo | Competitiv | Soutěžní | Rekabetçi | Соревновательный | Súťažný | Змагальний | 竞技
Csendes | Quiet | Leise | Silencioso | Discret | Cichy | Silenzioso | Silencioso | Silențios | Tichý | Sessiz | Тихий | Tichý | Тихий | 安静
Az ajánlott, jól visszavonható beállítások. Ezzel kezdd. | The recommended settings, easy to undo. Start here. | Die empfohlenen Einstellungen, leicht zurückzunehmen. Fang hiermit an. | Los ajustes recomendados, fáciles de deshacer. Empieza por aquí. | Les réglages conseillés, faciles à annuler. Commencez ici. | Zalecane ustawienia, łatwe do cofnięcia. Zacznij od tego. | Le impostazioni consigliate, facili da annullare. Inizia da qui. | Os ajustes recomendados, fáceis de desfazer. Comece por aqui. | Setările recomandate, ușor de anulat. Începe cu acestea. | Doporučená nastavení, která lze snadno vrátit. Začni tady. | Önerilen, kolay geri alınan ayarlar. Buradan başla. | Рекомендуемые параметры, их легко вернуть. Начните с них. | Odporúčané nastavenia, ktoré sa dobre vracajú. Začni týmto. | Рекомендовані параметри, які легко скасувати. Почніть із цього. | 推荐的设置，易于撤销。从这里开始。
Az ajánlottak mellé kis késleltetés, több fogyasztásért. | The recommended ones plus low latency, for more power use. | Die empfohlenen plus geringe Verzögerung, bei mehr Verbrauch. | Los recomendados más baja latencia, con más consumo. | Les réglages conseillés plus une faible latence, pour plus de consommation. | Zalecane plus małe opóźnienia, kosztem poboru mocy. | Quelle consigliate più bassa latenza, con più consumo. | Os recomendados mais baixa latência, com mais consumo. | Cele recomandate plus latență mică, cu consum mai mare. | Doporučená plus nízká latence, za vyšší spotřebu. | Önerilenlere ek düşük gecikme, daha çok güç tüketir. | Рекомендуемые плюс низкая задержка, но выше расход. | K odporúčaným pridá malé oneskorenie za vyššiu spotrebu. | До рекомендованих додає малу затримку ціною споживання. | 在推荐设置之上降低延迟，功耗更高。
Csak reklám, telemetria és háttérmunka ki. Laptopra is jó. | Only ads, telemetry and background work off. Good for laptops too. | Nur Werbung, Telemetrie und Hintergrundarbeit aus. Auch für Laptops gut. | Solo quita publicidad, telemetría y tareas de fondo. También para portátiles. | Coupe seulement pubs, télémétrie et tâches de fond. Convient aussi aux portables. | Wyłącza tylko reklamy, telemetrię i pracę w tle. Dobre też dla laptopów. | Disattiva solo pubblicità, telemetria e attività di fondo. Va bene anche sui portatili. | Só desliga anúncios, telemetria e tarefas de fundo. Bom também para notebooks. | Oprește doar reclamele, telemetria și fundalul. Bun și pentru laptop. | Vypne jen reklamy, telemetrii a práci na pozadí. Hodí se i pro notebook. | Yalnızca reklam, telemetri ve arka plan işlerini kapatır. Dizüstü için de uygun. | Отключает только рекламу, телеметрию и фон. Подходит и ноутбукам. | Vypne len reklamy, telemetriu a prácu na pozadí. Dobré aj na notebook. | Вимикає лише рекламу, телеметрію і фонову роботу. Добре й для ноутбука. | 只关闭广告、遥测和后台工作。也适合笔记本。
dokumentált | documented | dokumentiert | documentado | documenté | udokumentowane | documentato | documentado | documentat | doloženo | belgelenmiş | документировано | zdokumentované | задокументовано | 有文档依据
közösségi tapasztalat | community experience | Erfahrung der Community | experiencia de la comunidad | expérience de la communauté | doświadczenie społeczności | esperienza della comunità | experiência da comunidade | experiența comunității | zkušenost komunity | topluluk deneyimi | опыт сообщества | skúsenosti komunity | досвід спільноти | 社区经验
nincs bizonyíték | no evidence | kein Nachweis | sin pruebas | sans preuve | brak dowodów | nessuna prova | sem provas | fără dovezi | bez důkazu | kanıt yok | нет доказательств | bez dôkazu | без доказів | 没有证据
Bekapcsolva | On | An | Activado | Activé | Włączone | Attivo | Ativado | Pornit | Zapnuto | Açık | Включено | Zapnuté | Увімкнено | 已开启
Részben | Partly | Teilweise | En parte | En partie | Częściowo | In parte | Em parte | Parțial | Částečně | Kısmen | Частично | Čiastočne | Частково | 部分开启
Kikapcsolva | Off | Aus | Desactivado | Désactivé | Wyłączone | Disattivato | Desativado | Oprit | Vypnuto | Kapalı | Выключено | Vypnuté | Вимкнено | 已关闭
Csak rendszergazdaként látszik | Only visible as administrator | Nur als Administrator sichtbar | Solo visible como administrador | Visible seulement en administrateur | Widoczne tylko jako administrator | Visibile solo come amministratore | Visível só como administrador | Vizibil doar ca administrator | Viditelné jen jako správce | Yalnızca yönetici olarak görünür | Видно только администратору | Vidno len ako správca | Видно лише адміністратору | 仅管理员可见
Kicsi | Small | Klein | Pequeño | Petite | Mały | Piccolo | Pequeno | Mic | Malá | Küçük | Мелкий | Malá | Малий | 小
Normál | Normal | Normal | Normal | Normale | Normalny | Normale | Normal | Normal | Normální | Normal | Обычный | Normálna | Звичайний | 标准
Nagy | Large | Groß | Grande | Grande | Duży | Grande | Grande | Mare | Velká | Büyük | Крупный | Veľká | Великий | 大
Biztonságos | Safe | Sicher | Seguro | Sûr | Bezpieczne | Sicuro | Seguro | Sigur | Bezpečné | Güvenli | Безопасно | Bezpečné | Безпечно | 安全
Óvatosan | Careful | Mit Vorsicht | Con cuidado | Prudence | Ostrożnie | Con cautela | Com cuidado | Cu grijă | Opatrně | Dikkatli | С осторожностью | Opatrne | Обережно | 谨慎
Kockázatos | Risky | Riskant | Arriesgado | Risqué | Ryzykowne | Rischioso | Arriscado | Riscant | Riskantní | Riskli | Рискованно | Riskantné | Ризиковано | 有风险
Induljon el magától, amikor egy játékom fut | Start by itself when one of my games runs | Von selbst starten, wenn eines meiner Spiele läuft | Iniciarse solo cuando se ejecute uno de mis juegos | Se lancer seul quand un de mes jeux tourne | Uruchom się sam, gdy działa jedna z moich gier | Avvio automatico quando parte un mio gioco | Iniciar sozinho quando um dos meus jogos rodar | Pornește singur când rulează un joc de-al meu | Spustit samo, když běží některá z mých her | Oyunlarımdan biri çalışınca kendiliğinden başlat | Включаться самому, когда запущена моя игра | Spustiť sám, keď beží niektorá moja hra | Вмикатися самому, коли працює моя гра | 我的游戏运行时自动启动
A Játékok oldalon megadott listát figyeli. | Watches the list on the Games page. | Beachtet die Liste auf der Seite Spiele. | Vigila la lista de la página Juegos. | Surveille la liste de la page Jeux. | Obserwuje listę ze strony Gry. | Controlla l'elenco della pagina Giochi. | Acompanha a lista da página Jogos. | Urmărește lista din pagina Jocuri. | Sleduje seznam na stránce Hry. | Oyunlar sayfasındaki listeyi izler. | Следит за списком на странице «Игры». | Sleduje zoznam na stránke Hry. | Стежить за списком на сторінці «Ігри». | 关注“游戏”页面上的列表。
A processzor nem vesz vissza. | The CPU does not hold back. | Die CPU hält sich nicht zurück. | La CPU no se frena. | Le CPU ne se bride pas. | Procesor się nie ogranicza. | La CPU non si limita. | A CPU não se contém. | CPU nu se limitează. | Procesor se nebrzdí. | İşlemci kendini kısmaz. | ЦП не сбавляет обороты. | Procesor sa nebrzdí. | Процесор себе не стримує. | 处理器不再收敛。
Háttérprogramok hátrébb sorolása | Lower priority for background programs | Hintergrundprogramme nachrangig | Menos prioridad a los programas de fondo | Priorité réduite pour l'arrière-plan | Niższy priorytet programów w tle | Priorità ridotta per i programmi in background | Menor prioridade para programas de fundo | Prioritate mai mică pentru programele de fundal | Nižší priorita programů na pozadí | Arka plan programlarına düşük öncelik | Пониженный приоритет фоновых программ | Nižšia priorita pre programy na pozadí | Нижчий пріоритет для фонових програм | 降低后台程序的优先级
A játék előbb kap processzoridőt. | The game gets CPU time first. | Das Spiel bekommt zuerst CPU-Zeit. | El juego recibe antes el tiempo de CPU. | Le jeu reçoit le temps CPU en premier. | Gra dostaje czas procesora jako pierwsza. | Il gioco riceve per primo il tempo CPU. | O jogo recebe tempo de CPU primeiro. | Jocul primește primul timp CPU. | Hra dostane čas procesoru jako první. | İşlemci süresini önce oyun alır. | Игра первой получает время ЦП. | Hra dostane čas procesora prvá. | Гра першою отримує час процесора. | 游戏优先获得处理器时间。
Háttérprogramok takarékos módban | Background programs in efficiency mode | Hintergrundprogramme im Effizienzmodus | Programas de fondo en modo eficiencia | Programmes de fond en mode efficacité | Programy w tle w trybie wydajności energetycznej | Programmi in background in modalità efficienza | Programas de fundo em modo eficiência | Programe de fundal în mod eficiență | Programy na pozadí v úsporném režimu | Arka plan programları verimlilik modunda | Фоновые программы в режиме эффективности | Programy na pozadí v úspornom režime | Фонові програми в режимі економії | 后台程序进入能效模式
Kevesebb energiát és órajelet kapnak. | They get less power and lower clocks. | Sie erhalten weniger Energie und Takt. | Reciben menos energía y frecuencia. | Ils reçoivent moins d'énergie et de fréquence. | Dostają mniej mocy i niższe taktowanie. | Ricevono meno energia e frequenza. | Recebem menos energia e frequência. | Primesc mai puțină energie și frecvență. | Dostanou méně energie a nižší takt. | Daha az güç ve hız alırlar. | Получают меньше энергии и частоты. | Dostanú menej energie a nižší takt. | Отримують менше енергії та нижчу частоту. | 它们获得更少的电力和更低的频率。
Háttérszolgáltatások szüneteltetése | Pause background services | Hintergrunddienste anhalten | Pausar servicios de fondo | Mettre en pause les services de fond | Wstrzymaj usługi w tle | Sospendi i servizi in background | Pausar serviços de fundo | Pune în pauză serviciile de fundal | Pozastavit služby na pozadí | Arka plan hizmetlerini duraklat | Приостановить фоновые службы | Pozastaviť služby na pozadí | Призупинити фонові служби | 暂停后台服务
Indexelés, előtöltés, telemetria. Rendszergazdai jog kell hozzá. | Indexing, preloading, telemetry. Needs administrator rights. | Indizierung, Vorabladen, Telemetrie. Benötigt Administratorrechte. | Indexación, precarga, telemetría. Requiere permisos de administrador. | Indexation, préchargement, télémétrie. Droits d'administrateur requis. | Indeksowanie, wstępne ładowanie, telemetria. Wymaga uprawnień administratora. | Indicizzazione, precaricamento, telemetria. Servono i diritti di amministratore. | Indexação, pré-carga, telemetria. Requer administrador. | Indexare, preîncărcare, telemetrie. Necesită drepturi de administrator. | Indexování, přednačítání, telemetrie. Vyžaduje práva správce. | Dizinleme, ön yükleme, telemetri. Yönetici izni gerekir. | Индексирование, предзагрузка, телеметрия. Нужны права администратора. | Indexovanie, prednačítanie, telemetria. Treba práva správcu. | Індексування, попереднє завантаження, телеметрія. Потрібні права адміністратора. | 索引、预载、遥测。需要管理员权限。
Pontos időzítő | Precise timer | Präziser Timer | Temporizador preciso | Minuteur précis | Dokładny zegar | Timer preciso | Temporizador preciso | Temporizator precis | Přesný časovač | Hassas zamanlayıcı | Точный таймер | Presný časovač | Точний таймер | 精确计时器
A Mérések oldalon kiválasztott értékkel. | Uses the value chosen on the Measure page. | Nutzt den Wert von der Seite Messungen. | Usa el valor elegido en la página Mediciones. | Utilise la valeur choisie dans la page Mesures. | Używa wartości ze strony Pomiary. | Usa il valore scelto nella pagina Misure. | Usa o valor escolhido na página Medições. | Folosește valoarea aleasă în pagina Măsurători. | Použije hodnotu ze stránky Měření. | Ölçümler sayfasında seçilen değeri kullanır. | Берёт значение со страницы «Замеры». | Používa hodnotu zvolenú na stránke Merania. | Використовує значення, вибране на сторінці «Вимірювання». | 使用在“测试”页面选定的数值。
A kijelző ne aludjon el | Keep the display awake | Bildschirm wach halten | Mantener la pantalla encendida | Garder l'écran allumé | Nie wygaszaj ekranu | Tieni acceso lo schermo | Manter a tela ligada | Ține ecranul aprins | Nevypínat obrazovku | Ekranı açık tut | Не гасить экран | Nechať obrazovku zapnutú | Тримати екран увімкненим | 保持屏幕常亮
Kontrollerrel játszva is ébren marad. | It stays on when you play with a controller too. | Bleibt auch beim Spielen mit Controller an. | También sigue encendida si juegas con mando. | Il reste allumé même à la manette. | Świeci też podczas gry na padzie. | Resta acceso anche se giochi con il controller. | Fica ligada também ao jogar com controle. | Rămâne aprins și când joci cu controllerul. | Svítí i při hraní s ovladačem. | Kontrolcüyle oynarken de açık kalır. | Не гаснет и при игре с геймпадом. | Nezhasne ani pri hraní s ovládačom. | Не гасне і під час гри з контролером. | 用手柄玩时也不会熄灭。
V-Sync ki | V-Sync off | V-Sync aus | V-Sync desactivado | V-Sync désactivée | V-Sync wyłączone | V-Sync disattivato | V-Sync desativado | V-Sync oprit | V-Sync vypnut | V-Sync kapalı | V-Sync отключена | V-Sync vyp. | V-Sync вимк. | 关闭 V-Sync
Kisebb késés. A játék legyen bezárva, amikor módosítod. | Less delay. Close the game before changing it. | Weniger Verzögerung. Schließe das Spiel vor der Änderung. | Menos retraso. Cierra el juego antes de cambiarlo. | Moins de délai. Fermez le jeu avant de changer. | Mniejsze opóźnienie. Zamknij grę przed zmianą. | Meno ritardo. Chiudi il gioco prima di modificarlo. | Menos atraso. Feche o jogo antes de alterar. | Mai puțină întârziere. Închide jocul înainte de modificare. | Menší zpoždění. Před změnou hru zavři. | Daha az gecikme. Değiştirmeden önce oyunu kapat. | Меньше задержка. Закройте игру перед изменением. | Menšie oneskorenie. Pred zmenou hru zavri. | Менша затримка. Закрийте гру перед зміною. | 延迟更低。更改前请关闭游戏。
Képszakadás látszhat, ha nincs G-Sync vagy FreeSync. | You may see tearing without G-Sync or FreeSync. | Ohne G-Sync oder FreeSync kann das Bild reißen. | Sin G-Sync o FreeSync puede verse la imagen cortada. | Déchirures possibles sans G-Sync ni FreeSync. | Bez G-Sync lub FreeSync obraz może się rwać. | Senza G-Sync o FreeSync l'immagine può spezzarsi. | Sem G-Sync ou FreeSync a imagem pode rasgar. | Fără G-Sync sau FreeSync imaginea se poate rupe. | Bez G-Sync nebo FreeSync se obraz může trhat. | G-Sync veya FreeSync yoksa görüntü yırtılabilir. | Без G-Sync или FreeSync возможны разрывы кадра. | Bez G-Sync alebo FreeSync sa obraz môže trhať. | Без G-Sync або FreeSync можливі розриви кадру. | 没有 G-Sync 或 FreeSync 时可能出现画面撕裂。
Minden állapot | Any status | Jeder Status | Cualquier estado | Tous les états | Każdy stan | Qualsiasi stato | Qualquer status | Orice stare | Jakýkoli stav | Tüm durumlar | Любое состояние | Každý stav | Будь-який стан | 任何状态
Javítsd | Fix this | Beheben | Arréglalo | À corriger | Napraw | Da correggere | Corrija | Repară | Oprav | Düzelt | Исправьте | Oprav | Виправте це | 需要修复
Nézd meg | Take a look | Ansehen | Revísalo | À vérifier | Sprawdź | Da verificare | Verifique | Verifică | Podívej se | Göz at | Проверьте | Pozri sa na to | Перегляньте | 建议查看
Tudnivaló | Good to know | Gut zu wissen | Para saber | À savoir | Warto wiedzieć | Da sapere | Bom saber | De știut | Dobré vědět | Bilgi | К сведению | Dobré vedieť | Варто знати | 供参考
Rendben | Fine | In Ordnung | Correcto | Correct | W porządku | A posto | Tudo certo | În regulă | V pořádku | Tamam | В порядке | V poriadku | Гаразд | 正常
Áttekintés | Overview | Übersicht | Resumen | Aperçu | Przegląd | Panoramica | Visão geral | Prezentare | Přehled | Genel bakış | Обзор | Prehľad | Огляд | 概览
Beállítások | Settings | Einstellungen | Ajustes | Réglages | Ustawienia | Impostazioni | Ajustes | Setări | Nastavení | Ayarlar | Параметры | Nastavenia | Параметри | 设置
Játékok | Games | Spiele | Juegos | Jeux | Gry | Giochi | Jogos | Jocuri | Hry | Oyunlar | Игры | Hry | Ігри | 游戏
Játék mód | Game Mode | Spielmodus | Modo juego | Mode jeu | Tryb gry | Modalità gioco | Modo jogo | Mod joc | Herní režim | Oyun modu | Игровой режим | Herný režim | Ігровий режим | 游戏模式
Mérések | Measure | Messungen | Mediciones | Mesures | Pomiary | Misure | Medições | Măsurători | Měření | Ölçümler | Замеры | Merania | Вимірювання | 测试
Tisztító | Cleaner | Bereinigung | Limpieza | Nettoyage | Czyszczenie | Pulizia | Limpeza | Curățare | Čištění | Temizlik | Очистка | Čistič | Очищення | 清理
Indulás | Startup | Autostart | Inicio | Démarrage | Autostart | Avvio | Inicialização | Pornire | Spouštění | Başlangıç | Автозапуск | Spustenie | Автозапуск | 启动项
Program | Program | Programm | Programa | Programme | Program | Programma | Programa | Program | Program | Program | Программа | Program | Програма | 程序
Vegyes: az egyik érték javult, a másik romlott. | Mixed: one value improved, the other got worse. | Gemischt: ein Wert wurde besser, der andere schlechter. | Mixto: un valor mejoró y el otro empeoró. | Mitigé : une valeur s'améliore, l'autre baisse. | Mieszany: jedna wartość lepsza, druga gorsza. | Misto: un valore è migliorato, l'altro peggiorato. | Misto: um valor melhorou e o outro piorou. | Mixt: o valoare e mai bună, alta mai slabă. | Smíšené: jedna hodnota se zlepšila, druhá zhoršila. | Karışık: bir değer iyileşti, diğeri kötüleşti. | Неоднозначно: одно значение лучше, другое хуже. | Zmiešané: jedna hodnota sa zlepšila, druhá zhoršila. | Неоднозначно: одне значення покращилося, інше погіршилося. | 结果不一：一项变好，另一项变差。
Jobb lett, és ez több a mérés szórásánál. | It got better, by more than the normal variation. | Besser, und zwar mehr als die normale Schwankung. | Mejoró, y más que la variación normal. | C'est mieux, au-delà de la variation normale. | Jest lepiej, bardziej niż zwykłe wahania. | È migliorato, più della normale variazione. | Melhorou, mais do que a variação normal. | E mai bine, peste variația normală. | Zlepšení, větší než běžné kolísání. | İyileşti, hem de olağan dalgalanmadan fazla. | Стало лучше, больше обычного разброса. | Zlepšilo sa, viac než bežné kolísanie. | Стало краще, більше за звичайні коливання. | 变好了，超出正常波动。
Rosszabb lett. Érdemes visszavonni. | It got worse. Consider undoing it. | Schlechter. Besser zurücknehmen. | Empeoró. Conviene deshacerlo. | C'est moins bien. Mieux vaut annuler. | Jest gorzej. Warto cofnąć. | È peggiorato. Meglio annullare. | Piorou. Considere desfazer. | E mai slab. Mai bine anulezi. | Zhoršení. Zvaž vrácení. | Kötüleşti. Geri almayı düşün. | Стало хуже. Лучше откатить. | Zhoršilo sa. Zváž vrátenie. | Стало гірше. Варто скасувати. | 变差了，建议撤销。
Nincs kimutatható különbség. | No measurable difference. | Kein messbarer Unterschied. | Sin diferencia medible. | Aucune différence mesurable. | Brak mierzalnej różnicy. | Nessuna differenza misurabile. | Nenhuma diferença mensurável. | Nicio diferență măsurabilă. | Žádný měřitelný rozdíl. | Ölçülebilir fark yok. | Измеримой разницы нет. | Žiadny merateľný rozdiel. | Вимірної різниці немає. | 没有可测出的差别。
Ideiglenes fájlok | Temporary files | Temporäre Dateien | Archivos temporales | Fichiers temporaires | Pliki tymczasowe | File temporanei | Arquivos temporários | Fișiere temporare | Dočasné soubory | Geçici dosyalar | Временные файлы | Dočasné súbory | Тимчасові файли | 临时文件
DirectX shader-gyorsítótár | DirectX shader cache | DirectX-Shader-Cache | Caché de shaders DirectX | Cache de shaders DirectX | Pamięć shaderów DirectX | Cache shader DirectX | Cache de shaders DirectX | Cache de shadere DirectX | Mezipaměť shaderů DirectX | DirectX gölgelendirici önbelleği | Кэш шейдеров DirectX | Vyrovnávacia pamäť shaderov DirectX | Кеш шейдерів DirectX | DirectX 着色器缓存
NVIDIA shader-gyorsítótár | NVIDIA shader cache | NVIDIA-Shader-Cache | Caché de shaders NVIDIA | Cache de shaders NVIDIA | Pamięć shaderów NVIDIA | Cache shader NVIDIA | Cache de shaders NVIDIA | Cache de shadere NVIDIA | Mezipaměť shaderů NVIDIA | NVIDIA gölgelendirici önbelleği | Кэш шейдеров NVIDIA | Vyrovnávacia pamäť shaderov NVIDIA | Кеш шейдерів NVIDIA | NVIDIA 着色器缓存
Összeomlási fájlok | Crash files | Absturzdateien | Archivos de fallos | Fichiers de plantage | Pliki awarii | File dei crash | Arquivos de falhas | Fișiere de erori | Soubory o pádech | Çökme dosyaları | Файлы сбоев | Súbory po pádoch | Файли збоїв | 崩溃文件
Discord-gyorsítótár | Discord cache | Discord-Cache | Caché de Discord | Cache Discord | Pamięć podręczna Discorda | Cache di Discord | Cache do Discord | Cache Discord | Mezipaměť Discordu | Discord önbelleği | Кэш Discord | Vyrovnávacia pamäť Discordu | Кеш Discord | Discord 缓存
Steam böngésző-gyorsítótár | Steam browser cache | Steam-Browser-Cache | Caché del navegador de Steam | Cache du navigateur Steam | Pamięć przeglądarki Steam | Cache del browser di Steam | Cache do navegador do Steam | Cache-ul browserului Steam | Mezipaměť prohlížeče Steamu | Steam tarayıcı önbelleği | Кэш браузера Steam | Vyrovnávacia pamäť prehliadača Steamu | Кеш браузера Steam | Steam 浏览器缓存
Mesa shader-gyorsítótár | Mesa shader cache | Mesa-Shader-Cache | Caché de shaders Mesa | Cache de shaders Mesa | Pamięć shaderów Mesa | Cache shader Mesa | Cache de shaders Mesa | Cache de shadere Mesa | Mezipaměť shaderů Mesa | Mesa gölgelendirici önbelleği | Кэш шейдеров Mesa | Vyrovnávacia pamäť shaderov Mesa | Кеш шейдерів Mesa | Mesa 着色器缓存
Bélyegképek | Thumbnails | Vorschaubilder | Miniaturas | Miniatures | Miniatury | Miniature | Miniaturas | Miniaturi | Miniatury | Küçük resimler | Эскизы | Miniatúry | Ескізи | 缩略图
Még nincs beállítva | Not set yet | Noch nicht gesetzt | Sin aplicar | Pas encore réglé | Jeszcze nieustawione | Non ancora impostati | Ainda não definidos | Încă nesetate | Zatím nenastaveno | Henüz ayarlanmadı | Ещё не задано | Ešte nenastavené | Ще не встановлено | 尚未设置
Kijelölve | Selected | Ausgewählt | Seleccionados | Sélectionnés | Zaznaczone | Selezionati | Selecionados | Selectate | Vybráno | Seçili | Выбрано | Vybrané | Вибрано | 已选择
Csak biztonságos | Safe only | Nur sichere | Solo seguros | Sûrs uniquement | Tylko bezpieczne | Solo sicuri | Só seguros | Doar sigure | Jen bezpečné | Yalnızca güvenli | Только безопасные | Len bezpečné | Лише безпечні | 仅安全项
Bezárás | Close | Schließen | Cerrar | Fermer | Zamknij | Chiudi | Fechar | Închide | Zavřít | Kapat | Закрыть | Zavrieť | Закрити | 关闭
Részletek | Details | Details | Detalles | Détails | Szczegóły | Dettagli | Detalhes | Detalii | Podrobnosti | Ayrıntılar | Подробности | Podrobnosti | Подробиці | 详情
Visszaállt az eredeti érték. | The original value is back. | Der ursprüngliche Wert ist wiederhergestellt. | Se restauró el valor original. | La valeur d'origine est rétablie. | Przywrócono pierwotną wartość. | Valore originale ripristinato. | O valor original foi restaurado. | Valoarea inițială a fost restaurată. | Původní hodnota je obnovena. | Özgün değer geri geldi. | Исходное значение восстановлено. | Pôvodná hodnota je späť. | Початкове значення повернуто. | 已恢复原值。
Újraellenőrzés | Check again | Erneut prüfen | Comprobar de nuevo | Vérifier à nouveau | Sprawdź ponownie | Controlla di nuovo | Verificar de novo | Verifică din nou | Zkontrolovat znovu | Yeniden denetle | Проверить снова | Skontrolovať znova | Перевірити знову | 重新检查
Oldalak | Pages | Seiten | Páginas | Pages | Strony | Pagine | Páginas | Pagini | Stránky | Sayfalar | Страницы | Stránky | Сторінки | 页面
Ellenőrizd a gépet | Check the PC | PC prüfen | Revisa el PC | Vérifiez le PC | Sprawdź komputer | Controlla il PC | Verifique o PC | Verifică PC-ul | Zkontroluj PC | Bilgisayarı denetle | Проверьте ПК | Skontroluj počítač | Перевірте комп'ютер | 检查电脑
Alkalmazz egy profilt | Apply a profile | Ein Profil anwenden | Aplica un perfil | Appliquez un profil | Zastosuj profil | Applica un profilo | Aplique um perfil | Aplică un profil | Použij profil | Bir profil uygula | Примените профиль | Použi niektorý profil | Застосуйте профіль | 应用一个方案
Indítsd újra, és erősítsd meg | Restart and confirm | Neu starten und bestätigen | Reinicia y confirma | Redémarrez et confirmez | Uruchom ponownie i potwierdź | Riavvia e conferma | Reinicie e confirme | Repornește și confirmă | Restartuj a potvrď | Yeniden başlat ve onayla | Перезагрузите и подтвердите | Reštartuj a potvrď | Перезавантажте й підтвердьте | 重启并确认
Mérd meg, segített-e | Measure whether it helped | Messen, ob es geholfen hat | Mide si ayudó | Mesurez si cela a aidé | Zmierz, czy pomogło | Misura se è servito | Meça se ajudou | Măsoară dacă a ajutat | Změř, jestli to pomohlo | İşe yaradı mı, ölç | Проверьте замером, помогло ли | Zmeraj, či to pomohlo | Виміряйте, чи допомогло | 测试是否有效
Hangolás | Tuning | Abstimmung | Optimización | Optimisation | Dostrajanie | Ottimizzazione | Otimização | Optimizare | Ladění | Ayarlama | Настройка | Ladenie | Налаштування | 调校
Ellenőrzés | Checks | Prüfung | Comprobación | Contrôle | Sprawdzanie | Verifica | Verificação | Verificare | Kontrola | Denetim | Проверка | Kontrola | Перевірка | 检测
Karbantartás | Maintenance | Wartung | Mantenimiento | Entretien | Konserwacja | Manutenzione | Manutenção | Întreținere | Údržba | Bakım | Обслуживание | Údržba | Обслуговування | 维护
most | now | jetzt | ahora | maintenant | teraz | ora | agora | acum | teď | şimdi | сейчас | teraz | зараз | 现在
Szolgáltatás | Service | Dienst | Servicio | Service | Usługa | Servizio | Serviço | Serviciu | Služba | Hizmet | Служба | Služba | Служба | 服务
Áruház | Store | Store | Tienda | Store | Sklep | Store | Loja | Magazin | Obchod | Mağaza | Магазин | Obchod | Магазин | 商店
Nincs rá bizonyíték, hogy segít. | There is no evidence that it helps. | Es gibt keinen Beleg, dass es hilft. | No hay pruebas de que ayude. | Rien ne prouve que cela aide. | Nie ma dowodów, że to pomaga. | Non ci sono prove che aiuti. | Não há provas de que ajude. | Nu există dovezi că ajută. | Není důkaz, že to pomáhá. | Yardım ettiğine dair kanıt yok. | Нет доказательств, что это помогает. | Nie je dôkaz, že to pomáha. | Немає доказів, що це допомагає. | 没有证据表明有帮助。
Hardver | Hardware | Hardware | Hardware | Matériel | Sprzęt | Hardware | Hardware | Hardware | Hardware | Donanım | Железо | Hardvér | Залізо | 硬件
Kisebb késés | Lower latency | Weniger Verzögerung | Menos latencia | Moins de latence | Mniejsze opóźnienie | Meno latenza | Menos latência | Latență mai mică | Nižší latence | Daha düşük gecikme | Меньше задержка | Menšie oneskorenie | Менша затримка | 更低延迟
Kisebb késés, több processzormunka. | Less delay, more CPU work. | Weniger Verzögerung, mehr CPU-Arbeit. | Menos retardo, más trabajo de CPU. | Moins de délai, plus de travail pour le processeur. | Mniejsze opóźnienie, więcej pracy procesora. | Meno ritardo, più lavoro per la CPU. | Menos atraso, mais trabalho da CPU. | Întârziere mai mică, mai mult lucru pentru procesor. | Menší zpoždění, víc práce pro procesor. | Daha az gecikme, daha çok işlemci yükü. | Меньше задержка, больше работы процессору. | Menšie oneskorenie, viac práce procesora. | Менша затримка, більше роботи процесору. | 延迟更低，处理器负担更大。
Widgetek | Widgets | Widgets | Widgets | Widgets | Widżety | Widget | Widgets | Widgeturi | Widgety | Widget'lar | Виджеты | Widgety | Віджети | 小组件
Részletes indulási üzenetek | Detailed startup messages | Ausführliche Startmeldungen | Mensajes de inicio detallados | Messages de démarrage détaillés | Szczegółowe komunikaty startowe | Messaggi di avvio dettagliati | Mensagens de inicialização detalhadas | Mesaje detaliate la pornire | Podrobné zprávy při startu | Ayrıntılı başlangıç iletileri | Подробные сообщения при запуске | Podrobné správy pri štarte | Докладні повідомлення під час запуску | 详细的启动信息
Leálláskor és induláskor látszik, mire vár a gép. | Shows what the PC is waiting for at shutdown and startup. | Zeigt beim Herunterfahren und Starten, worauf der PC wartet. | Al apagar y arrancar se ve a qué espera el PC. | Montre ce que le PC attend à l'arrêt et au démarrage. | Przy zamykaniu i starcie widać, na co czeka komputer. | Allo spegnimento e all'avvio mostra cosa attende il PC. | Ao desligar e ligar, mostra o que o PC está esperando. | La oprire și pornire se vede ce așteaptă PC-ul. | Při vypínání a startu je vidět, na co počítač čeká. | Kapanırken ve açılırken bilgisayarın neyi beklediği görünür. | При выключении и запуске видно, чего ждёт компьютер. | Pri vypínaní a štarte vidno, na čo počítač čaká. | Під час вимкнення й запуску видно, на що чекає комп'ютер. | 关机和启动时显示电脑在等待什么。
NumLock bekapcsolva induláskor | NumLock on at startup | NumLock beim Start an | Bloq Num activado al iniciar | Verr. num. activé au démarrage | NumLock włączony przy starcie | Bloc Num attivo all'avvio | NumLock ligado ao iniciar | NumLock activ la pornire | NumLock zapnutý při startu | Başlangıçta NumLock açık | NumLock включён при запуске | NumLock zapnutý pri štarte | NumLock увімкнено під час запуску | 启动时开启 NumLock
Alt+Shift ne váltson nyelvet | Alt+Shift does not switch language | Alt+Umschalt wechselt nicht die Sprache | Alt+Mayús no cambia el idioma | Alt+Maj ne change pas la langue | Alt+Shift nie zmienia języka | Alt+Maiusc non cambia lingua | Alt+Shift não troca o idioma | Alt+Shift nu schimbă limba | Alt+Shift nepřepíná jazyk | Alt+Shift dili değiştirmesin | Alt+Shift не меняет язык | Alt+Shift neprepína jazyk | Alt+Shift не змінює мову | Alt+Shift 不切换语言
Játék közben nem vált át véletlenül a billentyűzet. A Win+Szóköz megmarad. | The keyboard does not change by accident while you play. Win+Space still works. | Die Tastatur wechselt beim Spielen nicht versehentlich. Win+Leertaste bleibt. | El teclado no cambia por accidente al jugar. Win+Espacio sigue funcionando. | Le clavier ne change pas par accident en jeu. Win+Espace reste actif. | Klawiatura nie przełączy się przypadkiem podczas gry. Win+Spacja nadal działa. | La tastiera non cambia per sbaglio in gioco. Win+Spazio resta attivo. | O teclado não muda sem querer durante o jogo. Win+Espaço continua. | Tastatura nu se schimbă din greșeală în joc. Win+Spațiu rămâne. | Klávesnice se při hře omylem nepřepne. Win+Mezerník zůstává. | Oyunda klavye yanlışlıkla değişmez. Win+Boşluk çalışmaya devam eder. | Раскладка не сменится случайно в игре. Win+Пробел продолжает работать. | Klávesnica sa pri hre omylom neprepne. Win+Medzerník ostáva. | Розкладка не зміниться випадково у грі. Win+Пробіл працює далі. | 玩游戏时键盘不会误切换。Win+空格仍可使用。
Narrátor gyorsbillentyűje ki | Narrator shortcut off | Kurzbefehl der Sprachausgabe aus | Atajo del Narrador desactivado | Raccourci du Narrateur désactivé | Skrót Narratora wył. | Scorciatoia dell'Assistente vocale disattivata | Atalho do Narrador desativado | Scurtătura Naratorului dezactivată | Zkratka Předčítání vyp. | Ekran Okuyucusu kısayolu kapalı | Клавиши Экранного диктора выкл. | Skratka Moderátora vyp. | Клавіші Екранного диктора вимк. | 关闭讲述人快捷键
A Win+Ctrl+Enter nem indítja el. | Win+Ctrl+Enter does not start it. | Win+Strg+Enter startet sie nicht. | Win+Ctrl+Intro no lo inicia. | Win+Ctrl+Entrée ne le lance pas. | Win+Ctrl+Enter go nie uruchamia. | Win+Ctrl+Invio non lo avvia. | Win+Ctrl+Enter não o inicia. | Win+Ctrl+Enter nu îl pornește. | Win+Ctrl+Enter ho nespustí. | Win+Ctrl+Enter onu başlatmaz. | Win+Ctrl+Enter его не запускает. | Win+Ctrl+Enter ho nespustí. | Win+Ctrl+Enter його не запускає. | Win+Ctrl+Enter 不会启动它。
Karbantartás ne ébressze fel a gépet | Maintenance does not wake the PC | Wartung weckt den PC nicht | El mantenimiento no despierta el PC | La maintenance ne réveille pas le PC | Konserwacja nie budzi komputera | La manutenzione non riattiva il PC | A manutenção não acorda o PC | Întreținerea nu trezește PC-ul | Údržba neprobudí počítač | Bakım bilgisayarı uyandırmasın | Обслуживание не будит компьютер | Údržba nezobudí počítač | Обслуговування не будить комп'ютер | 维护不唤醒电脑
Visszaállítási pont bármikor | Restore point at any time | Wiederherstellungspunkt jederzeit | Punto de restauración en cualquier momento | Point de restauration à tout moment | Punkt przywracania w każdej chwili | Punto di ripristino in ogni momento | Ponto de restauração a qualquer hora | Punct de restaurare oricând | Bod obnovení kdykoli | Her an geri yükleme noktası | Точка восстановления в любое время | Bod obnovenia kedykoľvek | Точка відновлення будь-коли | 随时创建还原点
Nem csak 24 óránként egy készülhet. | Not limited to one every 24 hours. | Nicht nur einer alle 24 Stunden. | No solo uno cada 24 horas. | Pas seulement un toutes les 24 heures. | Nie tylko jeden na 24 godziny. | Non solo uno ogni 24 ore. | Não só um a cada 24 horas. | Nu doar unul la 24 de ore. | Ne jen jeden za 24 hodin. | 24 saatte bir taneyle sınırlı değil. | Не только одна в 24 часа. | Nielen jeden za 24 hodín. | Не лише одна на 24 години. | 不限于每 24 小时一个。
Kis hibafájl összeomláskor | Small crash file | Kleine Absturzdatei | Archivo de error pequeño | Petit fichier de plantage | Mały plik awarii | File di errore piccolo | Arquivo de falha pequeno | Fișier de eroare mic | Malý soubor při pádu | Küçük çökme dosyası | Маленький файл сбоя | Malý súbor pri páde | Малий файл збою | 小型崩溃文件
Több GB helyett néhány száz KB. Hibakereséshez általában elég. | A few hundred KB instead of several GB. Usually enough for troubleshooting. | Einige hundert KB statt mehrerer GB. Reicht meist zur Fehlersuche. | Unos cientos de KB en vez de varios GB. Suele bastar para buscar el fallo. | Quelques centaines de Ko au lieu de plusieurs Go. Suffit en général pour le dépannage. | Kilkaset KB zamiast wielu GB. Zwykle wystarcza do szukania błędu. | Poche centinaia di KB invece di vari GB. Di solito basta per trovare l'errore. | Algumas centenas de KB em vez de vários GB. Costuma bastar para achar o erro. | Câteva sute de KB în loc de mai mulți GB. De obicei ajunge pentru depanare. | Pár set KB místo několika GB. K hledání chyby obvykle stačí. | Birkaç GB yerine birkaç yüz KB. Hata aramak için genelde yeterli. | Несколько сотен КБ вместо нескольких ГБ. Обычно хватает для поиска ошибки. | Pár sto KB namiesto niekoľkých GB. Na hľadanie chyby to zvyčajne stačí. | Кількасот КБ замість кількох ГБ. Для пошуку помилки зазвичай досить. | 几百 KB，而不是几个 GB。排查问题通常够用。
Processzor- és memóriakorlát törlése | Remove processor and memory limits | Prozessor- und Speicherlimit entfernen | Quitar límites de procesador y memoria | Supprimer les limites de processeur et de mémoire | Usuń limity procesora i pamięci | Rimuovi i limiti di processore e memoria | Remover limites de processador e memória | Șterge limitele de procesor și memorie | Odstranit limity procesoru a paměti | İşlemci ve bellek sınırını kaldır | Снять ограничения процессора и памяти | Zrušiť limity procesora a pamäte | Зняти обмеження процесора й пам'яті | 移除处理器和内存限制
Eltávolítja a rendszerindításból a kézzel beállított korlátokat. | Removes limits set by hand in the boot settings. | Entfernt von Hand gesetzte Limits aus den Startoptionen. | Elimina del arranque los límites puestos a mano. | Retire du démarrage les limites réglées à la main. | Usuwa z rozruchu limity ustawione ręcznie. | Toglie dall'avvio i limiti impostati a mano. | Remove da inicialização os limites definidos à mão. | Scoate din pornire limitele puse manual. | Odstraní ze startu ručně nastavené limity. | Elle konmuş sınırları önyüklemeden siler. | Убирает из загрузки ограничения, заданные вручную. | Odstráni zo štartu ručne nastavené limity. | Прибирає із запуску обмеження, задані вручну. | 移除启动设置中手动设下的限制。
Szigorúbb órajel-szinkron (TSC) | Stricter clock sync (TSC) | Strengere Taktsynchronisierung (TSC) | Sincronización de reloj más estricta (TSC) | Synchronisation d'horloge plus stricte (TSC) | Ściślejsza synchronizacja zegara (TSC) | Sincronizzazione del clock più rigida (TSC) | Sincronização de clock mais rígida (TSC) | Sincronizare mai strictă a ceasului (TSC) | Přísnější synchronizace hodin (TSC) | Daha sıkı saat eşitleme (TSC) | Строгая синхронизация часов (TSC) | Prísnejšia synchronizácia hodín (TSC) | Суворіша синхронізація годинника (TSC) | 更严格的时钟同步（TSC）
Időzítők elosztása a magok között | Spread timers across cores | Timer auf Kerne verteilen | Repartir temporizadores entre núcleos | Répartir les minuteurs entre les cœurs | Rozłóż liczniki czasu na rdzenie | Distribuisci i timer tra i core | Distribuir temporizadores entre os núcleos | Distribuie temporizatoarele pe nuclee | Rozložit časovače mezi jádra | Zamanlayıcıları çekirdeklere dağıt | Распределить таймеры по ядрам | Rozdeliť časovače medzi jadrá | Розподілити таймери між ядрами | 把计时器分散到各核心
A rendszer időzítői nem mind az első magon futnak. | System timers do not all run on the first core. | Systemtimer laufen nicht alle auf dem ersten Kern. | Los temporizadores del sistema no van todos en el primer núcleo. | Les minuteurs du système ne tournent pas tous sur le premier cœur. | Liczniki systemu nie działają wszystkie na pierwszym rdzeniu. | I timer di sistema non girano tutti sul primo core. | Os temporizadores do sistema não rodam todos no primeiro núcleo. | Temporizatoarele sistemului nu rulează toate pe primul nucleu. | Systémové časovače neběží všechny na prvním jádru. | Sistem zamanlayıcılarının hepsi ilk çekirdekte çalışmaz. | Системные таймеры работают не только на первом ядре. | Systémové časovače nebežia všetky na prvom jadre. | Системні таймери працюють не всі на першому ядрі. | 系统计时器不会全部在第一个核心上运行。
Szálas DPC ki | Threaded DPC off | Threaded DPC aus | DPC por hilos desactivado | DPC par threads désactivé | Wątkowe DPC wył. | DPC a thread disattivato | DPC em threads desativado | DPC pe fire dezactivat | Vláknové DPC vyp. | İş parçacıklı DPC kapalı | Потоковые DPC выкл. | Vláknové DPC vyp. | Потокові DPC вимк. | 关闭线程化 DPC
Régi trükk. Nincs rá bizonyíték, hogy segít. | An old trick. There is no evidence that it helps. | Alter Trick. Es gibt keinen Beleg, dass er hilft. | Truco antiguo. No hay pruebas de que ayude. | Vieille astuce. Rien ne prouve qu'elle aide. | Stara sztuczka. Nie ma dowodów, że pomaga. | Vecchio trucco. Non ci sono prove che aiuti. | Truque antigo. Não há provas de que ajude. | Truc vechi. Nu există dovezi că ajută. | Starý trik. Není důkaz, že pomáhá. | Eski bir numara. Yardım ettiğine dair kanıt yok. | Старый трюк. Нет доказательств, что он помогает. | Starý trik. Nie je dôkaz, že pomáha. | Старий трюк. Немає доказів, що він допомагає. | 老把戏。没有证据表明有帮助。
Egyes driverek hibázhatnak vele. | Some drivers can fail with it. | Manche Treiber können damit Fehler machen. | Algunos controladores pueden fallar. | Certains pilotes peuvent mal le supporter. | Niektóre sterowniki mogą mieć z tym problem. | Alcuni driver possono dare errori. | Alguns drivers podem falhar com isso. | Unele drivere pot da erori. | Některé ovladače s tím mohou mít problém. | Bazı sürücüler hata verebilir. | Некоторые драйверы могут сбоить. | Niektoré ovládače s tým môžu mať problém. | Деякі драйвери можуть давати збій. | 部分驱动可能因此出错。
Multimédiás ütemező mindig éber | Multimedia scheduler always awake | Multimedia-Planer immer wach | Planificador multimedia siempre activo | Planificateur multimédia toujours actif | Planista multimediów zawsze aktywny | Scheduler multimediale sempre attivo | Agendador multimídia sempre ativo | Planificator multimedia mereu activ | Multimediální plánovač stále aktivní | Multimedya zamanlayıcı hep uyanık | Планировщик мультимедиа всегда активен | Multimediálny plánovač stále aktívny | Планувальник мультимедіа завжди активний | 多媒体调度器始终唤醒
Kisebb egér- és billentyűpuffer | Smaller mouse and keyboard buffer | Kleinerer Maus- und Tastaturpuffer | Búfer de ratón y teclado más pequeño | Tampon souris et clavier réduit | Mniejszy bufor myszy i klawiatury | Buffer di mouse e tastiera più piccolo | Buffer de mouse e teclado menor | Buffer mai mic pentru mouse și tastatură | Menší vyrovnávací paměť myši a klávesnice | Daha küçük fare ve klavye arabelleği | Меньший буфер мыши и клавиатуры | Menší buffer myši a klávesnice | Менший буфер миші й клавіатури | 更小的鼠标和键盘缓冲
Ismert tévhit: a puffer mérete nem okoz késést, csak ha betelik. | A known myth: the buffer size causes no delay unless it fills up. | Bekannter Mythos: Die Puffergröße verzögert nichts, solange er nicht voll ist. | Mito conocido: el tamaño del búfer no causa retardo salvo que se llene. | Mythe connu : la taille du tampon ne crée aucun délai tant qu'il n'est pas plein. | Znany mit: rozmiar bufora nie daje opóźnienia, chyba że się zapełni. | Mito noto: la dimensione del buffer non crea ritardo, a meno che si riempia. | Mito conhecido: o tamanho do buffer não causa atraso, só se encher. | Mit cunoscut: mărimea bufferului nu dă întârziere decât dacă se umple. | Známý mýtus: velikost nezpůsobuje zpoždění, dokud se nezaplní. | Bilinen efsane: arabellek dolmadıkça boyutu gecikme yaratmaz. | Известный миф: размер буфера не даёт задержки, пока он не заполнен. | Známy mýtus: veľkosť buffera nespôsobuje oneskorenie, kým sa nezaplní. | Відомий міф: розмір буфера не дає затримки, доки він не заповниться. | 常见误区：缓冲大小不会造成延迟，除非被填满。
Terhelés alatt kimaradhat egérmozgás. | Mouse movement can be lost under load. | Unter Last können Mausbewegungen fehlen. | Con carga puede perderse movimiento del ratón. | Des mouvements de souris peuvent se perdre sous charge. | Pod obciążeniem mogą ginąć ruchy myszy. | Sotto carico si possono perdere movimenti del mouse. | Sob carga, movimentos do mouse podem se perder. | Sub sarcină se pot pierde mișcări ale mouse-ului. | Při zátěži se může ztratit pohyb myši. | Yük altında fare hareketi kaybolabilir. | Под нагрузкой может теряться движение мыши. | Pri záťaži sa môže stratiť pohyb myši. | Під навантаженням може губитися рух миші. | 高负载时可能丢失鼠标移动。
Régi 8.3-as fájlnevek ki | Old 8.3 file names off | Alte 8.3-Dateinamen aus | Nombres 8.3 antiguos desactivados | Anciens noms 8.3 désactivés | Stare nazwy 8.3 wył. | Vecchi nomi 8.3 disattivati | Nomes 8.3 antigos desativados | Nume vechi 8.3 dezactivate | Staré názvy 8.3 vyp. | Eski 8.3 dosya adları kapalı | Старые имена 8.3 выкл. | Staré názvy 8.3 vyp. | Старі імена 8.3 вимк. | 关闭旧式 8.3 文件名
Nem készít minden fájlhoz második, rövid nevet. | Does not create a second, short name for every file. | Legt nicht für jede Datei einen zweiten, kurzen Namen an. | No crea un segundo nombre corto para cada archivo. | Ne crée pas de second nom court pour chaque fichier. | Nie tworzy drugiej, krótkiej nazwy dla każdego pliku. | Non crea un secondo nome breve per ogni file. | Não cria um segundo nome curto para cada arquivo. | Nu creează un al doilea nume scurt pentru fiecare fișier. | Nevytváří ke každému souboru druhý, krátký název. | Her dosyaya ikinci, kısa bir ad vermez. | Не создаёт каждому файлу второе, короткое имя. | Nevytvára ku každému súboru druhý, krátky názov. | Не створює кожному файлу друге, коротке ім'я. | 不再为每个文件创建第二个短名称。
Néhány 16 bites kori telepítőnek kell. | Some installers from the 16-bit era need it. | Manche Installer aus der 16-Bit-Zeit brauchen es. | Algunos instaladores de la época de 16 bits lo necesitan. | Certains installateurs de l'ère 16 bits en ont besoin. | Potrzebują ich niektóre instalatory z ery 16-bitowej. | Serve ad alcuni installer dell'epoca a 16 bit. | Alguns instaladores da era 16 bits precisam disso. | Unele programe de instalare din era pe 16 biți au nevoie de ele. | Potřebují to některé instalátory z 16bitové éry. | 16 bit döneminden bazı yükleyicilere gerekir. | Нужны некоторым установщикам 16-битной эпохи. | Treba ich pre niektoré inštalátory zo 16-bitovej éry. | Потрібні деяким інсталяторам 16-бітної доби. | 部分 16 位时代的安装程序需要它。
Memóriatömörítés ki | Memory compression off | Speicherkomprimierung aus | Compresión de memoria desactivada | Compression de la mémoire désactivée | Kompresja pamięci wył. | Compressione memoria disattivata | Compressão de memória desativada | Compresia memoriei dezactivată | Komprese paměti vyp. | Bellek sıkıştırma kapalı | Сжатие памяти выкл. | Kompresia pamäte vyp. | Стиснення пам'яті вимк. | 关闭内存压缩
Kevesebb processzormunka, de hamarabb telik meg a memória. | Less CPU work, but memory fills up sooner. | Weniger CPU-Arbeit, aber der Speicher ist schneller voll. | Menos trabajo de CPU, pero la memoria se llena antes. | Moins de travail processeur, mais la mémoire se remplit plus vite. | Mniej pracy procesora, ale pamięć szybciej się zapełnia. | Meno lavoro per la CPU, ma la memoria si riempie prima. | Menos trabalho da CPU, mas a memória enche antes. | Mai puțin lucru pentru procesor, dar memoria se umple mai repede. | Méně práce pro procesor, ale paměť se dřív zaplní. | İşlemciye daha az yük, ama bellek daha çabuk dolar. | Меньше работы процессору, но память заполняется раньше. | Menej práce procesora, no pamäť sa skôr zaplní. | Менше роботи процесору, але пам'ять швидше заповнюється. | 处理器负担更小，但内存更快用满。
Csak 32 GB memóriától érdemes. | Only worth it from 32 GB of memory. | Erst ab 32 GB Speicher sinnvoll. | Solo vale la pena desde 32 GB de memoria. | Utile seulement à partir de 32 Go de mémoire. | Warto dopiero od 32 GB pamięci. | Conviene solo da 32 GB di memoria. | Só vale a pena a partir de 32 GB de memória. | Merită abia de la 32 GB de memorie. | Vyplatí se až od 32 GB paměti. | Ancak 32 GB bellekten sonra değer. | Имеет смысл только от 32 ГБ памяти. | Oplatí sa až od 32 GB pamäte. | Варто лише від 32 ГБ пам'яті. | 32 GB 以上内存才值得。
Memórialapok egyesítése ki | Memory page combining off | Zusammenlegen von Speicherseiten aus | Combinación de páginas de memoria desactivada | Fusion des pages mémoire désactivée | Łączenie stron pamięci wył. | Unione delle pagine di memoria disattivata | Combinação de páginas de memória desativada | Combinarea paginilor de memorie dezactivată | Slučování stránek paměti vyp. | Bellek sayfası birleştirme kapalı | Объединение страниц памяти выкл. | Spájanie stránok pamäte vyp. | Об'єднання сторінок пам'яті вимк. | 关闭内存页合并
Nem keres a háttérben egyforma lapokat. | Does not look for identical pages in the background. | Sucht im Hintergrund nicht nach gleichen Seiten. | No busca páginas iguales en segundo plano. | Ne cherche pas de pages identiques en arrière-plan. | Nie szuka w tle jednakowych stron. | Non cerca pagine uguali in background. | Não procura páginas iguais em segundo plano. | Nu caută pagini identice în fundal. | Nehledá na pozadí stejné stránky. | Arka planda aynı sayfaları aramaz. | Не ищет в фоне одинаковые страницы. | Nehľadá na pozadí rovnaké stránky. | Не шукає у фоні однакових сторінок. | 不在后台查找相同的内存页。
A játékok shaderei maradjanak meg | Keep game shaders | Spiele-Shader behalten | Conservar los shaders de los juegos | Garder les shaders des jeux | Zachowaj shadery gier | Conserva gli shader dei giochi | Manter os shaders dos jogos | Păstrează shaderele jocurilor | Zachovat shadery her | Oyun shader'ları kalsın | Сохранять шейдеры игр | Zachovať shadery hier | Зберігати шейдери ігор | 保留游戏着色器
A Windows takarítása nem törli őket, így nincs újrafordítás és akadozás. | Windows cleanup does not delete them, so there is no recompiling and stutter. | Die Windows-Bereinigung löscht sie nicht, also kein Neukompilieren und Ruckeln. | La limpieza de Windows no los borra, así no se recompilan ni hay tirones. | Le nettoyage de Windows ne les supprime pas : pas de recompilation ni de saccades. | Czyszczenie Windows ich nie usuwa, więc nie ma ponownej kompilacji i przycięć. | La pulizia di Windows non li elimina, quindi niente ricompilazione e scatti. | A limpeza do Windows não os apaga, então não há recompilação nem travadas. | Curățarea Windows nu le șterge, deci fără recompilare și sacadări. | Čištění Windows je nesmaže, takže odpadá nový překlad a zasekávání. | Windows temizliği silmez, yeniden derleme ve takılma olmaz. | Очистка Windows их не удаляет, поэтому нет перекомпиляции и рывков. | Čistenie Windows ich nezmaže, takže odpadá nový preklad a sekanie. | Очищення Windows їх не видаляє, тож немає перекомпіляції й ривків. | Windows 清理不会删除它们，避免重新编译和卡顿。
Bélyegképek maradjanak meg | Keep thumbnails | Miniaturansichten behalten | Conservar las miniaturas | Garder les miniatures | Zachowaj miniatury | Conserva le miniature | Manter as miniaturas | Păstrează miniaturile | Zachovat miniatury | Küçük resimler kalsın | Сохранять эскизы | Zachovať miniatúry | Зберігати ескізи | 保留缩略图
Alt+Tab csak ablakokkal | Alt+Tab with windows only | Alt+Tab nur mit Fenstern | Alt+Tab solo con ventanas | Alt+Tab avec les fenêtres seulement | Alt+Tab tylko z oknami | Alt+Tab solo con le finestre | Alt+Tab só com janelas | Alt+Tab doar cu ferestre | Alt+Tab jen s okny | Alt+Tab yalnızca pencerelerle | Alt+Tab только с окнами | Alt+Tab len s oknami | Alt+Tab лише з вікнами | Alt+Tab 只显示窗口
A böngészőfülek nem jelennek meg benne. | Browser tabs do not appear in it. | Browser-Tabs erscheinen dort nicht. | No aparecen las pestañas del navegador. | Les onglets du navigateur n'y apparaissent pas. | Nie pokazuje kart przeglądarki. | Le schede del browser non compaiono. | As abas do navegador não aparecem nele. | Filele browserului nu apar în el. | Karty prohlížeče se v něm neukazují. | Tarayıcı sekmeleri görünmez. | Вкладки браузера в нём не показываются. | Karty prehliadača sa v ňom neukazujú. | Вкладки браузера в ньому не з'являються. | 其中不出现浏览器标签页。
Asztal betekintése ki | Desktop peek off | Desktopvorschau aus | Vista del escritorio desactivada | Aperçu du bureau désactivé | Podgląd pulpitu wył. | Anteprima desktop disattivata | Espiar área de trabalho desativado | Previzualizarea desktopului dezactivată | Náhled plochy vyp. | Masaüstüne göz atma kapalı | Просмотр рабочего стола выкл. | Náhľad plochy vyp. | Перегляд робочого столу вимк. | 关闭桌面速览
Mappatípus-felismerés ki | Folder type detection off | Ordnertyp-Erkennung aus | Detección del tipo de carpeta desactivada | Détection du type de dossier désactivée | Wykrywanie typu folderu wył. | Rilevamento del tipo di cartella disattivato | Detecção do tipo de pasta desativada | Detectarea tipului de folder dezactivată | Rozpoznání typu složky vyp. | Klasör türü algılama kapalı | Определение типа папки выкл. | Rozpoznanie typu priečinka vyp. | Визначення типу папки вимк. | 关闭文件夹类型识别
A nagy mappák gyorsabban nyílnak meg. | Large folders open faster. | Große Ordner öffnen schneller. | Las carpetas grandes se abren antes. | Les gros dossiers s'ouvrent plus vite. | Duże foldery otwierają się szybciej. | Le cartelle grandi si aprono prima. | Pastas grandes abrem mais rápido. | Folderele mari se deschid mai repede. | Velké složky se otevírají rychleji. | Büyük klasörler daha hızlı açılır. | Большие папки открываются быстрее. | Veľké priečinky sa otvárajú rýchlejšie. | Великі папки відкриваються швидше. | 大文件夹打开更快。
Mappaablakok külön folyamatban | Folder windows in a separate process | Ordnerfenster in eigenem Prozess | Ventanas de carpetas en proceso aparte | Fenêtres de dossiers dans un processus séparé | Okna folderów w osobnym procesie | Finestre delle cartelle in un processo separato | Janelas de pastas em processo separado | Ferestre de foldere în proces separat | Okna složek ve vlastním procesu | Klasör pencereleri ayrı işlemde | Окна папок в отдельном процессе | Okná priečinkov vo vlastnom procese | Вікна папок в окремому процесі | 文件夹窗口使用独立进程
Ha egy ablak lefagy, a tálca nem fagy le vele. | If a window freezes, the taskbar does not freeze with it. | Hängt ein Fenster, hängt die Taskleiste nicht mit. | Si una ventana se cuelga, la barra de tareas no se cuelga con ella. | Si une fenêtre se bloque, la barre des tâches ne se bloque pas avec. | Gdy okno się zawiesi, pasek zadań nie zawiesi się z nim. | Se una finestra si blocca, la barra delle applicazioni non si blocca. | Se uma janela travar, a barra de tarefas não trava junto. | Dacă o fereastră se blochează, bara de activități nu se blochează cu ea. | Když okno zamrzne, hlavní panel nezamrzne s ním. | Bir pencere donarsa görev çubuğu donmaz. | Если окно зависнет, панель задач не зависнет вместе с ним. | Keď okno zamrzne, panel úloh nezamrzne s ním. | Якщо вікно зависне, панель завдань не зависне разом із ним. | 某个窗口卡死时，任务栏不会一起卡死。
Legutóbbi fájlok ki | Recent files off | Zuletzt verwendete Dateien aus | Archivos recientes desactivados | Fichiers récents désactivés | Ostatnie pliki wył. | File recenti disattivati | Arquivos recentes desativados | Fișiere recente dezactivate | Poslední soubory vyp. | Son dosyalar kapalı | Недавние файлы выкл. | Posledné súbory vyp. | Недавні файли вимк. | 关闭最近使用的文件
Az Intéző és a Start nem mutatja, mit nyitottál meg. | File Explorer and Start do not show what you opened. | Explorer und Start zeigen nicht, was du geöffnet hast. | El Explorador e Inicio no muestran lo que abriste. | L'Explorateur et Démarrer ne montrent pas ce que tu as ouvert. | Eksplorator i Start nie pokazują, co otwierasz. | Esplora file e Start non mostrano cosa hai aperto. | O Explorador e o Iniciar não mostram o que você abriu. | Explorer și Start nu arată ce ai deschis. | Průzkumník a Start neukazují, co jsi otevřel(a). | Gezgin ve Başlat neyi açtığını göstermez. | Проводник и Пуск не показывают, что вы открывали. | Prieskumník a Štart neukazujú, čo otváraš. | Провідник і «Пуск» не показують, що ви відкривали. | 资源管理器和“开始”不显示你打开过什么。
Ikonok bélyegképek helyett | Icons instead of thumbnails | Symbole statt Miniaturansichten | Iconos en vez de miniaturas | Icônes au lieu des miniatures | Ikony zamiast miniatur | Icone invece delle miniature | Ícones em vez de miniaturas | Pictograme în loc de miniaturi | Ikony místo miniatur | Küçük resim yerine simge | Значки вместо эскизов | Ikony namiesto miniatúr | Значки замість ескізів | 用图标代替缩略图
Gyorsabb mappák képek és videók között. | Faster folders full of pictures and videos. | Schnellere Ordner mit Bildern und Videos. | Carpetas de fotos y vídeos más rápidas. | Dossiers d'images et de vidéos plus rapides. | Szybsze foldery ze zdjęciami i filmami. | Cartelle di foto e video più veloci. | Pastas de fotos e vídeos mais rápidas. | Foldere cu poze și clipuri mai rapide. | Rychlejší složky s obrázky a videi. | Resim ve video klasörleri daha hızlı. | Папки с фото и видео быстрее. | Rýchlejšie priečinky s obrázkami a videami. | Швидші папки із зображеннями та відео. | 图片和视频文件夹更快。
A képeknek nem lesz előnézete. | Pictures will have no preview. | Bilder haben keine Vorschau. | Las imágenes no tendrán vista previa. | Les images n'auront pas d'aperçu. | Obrazy nie będą miały podglądu. | Le immagini non avranno anteprima. | As imagens não terão prévia. | Imaginile nu vor avea previzualizare. | Obrázky nebudou mít náhled. | Resimlerin önizlemesi olmaz. | У картинок не будет предпросмотра. | Obrázky nebudú mať náhľad. | Зображення не матимуть перегляду. | 图片将没有预览。
Értesítési központ ki | Notification center off | Benachrichtigungscenter aus | Centro de notificaciones desactivado | Centre de notifications désactivé | Centrum powiadomień wył. | Centro notifiche disattivato | Central de notificações desativada | Centrul de notificări dezactivat | Centrum oznámení vyp. | Bildirim merkezi kapalı | Центр уведомлений выкл. | Centrum upozornení vyp. | Центр сповіщень вимк. | 关闭通知中心
A naptár és a gyorsbeállítások egy része is eltűnhet. | The calendar and part of the quick settings may disappear too. | Auch der Kalender und Teile der Schnelleinstellungen können verschwinden. | También pueden desaparecer el calendario y parte de los ajustes rápidos. | Le calendrier et une partie des réglages rapides peuvent aussi disparaître. | Może też zniknąć kalendarz i część szybkich ustawień. | Possono sparire anche il calendario e parte delle impostazioni rapide. | O calendário e parte das configurações rápidas também podem sumir. | Pot dispărea și calendarul și o parte din setările rapide. | Může zmizet i kalendář a část rychlých nastavení. | Takvim ve hızlı ayarların bir kısmı da kaybolabilir. | Могут исчезнуть календарь и часть быстрых настроек. | Môže zmiznúť aj kalendár a časť rýchlych nastavení. | Можуть зникнути календар і частина швидких параметрів. | 日历和部分快速设置也可能消失。
NVIDIA: legnagyobb képfrissítés | NVIDIA: highest refresh rate | NVIDIA: höchste Bildrate des Monitors | NVIDIA: frecuencia de refresco máxima | NVIDIA : fréquence d'affichage maximale | NVIDIA: najwyższe odświeżanie | NVIDIA: frequenza di aggiornamento massima | NVIDIA: maior taxa de atualização | NVIDIA: cea mai mare rată de reîmprospătare | NVIDIA: nejvyšší obnovovací frekvence | NVIDIA: en yüksek yenileme hızı | NVIDIA: наивысшая частота обновления | NVIDIA: najvyššia obnovovacia frekvencia | NVIDIA: найвища частота оновлення | NVIDIA：最高刷新率
Teljes képernyőn a játék kérésétől függetlenül a monitor legjobb Hz-én fut. | In full screen it uses the monitor's best Hz, whatever the game asks for. | Im Vollbild läuft der Monitor mit seinen besten Hz, egal was das Spiel verlangt. | A pantalla completa usa los mejores Hz del monitor, pida lo que pida el juego. | En plein écran, utilise les meilleurs Hz de l'écran, quoi que demande le jeu. | Na pełnym ekranie używa najlepszych Hz monitora, niezależnie od gry. | A schermo intero usa gli Hz migliori del monitor, qualunque cosa chieda il gioco. | Em tela cheia usa o melhor Hz do monitor, não importa o que o jogo peça. | Pe tot ecranul folosește cel mai bun Hz al monitorului, orice ar cere jocul. | Na celé obrazovce použije nejlepší Hz monitoru, ať hra žádá cokoli. | Tam ekranda oyun ne isterse istesin monitörün en iyi Hz değerini kullanır. | На полном экране работают лучшие Гц монитора, что бы ни просила игра. | Na celej obrazovke použije najlepšie Hz monitora, nech hra žiada čokoľvek. | На повному екрані діють найкращі Гц монітора, хай що просить гра. | 全屏时使用显示器的最高 Hz，不管游戏要求多少。
NVIDIA: korlátlan shader-gyorsítótár | NVIDIA: unlimited shader cache | NVIDIA: unbegrenzter Shader-Cache | NVIDIA: caché de shaders sin límite | NVIDIA : cache de shaders illimité | NVIDIA: nieograniczona pamięć shaderów | NVIDIA: cache shader illimitata | NVIDIA: cache de shaders ilimitado | NVIDIA: cache de shadere nelimitat | NVIDIA: neomezená mezipaměť shaderů | NVIDIA: sınırsız shader önbelleği | NVIDIA: кэш шейдеров без ограничений | NVIDIA: neobmedzené ukladanie shaderov | NVIDIA: необмежений кеш шейдерів | NVIDIA：不限着色器缓存
Nem dobja el a régi shadereket, így ritkább az akadás. | Old shaders are not thrown away, so stutter is rarer. | Alte Shader werden nicht verworfen, Ruckler werden seltener. | No descarta shaders antiguos, así hay menos tirones. | Les anciens shaders ne sont pas jetés, donc moins de saccades. | Nie wyrzuca starych shaderów, więc przycięcia są rzadsze. | Non scarta i vecchi shader, quindi meno scatti. | Não descarta shaders antigos, então trava menos. | Nu aruncă shaderele vechi, deci sacadările sunt mai rare. | Staré shadery nezahazuje, takže je méně záseků. | Eski shader'ları atmaz, takılma azalır. | Старые шейдеры не выбрасываются, рывков меньше. | Staré shadery nezahadzuje, takže sekania je menej. | Не викидає старих шейдерів, тому ривки рідші. | 不丢弃旧着色器，卡顿更少。
Több GB helyet foglalhat. | It can take up several GB. | Kann mehrere GB belegen. | Puede ocupar varios GB. | Peut occuper plusieurs Go. | Może zająć kilka GB. | Può occupare vari GB. | Pode ocupar vários GB. | Poate ocupa mai mulți GB. | Může zabrat několik GB. | Birkaç GB yer kaplayabilir. | Может занять несколько ГБ. | Môže zabrať niekoľko GB. | Може зайняти кілька ГБ. | 可能占用几个 GB。
NVIDIA: többszálas OpenGL | NVIDIA: threaded OpenGL | NVIDIA: OpenGL mit mehreren Threads | NVIDIA: OpenGL con varios hilos | NVIDIA : OpenGL multithread | NVIDIA: wielowątkowy OpenGL | NVIDIA: OpenGL multithread | NVIDIA: OpenGL com várias threads | NVIDIA: OpenGL pe mai multe fire | NVIDIA: vícevláknové OpenGL | NVIDIA: çok iş parçacıklı OpenGL | NVIDIA: многопоточный OpenGL | NVIDIA: viacvláknové OpenGL | NVIDIA: багатопотоковий OpenGL | NVIDIA：多线程 OpenGL
Régebbi OpenGL-játékoknál segíthet. | It can help older OpenGL games. | Kann älteren OpenGL-Spielen helfen. | Puede ayudar en juegos OpenGL antiguos. | Peut aider les anciens jeux OpenGL. | Może pomóc starszym grom OpenGL. | Può aiutare i vecchi giochi OpenGL. | Pode ajudar jogos OpenGL antigos. | Poate ajuta jocurile OpenGL mai vechi. | Může pomoct starším hrám s OpenGL. | Eski OpenGL oyunlarına yardım edebilir. | Может помочь старым играм на OpenGL. | Môže pomôcť starším hrám s OpenGL. | Може допомогти старим іграм на OpenGL. | 可能对较旧的 OpenGL 游戏有帮助。
NVIDIA: V-Sync mindig ki | NVIDIA: V-Sync always off | NVIDIA: V-Sync immer aus | NVIDIA: V-Sync siempre desactivado | NVIDIA : V-Sync toujours désactivé | NVIDIA: V-Sync zawsze wył. | NVIDIA: V-Sync sempre disattivato | NVIDIA: V-Sync sempre desativado | NVIDIA: V-Sync mereu dezactivat | NVIDIA: V-Sync vždy vyp. | NVIDIA: V-Sync hep kapalı | NVIDIA: V-Sync всегда выкл. | NVIDIA: V-Sync vždy vyp. | NVIDIA: V-Sync завжди вимк. | NVIDIA：始终关闭 V-Sync
A játék saját beállítását is felülírja. | It overrides the game's own setting. | Überschreibt auch die Einstellung des Spiels. | Anula también el ajuste del juego. | Remplace aussi le réglage du jeu. | Nadpisuje też ustawienie gry. | Sostituisce anche l'impostazione del gioco. | Substitui também o ajuste do jogo. | Înlocuiește și setarea jocului. | Přepíše i nastavení hry. | Oyunun kendi ayarını da geçersiz kılar. | Перекрывает и настройку игры. | Prepíše aj nastavenie hry. | Перекриває і параметр самої гри. | 同时覆盖游戏自身的设置。
G-Sync mellé épp a bekapcsolt driveres V-Sync ajánlott. | With G-Sync, driver V-Sync turned on is the recommended choice. | Mit G-Sync wird gerade das V-Sync des Treibers empfohlen. | Con G-Sync se recomienda justo el V-Sync del controlador activado. | Avec G-Sync, il est justement conseillé d'activer le V-Sync du pilote. | Przy G-Sync zalecany jest właśnie włączony V-Sync sterownika. | Con G-Sync è consigliato proprio il V-Sync del driver attivo. | Com G-Sync, o recomendado é justamente o V-Sync do driver ligado. | Cu G-Sync este recomandat chiar V-Sync-ul activ din driver. | Ke G-Sync se naopak doporučuje zapnutý V-Sync ovladače. | G-Sync ile aksine sürücünün V-Sync'i açık önerilir. | С G-Sync, наоборот, советуют включить V-Sync драйвера. | Ku G-Sync sa naopak odporúča zapnutý V-Sync ovládača. | З G-Sync, навпаки, радять увімкнений V-Sync драйвера. | 使用 G-Sync 时反而建议开启驱动的 V-Sync。
NVIDIA: OpenGL és Vulkan DXGI-n át | NVIDIA: OpenGL and Vulkan through DXGI | NVIDIA: OpenGL und Vulkan über DXGI | NVIDIA: OpenGL y Vulkan mediante DXGI | NVIDIA : OpenGL et Vulkan via DXGI | NVIDIA: OpenGL i Vulkan przez DXGI | NVIDIA: OpenGL e Vulkan tramite DXGI | NVIDIA: OpenGL e Vulkan via DXGI | NVIDIA: OpenGL și Vulkan prin DXGI | NVIDIA: OpenGL a Vulkan přes DXGI | NVIDIA: DXGI üzerinden OpenGL ve Vulkan | NVIDIA: OpenGL и Vulkan через DXGI | NVIDIA: OpenGL a Vulkan cez DXGI | NVIDIA: OpenGL і Vulkan через DXGI | NVIDIA：OpenGL 和 Vulkan 经由 DXGI
Ablakos módban is gyors megjelenítés és VRR. | Fast display and VRR in windowed mode too. | Schnelle Anzeige und VRR auch im Fenstermodus. | Presentación rápida y VRR también en ventana. | Affichage rapide et VRR même en fenêtre. | Szybkie wyświetlanie i VRR także w oknie. | Visualizzazione rapida e VRR anche in finestra. | Exibição rápida e VRR também em janela. | Afișare rapidă și VRR și în fereastră. | Rychlé zobrazení a VRR i v okně. | Pencerede de hızlı görüntüleme ve VRR. | Быстрый вывод и VRR даже в окне. | Rýchle zobrazenie a VRR aj v okne. | Швидкий показ і VRR навіть у вікні. | 窗口模式下也有快速显示和 VRR。
NVIDIA: Ansel ki | NVIDIA: Ansel off | NVIDIA: Ansel aus | NVIDIA: Ansel desactivado | NVIDIA : Ansel désactivé | NVIDIA: Ansel wył. | NVIDIA: Ansel disattivato | NVIDIA: Ansel desativado | NVIDIA: Ansel dezactivat | NVIDIA: Ansel vyp. | NVIDIA: Ansel kapalı | NVIDIA: Ansel выкл. | NVIDIA: Ansel vyp. | NVIDIA: Ansel вимк. | NVIDIA：关闭 Ansel
A képkészítő modul nem töltődik be a játékokba. | The screenshot module is not loaded into games. | Das Screenshot-Modul wird nicht in Spiele geladen. | El módulo de capturas no se carga en los juegos. | Le module de capture n'est pas chargé dans les jeux. | Moduł zrzutów nie ładuje się do gier. | Il modulo per le schermate non si carica nei giochi. | O módulo de captura não é carregado nos jogos. | Modulul de capturi nu se încarcă în jocuri. | Modul pro snímky se do her nenačítá. | Ekran görüntüsü modülü oyunlara yüklenmez. | Модуль снимков не загружается в игры. | Modul na snímky sa do hier nenačíta. | Модуль знімків не завантажується в ігри. | 截图模块不会载入游戏。
NVIDIA ikon ne induljon a tálcán | NVIDIA icon does not start in the tray | NVIDIA-Symbol startet nicht im Infobereich | El icono de NVIDIA no se inicia en la bandeja | L'icône NVIDIA ne démarre pas dans la barre | Ikona NVIDIA nie startuje w zasobniku | L'icona NVIDIA non si avvia nella barra | O ícone da NVIDIA não inicia na bandeja | Pictograma NVIDIA nu pornește în bară | Ikona NVIDIA se nespouští na liště | NVIDIA simgesi tepside başlamasın | Значок NVIDIA не запускается в трее | Ikona NVIDIA sa nespúšťa na lište | Значок NVIDIA не запускається в треї | NVIDIA 图标不在托盘启动
DLSS-jelző a képernyőn | DLSS indicator on screen | DLSS-Anzeige auf dem Bildschirm | Indicador DLSS en pantalla | Indicateur DLSS à l'écran | Wskaźnik DLSS na ekranie | Indicatore DLSS sullo schermo | Indicador DLSS na tela | Indicator DLSS pe ecran | Ukazatel DLSS na obrazovce | Ekranda DLSS göstergesi | Индикатор DLSS на экране | Ukazovateľ DLSS na obrazovke | Індикатор DLSS на екрані | 屏幕上的 DLSS 指示
A sarokban látszik, melyik DLSS fut és mekkora felbontásból. | A corner shows which DLSS is running and from what resolution. | In der Ecke steht, welches DLSS läuft und aus welcher Auflösung. | En la esquina se ve qué DLSS funciona y desde qué resolución. | Le coin montre quel DLSS tourne et depuis quelle résolution. | W rogu widać, jaki DLSS działa i z jakiej rozdzielczości. | Nell'angolo si vede quale DLSS è attivo e da che risoluzione. | No canto aparece qual DLSS está ativo e de qual resolução. | În colț se vede ce DLSS rulează și de la ce rezoluție. | V rohu je vidět, které DLSS běží a z jakého rozlišení. | Köşede hangi DLSS'in hangi çözünürlükten çalıştığı görünür. | В углу видно, какой DLSS работает и с какого разрешения. | V rohu vidno, ktoré DLSS beží a z akého rozlíšenia. | У куті видно, який DLSS працює і з якої роздільності. | 角落显示正在使用哪种 DLSS 以及原始分辨率。
Hibernálás ki | Hibernation off | Ruhezustand aus | Hibernación desactivada | Veille prolongée désactivée | Hibernacja wył. | Ibernazione disattivata | Hibernação desativada | Hibernare dezactivată | Hibernace vyp. | Hazırda bekletme kapalı | Гибернация выкл. | Hibernácia vyp. | Гібернація вимк. | 关闭休眠
Felszabadul a memória méretének nagyjából 40%-a a lemezen. | Frees disk space of about 40% of your memory size. | Gibt Speicherplatz von etwa 40 % deiner RAM-Größe frei. | Libera en disco cerca del 40 % del tamaño de la memoria. | Libère sur le disque environ 40 % de la taille de la mémoire. | Zwalnia na dysku około 40% rozmiaru pamięci. | Libera su disco circa il 40% della dimensione della memoria. | Libera no disco cerca de 40% do tamanho da memória. | Eliberează pe disc cam 40% din mărimea memoriei. | Uvolní na disku asi 40 % velikosti paměti. | Diskte bellek boyutunun yaklaşık %40'ı kadar yer açar. | Освобождает на диске около 40% объёма памяти. | Uvoľní na disku asi 40 % veľkosti pamäte. | Звільняє на диску близько 40% обсягу пам'яті. | 释放约为内存大小 40% 的硬盘空间。
A gyors rendszerindítás sem működik. | Fast Startup stops working too. | Auch der Schnellstart funktioniert nicht mehr. | El inicio rápido tampoco funciona. | Le démarrage rapide ne fonctionne plus non plus. | Nie działa też szybkie uruchamianie. | Anche l'avvio rapido smette di funzionare. | A inicialização rápida também para de funcionar. | Nici pornirea rapidă nu mai merge. | Nefunguje ani rychlé spuštění. | Hızlı başlatma da çalışmaz. | Быстрый запуск тоже не работает. | Nefunguje ani rýchle spustenie. | Швидкий запуск теж не працює. | 快速启动也会失效。
USB-eszközök ne aludjanak el | USB devices do not sleep | USB-Geräte schlafen nicht ein | Los dispositivos USB no se duermen | Les appareils USB ne s'endorment pas | Urządzenia USB nie zasypiają | I dispositivi USB non vanno in sospensione | Dispositivos USB não dormem | Dispozitivele USB nu adorm | Zařízení USB neusínají | USB aygıtları uyumasın | USB-устройства не засыпают | Zariadenia USB nezaspia | USB-пристрої не засинають | USB 设备不休眠
Az egér, a billentyűzet és a headset mindig ébren marad. | Mouse, keyboard and headset always stay awake. | Maus, Tastatur und Headset bleiben immer wach. | Ratón, teclado y auriculares siempre despiertos. | Souris, clavier et casque restent toujours éveillés. | Mysz, klawiatura i słuchawki są zawsze aktywne. | Mouse, tastiera e cuffie restano sempre attivi. | Mouse, teclado e headset ficam sempre acordados. | Mouse-ul, tastatura și căștile rămân mereu active. | Myš, klávesnice a headset zůstávají vzhůru. | Fare, klavye ve kulaklık hep uyanık kalır. | Мышь, клавиатура и гарнитура всегда активны. | Myš, klávesnica a headset ostávajú vždy hore. | Миша, клавіатура й гарнітура завжди активні. | 鼠标、键盘和耳机始终保持唤醒。
Energiafogyasztás naplózása ki | Energy use logging off | Aufzeichnung des Energieverbrauchs aus | Registro de consumo de energía desactivado | Journal de consommation d'énergie désactivé | Rejestrowanie zużycia energii wył. | Registro dei consumi disattivato | Registro de consumo de energia desativado | Jurnalul consumului de energie dezactivat | Záznam spotřeby energie vyp. | Enerji kullanımı kaydı kapalı | Учёт расхода энергии выкл. | Záznam spotreby energie vyp. | Облік енерговитрат вимк. | 关闭能耗记录
Nem méri és nem jegyzi fel, melyik app mennyit fogyaszt. | It does not measure and record how much each app uses. | Misst und notiert nicht, wie viel jede App verbraucht. | No mide ni anota cuánto gasta cada app. | Ne mesure pas et ne note pas ce que consomme chaque appli. | Nie mierzy i nie zapisuje, ile zużywa każda aplikacja. | Non misura e non annota quanto consuma ogni app. | Não mede nem anota quanto cada app consome. | Nu măsoară și nu notează cât consumă fiecare aplicație. | Neměří a nezapisuje, kolik která aplikace spotřebuje. | Hangi uygulamanın ne kadar harcadığını ölçmez, kaydetmez. | Не измеряет и не записывает, сколько тратит каждое приложение. | Nemeria a nezapisuje, koľko ktorá aplikácia spotrebuje. | Не вимірює і не записує, скільки витрачає кожна програма. | 不测量也不记录各应用的耗电。
Modern készenlét ki | Modern standby off | Moderner Standby aus | Espera moderna desactivada | Veille moderne désactivée | Nowoczesny stan wstrzymania wył. | Standby moderno disattivato | Espera moderna desativada | Standby modern dezactivat | Moderní pohotovostní režim vyp. | Modern bekleme kapalı | Современный режим ожидания выкл. | Moderný úsporný režim vyp. | Сучасний режим очікування вимк. | 关闭现代待机
Alváskor nem dolgozik és nem melegszik tovább a gép. | The PC does not keep working and heating up while asleep. | Der PC arbeitet und erwärmt sich im Schlaf nicht weiter. | El PC no sigue trabajando ni calentándose al dormir. | Le PC ne continue pas à travailler et à chauffer en veille. | Uśpiony komputer nie pracuje i nie grzeje się dalej. | In sospensione il PC non continua a lavorare e scaldarsi. | O PC não continua trabalhando e esquentando ao dormir. | PC-ul nu mai lucrează și nu se mai încălzește în somn. | Uspaný počítač dál nepracuje a nehřeje se. | Bilgisayar uykuda çalışmaya ve ısınmaya devam etmez. | Во сне компьютер не продолжает работать и греться. | Uspatý počítač ďalej nepracuje a nehreje sa. | Уві сні комп'ютер не працює і не гріється далі. | 睡眠时电脑不再继续工作和发热。
Ha a gép nem ismeri a régi alvó módot, alvás egyáltalán nem lesz. | If the PC does not know the old sleep mode, there will be no sleep at all. | Kennt der PC den alten Schlafmodus nicht, gibt es gar keinen Schlafmodus. | Si el PC no conoce el modo de suspensión antiguo, no habrá suspensión. | Si le PC ne connaît pas l'ancienne veille, il n'y aura plus de veille du tout. | Jeśli komputer nie zna starego trybu uśpienia, nie będzie go wcale. | Se il PC non conosce la vecchia sospensione, non ci sarà alcuna sospensione. | Se o PC não conhecer o modo de suspensão antigo, não haverá suspensão. | Dacă PC-ul nu știe vechiul mod de repaus, nu va mai avea deloc. | Pokud počítač nezná starý režim spánku, nebude mít žádný. | Bilgisayar eski uyku kipini tanımıyorsa hiç uyku olmaz. | Если компьютер не знает старый режим сна, сна не будет совсем. | Ak počítač nepozná starý režim spánku, nebude mať žiadny. | Якщо комп'ютер не знає старого режиму сну, сну не буде зовсім. | 如果电脑不支持旧的睡眠模式，将完全无法睡眠。
Proxykeresés ki (WPAD) | Proxy detection off (WPAD) | Proxysuche aus (WPAD) | Búsqueda de proxy desactivada (WPAD) | Recherche de proxy désactivée (WPAD) | Wykrywanie proxy wył. (WPAD) | Ricerca proxy disattivata (WPAD) | Busca de proxy desativada (WPAD) | Căutarea proxy dezactivată (WPAD) | Hledání proxy vyp. (WPAD) | Proxy arama kapalı (WPAD) | Поиск прокси выкл. (WPAD) | Hľadanie proxy vyp. (WPAD) | Пошук проксі вимк. (WPAD) | 关闭代理查找（WPAD）
Otthoni hálózaton felesleges, és támadható. | Not needed at home, and it can be attacked. | Zu Hause unnötig und angreifbar. | Innecesaria en casa y atacable. | Inutile à la maison, et attaquable. | W domu zbędne i podatne na atak. | Inutile in casa e attaccabile. | Desnecessária em casa e atacável. | Inutilă acasă și poate fi atacată. | Doma zbytečné a zneužitelné. | Evde gereksiz ve saldırıya açık. | Дома не нужен и уязвим. | Doma zbytočné a zneužiteľné. | Удома зайвий і вразливий до атак. | 家庭网络不需要，且可被攻击。
NetBIOS ki | NetBIOS off | NetBIOS aus | NetBIOS desactivado | NetBIOS désactivé | NetBIOS wył. | NetBIOS disattivato | NetBIOS desativado | NetBIOS dezactivat | NetBIOS vyp. | NetBIOS kapalı | NetBIOS выкл. | NetBIOS vyp. | NetBIOS вимк. | 关闭 NetBIOS
Elavult helyi névkeresés. | An outdated local name lookup. | Veraltete lokale Namenssuche. | Búsqueda local de nombres anticuada. | Recherche locale de noms dépassée. | Przestarzałe lokalne wyszukiwanie nazw. | Ricerca locale dei nomi superata. | Busca local de nomes ultrapassada. | Căutare locală de nume depășită. | Zastaralé místní hledání názvů. | Eskimiş yerel ad araması. | Устаревший локальный поиск имён. | Zastarané miestne hľadanie názvov. | Застарілий локальний пошук імен. | 过时的本地名称查找。
Régi hálózati meghajtók elérhetetlenné válhatnak. | Old network drives may become unreachable. | Alte Netzlaufwerke können unerreichbar werden. | Unidades de red antiguas pueden quedar inaccesibles. | D'anciens lecteurs réseau peuvent devenir inaccessibles. | Stare dyski sieciowe mogą być niedostępne. | Le vecchie unità di rete possono diventare irraggiungibili. | Unidades de rede antigas podem ficar inacessíveis. | Unitățile de rețea vechi pot deveni inaccesibile. | Staré síťové disky mohou být nedostupné. | Eski ağ sürücülerine erişilemeyebilir. | Старые сетевые диски могут стать недоступны. | Staré sieťové disky môžu byť nedostupné. | Старі мережеві диски можуть стати недоступними. | 旧的网络驱动器可能无法访问。
Teredo ki | Teredo off | Teredo aus | Teredo desactivado | Teredo désactivé | Teredo wył. | Teredo disattivato | Teredo desativado | Teredo dezactivat | Teredo vyp. | Teredo kapalı | Teredo выкл. | Teredo vyp. | Teredo вимк. | 关闭 Teredo
Régi IPv6-alagút. | An old IPv6 tunnel. | Alter IPv6-Tunnel. | Túnel IPv6 antiguo. | Ancien tunnel IPv6. | Stary tunel IPv6. | Vecchio tunnel IPv6. | Túnel IPv6 antigo. | Tunel IPv6 vechi. | Starý tunel IPv6. | Eski IPv6 tüneli. | Старый туннель IPv6. | Starý tunel IPv6. | Старий тунель IPv6. | 旧的 IPv6 隧道。
Néhány Xbox-játék többjátékos módjának kell. | Multiplayer in some Xbox games needs it. | Der Mehrspielermodus mancher Xbox-Spiele braucht es. | El multijugador de algunos juegos de Xbox lo necesita. | Le multijoueur de certains jeux Xbox en a besoin. | Potrzebuje go tryb wieloosobowy niektórych gier Xbox. | Serve al multigiocatore di alcuni giochi Xbox. | O multijogador de alguns jogos de Xbox precisa dele. | Modul multiplayer al unor jocuri Xbox are nevoie de el. | Potřebuje ho multiplayer některých her pro Xbox. | Bazı Xbox oyunlarının çok oyunculu modu için gerekir. | Нужен мультиплееру некоторых игр Xbox. | Treba ho pre multiplayer niektorých hier Xbox. | Потрібен мультиплеєру деяких ігор Xbox. | 部分 Xbox 游戏的多人模式需要它。
Beérkező csomagok összevárása ki (RSC) | Receive coalescing off (RSC) | Zusammenfassen empfangener Pakete aus (RSC) | Agrupación de paquetes recibidos desactivada (RSC) | Regroupement des paquets reçus désactivé (RSC) | Łączenie odbieranych pakietów wył. (RSC) | Unione dei pacchetti ricevuti disattivata (RSC) | Agrupamento de pacotes recebidos desativado (RSC) | Gruparea pachetelor primite dezactivată (RSC) | Slučování přijatých paketů vyp. (RSC) | Gelen paket birleştirme kapalı (RSC) | Объединение входящих пакетов выкл. (RSC) | Zlučovanie prijatých paketov vyp. (RSC) | Об'єднання вхідних пакетів вимк. (RSC) | 关闭接收合并（RSC）
Csomagösszevonó szűrő ki | Packet coalescing filter off | Filter zur Paketzusammenfassung aus | Filtro de agrupación de paquetes desactivado | Filtre de regroupement de paquets désactivé | Filtr łączenia pakietów wył. | Filtro di unione pacchetti disattivato | Filtro de agrupamento de pacotes desativado | Filtrul de grupare a pachetelor dezactivat | Filtr slučování paketů vyp. | Paket birleştirme filtresi kapalı | Фильтр объединения пакетов выкл. | Filter zlučovania paketov vyp. | Фільтр об'єднання пакетів вимк. | 关闭数据包合并过滤器
Hálózati másolás korlát nélkül | Network copying without a limit | Netzwerkkopien ohne Limit | Copia en red sin límite | Copie réseau sans limite | Kopiowanie sieciowe bez limitu | Copia in rete senza limite | Cópia em rede sem limite | Copiere în rețea fără limită | Síťové kopírování bez limitu | Sınırsız ağ kopyalama | Сетевое копирование без ограничений | Sieťové kopírovanie bez limitu | Мережеве копіювання без обмеження | 不限速的网络复制
Gyorsabb másolás otthoni szerverre vagy NAS-ra. | Faster copying to a home server or NAS. | Schnelleres Kopieren auf Heimserver oder NAS. | Copias más rápidas a un servidor doméstico o NAS. | Copie plus rapide vers un serveur maison ou un NAS. | Szybsze kopiowanie na serwer domowy lub NAS. | Copie più veloci su server domestico o NAS. | Cópias mais rápidas para servidor doméstico ou NAS. | Copiere mai rapidă pe server de acasă sau NAS. | Rychlejší kopírování na domácí server nebo NAS. | Ev sunucusuna veya NAS'a daha hızlı kopyalama. | Быстрее копирование на домашний сервер или NAS. | Rýchlejšie kopírovanie na domáci server alebo NAS. | Швидше копіювання на домашній сервер або NAS. | 向家庭服务器或 NAS 复制更快。
Frissítések lassabb letöltése | Slower update downloads | Updates langsamer laden | Descarga de actualizaciones más lenta | Téléchargement des mises à jour ralenti | Wolniejsze pobieranie aktualizacji | Download degli aggiornamenti più lento | Download de atualizações mais lento | Descărcare mai lentă a actualizărilor | Pomalejší stahování aktualizací | Güncellemeler daha yavaş insin | Медленнее загрузка обновлений | Pomalšie sťahovanie aktualizácií | Повільніше завантаження оновлень | 放慢更新下载
A háttérben futó Windows-letöltés legfeljebb a vonal 10%-át viszi el. | Windows downloads in the background use at most 10% of the line. | Windows-Downloads im Hintergrund nutzen höchstens 10 % der Leitung. | Las descargas de Windows en segundo plano usan como mucho el 10 % de la línea. | Les téléchargements Windows en arrière-plan prennent au plus 10 % de la ligne. | Pobieranie Windows w tle zajmuje najwyżej 10% łącza. | I download di Windows in background usano al massimo il 10% della linea. | Os downloads do Windows em segundo plano usam no máximo 10% da linha. | Descărcările Windows din fundal folosesc cel mult 10% din linie. | Stahování Windows na pozadí zabere nejvýš 10 % linky. | Arka plandaki Windows indirmesi hattın en çok %10'unu kullanır. | Фоновые загрузки Windows занимают не больше 10% канала. | Sťahovanie Windows na pozadí zaberie najviac 10 % linky. | Фонові завантаження Windows займають щонайбільше 10% лінії. | 后台的 Windows 下载最多占用 10% 的带宽。
Hálókártya mélyebb takarékossága ki | Deeper network card power saving off | Tieferes Energiesparen der Netzwerkkarte aus | Ahorro profundo de la tarjeta de red desactivado | Économie poussée de la carte réseau désactivée | Głębsze oszczędzanie karty sieciowej wył. | Risparmio profondo della scheda di rete disattivato | Economia profunda da placa de rede desativada | Economisirea profundă a plăcii de rețea dezactivată | Hlubší úspora síťové karty vyp. | Ağ kartının derin tasarrufu kapalı | Глубокая экономия сетевой карты выкл. | Hlbšia úspora sieťovej karty vyp. | Глибока економія мережевої карти вимк. | 关闭网卡深度节能
Adatfolyam-vezérlés ki | Flow control off | Flusssteuerung aus | Control de flujo desactivado | Contrôle de flux désactivé | Kontrola przepływu wył. | Controllo di flusso disattivato | Controle de fluxo desativado | Controlul fluxului dezactivat | Řízení toku vyp. | Akış denetimi kapalı | Управление потоком выкл. | Riadenie toku vyp. | Керування потоком вимк. | 关闭流量控制
A kártya nem állíttatja meg a küldést, ha a router kéri. | The card does not pause sending when the router asks for it. | Die Karte hält das Senden nicht an, wenn der Router es verlangt. | La tarjeta no detiene el envío cuando el router lo pide. | La carte n'arrête pas l'envoi quand le routeur le demande. | Karta nie wstrzymuje wysyłania na prośbę routera. | La scheda non ferma l'invio quando il router lo chiede. | A placa não pausa o envio quando o roteador pede. | Placa nu oprește trimiterea când o cere routerul. | Karta nezastaví odesílání, když to router žádá. | Yönlendirici istese de kart göndermeyi durdurmaz. | Карта не приостанавливает отправку по просьбе роутера. | Karta nezastaví odosielanie, keď o to žiada router. | Карта не призупиняє надсилання на прохання роутера. | 路由器要求时网卡也不暂停发送。
Gyenge routernél csomagvesztést okozhat. | It can cause packet loss with a weak router. | Kann bei schwachem Router Paketverlust verursachen. | Con un router débil puede causar pérdida de paquetes. | Peut causer des pertes de paquets avec un routeur faible. | Przy słabym routerze może powodować utratę pakietów. | Con un router debole può causare perdita di pacchetti. | Com roteador fraco pode causar perda de pacotes. | Cu un router slab poate cauza pierderi de pachete. | Se slabým routerem může způsobit ztrátu paketů. | Zayıf yönlendiricide paket kaybına yol açabilir. | Со слабым роутером возможна потеря пакетов. | So slabým routerom môže spôsobiť stratu paketov. | Зі слабким роутером можлива втрата пакетів. | 路由器较弱时可能丢包。
Hálózati munka több magon (RSS) | Network work on several cores (RSS) | Netzwerkarbeit auf mehreren Kernen (RSS) | Trabajo de red en varios núcleos (RSS) | Travail réseau sur plusieurs cœurs (RSS) | Praca sieci na wielu rdzeniach (RSS) | Lavoro di rete su più core (RSS) | Trabalho de rede em vários núcleos (RSS) | Lucru de rețea pe mai multe nuclee (RSS) | Síťová práce na více jádrech (RSS) | Ağ işi birden çok çekirdekte (RSS) | Работа сети на нескольких ядрах (RSS) | Sieťová práca na viacerých jadrách (RSS) | Робота мережі на кількох ядрах (RSS) | 多核处理网络（RSS）
A csomagokat nem egyetlen mag dolgozza fel. | Packets are not all handled by a single core. | Nicht ein einziger Kern verarbeitet alle Pakete. | Los paquetes no los procesa un solo núcleo. | Les paquets ne passent pas tous par un seul cœur. | Pakietów nie obsługuje jeden rdzeń. | I pacchetti non passano tutti da un solo core. | Os pacotes não passam todos por um único núcleo. | Pachetele nu sunt prelucrate de un singur nucleu. | Pakety nezpracovává jediné jádro. | Paketleri tek bir çekirdek işlemez. | Пакеты обрабатывает не одно ядро. | Pakety nespracúva jediné jadro. | Пакети обробляє не одне ядро. | 数据包不再只由一个核心处理。
A Hálózat oldalon megmérheted, melyik a leggyorsabb. | You can measure which one is fastest on the Network page. | Auf der Seite Netzwerk kannst du messen, welcher am schnellsten ist. | En la página Red puedes medir cuál es el más rápido. | La page Réseau permet de mesurer lequel est le plus rapide. | Na stronie Sieć zmierzysz, który jest najszybszy. | Nella pagina Rete puoi misurare qual è il più veloce. | Na página Rede você mede qual é o mais rápido. | Pe pagina Rețea poți măsura care este cel mai rapid. | Na stránce Síť změříš, který je nejrychlejší. | Hangisinin en hızlı olduğunu Ağ sayfasında ölçebilirsin. | На странице «Сеть» можно измерить, какой быстрее. | Na stránke Sieť zmeriaš, ktorý je najrýchlejší. | На сторінці «Мережа» можна виміряти, який найшвидший. | 可以在“网络”页面测试哪个最快。
A routered saját nevei és szűrései nem működnek vele. | Your router's own names and filters do not work with it. | Eigene Namen und Filter deines Routers funktionieren damit nicht. | Los nombres y filtros propios de tu router no funcionan con él. | Les noms et filtres propres à ton routeur ne marchent pas avec. | Własne nazwy i filtry routera z tym nie działają. | I nomi e i filtri del tuo router non funzionano con questo. | Nomes e filtros próprios do seu roteador não funcionam com ele. | Numele și filtrele proprii ale routerului nu merg cu el. | Vlastní názvy a filtry routeru s ním nefungují. | Yönlendiricinin kendi adları ve filtreleri bununla çalışmaz. | Собственные имена и фильтры роутера с ним не работают. | Vlastné názvy a filtre routera s ním nefungujú. | Власні імена й фільтри роутера з ним не працюють. | 路由器自带的名称和过滤将不起作用。
Hibaelhárító szolgáltatások ki | Troubleshooting services off | Problembehandlungsdienste aus | Servicios de solución de problemas desactivados | Services de dépannage désactivés | Usługi rozwiązywania problemów wył. | Servizi di risoluzione problemi disattivati | Serviços de solução de problemas desativados | Servicii de depanare dezactivate | Služby řešení potíží vyp. | Sorun giderme hizmetleri kapalı | Службы устранения неполадок выкл. | Služby riešenia problémov vyp. | Служби усунення неполадок вимк. | 关闭疑难解答服务
Nem figyeli a háttérben, mi romlott el. | It does not watch in the background for things that break. | Achtet im Hintergrund nicht darauf, was kaputtgeht. | No vigila en segundo plano qué se ha estropeado. | Ne surveille pas en arrière-plan ce qui tombe en panne. | Nie sprawdza w tle, co się zepsuło. | Non controlla in background cosa si è rotto. | Não vigia em segundo plano o que quebrou. | Nu urmărește în fundal ce s-a stricat. | Nesleduje na pozadí, co se pokazilo. | Neyin bozulduğunu arka planda izlemez. | Не следит в фоне, что сломалось. | Nesleduje na pozadí, čo sa pokazilo. | Не стежить у фоні, що зламалося. | 不在后台监视哪里出了问题。
A Windows hibaelhárítói nem működnek. | Windows troubleshooters stop working. | Die Problembehandlung von Windows funktioniert nicht. | Los solucionadores de Windows no funcionan. | Les outils de résolution de Windows ne fonctionnent plus. | Narzędzia do rozwiązywania problemów Windows nie działają. | Gli strumenti di risoluzione di Windows non funzionano. | Os solucionadores do Windows não funcionam. | Instrumentele de depanare Windows nu funcționează. | Poradci při potížích ve Windows nefungují. | Windows sorun gidericileri çalışmaz. | Средства устранения неполадок Windows не работают. | Nástroje Windows na riešenie problémov nefungujú. | Засоби усунення неполадок Windows не працюють. | Windows 疑难解答将无法使用。
Hivatkozáskövetés ki | Link tracking off | Linkverfolgung aus | Seguimiento de vínculos desactivado | Suivi des liens désactivé | Śledzenie łączy wył. | Tracciamento collegamenti disattivato | Rastreamento de links desativado | Urmărirea legăturilor dezactivată | Sledování odkazů vyp. | Bağlantı izleme kapalı | Отслеживание ссылок выкл. | Sledovanie odkazov vyp. | Відстеження посилань вимк. | 关闭链接跟踪
Nem figyeli az áthelyezett fájlok parancsikonjait. | It does not follow shortcuts to moved files. | Verfolgt keine Verknüpfungen zu verschobenen Dateien. | No sigue los accesos directos de archivos movidos. | Ne suit pas les raccourcis des fichiers déplacés. | Nie śledzi skrótów do przeniesionych plików. | Non segue i collegamenti ai file spostati. | Não acompanha atalhos de arquivos movidos. | Nu urmărește scurtăturile fișierelor mutate. | Nesleduje zástupce přesunutých souborů. | Taşınan dosyaların kısayollarını izlemez. | Не следит за ярлыками перемещённых файлов. | Nesleduje odkazy na presunuté súbory. | Не стежить за ярликами переміщених файлів. | 不跟踪已移动文件的快捷方式。
Érzékelők ki | Sensors off | Sensoren aus | Sensores desactivados | Capteurs désactivés | Czujniki wył. | Sensori disattivati | Sensores desativados | Senzori dezactivați | Senzory vyp. | Sensörler kapalı | Датчики выкл. | Senzory vyp. | Датчики вимк. | 关闭传感器
Fényerő- és mozgásérzékelő, főleg laptopon és tableten van. | Light and motion sensors, mostly found in laptops and tablets. | Helligkeits- und Bewegungssensor, meist in Laptops und Tablets. | Sensores de luz y movimiento, sobre todo en portátiles y tabletas. | Capteurs de lumière et de mouvement, surtout sur portables et tablettes. | Czujniki światła i ruchu, głównie w laptopach i tabletach. | Sensori di luce e movimento, soprattutto su portatili e tablet. | Sensores de luz e movimento, mais comuns em notebooks e tablets. | Senzori de lumină și mișcare, mai ales pe laptopuri și tablete. | Senzory světla a pohybu, hlavně v noteboocích a tabletech. | Işık ve hareket sensörü, daha çok dizüstü ve tabletlerde bulunur. | Датчики света и движения, чаще в ноутбуках и планшетах. | Senzory svetla a pohybu, najmä v notebookoch a tabletoch. | Датчики світла й руху, переважно в ноутбуках і планшетах. | 光线和运动传感器，多见于笔记本和平板。
Telefonszolgáltatás ki | Phone service off | Telefondienst aus | Servicio de teléfono desactivado | Service de téléphonie désactivé | Usługa telefonu wył. | Servizio telefono disattivato | Serviço de telefone desativado | Serviciul de telefonie dezactivat | Telefonní služba vyp. | Telefon hizmeti kapalı | Служба телефонии выкл. | Telefónna služba vyp. | Служба телефонії вимк. | 关闭电话服务
Intelligens kártya ki | Smart card off | Smartcard aus | Tarjeta inteligente desactivada | Carte à puce désactivée | Karta inteligentna wył. | Smart card disattivata | Cartão inteligente desativado | Card inteligent dezactivat | Čipová karta vyp. | Akıllı kart kapalı | Смарт-карта выкл. | Čipová karta vyp. | Смарт-картка вимк. | 关闭智能卡
Ha nem használsz kártyaolvasót. | If you do not use a card reader. | Wenn du keinen Kartenleser nutzt. | Si no usas lector de tarjetas. | Si tu n'utilises pas de lecteur de carte. | Jeśli nie używasz czytnika kart. | Se non usi un lettore di schede. | Se você não usa leitor de cartão. | Dacă nu folosești cititor de carduri. | Pokud nepoužíváš čtečku karet. | Kart okuyucu kullanmıyorsan. | Если вы не пользуетесь картридером. | Ak nepoužívaš čítačku kariet. | Якщо ви не користуєтеся зчитувачем карток. | 如果你不使用读卡器。
Az e-személyi olvasó sem működik. | Electronic ID card readers stop working too. | Auch Lesegeräte für Ausweise funktionieren nicht. | El lector de DNI electrónico tampoco funciona. | Le lecteur de carte d'identité ne marche plus non plus. | Czytnik e-dowodu też nie działa. | Anche il lettore della carta d'identità non funziona. | O leitor de identidade eletrônica também não funciona. | Nici cititorul de buletin electronic nu merge. | Nefunguje ani čtečka e-občanky. | Elektronik kimlik okuyucusu da çalışmaz. | Считыватель электронного удостоверения тоже не работает. | Nefunguje ani čítačka elektronického občianskeho. | Зчитувач електронного посвідчення теж не працює. | 电子身份证读卡器也无法使用。
Ujjlenyomat és arcfelismerés ki | Fingerprint and face recognition off | Fingerabdruck und Gesichtserkennung aus | Huella y reconocimiento facial desactivados | Empreinte et reconnaissance faciale désactivées | Odcisk palca i rozpoznawanie twarzy wył. | Impronta e riconoscimento del volto disattivati | Digital e reconhecimento facial desativados | Amprenta și recunoașterea feței dezactivate | Otisk prstu a rozpoznání obličeje vyp. | Parmak izi ve yüz tanıma kapalı | Отпечаток и распознавание лица выкл. | Odtlačok prsta a rozpoznanie tváre vyp. | Відбиток і розпізнавання обличчя вимк. | 关闭指纹和面部识别
A Windows Hello csak PIN-kóddal enged be. | Windows Hello only lets you in with a PIN. | Windows Hello lässt dich nur mit PIN hinein. | Windows Hello solo te deja entrar con PIN. | Windows Hello n'accepte plus que le code PIN. | Windows Hello wpuszcza tylko kodem PIN. | Windows Hello ti fa entrare solo con il PIN. | O Windows Hello só deixa entrar com PIN. | Windows Hello te lasă doar cu PIN. | Windows Hello pustí dovnitř jen s PINem. | Windows Hello yalnızca PIN ile içeri alır. | Windows Hello пускает только по PIN-коду. | Windows Hello pustí dnu len s PIN kódom. | Windows Hello пускає лише за PIN-кодом. | Windows Hello 只能用 PIN 登录。
Vegyes valóság ki | Mixed reality off | Mixed Reality aus | Realidad mixta desactivada | Réalité mixte désactivée | Rzeczywistość mieszana wył. | Realtà mista disattivata | Realidade misturada desativada | Realitatea mixtă dezactivată | Smíšená realita vyp. | Karma gerçeklik kapalı | Смешанная реальность выкл. | Zmiešaná realita vyp. | Змішана реальність вимк. | 关闭混合现实
Kapcsolat nélküli fájlok ki | Offline files off | Offlinedateien aus | Archivos sin conexión desactivados | Fichiers hors connexion désactivés | Pliki trybu offline wył. | File offline disattivati | Arquivos offline desativados | Fișiere offline dezactivate | Offline soubory vyp. | Çevrimdışı dosyalar kapalı | Автономные файлы выкл. | Súbory offline vyp. | Автономні файли вимк. | 关闭脱机文件
Céges hálózati mappák helyi másolata. | Local copies of company network folders. | Lokale Kopie von Netzwerkordnern der Firma. | Copia local de carpetas de red de empresa. | Copie locale de dossiers réseau d'entreprise. | Lokalna kopia firmowych folderów sieciowych. | Copia locale delle cartelle di rete aziendali. | Cópia local de pastas de rede da empresa. | Copie locală a folderelor de rețea ale firmei. | Místní kopie firemních síťových složek. | Şirket ağ klasörlerinin yerel kopyası. | Локальная копия сетевых папок компании. | Miestna kópia firemných sieťových priečinkov. | Локальна копія мережевих папок компанії. | 公司网络文件夹的本地副本。
Eszközkeresés ki (UPnP) | Device discovery off (UPnP) | Gerätesuche aus (UPnP) | Búsqueda de dispositivos desactivada (UPnP) | Recherche d'appareils désactivée (UPnP) | Wyszukiwanie urządzeń wył. (UPnP) | Ricerca dispositivi disattivata (UPnP) | Busca de dispositivos desativada (UPnP) | Căutarea dispozitivelor dezactivată (UPnP) | Hledání zařízení vyp. (UPnP) | Aygıt arama kapalı (UPnP) | Поиск устройств выкл. (UPnP) | Hľadanie zariadení vyp. (UPnP) | Пошук пристроїв вимк. (UPnP) | 关闭设备发现（UPnP）
Nem keres tévét és hangszórót a hálózaton. | It does not look for TVs and speakers on the network. | Sucht im Netzwerk nicht nach Fernsehern und Lautsprechern. | No busca televisores ni altavoces en la red. | Ne cherche pas de télés ni d'enceintes sur le réseau. | Nie szuka telewizorów i głośników w sieci. | Non cerca TV e casse nella rete. | Não procura TVs e caixas de som na rede. | Nu caută televizoare și boxe în rețea. | Nehledá v síti televize a reproduktory. | Ağda televizyon ve hoparlör aramaz. | Не ищет в сети телевизоры и колонки. | Nehľadá v sieti televízory a reproduktory. | Не шукає в мережі телевізори й колонки. | 不在网络中查找电视和音箱。
A Spotify Connect és a tévére vetítés nem talál eszközt. | Spotify Connect and casting to a TV will not find devices. | Spotify Connect und Streamen zum Fernseher finden keine Geräte. | Spotify Connect y el envío al televisor no encuentran dispositivos. | Spotify Connect et la diffusion vers la télé ne trouvent plus d'appareil. | Spotify Connect i przesyłanie na telewizor nie znajdą urządzeń. | Spotify Connect e la trasmissione alla TV non trovano dispositivi. | Spotify Connect e transmissão para a TV não acham dispositivos. | Spotify Connect și proiectarea pe televizor nu găsesc dispozitive. | Spotify Connect a přenos do televize nenajdou zařízení. | Spotify Connect ve televizyona yansıtma aygıt bulamaz. | Spotify Connect и вывод на телевизор не найдут устройств. | Spotify Connect a prenos na televízor nenájdu zariadenia. | Spotify Connect і показ на телевізорі не знайдуть пристроїв. | Spotify Connect 和投屏到电视将找不到设备。
AI-szolgáltatás csak kérésre | AI service only on demand | KI-Dienst nur bei Bedarf | Servicio de IA solo cuando se pide | Service d'IA à la demande seulement | Usługa AI tylko na żądanie | Servizio IA solo su richiesta | Serviço de IA só sob demanda | Serviciu AI doar la cerere | Služba AI jen na vyžádání | Yapay zekâ hizmeti yalnızca istenince | Служба ИИ только по запросу | Služba AI len na požiadanie | Служба ШІ лише на запит | AI 服务仅按需启动
Nem indul el a géppel együtt. | It does not start with the PC. | Startet nicht mit dem PC. | No arranca con el PC. | Ne démarre pas avec le PC. | Nie uruchamia się z komputerem. | Non parte con il PC. | Não inicia com o PC. | Nu pornește odată cu PC-ul. | Nespouští se s počítačem. | Bilgisayarla birlikte başlamaz. | Не запускается вместе с компьютером. | Nespúšťa sa s počítačom. | Не запускається разом із комп'ютером. | 不随电脑启动。
Vágólapelőzmények ki | Clipboard history off | Zwischenablageverlauf aus | Historial del portapapeles desactivado | Historique du presse-papiers désactivé | Historia schowka wył. | Cronologia appunti disattivata | Histórico da área de transferência desativado | Istoricul clipboardului dezactivat | Historie schránky vyp. | Pano geçmişi kapalı | Журнал буфера обмена выкл. | História schránky vyp. | Журнал буфера обміну вимк. | 关闭剪贴板历史
Nem őrzi meg és nem szinkronizálja, amit másolsz. | It does not keep or sync what you copy. | Speichert und synchronisiert nicht, was du kopierst. | No guarda ni sincroniza lo que copias. | Ne garde pas et ne synchronise pas ce que tu copies. | Nie zapamiętuje i nie synchronizuje tego, co kopiujesz. | Non conserva e non sincronizza ciò che copi. | Não guarda nem sincroniza o que você copia. | Nu păstrează și nu sincronizează ce copiezi. | Neukládá a nesynchronizuje, co kopíruješ. | Kopyaladıklarını saklamaz ve eşitlemez. | Не хранит и не синхронизирует то, что вы копируете. | Neukladá a nesynchronizuje, čo kopíruješ. | Не зберігає і не синхронізує те, що ви копіюєте. | 不保存也不同步你复制的内容。
A Win+V nem működik. | Win+V stops working. | Win+V funktioniert nicht. | Win+V no funciona. | Win+V ne fonctionne plus. | Win+V nie działa. | Win+V non funziona. | Win+V não funciona. | Win+V nu funcționează. | Win+V nefunguje. | Win+V çalışmaz. | Win+V не работает. | Win+V nefunguje. | Win+V не працює. | Win+V 将无法使用。
Online beszédfelismerés ki | Online speech recognition off | Online-Spracherkennung aus | Reconocimiento de voz en línea desactivado | Reconnaissance vocale en ligne désactivée | Rozpoznawanie mowy online wył. | Riconoscimento vocale online disattivato | Reconhecimento de fala online desativado | Recunoașterea vocală online dezactivată | Online rozpoznávání řeči vyp. | Çevrimiçi konuşma tanıma kapalı | Онлайн-распознавание речи выкл. | Online rozpoznávanie reči vyp. | Онлайн-розпізнавання мовлення вимк. | 关闭在线语音识别
A hangod nem megy a Microsofthoz. | Your voice is not sent to Microsoft. | Deine Stimme geht nicht an Microsoft. | Tu voz no se envía a Microsoft. | Ta voix n'est pas envoyée à Microsoft. | Twój głos nie trafia do Microsoftu. | La tua voce non va a Microsoft. | Sua voz não vai para a Microsoft. | Vocea ta nu ajunge la Microsoft. | Tvůj hlas nejde do Microsoftu. | Sesin Microsoft'a gitmez. | Ваш голос не уходит в Microsoft. | Tvoj hlas nejde do Microsoftu. | Ваш голос не йде до Microsoft. | 你的声音不会发送给 Microsoft。
A Win+H diktálás nem működik. | Win+H dictation stops working. | Das Diktieren mit Win+H funktioniert nicht. | El dictado con Win+H no funciona. | La dictée Win+H ne fonctionne plus. | Dyktowanie Win+H nie działa. | La dettatura con Win+H non funziona. | O ditado com Win+H não funciona. | Dictarea cu Win+H nu funcționează. | Diktování Win+H nefunguje. | Win+H dikte çalışmaz. | Диктовка Win+H не работает. | Diktovanie Win+H nefunguje. | Диктування Win+H не працює. | Win+H 听写将无法使用。
Appok ne figyeljenek hangra | Apps do not listen for voice | Apps hören nicht auf Sprache | Las apps no escuchan la voz | Les applis n'écoutent pas la voix | Aplikacje nie nasłuchują głosu | Le app non ascoltano la voce | Apps não escutam a voz | Aplicațiile nu ascultă vocea | Aplikace neposlouchají hlas | Uygulamalar sesi dinlemesin | Приложения не слушают голос | Aplikácie nepočúvajú hlas | Програми не слухають голос | 应用不监听语音
Appok ne lássák, mi fut | Apps cannot see what is running | Apps sehen nicht, was läuft | Las apps no ven qué se ejecuta | Les applis ne voient pas ce qui tourne | Aplikacje nie widzą, co działa | Le app non vedono cosa è in esecuzione | Apps não veem o que está rodando | Aplicațiile nu văd ce rulează | Aplikace nevidí, co běží | Uygulamalar neyin çalıştığını görmesin | Приложения не видят, что запущено | Aplikácie nevidia, čo beží | Програми не бачать, що працює | 应用看不到正在运行什么
Előzetes Windows-verziók ki | Windows preview builds off | Windows-Vorabversionen aus | Versiones preliminares de Windows desactivadas | Versions préliminaires de Windows désactivées | Wersje zapoznawcze Windows wył. | Versioni di anteprima di Windows disattivate | Versões prévias do Windows desativadas | Versiuni Windows de previzualizare dezactivate | Předběžné verze Windows vyp. | Windows önizleme sürümleri kapalı | Предварительные версии Windows выкл. | Predbežné verzie Windows vyp. | Попередні версії Windows вимк. | 关闭 Windows 预览版
Beállítások szinkronja ki | Settings sync off | Synchronisierung der Einstellungen aus | Sincronización de ajustes desactivada | Synchronisation des réglages désactivée | Synchronizacja ustawień wył. | Sincronizzazione impostazioni disattivata | Sincronização de configurações desativada | Sincronizarea setărilor dezactivată | Synchronizace nastavení vyp. | Ayar eşitleme kapalı | Синхронизация настроек выкл. | Synchronizácia nastavení vyp. | Синхронізація параметрів вимк. | 关闭设置同步
A téma és a jelszavak nem másolódnak a többi gépedre. | Your theme and passwords are not copied to your other PCs. | Design und Passwörter werden nicht auf deine anderen PCs kopiert. | El tema y las contraseñas no se copian a tus otros PC. | Le thème et les mots de passe ne sont pas copiés sur tes autres PC. | Motyw i hasła nie kopiują się na inne komputery. | Tema e password non vengono copiati sugli altri tuoi PC. | O tema e as senhas não são copiados para seus outros PCs. | Tema și parolele nu se copiază pe celelalte PC-uri. | Motiv a hesla se nekopírují na tvé další počítače. | Tema ve parolalar diğer bilgisayarlarına kopyalanmaz. | Тема и пароли не копируются на другие ваши ПК. | Motív a heslá sa nekopírujú na tvoje ďalšie počítače. | Тема й паролі не копіюються на інші ваші ПК. | 主题和密码不会复制到你的其他电脑。
Megosztás eszközök között ki | Sharing between devices off | Teilen zwischen Geräten aus | Compartir entre dispositivos desactivado | Partage entre appareils désactivé | Udostępnianie między urządzeniami wył. | Condivisione tra dispositivi disattivata | Compartilhamento entre dispositivos desativado | Partajarea între dispozitive dezactivată | Sdílení mezi zařízeními vyp. | Aygıtlar arası paylaşım kapalı | Обмен между устройствами выкл. | Zdieľanie medzi zariadeniami vyp. | Обмін між пристроями вимк. | 关闭设备间共享
Weboldalak ne lássák a nyelveidet | Websites cannot see your languages | Websites sehen deine Sprachen nicht | Las webs no ven tus idiomas | Les sites ne voient pas tes langues | Strony nie widzą twoich języków | I siti non vedono le tue lingue | Sites não veem seus idiomas | Site-urile nu îți văd limbile | Weby nevidí tvoje jazyky | Siteler dillerini görmesin | Сайты не видят ваши языки | Weby nevidia tvoje jazyky | Сайти не бачать ваших мов | 网站看不到你的语言
Appindítások követése ki | App launch tracking off | Erfassung von App-Starts aus | Seguimiento de inicio de apps desactivado | Suivi des lancements d'applis désactivé | Śledzenie uruchamiania aplikacji wył. | Tracciamento avvio app disattivato | Rastreamento de abertura de apps desativado | Urmărirea pornirii aplicațiilor dezactivată | Sledování spouštění aplikací vyp. | Uygulama açılışı izleme kapalı | Отслеживание запуска приложений выкл. | Sledovanie spúšťania aplikácií vyp. | Відстеження запуску програм вимк. | 关闭应用启动跟踪
A Start nem mutatja a gyakran használt programokat. | Start does not show your most used programs. | Start zeigt die oft genutzten Programme nicht. | Inicio no muestra los programas más usados. | Démarrer ne montre pas les programmes les plus utilisés. | Start nie pokazuje często używanych programów. | Start non mostra i programmi più usati. | O Iniciar não mostra os programas mais usados. | Start nu arată programele folosite des. | Start neukazuje často používané programy. | Başlat sık kullanılan programları göstermez. | Пуск не показывает часто используемые программы. | Štart neukazuje často používané programy. | «Пуск» не показує часто вживаних програм. | “开始”不显示常用程序。
Visszajelzést kérő ablakok ki | Feedback prompts off | Feedback-Fragen aus | Ventanas que piden opinión desactivadas | Demandes d'avis désactivées | Prośby o opinię wył. | Richieste di feedback disattivate | Pedidos de feedback desativados | Cereri de feedback dezactivate | Žádosti o zpětnou vazbu vyp. | Geri bildirim soruları kapalı | Запросы отзывов выкл. | Žiadosti o spätnú väzbu vyp. | Запити відгуків вимк. | 关闭反馈提示
Visszajelzés | Feedback | Feedback | Comentarios | Commentaires | Opinie | Feedback | Feedback | Feedback | Zpětná vazba | Geri Bildirim | Отзывы | Spätná väzba | Відгуки | 反馈
PowerShell és .NET telemetria ki | PowerShell and .NET telemetry off | Telemetrie von PowerShell und .NET aus | Telemetría de PowerShell y .NET desactivada | Télémétrie de PowerShell et .NET désactivée | Telemetria PowerShell i .NET wył. | Telemetria di PowerShell e .NET disattivata | Telemetria do PowerShell e .NET desativada | Telemetria PowerShell și .NET dezactivată | Telemetrie PowerShellu a .NET vyp. | PowerShell ve .NET telemetrisi kapalı | Телеметрия PowerShell и .NET выкл. | Telemetria PowerShell a .NET vyp. | Телеметрія PowerShell і .NET вимк. | 关闭 PowerShell 和 .NET 遥测
Áruház ne frissítsen magától | Store does not update by itself | Store aktualisiert nicht von selbst | La Tienda no actualiza sola | Le Store ne se met pas à jour seul | Sklep nie aktualizuje sam | Lo Store non aggiorna da solo | A Loja não atualiza sozinha | Magazinul nu actualizează singur | Obchod neaktualizuje sám | Mağaza kendiliğinden güncellemesin | Магазин не обновляет сам | Obchod neaktualizuje sám | Магазин не оновлює сам | 商店不自动更新
Az appokat neked kell frissítened. | You have to update the apps yourself. | Du musst die Apps selbst aktualisieren. | Tienes que actualizar las apps tú. | Tu dois mettre à jour les applis toi-même. | Aplikacje musisz aktualizować samodzielnie. | Devi aggiornare le app da te. | Você precisa atualizar os apps. | Trebuie să actualizezi tu aplicațiile. | Aplikace musíš aktualizovat ručně. | Uygulamaları senin güncellemen gerekir. | Приложения придётся обновлять самостоятельно. | Aplikácie musíš aktualizovať ručne. | Програми доведеться оновлювати самостійно. | 你需要自己更新应用。
Keresés felhő és érdekességek nélkül | Search without cloud and highlights | Suche ohne Cloud und Highlights | Búsqueda sin nube ni curiosidades | Recherche sans cloud ni anecdotes | Wyszukiwanie bez chmury i ciekawostek | Ricerca senza cloud e curiosità | Busca sem nuvem e curiosidades | Căutare fără cloud și curiozități | Hledání bez cloudu a zajímavostí | Bulutsuz ve ilginç bilgisiz arama | Поиск без облака и интересных фактов | Hľadanie bez cloudu a zaujímavostí | Пошук без хмари й цікавинок | 搜索不含云端和趣闻
„Fejezzük be a beállítást” ablak ki | "Let's finish setting up" screen off | Fenster „Einrichtung abschließen“ aus | Ventana «Terminemos la configuración» desactivada | Écran « Terminons la configuration » désactivé | Okno „Dokończmy konfigurację” wył. | Schermata «Completiamo la configurazione» disattivata | Tela “Vamos concluir a configuração” desativada | Fereastra „Să terminăm configurarea” dezactivată | Okno „Dokončíme nastavení“ vyp. | “Kurulumu bitirelim” ekranı kapalı | Окно «Завершим настройку» выкл. | Okno „Dokončime nastavenie“ vyp. | Вікно «Завершімо налаштування» вимк. | 关闭“让我们完成设置”界面
Javasolt műveletek másoláskor ki | Suggested actions on copy off | Vorgeschlagene Aktionen beim Kopieren aus | Acciones sugeridas al copiar desactivadas | Actions suggérées à la copie désactivées | Sugerowane akcje przy kopiowaniu wył. | Azioni suggerite alla copia disattivate | Ações sugeridas ao copiar desativadas | Acțiuni sugerate la copiere dezactivate | Navrhované akce při kopírování vyp. | Kopyalarken önerilen eylemler kapalı | Предлагаемые действия при копировании выкл. | Navrhované akcie pri kopírovaní vyp. | Пропоновані дії під час копіювання вимк. | 关闭复制时的建议操作
Windows Ink-munkaterület ki | Windows Ink Workspace off | Windows Ink-Arbeitsbereich aus | Área de trabajo de Windows Ink desactivada | Espace de travail Windows Ink désactivé | Obszar roboczy Windows Ink wył. | Area di lavoro Windows Ink disattivata | Espaço de trabalho do Windows Ink desativado | Spațiul de lucru Windows Ink dezactivat | Pracovní prostor Windows Ink vyp. | Windows Ink Çalışma Alanı kapalı | Рабочая область Windows Ink выкл. | Pracovný priestor Windows Ink vyp. | Робоча область Windows Ink вимк. | 关闭 Windows Ink 工作区
Csak tollas kijelzőn hasznos. | Only useful on a pen display. | Nur auf einem Stiftdisplay nützlich. | Solo útil en una pantalla con lápiz. | Utile seulement sur un écran à stylet. | Przydatny tylko na ekranie z piórem. | Utile solo su uno schermo con penna. | Só é útil em tela com caneta. | Util doar pe un ecran cu stilou. | Užitečné jen na displeji s perem. | Yalnızca kalemli ekranda işe yarar. | Полезна только на экране с пером. | Užitočné len na displeji s perom. | Корисна лише на екрані з пером. | 只对手写屏有用。
Edge AI ki | Edge AI off | Edge-KI aus | IA de Edge desactivada | IA d'Edge désactivée | AI w Edge wył. | IA di Edge disattivata | IA do Edge desativada | AI în Edge dezactivat | AI v Edge vyp. | Edge yapay zekâsı kapalı | ИИ в Edge выкл. | AI v Edge vyp. | ШІ в Edge вимк. | 关闭 Edge AI
Nem tölt le több GB-os AI-modellt. | It does not download an AI model of several GB. | Lädt kein mehrere GB großes KI-Modell herunter. | No descarga un modelo de IA de varios GB. | Ne télécharge pas de modèle d'IA de plusieurs Go. | Nie pobiera modelu AI o rozmiarze kilku GB. | Non scarica un modello di IA da vari GB. | Não baixa um modelo de IA de vários GB. | Nu descarcă un model AI de mai mulți GB. | Nestahuje AI model o velikosti několika GB. | Birkaç GB'lık yapay zekâ modeli indirmez. | Не загружает модель ИИ на несколько ГБ. | Nesťahuje model AI s veľkosťou niekoľkých GB. | Не завантажує модель ШІ на кілька ГБ. | 不下载几个 GB 的 AI 模型。
Edge hírek és ajánlások ki | Edge news and recommendations off | Edge-Nachrichten und Empfehlungen aus | Noticias y recomendaciones de Edge desactivadas | Actualités et suggestions d'Edge désactivées | Wiadomości i rekomendacje Edge wył. | Notizie e consigli di Edge disattivati | Notícias e recomendações do Edge desativadas | Știri și recomandări Edge dezactivate | Zprávy a doporučení Edge vyp. | Edge haberleri ve önerileri kapalı | Новости и рекомендации Edge выкл. | Správy a odporúčania Edge vyp. | Новини й рекомендації Edge вимк. | 关闭 Edge 新闻和推荐
Edge telemetria ki | Edge telemetry off | Edge-Telemetrie aus | Telemetría de Edge desactivada | Télémétrie d'Edge désactivée | Telemetria Edge wył. | Telemetria di Edge disattivata | Telemetria do Edge desativada | Telemetria Edge dezactivată | Telemetrie Edge vyp. | Edge telemetrisi kapalı | Телеметрия Edge выкл. | Telemetria Edge vyp. | Телеметрія Edge вимк. | 关闭 Edge 遥测
Chrome AI ki | Chrome AI off | Chrome-KI aus | IA de Chrome desactivada | IA de Chrome désactivée | AI w Chrome wył. | IA di Chrome disattivata | IA do Chrome desativada | AI în Chrome dezactivat | AI v Chrome vyp. | Chrome yapay zekâsı kapalı | ИИ в Chrome выкл. | AI v Chrome vyp. | ШІ в Chrome вимк. | 关闭 Chrome AI
Chrome telemetria ki | Chrome telemetry off | Chrome-Telemetrie aus | Telemetría de Chrome desactivada | Télémétrie de Chrome désactivée | Telemetria Chrome wył. | Telemetria di Chrome disattivata | Telemetria do Chrome desativada | Telemetria Chrome dezactivată | Telemetrie Chrome vyp. | Chrome telemetrisi kapalı | Телеметрия Chrome выкл. | Telemetria Chrome vyp. | Телеметрія Chrome вимк. | 关闭 Chrome 遥测
Firefox telemetria ki | Firefox telemetry off | Firefox-Telemetrie aus | Telemetría de Firefox desactivada | Télémétrie de Firefox désactivée | Telemetria Firefox wył. | Telemetria di Firefox disattivata | Telemetria do Firefox desativada | Telemetria Firefox dezactivată | Telemetrie Firefoxu vyp. | Firefox telemetrisi kapalı | Телеметрия Firefox выкл. | Telemetria Firefoxu vyp. | Телеметрія Firefox вимк. | 关闭 Firefox 遥测
Böngészők ne használják a videokártyát | Browsers do not use the graphics card | Browser nutzen die Grafikkarte nicht | Los navegadores no usan la tarjeta gráfica | Les navigateurs n'utilisent pas la carte graphique | Przeglądarki nie używają karty graficznej | I browser non usano la scheda video | Navegadores não usam a placa de vídeo | Browserele nu folosesc placa video | Prohlížeče nepoužívají grafickou kartu | Tarayıcılar ekran kartını kullanmasın | Браузеры не используют видеокарту | Prehliadače nepoužívajú grafickú kartu | Браузери не використовують відеокарту | 浏览器不使用显卡
Játék mellett futó böngészőnél szabadul fel videomemória. | Frees video memory when a browser runs next to the game. | Gibt Grafikspeicher frei, wenn neben dem Spiel ein Browser läuft. | Libera memoria de vídeo si hay un navegador abierto junto al juego. | Libère de la mémoire vidéo quand un navigateur tourne à côté du jeu. | Zwalnia pamięć wideo, gdy obok gry działa przeglądarka. | Libera memoria video quando un browser è aperto accanto al gioco. | Libera memória de vídeo quando há um navegador aberto junto do jogo. | Eliberează memorie video când rulează un browser lângă joc. | Uvolní grafickou paměť, když vedle hry běží prohlížeč. | Oyunun yanında tarayıcı açıkken görüntü belleği boşalır. | Освобождает видеопамять, когда рядом с игрой открыт браузер. | Uvoľní grafickú pamäť, keď popri hre beží prehliadač. | Звільняє відеопам'ять, коли поруч із грою відкритий браузер. | 玩游戏时开着浏览器也能腾出显存。
A videók jobban terhelik a processzort. | Videos put more load on the CPU. | Videos belasten den Prozessor stärker. | Los vídeos cargan más el procesador. | Les vidéos chargent plus le processeur. | Filmy bardziej obciążają procesor. | I video caricano di più il processore. | Os vídeos pesam mais no processador. | Clipurile încarcă mai mult procesorul. | Videa víc zatěžují procesor. | Videolar işlemciyi daha çok yorar. | Видео сильнее нагружает процессор. | Videá viac zaťažia procesor. | Відео більше навантажує процесор. | 视频会更占用处理器。
Elsőbbség a hálózaton | Network priority | Vorrang im Netzwerk | Prioridad en la red | Priorité sur le réseau | Pierwszeństwo w sieci | Priorità in rete | Prioridade na rede | Prioritate în rețea | Přednost v síti | Ağda öncelik | Приоритет в сети | Prednosť v sieti | Пріоритет у мережі | 网络优先
240 FPS-es korlát | 240 FPS cap | Limit 240 FPS | Límite de 240 FPS | Limite de 240 FPS | Limit 240 FPS | Limite di 240 FPS | Limite de 240 FPS | Limită de 240 FPS | Limit 240 FPS | 240 FPS sınırı | Предел 240 FPS | Limit 240 FPS | Обмеження 240 FPS | 240 FPS 上限
60 helyett. A játék legyen bezárva, amikor módosítod. | Instead of 60. Close the game before changing it. | Statt 60. Das Spiel muss beim Ändern geschlossen sein. | En vez de 60. Cierra el juego antes de cambiarlo. | Au lieu de 60. Ferme le jeu avant de le modifier. | Zamiast 60. Zamknij grę przed zmianą. | Invece di 60. Chiudi il gioco prima di modificare. | Em vez de 60. Feche o jogo antes de mudar. | În loc de 60. Închide jocul înainte să modifici. | Místo 60. Před změnou hru zavři. | 60 yerine. Değiştirmeden önce oyunu kapat. | Вместо 60. Закройте игру перед изменением. | Namiesto 60. Pred zmenou hru zavri. | Замість 60. Закрийте гру перед зміною. | 原为 60。更改前请关闭游戏。
NVIDIA Reflex be | NVIDIA Reflex on | NVIDIA Reflex an | NVIDIA Reflex activado | NVIDIA Reflex activé | NVIDIA Reflex wł. | NVIDIA Reflex attivo | NVIDIA Reflex ativado | NVIDIA Reflex activat | NVIDIA Reflex zap. | NVIDIA Reflex açık | NVIDIA Reflex вкл. | NVIDIA Reflex zap. | NVIDIA Reflex увімк. | 开启 NVIDIA Reflex
Hamarabb ér a képernyőre az egérmozgás. A játék legyen bezárva. | Mouse movement reaches the screen sooner. Close the game first. | Mausbewegungen erreichen den Bildschirm früher. Das Spiel muss geschlossen sein. | El movimiento del ratón llega antes a la pantalla. Cierra el juego. | Le mouvement de souris arrive plus tôt à l'écran. Ferme le jeu. | Ruch myszy szybciej trafia na ekran. Zamknij grę. | Il movimento del mouse arriva prima sullo schermo. Chiudi il gioco. | O movimento do mouse chega antes à tela. Feche o jogo. | Mișcarea mouse-ului ajunge mai repede pe ecran. Închide jocul. | Pohyb myši se dřív dostane na obrazovku. Hru zavři. | Fare hareketi ekrana daha erken ulaşır. Oyunu kapat. | Движение мыши раньше попадает на экран. Закройте игру. | Pohyb myši sa skôr dostane na obrazovku. Hru zavri. | Рух миші швидше потрапляє на екран. Закрийте гру. | 鼠标动作更快显示到屏幕。请先关闭游戏。
Elszabadult háttérprogramok fékezése | Slow down runaway background programs | Ausufernde Hintergrundprogramme bremsen | Frenar programas descontrolados | Freiner les programmes qui s'emballent | Hamowanie rozpędzonych programów w tle | Frena i programmi fuori controllo | Frear programas descontrolados | Frânează programele scăpate de sub control | Brzdění splašených programů na pozadí | Kontrolden çıkan programları frenle | Притормаживать разогнавшиеся программы | Brzdiť splašené programy na pozadí | Гальмувати програми, що розігналися | 压制失控的后台程序
Ami játék közben 15%-nál több processzort visz, háttérbe kerül. | Anything using more than 15% CPU during a game is pushed back. | Was beim Spielen mehr als 15 % CPU nutzt, wird zurückgestellt. | Lo que use más del 15 % de CPU al jugar pasa a segundo plano. | Ce qui prend plus de 15 % du processeur en jeu passe à l'arrière-plan. | Co podczas gry zużywa ponad 15% procesora, trafia na dalszy plan. | Ciò che in gioco usa più del 15% di CPU passa in secondo piano. | O que usar mais de 15% da CPU durante o jogo vai para segundo plano. | Ce folosește peste 15% procesor în joc trece în fundal. | Co při hře bere přes 15 % procesoru, jde do pozadí. | Oyunda işlemcinin %15'inden fazlasını kullanan geri plana alınır. | Всё, что в игре занимает больше 15% процессора, уходит на задний план. | Čo pri hre berie viac než 15 % procesora, ide do pozadia. | Що під час гри бере понад 15% процесора, іде на задній план. | 玩游戏时占用处理器超过 15% 的程序会退到后台。
Memória ürítése, ha fogy | Clear memory when it runs low | Speicher leeren, wenn er knapp wird | Vaciar la memoria cuando falte | Vider la mémoire quand elle manque | Czyść pamięć, gdy jej brakuje | Svuota la memoria quando scarseggia | Esvaziar a memória quando faltar | Golește memoria când se termină | Vyprázdnit paměť, když dochází | Azalınca belleği boşalt | Очищать память, когда её мало | Vyprázdniť pamäť, keď dochádza | Очищати пам'ять, коли її мало | 内存不足时清理
Egy frissítés újraindításra vár | An update is waiting for a restart | Ein Update wartet auf den Neustart | Una actualización espera el reinicio | Une mise à jour attend un redémarrage | Aktualizacja czeka na ponowne uruchomienie | Un aggiornamento attende il riavvio | Uma atualização espera a reinicialização | O actualizare așteaptă repornirea | Aktualizace čeká na restart | Bir güncelleme yeniden başlatma bekliyor | Обновление ждёт перезагрузки | Aktualizácia čaká na reštart | Оновлення чекає на перезавантаження | 有更新等待重启
Addig a háttérben dolgozhat. Indítsd újra a gépet. | Until then it may work in the background. Restart the PC. | Bis dahin kann es im Hintergrund arbeiten. Starte den PC neu. | Hasta entonces puede trabajar en segundo plano. Reinicia el PC. | D'ici là, elle peut travailler en arrière-plan. Redémarre le PC. | Do tego czasu może działać w tle. Uruchom komputer ponownie. | Fino ad allora può lavorare in background. Riavvia il PC. | Até lá ela pode trabalhar em segundo plano. Reinicie o PC. | Până atunci poate lucra în fundal. Repornește PC-ul. | Do té doby může pracovat na pozadí. Restartuj počítač. | O zamana dek arka planda çalışabilir. Bilgisayarı yeniden başlat. | До этого оно может работать в фоне. Перезагрузите компьютер. | Dovtedy môže pracovať na pozadí. Reštartuj počítač. | До того воно може працювати у фоні. Перезавантажте комп'ютер. | 在此之前它可能在后台工作。请重启电脑。
Be van kapcsolva az SMBv1 | SMBv1 is turned on | SMBv1 ist eingeschaltet | SMBv1 está activado | SMBv1 est activé | SMBv1 jest włączony | SMBv1 è attivo | O SMBv1 está ligado | SMBv1 este activ | SMBv1 je zapnuté | SMBv1 açık | Включён SMBv1 | SMBv1 je zapnuté | Увімкнено SMBv1 | SMBv1 已开启
Elavult és támadható. A Windows-szolgáltatások közt kapcsolható ki. | Outdated and open to attack. Turn it off under Windows features. | Veraltet und angreifbar. Unter Windows-Features abschaltbar. | Anticuado y atacable. Se desactiva en las características de Windows. | Dépassé et attaquable. Se désactive dans les fonctionnalités de Windows. | Przestarzały i podatny na atak. Wyłączysz go w funkcjach Windows. | Superato e attaccabile. Si disattiva tra le funzionalità di Windows. | Ultrapassado e atacável. Desligue nos recursos do Windows. | Depășit și poate fi atacat. Se oprește din funcțiile Windows. | Zastaralé a zneužitelné. Vypneš ho ve funkcích Windows. | Eskimiş ve saldırıya açık. Windows özelliklerinden kapatılır. | Устарел и уязвим. Отключается в компонентах Windows. | Zastarané a zneužiteľné. Vypneš ho vo funkciách Windows. | Застарілий і вразливий. Вимикається в компонентах Windows. | 过时且可被攻击。可在 Windows 功能中关闭。
Energiatakarékos séma fut | A power saver plan is active | Ein Energiesparplan ist aktiv | Hay un plan de ahorro de energía activo | Un mode économie d'énergie est actif | Działa plan oszczędzania energii | È attiva una combinazione a risparmio energetico | Um plano de economia de energia está ativo | Rulează un plan de economisire a energiei | Běží úsporný režim napájení | Güç tasarrufu planı etkin | Работает экономичная схема питания | Beží úsporný plán napájania | Діє ощадна схема живлення | 正在使用节能电源计划
Visszafogja a processzort. Válassz kiegyensúlyozottat vagy erősebbet. | It holds the CPU back. Choose a balanced or stronger plan. | Er bremst den Prozessor. Wähle einen ausgewogenen oder stärkeren. | Frena el procesador. Elige uno equilibrado o más potente. | Il bride le processeur. Choisis un mode équilibré ou plus puissant. | Hamuje procesor. Wybierz zrównoważony lub mocniejszy. | Frena il processore. Scegline una bilanciata o più potente. | Ele freia o processador. Escolha um equilibrado ou mais forte. | Frânează procesorul. Alege unul echilibrat sau mai puternic. | Brzdí procesor. Zvol vyvážený nebo výkonnější. | İşlemciyi frenler. Dengeli veya daha güçlü bir plan seç. | Она сдерживает процессор. Выберите сбалансированную или мощнее. | Brzdí procesor. Zvoľ vyvážený alebo výkonnejší. | Вона стримує процесор. Виберіть збалансовану або потужнішу. | 它会限制处理器。请选择均衡或更强的计划。
A Resizable BAR ki van kapcsolva | Resizable BAR is off | Resizable BAR ist aus | Resizable BAR está desactivado | Resizable BAR est désactivé | Resizable BAR jest wyłączony | Resizable BAR è disattivato | O Resizable BAR está desligado | Resizable BAR este oprit | Resizable BAR je vypnutý | Resizable BAR kapalı | Resizable BAR выключен | Resizable BAR je vypnutý | Resizable BAR вимкнено | Resizable BAR 已关闭
A BIOS oldalon látod, mit kell átállítani hozzá. | The BIOS page shows what to change for it. | Die Seite BIOS zeigt, was dafür umzustellen ist. | En la página BIOS ves qué hay que cambiar. | La page BIOS montre ce qu'il faut changer. | Na stronie BIOS zobaczysz, co trzeba zmienić. | La pagina BIOS mostra cosa cambiare. | A página BIOS mostra o que mudar. | Pagina BIOS arată ce trebuie schimbat. | Na stránce BIOS uvidíš, co je potřeba změnit. | Neyi değiştirmen gerektiğini BIOS sayfasında görürsün. | На странице BIOS видно, что для него изменить. | Na stránke BIOS vidíš, čo treba zmeniť. | На сторінці BIOS видно, що для нього змінити. | BIOS 页面会显示需要更改什么。
A Resizable BAR működik | Resizable BAR works | Resizable BAR funktioniert | Resizable BAR funciona | Resizable BAR fonctionne | Resizable BAR działa | Resizable BAR funziona | O Resizable BAR funciona | Resizable BAR funcționează | Resizable BAR funguje | Resizable BAR çalışıyor | Resizable BAR работает | Resizable BAR funguje | Resizable BAR працює | Resizable BAR 正常工作
A gép {n} napja nem indult újra | The PC has not restarted for {n} days | Der PC wurde seit {n} Tagen nicht neu gestartet | El PC lleva {n} días sin reiniciarse | Le PC n'a pas redémarré depuis {n} jours | Komputer nie był uruchamiany ponownie od {n} dni | Il PC non viene riavviato da {n} giorni | O PC não é reiniciado há {n} dias | PC-ul nu a fost repornit de {n} zile | Počítač se nerestartoval {n} dní | Bilgisayar {n} gündür yeniden başlatılmadı | Компьютер не перезагружали {n} дн. | Počítač sa nereštartoval {n} dní | Комп'ютер не перезавантажували {n} дн. | 电脑已有 {n} 天没有重启
Játék előtt érdemes újraindítani. | Worth restarting before you play. | Vor dem Spielen lohnt sich ein Neustart. | Conviene reiniciar antes de jugar. | Mieux vaut redémarrer avant de jouer. | Przed grą warto uruchomić go ponownie. | Conviene riavviare prima di giocare. | Vale a pena reiniciar antes de jogar. | Merită repornit înainte de joc. | Před hrou se vyplatí restart. | Oyundan önce yeniden başlatmaya değer. | Перед игрой стоит перезагрузить. | Pred hrou sa oplatí reštart. | Перед грою варто перезавантажити. | 玩游戏前建议重启。
Teljesítménykorlát | Power limit | Leistungslimit | Límite de potencia | Limite de puissance | Limit mocy | Limite di potenza | Limite de energia | Limită de putere | Limit výkonu | Güç sınırı | Предел мощности | Limit výkonu | Обмеження потужності | 功耗上限
Tápellátás | Power supply | Stromversorgung | Alimentación | Alimentation | Zasilanie | Alimentazione | Alimentação | Alimentare | Napájení | Güç kaynağı | Питание | Napájanie | Живлення | 供电
Hőmérséklet | Temperature | Temperatur | Temperatura | Température | Temperatura | Temperatura | Temperatura | Temperatură | Teplota | Sıcaklık | Температура | Teplota | Температура | 温度
Hardveres fék | Hardware brake | Hardwarebremse | Freno de hardware | Frein matériel | Hamulec sprzętowy | Freno hardware | Freio de hardware | Frână hardware | Hardwarová brzda | Donanım freni | Аппаратное ограничение | Hardvérová brzda | Апаратне гальмо | 硬件限制
Nincs terhelés | No load | Keine Last | Sin carga | Aucune charge | Brak obciążenia | Nessun carico | Sem carga | Fără sarcină | Bez zátěže | Yük yok | Нет нагрузки | Bez záťaže | Немає навантаження | 无负载
Ezt az értéket a kártya nem engedi. | The card does not allow this value. | Diesen Wert lässt die Karte nicht zu. | La tarjeta no permite este valor. | La carte n'accepte pas cette valeur. | Karta nie pozwala na tę wartość. | La scheda non consente questo valore. | A placa não permite este valor. | Placa nu permite această valoare. | Tuto hodnotu karta nedovolí. | Kart bu değere izin vermiyor. | Карта не допускает это значение. | Túto hodnotu karta nedovolí. | Карта не дозволяє це значення. | 显卡不允许此数值。
A driver nem engedte a módosítást (kód: {k}). | The driver did not allow the change (code: {k}). | Der Treiber hat die Änderung nicht zugelassen (Code: {k}). | El controlador no permitió el cambio (código: {k}). | Le pilote a refusé la modification (code : {k}). | Sterownik nie pozwolił na zmianę (kod: {k}). | Il driver non ha consentito la modifica (codice: {k}). | O driver não permitiu a mudança (código: {k}). | Driverul nu a permis modificarea (cod: {k}). | Ovladač změnu nepovolil (kód: {k}). | Sürücü değişikliğe izin vermedi (kod: {k}). | Драйвер не разрешил изменение (код: {k}). | Ovládač zmenu nepovolil (kód: {k}). | Драйвер не дозволив зміну (код: {k}). | 驱动不允许此更改（代码：{k}）。
Játssz tovább. Még {n} másodperc. | Keep playing. {n} seconds left. | Spiel weiter. Noch {n} Sekunden. | Sigue jugando. Quedan {n} segundos. | Continue à jouer. Encore {n} secondes. | Graj dalej. Jeszcze {n} s. | Continua a giocare. Ancora {n} secondi. | Continue jogando. Faltam {n} segundos. | Joacă mai departe. Încă {n} secunde. | Hraj dál. Ještě {n} s. | Oynamaya devam et. {n} saniye kaldı. | Играйте дальше. Ещё {n} с. | Hraj ďalej. Ešte {n} s. | Грайте далі. Ще {n} с. | 请继续玩，还剩 {n} 秒。
Memóriateszt | Memory test | Speichertest | Prueba de memoria | Test de mémoire | Test pamięci | Test della memoria | Teste de memória | Test de memorie | Test paměti | Bellek testi | Тест памяти | Test pamäte | Тест пам'яті | 内存测试
Memóriateszt: {n}% | Memory test: {n}% | Speichertest: {n}% | Prueba de memoria: {n}% | Test de mémoire : {n}% | Test pamięci: {n}% | Test della memoria: {n}% | Teste de memória: {n}% | Test de memorie: {n}% | Test paměti: {n}% | Bellek testi: %{n} | Тест памяти: {n}% | Test pamäte: {n}% | Тест пам'яті: {n}% | 内存测试：{n}%
Ne indíts most semmit. Még {n} másodperc. | Do not start anything now. {n} seconds left. | Starte jetzt nichts. Noch {n} Sekunden. | No inicies nada ahora. Quedan {n} segundos. | Ne lance rien maintenant. Encore {n} secondes. | Nic teraz nie uruchamiaj. Jeszcze {n} s. | Non avviare nulla ora. Ancora {n} secondi. | Não abra nada agora. Faltam {n} segundos. | Nu porni nimic acum. Încă {n} secunde. | Teď nic nespouštěj. Ještě {n} s. | Şimdi hiçbir şey başlatma. {n} saniye kaldı. | Сейчас ничего не запускайте. Ещё {n} с. | Teraz nič nespúšťaj. Ešte {n} s. | Зараз нічого не запускайте. Ще {n} с. | 现在不要启动任何程序，还剩 {n} 秒。
Több FPS | More FPS | Mehr FPS | Más FPS | Plus de FPS | Więcej FPS | Più FPS | Mais FPS | Mai multe FPS | Více FPS | Daha çok FPS | Больше FPS | Viac FPS | Більше FPS | 更多 FPS
Méréssel próbáld ki | Try it and measure | Mit Messung ausprobieren | Pruébalo midiendo | À essayer avec une mesure | Sprawdź pomiarem | Prova e misura | Teste medindo | Încearcă și măsoară | Vyzkoušej s měřením | Ölçerek dene | Проверьте измерением | Vyskúšaj s meraním | Перевірте вимірюванням | 通过测试来尝试
A memória a dobozán lévő sebességen jár. Most {a} MT/s. | The memory runs at the speed on its box. Now {a} MT/s. | Der Speicher läuft mit dem Tempo auf der Packung. Jetzt {a} MT/s. | La memoria va a la velocidad de su caja. Ahora {a} MT/s. | La mémoire tourne à la vitesse indiquée sur sa boîte. Actuellement {a} MT/s. | Pamięć działa z prędkością z opakowania. Teraz {a} MT/s. | La memoria va alla velocità indicata sulla scatola. Ora {a} MT/s. | A memória roda na velocidade da caixa. Agora {a} MT/s. | Memoria merge la viteza de pe cutie. Acum {a} MT/s. | Paměť běží rychlostí z krabičky. Teď {a} MT/s. | Bellek kutusunda yazan hızda çalışır. Şimdi {a} MT/s. | Память работает на скорости с упаковки. Сейчас {a} МТ/с. | Pamäť beží rýchlosťou z krabičky. Teraz {a} MT/s. | Пам'ять працює на швидкості з коробки. Зараз {a} МТ/с. | 内存按包装上的速度运行。当前 {a} MT/s。
A memória a dobozán lévő sebességen jár. | The memory runs at the speed on its box. | Der Speicher läuft mit dem Tempo auf der Packung. | La memoria va a la velocidad de su caja. | La mémoire tourne à la vitesse indiquée sur sa boîte. | Pamięć działa z prędkością z opakowania. | La memoria va alla velocità indicata sulla scatola. | A memória roda na velocidade da caixa. | Memoria merge la viteza de pe cutie. | Paměť běží rychlostí z krabičky. | Bellek kutusunda yazan hızda çalışır. | Память работает на скорости с упаковки. | Pamäť beží rýchlosťou z krabičky. | Пам'ять працює на швидкості з коробки. | 内存按包装上的速度运行。
A Resizable BAR-hoz kell. | Needed for Resizable BAR. | Nötig für Resizable BAR. | Necesario para Resizable BAR. | Nécessaire pour Resizable BAR. | Potrzebne do Resizable BAR. | Serve per Resizable BAR. | Necessário para o Resizable BAR. | Necesar pentru Resizable BAR. | Potřebné pro Resizable BAR. | Resizable BAR için gerekir. | Нужно для Resizable BAR. | Treba pre Resizable BAR. | Потрібно для Resizable BAR. | Resizable BAR 需要它。
A processzor egyben látja a videomemóriát. Néhány játékban 5–10% FPS. | The CPU sees all video memory at once. 5–10% FPS in some games. | Der Prozessor sieht den ganzen Grafikspeicher. In manchen Spielen 5–10 % FPS. | El procesador ve toda la memoria de vídeo. 5–10 % de FPS en algunos juegos. | Le processeur voit toute la mémoire vidéo. 5 à 10 % de FPS dans certains jeux. | Procesor widzi całą pamięć wideo. W niektórych grach 5–10% FPS. | Il processore vede tutta la memoria video. 5–10% di FPS in alcuni giochi. | O processador vê toda a memória de vídeo. 5–10% de FPS em alguns jogos. | Procesorul vede toată memoria video. 5–10% FPS în unele jocuri. | Procesor vidí celou grafickou paměť. V některých hrách 5–10 % FPS. | İşlemci tüm görüntü belleğini görür. Bazı oyunlarda %5–10 FPS. | Процессор видит всю видеопамять сразу. В некоторых играх 5–10% FPS. | Procesor vidí celú grafickú pamäť. V niektorých hrách 5–10 % FPS. | Процесор бачить усю відеопам'ять. У деяких іграх 5–10% FPS. | 处理器可一次访问全部显存。部分游戏提升 5–10% FPS。
A Resizable BAR és a Secure Boot csak nélküle működik. | Resizable BAR and Secure Boot only work without it. | Resizable BAR und Secure Boot gehen nur ohne. | Resizable BAR y Secure Boot solo funcionan sin él. | Resizable BAR et Secure Boot ne marchent que sans lui. | Resizable BAR i Secure Boot działają tylko bez niego. | Resizable BAR e Secure Boot funzionano solo senza. | Resizable BAR e Secure Boot só funcionam sem ele. | Resizable BAR și Secure Boot merg doar fără el. | Resizable BAR a Secure Boot fungují jen bez něj. | Resizable BAR ve Secure Boot yalnızca onsuz çalışır. | Resizable BAR и Secure Boot работают только без него. | Resizable BAR a Secure Boot fungujú len bez neho. | Resizable BAR і Secure Boot працюють лише без нього. | 只有关闭它，Resizable BAR 和 Secure Boot 才能工作。
A processzor magasabb órajelre mehet, ha hűvös. | The CPU can clock higher when it is cool. | Der Prozessor darf höher takten, wenn er kühl ist. | El procesador puede subir más si está fresco. | Le processeur peut monter plus haut s'il est frais. | Chłodny procesor może działać szybciej. | Il processore può salire di clock se è fresco. | O processador pode subir mais o clock se estiver frio. | Procesorul poate urca mai sus dacă e rece. | Chladný procesor může jít na vyšší takt. | İşlemci serinse daha yüksek hıza çıkabilir. | Холодный процессор может работать на большей частоте. | Chladný procesor môže ísť na vyšší takt. | Холодний процесор може працювати на вищій частоті. | 温度低时处理器可以跑得更快。
A videokártya és az SSD nem alszik el félúton. | The graphics card and the SSD do not doze off halfway. | Grafikkarte und SSD schlafen nicht zwischendurch ein. | La tarjeta gráfica y el SSD no se duermen a medias. | La carte graphique et le SSD ne s'endorment pas en route. | Karta graficzna i SSD nie przysypiają w trakcie. | Scheda video e SSD non si addormentano a metà. | A placa de vídeo e o SSD não cochilam no meio do caminho. | Placa video și SSD-ul nu ațipesc pe parcurs. | Grafická karta a SSD v půli cesty neusnou. | Ekran kartı ve SSD yarı yolda uyumaz. | Видеокарта и SSD не засыпают на полпути. | Grafická karta a SSD na polceste nezaspia. | Відеокарта й SSD не засинають на півдорозі. | 显卡和 SSD 不会中途打盹。
Egyenletesebb órajel. | A steadier clock. | Gleichmäßigerer Takt. | Reloj más estable. | Horloge plus régulière. | Równiejszy zegar. | Clock più regolare. | Clock mais estável. | Ceas mai constant. | Rovnoměrnější takt. | Daha düzenli saat hızı. | Ровнее частота. | Rovnomernejší takt. | Рівніша частота. | 频率更平稳。
Teljesítményre nem hat, de a Valorant és a Battlefield 6 megköveteli. | No effect on performance, but Valorant and Battlefield 6 require it. | Keine Wirkung auf die Leistung, aber Valorant und Battlefield 6 verlangen es. | No afecta al rendimiento, pero Valorant y Battlefield 6 lo exigen. | Sans effet sur les performances, mais Valorant et Battlefield 6 l'exigent. | Nie wpływa na wydajność, ale wymagają go Valorant i Battlefield 6. | Non incide sulle prestazioni, ma Valorant e Battlefield 6 lo richiedono. | Não afeta o desempenho, mas Valorant e Battlefield 6 exigem. | Nu afectează performanța, dar Valorant și Battlefield 6 îl cer. | Na výkon nemá vliv, ale Valorant a Battlefield 6 ho vyžadují. | Performansı etkilemez, ama Valorant ve Battlefield 6 ister. | На скорость не влияет, но Valorant и Battlefield 6 его требуют. | Na výkon nemá vplyv, ale Valorant a Battlefield 6 ho vyžadujú. | На швидкість не впливає, але Valorant і Battlefield 6 його вимагають. | 不影响性能，但 Valorant 和 Battlefield 6 要求开启。
Így kerül a játék a nagy gyorsítótáras magokra. | This is how the game gets onto the cores with the large cache. | So kommt das Spiel auf die Kerne mit dem großen Cache. | Así el juego va a los núcleos con la caché grande. | C'est ainsi que le jeu va sur les cœurs au grand cache. | Tak gra trafia na rdzenie z dużą pamięcią podręczną. | Così il gioco va sui core con la cache grande. | Assim o jogo vai para os núcleos com o cache grande. | Așa ajunge jocul pe nucleele cu cache mare. | Tak se hra dostane na jádra s velkou mezipamětí. | Oyun büyük önbellekli çekirdeklere böyle geçer. | Так игра попадает на ядра с большим кэшем. | Takto sa hra dostane na jadrá s veľkou vyrovnávacou pamäťou. | Так гра потрапляє на ядра з великим кешем. | 这样游戏会运行在大缓存的核心上。
Kisebb ingadozás, de melegebb gép üresjáratban. | Less fluctuation, but a warmer PC when idle. | Weniger Schwankung, aber wärmerer PC im Leerlauf. | Menos variación, pero el PC se calienta más en reposo. | Moins de variations, mais un PC plus chaud au repos. | Mniejsze wahania, ale cieplejszy komputer w spoczynku. | Meno oscillazioni, ma PC più caldo a riposo. | Menos oscilação, mas o PC esquenta mais parado. | Variații mai mici, dar PC mai cald în repaus. | Menší výkyvy, ale teplejší počítač v klidu. | Daha az dalgalanma, ama boştayken daha sıcak bilgisayar. | Меньше колебаний, но в простое компьютер теплее. | Menšie kolísanie, no v pokoji teplejší počítač. | Менші коливання, але тепліший комп'ютер у спокої. | 波动更小，但空闲时电脑更热。
Néhány játékban gyorsabb nélküle, a legtöbben lassabb. | Some games are faster without it, most are slower. | In manchen Spielen ohne schneller, in den meisten langsamer. | Algunos juegos van más rápido sin él, la mayoría más lento. | Quelques jeux vont plus vite sans, la plupart plus lentement. | Kilka gier działa bez tego szybciej, większość wolniej. | Alcuni giochi sono più veloci senza, la maggior parte più lenti. | Alguns jogos ficam mais rápidos sem ele, a maioria mais lenta. | Câteva jocuri merg mai repede fără el, majoritatea mai încet. | Pár her je bez něj rychlejších, většina pomalejší. | Bazı oyunlar onsuz daha hızlı, çoğu daha yavaş. | Некоторые игры без него быстрее, большинство медленнее. | Pár hier je bez neho rýchlejších, väčšina pomalšia. | Деякі ігри без нього швидші, більшість повільніші. | 少数游戏关闭后更快，多数更慢。
Meredekebb görbe | Steeper curve | Steilere Kurve | Curva más pronunciada | Courbe plus raide | Bardziej stroma krzywa | Curva più ripida | Curva mais íngreme | Curbă mai abruptă | Strmější křivka | Daha dik eğri | Более крутая кривая | Strmšia krivka | Крутіша крива | 更陡的曲线
Hűvösebb gép, magasabb órajel, több zaj. | Cooler PC, higher clocks, more noise. | Kühlerer PC, höherer Takt, mehr Lärm. | PC más fresco, reloj más alto, más ruido. | PC plus frais, fréquences plus hautes, plus de bruit. | Chłodniejszy komputer, wyższy zegar, więcej hałasu. | PC più fresco, clock più alto, più rumore. | PC mais frio, clock mais alto, mais barulho. | PC mai rece, frecvență mai mare, mai mult zgomot. | Chladnější počítač, vyšší takt, víc hluku. | Daha serin bilgisayar, daha yüksek hız, daha çok gürültü. | Прохладнее, выше частота, больше шума. | Chladnejší počítač, vyšší takt, viac hluku. | Прохолодніше, вища частота, більше шуму. | 温度更低，频率更高，噪音更大。
Csak akkor, ha egy régi játék rosszul osztja el a magokat. | Only if an old game spreads its work badly across the cores. | Nur wenn ein altes Spiel die Kerne schlecht nutzt. | Solo si un juego antiguo reparte mal los núcleos. | Seulement si un vieux jeu répartit mal son travail entre les cœurs. | Tylko gdy stara gra źle rozkłada pracę na rdzenie. | Solo se un vecchio gioco distribuisce male il lavoro sui core. | Só se um jogo antigo distribuir mal os núcleos. | Doar dacă un joc vechi împarte prost lucrul pe nuclee. | Jen když stará hra špatně rozděluje práci mezi jádra. | Yalnızca eski bir oyun çekirdekleri kötü kullanıyorsa. | Только если старая игра плохо распределяет работу по ядрам. | Len ak stará hra zle delí prácu medzi jadrá. | Лише якщо стара гра погано ділить роботу між ядрами. | 仅当旧游戏不能合理分配核心时使用。
Videóvágó | Video editor | Videoschnitt | Editor de vídeo | Montage vidéo | Edytor wideo | Editor video | Editor de vídeo | Editor video | Střih videa | Video düzenleyici | Видеоредактор | Strih videa | Відеоредактор | 视频编辑
Hírek | News | Nachrichten | Noticias | Actualités | Wiadomości | Notizie | Notícias | Știri | Zprávy | Haberler | Новости | Správy | Новини | 新闻
Időjárás | Weather | Wetter | El tiempo | Météo | Pogoda | Meteo | Clima | Vreme | Počasí | Hava Durumu | Погода | Počasie | Погода | 天气
Bing keresés | Bing search | Bing-Suche | Búsqueda de Bing | Recherche Bing | Wyszukiwanie Bing | Ricerca Bing | Busca do Bing | Căutare Bing | Hledání Bing | Bing araması | Поиск Bing | Hľadanie Bing | Пошук Bing | Bing 搜索
Segítség kérése | Get help | Hilfe anfordern | Obtener ayuda | Obtenir de l'aide | Uzyskaj pomoc | Richiedi assistenza | Obter ajuda | Obține ajutor | Získat pomoc | Yardım Al | Техническая поддержка | Získať pomoc | Отримати допомогу | 获取帮助
Tippek | Tips | Tipps | Sugerencias | Astuces | Porady | Suggerimenti | Dicas | Sfaturi | Tipy | İpuçları | Советы | Tipy | Поради | 提示
Az Office programok maradnak | The Office programs stay | Die Office-Programme bleiben | Los programas de Office se quedan | Les programmes Office restent | Programy Office zostają | I programmi Office restano | Os programas do Office ficam | Programele Office rămân | Programy Office zůstanou | Office programları kalır | Программы Office остаются | Programy Office ostanú | Програми Office лишаються | Office 程序会保留
Kapcsolatok | People | Kontakte | Contactos | Contacts | Kontakty | Contatti | Contatos | Persoane | Lidé | Kişiler | Люди | Ľudia | Люди | 人脉
Teendőlista | To-do list | Aufgabenliste | Lista de tareas | Liste de tâches | Lista zadań | Elenco attività | Lista de tarefas | Listă de sarcini | Seznam úkolů | Yapılacaklar listesi | Список дел | Zoznam úloh | Список справ | 待办清单
Automatizáló | Automation | Automatisierung | Automatización | Automatisation | Automatyzacja | Automazione | Automação | Automatizare | Automatizace | Otomasyon | Автоматизация | Automatizácia | Автоматизація | 自动化
Térképek | Maps | Karten | Mapas | Cartes | Mapy | Mappe | Mapas | Hărți | Mapy | Haritalar | Карты | Mapy | Карти | 地图
Telefonkapcsolat | Phone Link | Smartphone-Link | Enlace Móvil | Mobile connecté | Łącze z telefonem | Collegamento al telefono | Vincular ao Celular | Legătură telefonică | Propojení s telefonem | Telefon Bağlantısı | Связь с телефоном | Prepojenie s telefónom | Зв'язок із телефоном | 手机连接
Telefon összekötése a géppel | Connects your phone to the PC | Verbindet dein Handy mit dem PC | Conecta tu teléfono con el PC | Relie ton téléphone au PC | Łączy telefon z komputerem | Collega il telefono al PC | Conecta o celular ao PC | Conectează telefonul la PC | Spojí telefon s počítačem | Telefonunu bilgisayara bağlar | Связывает телефон с компьютером | Spojí telefón s počítačom | З'єднує телефон із комп'ютером | 把手机连接到电脑
Médialejátszó | Media Player | Medienwiedergabe | Reproductor multimedia | Lecteur multimédia | Odtwarzacz multimedialny | Lettore multimediale | Reprodutor multimídia | Player media | Přehrávač médií | Medya Oynatıcı | Медиаплеер | Prehrávač médií | Медіапрогравач | 媒体播放器
Zene és videó lejátszása | Plays music and video | Spielt Musik und Videos ab | Reproduce música y vídeo | Lit la musique et les vidéos | Odtwarza muzykę i wideo | Riproduce musica e video | Toca música e vídeo | Redă muzică și video | Přehrává hudbu a video | Müzik ve video oynatır | Воспроизводит музыку и видео | Prehráva hudbu a video | Відтворює музику та відео | 播放音乐和视频
Filmek és TV | Movies & TV | Filme & TV | Películas y TV | Films et TV | Filmy i TV | Film e TV | Filmes e TV | Filme și TV | Filmy a TV | Filmler ve TV | Кино и ТВ | Filmy a TV | Кіно й ТБ | 电影和电视
Vegyes valóság portál | Mixed Reality Portal | Mixed Reality-Portal | Portal de realidad mixta | Portail de réalité mixte | Portal rzeczywistości mieszanej | Portale realtà mista | Portal de realidade misturada | Portal realitate mixtă | Portál smíšené reality | Karma Gerçeklik Portalı | Портал смешанной реальности | Portál zmiešanej reality | Портал змішаної реальності | 混合现实门户
Cetlik | Sticky Notes | Kurznotizen | Notas rápidas | Pense-bêtes | Karteczki | Memo | Notas autoadesivas | Notițe | Rychlé poznámky | Yapışkan Notlar | Записки | Rýchle poznámky | Нотатки | 便笺
A cetlijeid is | Your notes too | Auch deine Notizen | También tus notas | Tes notes aussi | Twoje notatki też | Anche le tue note | Suas notas também | Și notițele tale | I tvoje poznámky | Notların da | И ваши записки | Aj tvoje poznámky | Ваші нотатки теж | 你的便笺也会删除
Outlook (új) | Outlook (new) | Outlook (neu) | Outlook (nuevo) | Outlook (nouveau) | Outlook (nowy) | Outlook (nuovo) | Outlook (novo) | Outlook (nou) | Outlook (nový) | Outlook (yeni) | Outlook (новый) | Outlook (nový) | Outlook (новий) | Outlook（新）
Levelezés | Email | E-Mail | Correo | E-mail | Poczta | Posta | E-mail | E-mail | Pošta | E-posta | Почта | Pošta | Пошта | 邮件
Posta és Naptár | Mail and Calendar | Mail und Kalender | Correo y Calendario | Courrier et calendrier | Poczta i Kalendarz | Posta e Calendario | Email e Calendário | Poștă și Calendar | Pošta a Kalendář | Posta ve Takvim | Почта и Календарь | Pošta a Kalendár | Пошта й Календар | 邮件和日历
Gyorssegély | Quick Assist | Remotehilfe | Asistencia rápida | Assistance rapide | Szybka pomoc | Assistenza rapida | Assistência rápida | Asistență rapidă | Rychlá pomoc | Hızlı Yardım | Быстрая помощь | Rýchla pomoc | Швидка допомога | 快速助手
Távoli segítség | Remote help | Hilfe aus der Ferne | Ayuda remota | Aide à distance | Pomoc zdalna | Aiuto remoto | Ajuda remota | Ajutor la distanță | Pomoc na dálku | Uzaktan yardım | Удалённая помощь | Pomoc na diaľku | Віддалена допомога | 远程协助
Óra | Clock | Uhr | Reloj | Horloge | Zegar | Orologio | Relógio | Ceas | Hodiny | Saat | Часы | Hodiny | Годинник | 时钟
Ébresztő és időzítő | Alarm and timer | Wecker und Timer | Alarma y temporizador | Alarme et minuteur | Alarm i minutnik | Sveglia e timer | Alarme e timer | Alarmă și cronometru | Budík a časovač | Alarm ve zamanlayıcı | Будильник и таймер | Budík a časovač | Будильник і таймер | 闹钟和计时器
Hangrögzítő | Sound Recorder | Audiorekorder | Grabadora de sonido | Enregistreur vocal | Rejestrator dźwięku | Registratore di suoni | Gravador de som | Înregistrator de sunet | Záznam zvuku | Ses Kaydedici | Звукозапись | Záznam zvuku | Диктофон | 录音机
Start-ajánlások | Start suggestions | Start-Empfehlungen | Sugerencias de Inicio | Suggestions de Démarrer | Sugestie w Start | Consigli di Start | Sugestões do Iniciar | Recomandări Start | Návrhy ve Startu | Başlat önerileri | Рекомендации в Пуске | Návrhy v Štarte | Поради в «Пуску» | “开始”推荐
Felvétel és a Win+G | Recording and Win+G | Aufnahme und Win+G | Grabación y Win+G | Enregistrement et Win+G | Nagrywanie i Win+G | Registrazione e Win+G | Gravação e Win+G | Înregistrare și Win+G | Nahrávání a Win+G | Kayıt ve Win+G | Запись и Win+G | Nahrávanie a Win+G | Запис і Win+G | 录制和 Win+G
Nem sikerült eltávolítani: {n} | Could not remove: {n} | Konnte nicht entfernt werden: {n} | No se pudo quitar: {n} | Suppression impossible : {n} | Nie udało się usunąć: {n} | Impossibile rimuovere: {n} | Não foi possível remover: {n} | Nu s-a putut elimina: {n} | Nepodařilo se odebrat: {n} | Kaldırılamadı: {n} | Не удалось удалить: {n} | Nepodarilo sa odstrániť: {n} | Не вдалося видалити: {n} | 无法移除：{n}
Párizs | Paris | Paris | París | Paris | Paryż | Parigi | Paris | Paris | Paříž | Paris | Париж | Paríž | Париж | 巴黎
Milánó | Milan | Mailand | Milán | Milan | Mediolan | Milano | Milão | Milano | Milán | Milano | Милан | Miláno | Мілан | 米兰
Bahrein | Bahrain | Bahrain | Baréin | Bahreïn | Bahrajn | Bahrein | Bahrein | Bahrain | Bahrajn | Bahreyn | Бахрейн | Bahrajn | Бахрейн | 巴林
Szingapúr | Singapore | Singapur | Singapur | Singapour | Singapur | Singapore | Singapura | Singapore | Singapur | Singapur | Сингапур | Singapur | Сінгапур | 新加坡
Tokió | Tokyo | Tokio | Tokio | Tokyo | Tokio | Tokyo | Tóquio | Tokyo | Tokio | Tokyo | Токио | Tokio | Токіо | 东京
{n} perc | {n} min | {n} Min. | {n} min | {n} min | {n} min | {n} min | {n} min | {n} min | {n} min | {n} dk | {n} мин | {n} min | {n} хв | {n} 分钟
Alkalmazások | Apps | Apps | Aplicaciones | Applications | Aplikacje | Applicazioni | Aplicativos | Aplicații | Aplikace | Uygulamalar | Приложения | Aplikácie | Застосунки | 应用
Következő lépés | Next step | Nächster Schritt | Siguiente paso | Étape suivante | Następny krok | Passo successivo | Próximo passo | Pasul următor | Další krok | Sonraki adım | Следующий шаг | Ďalší krok | Наступний крок | 下一步
{n} módosítás | {n} changes | {n} Änderungen | {n} cambios | {n} modifications | {n} zmian | {n} modifiche | {n} mudanças | {n} modificări | Změny: {n} | {n} değişiklik | Изменений: {n} | Zmeny: {n} | Змін: {n} | {n} 项更改
Kész | Done | Fertig | Listo | Terminé | Gotowe | Fatto | Pronto | Gata | Hotovo | Tamam | Готово | Hotovo | Готово | 完成
Késleltetésteszt | Latency test | Latenztest | Prueba de latencia | Test de latence | Test opóźnień | Test di latenza | Teste de latência | Test de latență | Test latence | Gecikme testi | Тест задержки | Test oneskorenia | Тест затримки | 延迟测试
Késleltetés mérése | Test latency | Latenz messen | Medir latencia | Mesurer la latence | Zmierz opóźnienie | Misura la latenza | Medir latência | Măsoară latența | Změřit latenci | Gecikmeyi ölç | Измерить задержку | Zmerať oneskorenie | Виміряти затримку | 测试延迟
A driverek rendben vannak. | The drivers are fine. | Die Treiber sind in Ordnung. | Los controladores están bien. | Les pilotes vont bien. | Sterowniki są w porządku. | I driver sono a posto. | Os drivers estão bem. | Driverele sunt în regulă. | Ovladače jsou v pořádku. | Sürücüler iyi durumda. | С драйверами всё в порядке. | Ovládače sú v poriadku. | З драйверами все гаразд. | 驱动状态良好。
A {i}. szálon {n}% driveridő van. Frissítsd a videokártya, a hálókártya és a hang driverét. | Thread {i} spends {n}% on drivers. Update the graphics, network and sound drivers. | Thread {i} hat {n}% Treiberzeit. Aktualisiere Grafik-, Netzwerk- und Soundtreiber. | El hilo {i} dedica un {n}% a controladores. Actualiza los de gráficos, red y sonido. | Le thread {i} passe {n}% de son temps sur les pilotes. Mets à jour ceux de la carte graphique, du réseau et du son. | Wątek {i} poświęca {n}% na sterowniki. Zaktualizuj sterowniki grafiki, sieci i dźwięku. | Il thread {i} dedica il {n}% ai driver. Aggiorna i driver di grafica, rete e audio. | A thread {i} gasta {n}% com drivers. Atualize os drivers de vídeo, rede e som. | Firul {i} petrece {n}% cu drivere. Actualizează driverele video, de rețea și de sunet. | Vlákno {i} tráví {n}% ovladači. Aktualizuj ovladače grafiky, sítě a zvuku. | {i}. iş parçacığında sürücü süresi %{n}. Ekran kartı, ağ ve ses sürücülerini güncelle. | Поток {i} тратит {n}% на драйверы. Обновите драйверы видеокарты, сети и звука. | Vlákno {i} trávi {n}% ovládačmi. Aktualizuj ovládače grafiky, siete a zvuku. | Потік {i} витрачає {n}% на драйвери. Оновіть драйвери відеокарти, мережі та звуку. | 线程 {i} 有 {n}% 的时间用于驱动。请更新显卡、网卡和声卡驱动。
Késői ébredés | Late wake-up | Spätes Aufwachen | Despertar tardío | Réveil tardif | Późne wybudzenie | Risveglio in ritardo | Despertar atrasado | Trezire întârziată | Pozdní probuzení | Geç uyanma | Позднее пробуждение | Neskoré prebudenie | Пізнє пробудження | 唤醒延迟
Driveridő processzorszálanként (%) | Driver time per CPU thread (%) | Treiberzeit pro CPU-Thread (%) | Tiempo de controladores por hilo (%) | Temps des pilotes par thread (%) | Czas sterowników na wątek (%) | Tempo dei driver per thread (%) | Tempo de drivers por thread (%) | Timp de drivere pe fir (%) | Čas ovladačů na vlákno (%) | İş parçacığı başına sürücü süresi (%) | Время драйверов по потокам (%) | Čas ovládačov na vlákno (%) | Час драйверів за потоками (%) | 各线程的驱动时间（%）
Régió | Region | Region | Región | Région | Region | Regione | Região | Regiune | Region | Bölge | Регион | Región | Регіон | 地区
Szerverek távolsága | Server distance | Entfernung der Server | Distancia a los servidores | Distance des serveurs | Odległość serwerów | Distanza dei server | Distância dos servidores | Distanța serverelor | Vzdálenost serverů | Sunucu uzaklığı | Расстояние до серверов | Vzdialenosť serverov | Відстань до серверів | 服务器距离
Régiók mérése | Test regions | Regionen messen | Medir regiones | Mesurer les régions | Zmierz regiony | Misura le regioni | Medir regiões | Măsoară regiunile | Změřit regiony | Bölgeleri ölç | Измерить регионы | Zmerať regióny | Виміряти регіони | 测试地区
Leggyorsabb beállítása | Use the fastest | Schnellsten einstellen | Usar el más rápido | Utiliser le plus rapide | Ustaw najszybszy | Usa il più veloce | Usar o mais rápido | Folosește cel mai rapid | Nastavit nejrychlejší | En hızlısını kullan | Включить самый быстрый | Nastaviť najrýchlejší | Увімкнути найшвидший | 使用最快的
DNS-gyorsítótár ürítése | Clear DNS cache | DNS-Cache leeren | Vaciar caché DNS | Vider le cache DNS | Wyczyść pamięć DNS | Svuota cache DNS | Limpar cache DNS | Golește cache-ul DNS | Vyprázdnit mezipaměť DNS | DNS önbelleğini boşalt | Очистить кэш DNS | Vyprázdniť medzipamäť DNS | Очистити кеш DNS | 清空 DNS 缓存
A DNS-gyorsítótár üres. | The DNS cache is empty. | Der DNS-Cache ist leer. | La caché DNS está vacía. | Le cache DNS est vide. | Pamięć DNS jest pusta. | La cache DNS è vuota. | O cache DNS está vazio. | Cache-ul DNS este gol. | Mezipaměť DNS je prázdná. | DNS önbelleği boş. | Кэш DNS пуст. | Medzipamäť DNS je prázdna. | Кеш DNS порожній. | DNS 缓存已清空。
Ürítés | Clear | Leeren | Vaciar | Vider | Wyczyść | Svuota | Esvaziar | Golește | Vyprázdnit | Boşalt | Очистить | Vyprázdniť | Очистити | 清空
Készenléti memória | Standby memory | Standby-Speicher | Memoria en espera | Mémoire en attente | Pamięć w rezerwie | Memoria in standby | Memória em espera | Memorie în așteptare | Pohotovostní paměť | Bekleme belleği | Резервная память | Pohotovostná pamäť | Резервна пам'ять | 待机内存
A Windows gyorsítótára. Csak akkor ürítsd, ha kevés a szabad memória; FPS-t magában nem ad. | Windows' own cache. Only clear it when free memory is low; it adds no FPS by itself. | Der Cache von Windows. Nur leeren, wenn wenig Speicher frei ist; FPS bringt es allein nicht. | La caché de Windows. Vacíala solo si queda poca memoria libre; por sí sola no da FPS. | Le cache de Windows. À vider seulement s'il reste peu de mémoire libre ; seul, cela ne donne pas de FPS. | Pamięć podręczna Windows. Czyść tylko przy małej ilości wolnej pamięci; samo to nie daje FPS. | La cache di Windows. Svuotala solo se c'è poca memoria libera; da sola non dà FPS. | O cache do Windows. Só esvazie se houver pouca memória livre; sozinho não dá FPS. | Cache-ul Windows. Golește-l doar când e puțină memorie liberă; singur nu dă FPS. | Mezipaměť Windows. Vyprazdňuj jen při nedostatku volné paměti; samo to FPS nepřidá. | Windows'un önbelleği. Yalnızca boş bellek azsa boşalt; tek başına FPS vermez. | Кэш Windows. Очищайте, только если свободной памяти мало; сам по себе FPS не добавляет. | Medzipamäť Windows. Vyprázdni ju, len keď je málo voľnej pamäte; sama FPS nepridá. | Кеш Windows. Очищайте лише тоді, коли вільної пам'яті мало; сам по собі FPS не додає. | Windows 的缓存。只在可用内存不足时清空；它本身不会增加 FPS。
{n} MB felszabadult. | {n} MB freed. | {n} MB freigegeben. | {n} MB liberados. | {n} Mo libérés. | Zwolniono {n} MB. | {n} MB liberati. | {n} MB liberados. | {n} MB eliberați. | Uvolněno {n} MB. | {n} MB boşaldı. | Освобождено {n} МБ. | Uvoľnené {n} MB. | Звільнено {n} МБ. | 已释放 {n} MB。
Más programok a háttérben | Other programs in the background | Andere Programme im Hintergrund | Otros programas en segundo plano | Autres programmes en arrière-plan | Inne programy w tle | Altri programmi in background | Outros programas em segundo plano | Alte programe în fundal | Jiné programy na pozadí | Arka plandaki diğer programlar | Другие программы в фоне | Iné programy na pozadí | Інші програми у фоні | 后台的其他程序
Kikapcsolva a szolgáltatás csak akkor indul el, ha a programja kéri; a feladat egyáltalán nem. | When off, a service only starts if its program asks for it; a task does not start at all. | Ausgeschaltet startet ein Dienst nur, wenn sein Programm ihn braucht; eine Aufgabe gar nicht. | Desactivado, un servicio solo arranca si su programa lo pide; una tarea no arranca. | Désactivé, un service ne démarre que si son programme le demande ; une tâche ne démarre pas du tout. | Po wyłączeniu usługa startuje tylko na żądanie programu; zadanie nie startuje wcale. | Disattivato, un servizio parte solo se il suo programma lo chiede; un'attività non parte affatto. | Desligado, um serviço só inicia se o programa pedir; uma tarefa não inicia. | Oprit, un serviciu pornește doar dacă îl cere programul lui; o sarcină nu pornește deloc. | Po vypnutí se služba spustí, jen když si ji program vyžádá; úloha vůbec. | Kapalıyken hizmet yalnızca programı isterse başlar; görev hiç başlamaz. | Выключенная служба запускается только по запросу своей программы, а задача не запускается совсем. | Po vypnutí sa služba spustí, len keď ju žiada jej program; úloha vôbec. | Вимкнена служба запускається лише на запит своєї програми, а завдання не запускається зовсім. | 关闭后，服务只在其程序需要时启动；任务则完全不启动。
Ütemezett feladat | Scheduled task | Geplante Aufgabe | Tarea programada | Tâche planifiée | Zaplanowane zadanie | Attività pianificata | Tarefa agendada | Sarcină programată | Naplánovaná úloha | Zamanlanmış görev | Запланированная задача | Naplánovaná úloha | Заплановане завдання | 计划任务
Védett | Protected | Geschützt | Protegido | Protégé | Chronione | Protetto | Protegido | Protejat | Chráněno | Korumalı | Защищено | Chránené | Захищено | 受保护
Eltávolítás | Remove | Entfernen | Quitar | Supprimer | Usuń | Rimuovi | Remover | Elimină | Odebrat | Kaldır | Удалить | Odstrániť | Прибрати | 移除
Nincs eltávolítható beépített app. | There are no built-in apps to remove. | Keine integrierte App zum Entfernen. | No hay apps integradas que quitar. | Aucune appli intégrée à supprimer. | Brak wbudowanych aplikacji do usunięcia. | Nessuna app integrata da rimuovere. | Não há apps integrados para remover. | Nu sunt aplicații incluse de eliminat. | Není tu žádná vestavěná aplikace k odebrání. | Kaldırılacak yerleşik uygulama yok. | Нет встроенных приложений для удаления. | Niet vstavanej aplikácie na odstránenie. | Немає вбудованих програм, які можна прибрати. | 没有可移除的内置应用。
Eltávolítod ezt: {n}? A benne tárolt adatok elvesznek. Az app az Áruházból visszatehető. | Remove {n}? The data stored in it is lost. You can get the app back from the Store. | {n} entfernen? Die darin gespeicherten Daten gehen verloren. Die App gibt es im Store wieder. | ¿Quitar {n}? Se pierden los datos guardados en ella. La app se puede recuperar en la Tienda. | Supprimer {n} ? Les données qu'elle contient seront perdues. L'appli reste disponible dans le Store. | Usunąć {n}? Zapisane w niej dane przepadną. Aplikację można przywrócić ze Sklepu. | Rimuovere {n}? I dati salvati al suo interno andranno persi. L'app si può riprendere dallo Store. | Remover {n}? Os dados guardados nele serão perdidos. O app pode ser recuperado na Loja. | Elimini {n}? Datele salvate în ea se pierd. Aplicația se poate recupera din Magazin. | Odebrat {n}? Uložená data se ztratí. Aplikaci lze vrátit z Obchodu. | {n} kaldırılsın mı? İçindeki veriler kaybolur. Uygulama Mağaza'dan geri alınabilir. | Удалить {n}? Сохранённые в нём данные пропадут. Приложение можно вернуть из Магазина. | Odstrániť {n}? Uložené údaje sa stratia. Aplikácia sa dá vrátiť z Obchodu. | Прибрати {n}? Збережені в ній дані зникнуть. Програму можна повернути з Магазину. | 要移除 {n} 吗？其中保存的数据会丢失。应用可从商店重新获取。
{n} eltávolítva. | {n} removed. | {n} entfernt. | {n} quitada. | {n} supprimé. | Usunięto: {n}. | {n} rimossa. | {n} removido. | {n} eliminat. | Odebráno: {n}. | {n} kaldırıldı. | Удалено: {n}. | Odstránené: {n}. | Прибрано: {n}. | 已移除 {n}。
Eltávolítás… | Removing… | Wird entfernt… | Quitando… | Suppression… | Usuwanie… | Rimozione… | Removendo… | Se elimină… | Odebírání… | Kaldırılıyor… | Удаление… | Odstraňuje sa… | Видалення… | 正在移除…
Órajel | Clock speed | Takt | Reloj | Fréquence | Zegar | Clock | Clock | Frecvență | Takt | Saat hızı | Частота | Takt | Частота | 频率
Fogyasztás | Power draw | Verbrauch | Consumo | Consommation | Pobór mocy | Consumo | Consumo | Consum | Spotřeba | Güç tüketimi | Потребление | Spotreba | Споживання | 功耗
Videomemória | Video memory | Grafikspeicher | Memoria de vídeo | Mémoire vidéo | Pamięć wideo | Memoria video | Memória de vídeo | Memorie video | Grafická paměť | Görüntü belleği | Видеопамять | Grafická pamäť | Відеопам'ять | 显存
Mi fogja vissza a kártyát | What holds the card back | Was die Karte bremst | Qué frena la tarjeta | Ce qui freine la carte | Co hamuje kartę | Cosa frena la scheda | O que segura a placa | Ce frânează placa | Co kartu brzdí | Kartı ne frenliyor | Что сдерживает карту | Čo brzdí kartu | Що стримує карту | 什么限制了显卡
30 másodpercig figyeli a kártyát. Indítsd el, és közben játssz. | Watches the card for 30 seconds. Start it and keep playing. | Beobachtet die Karte 30 Sekunden lang. Starte es und spiel dabei. | Vigila la tarjeta durante 30 segundos. Iníciala y sigue jugando. | Observe la carte pendant 30 secondes. Lance-le et continue à jouer. | Obserwuje kartę przez 30 sekund. Uruchom i graj dalej. | Osserva la scheda per 30 secondi. Avvialo e continua a giocare. | Observa a placa por 30 segundos. Inicie e continue jogando. | Urmărește placa 30 de secunde. Pornește-l și joacă mai departe. | Sleduje kartu 30 sekund. Spusť to a hraj dál. | Kartı 30 saniye izler. Başlat ve oynamaya devam et. | Следит за картой 30 секунд. Запустите и продолжайте играть. | Sleduje kartu 30 sekúnd. Spusti to a hraj ďalej. | Стежить за картою 30 секунд. Запустіть і грайте далі. | 监测显卡 30 秒。启动后请继续玩游戏。
Figyelés indítása | Start watching | Beobachtung starten | Empezar a vigilar | Lancer l'observation | Zacznij obserwację | Avvia osservazione | Começar a observar | Pornește urmărirea | Začít sledovat | İzlemeyi başlat | Начать наблюдение | Začať sledovať | Почати спостереження | 开始监测
Gyári érték | Factory value | Werkswert | Valor de fábrica | Valeur d'usine | Wartość fabryczna | Valore di fabbrica | Valor de fábrica | Valoare din fabrică | Tovární hodnota | Fabrika değeri | Заводское значение | Výrobná hodnota | Заводське значення | 出厂值
A videokártya adatai csak NVIDIA kártyánál látszanak. | Graphics card details are only shown for NVIDIA cards. | Details zur Grafikkarte gibt es nur bei NVIDIA-Karten. | Los datos de la tarjeta gráfica solo se ven con NVIDIA. | Les détails de la carte graphique ne s'affichent qu'avec une carte NVIDIA. | Dane karty graficznej widać tylko przy kartach NVIDIA. | I dati della scheda video si vedono solo con schede NVIDIA. | Os dados da placa de vídeo só aparecem com placas NVIDIA. | Datele plăcii video se văd doar la plăci NVIDIA. | Údaje o grafické kartě se ukazují jen u karet NVIDIA. | Ekran kartı bilgileri yalnızca NVIDIA kartlarda görünür. | Данные видеокарты видны только для карт NVIDIA. | Údaje o grafickej karte vidno len pri kartách NVIDIA. | Дані відеокарти видно лише для карт NVIDIA. | 仅 NVIDIA 显卡可显示详细信息。
Memória tesztelése | Test memory | Speicher testen | Probar memoria | Tester la mémoire | Testuj pamięć | Prova la memoria | Testar memória | Testează memoria | Otestovat paměť | Belleği test et | Проверить память | Otestovať pamäť | Перевірити пам'ять | 测试内存
A kártya alig dolgozott ({n}%). Futtasd játék közben. | The card hardly worked ({n}%). Run it while playing. | Die Karte hatte kaum zu tun ({n}%). Starte es beim Spielen. | La tarjeta apenas trabajó ({n}%). Hazlo mientras juegas. | La carte a à peine travaillé ({n}%). Lance-le en jouant. | Karta prawie nie pracowała ({n}%). Uruchom podczas gry. | La scheda ha lavorato appena ({n}%). Avvialo mentre giochi. | A placa quase não trabalhou ({n}%). Rode durante o jogo. | Placa abia a lucrat ({n}%). Rulează-l în timpul jocului. | Karta skoro nepracovala ({n}%). Spusť to při hře. | Kart neredeyse çalışmadı (%{n}). Oyun sırasında çalıştır. | Карта почти не работала ({n}%). Запустите во время игры. | Karta takmer nepracovala ({n}%). Spusti to počas hry. | Карта майже не працювала ({n}%). Запустіть під час гри. | 显卡几乎没有工作（{n}%）。请在玩游戏时运行。
Az idő ennyi részében fogta vissza: | Held back for this share of the time: | So viel der Zeit wurde sie gebremst: | Frenada durante esta parte del tiempo: | Freinée pendant cette part du temps : | Hamowana przez taką część czasu: | Frenata per questa parte del tempo: | Segurada durante esta parte do tempo: | Frânată în această parte din timp: | Brzděná po tuto část času: | Sürenin şu kadarında frenlendi: | Сдерживалась такую долю времени: | Brzdená počas tejto časti času: | Стримувалася таку частку часу: | 受限时间占比：
Semmi nem fogta vissza a kártyát. | Nothing held the card back. | Nichts hat die Karte gebremst. | Nada frenó la tarjeta. | Rien n'a freiné la carte. | Nic nie hamowało karty. | Nulla ha frenato la scheda. | Nada segurou a placa. | Nimic nu a frânat placa. | Kartu nic nebrzdilo. | Kartı hiçbir şey frenlemedi. | Карту ничто не сдерживало. | Kartu nič nebrzdilo. | Карту ніщо не стримувало. | 没有任何因素限制显卡。
A kártya a szűk keresztmetszet, ez játékban jó. | The card is the bottleneck, which is good in games. | Die Karte ist der Engpass, das ist beim Spielen gut. | La tarjeta es el cuello de botella, y en juegos eso es bueno. | La carte est le facteur limitant, ce qui est bien en jeu. | Wąskim gardłem jest karta, w grach to dobrze. | La scheda è il collo di bottiglia, e nei giochi va bene. | A placa é o gargalo, o que é bom em jogos. | Placa este limita, ceea ce e bine în jocuri. | Úzké hrdlo je karta, u her je to dobře. | Darboğaz ekran kartı, bu oyunda iyidir. | Узкое место — карта, для игр это хорошо. | Úzke hrdlo je karta, v hrách je to dobre. | Вузьке місце — карта, для ігор це добре. | 瓶颈是显卡，玩游戏时这是好事。
A kártyának maradt tartaléka: a processzor vagy egy FPS-korlát a szűk keresztmetszet. | The card had room to spare: the CPU or an FPS cap is the bottleneck. | Die Karte hatte Reserven: Der Prozessor oder ein FPS-Limit ist der Engpass. | A la tarjeta le sobraba margen: el límite es el procesador o un tope de FPS. | La carte avait de la marge : le processeur ou une limite de FPS bloque. | Karta miała zapas: ogranicza procesor lub limit FPS. | La scheda aveva margine: il limite è il processore o un tetto di FPS. | A placa tinha folga: o gargalo é o processador ou um limite de FPS. | Placa avea rezervă: limita e procesorul sau o limită de FPS. | Karta měla rezervu: brzdí procesor nebo limit FPS. | Kartın payı vardı: darboğaz işlemci veya bir FPS sınırı. | У карты был запас: ограничивает процессор или предел FPS. | Karta mala rezervu: brzdí procesor alebo limit FPS. | Карта мала запас: обмежує процесор або ліміт FPS. | 显卡仍有余力：瓶颈是处理器或 FPS 上限。
Teljesítménykorlát: {n} W | Power limit: {n} W | Leistungslimit: {n} W | Límite de potencia: {n} W | Limite de puissance : {n} W | Limit mocy: {n} W | Limite di potenza: {n} W | Limite de energia: {n} W | Limită de putere: {n} W | Limit výkonu: {n} W | Güç sınırı: {n} W | Предел мощности: {n} Вт | Limit výkonu: {n} W | Обмеження потужності: {n} Вт | 功耗上限：{n} W
Hibás memória: {n} blokk. Vedd vissza a memória sebességét a BIOS-ban. | Faulty memory: {n} blocks. Lower the memory speed in the BIOS. | Fehlerhafter Speicher: {n} Blöcke. Senke das Speichertempo im BIOS. | Memoria defectuosa: {n} bloques. Baja la velocidad de la memoria en la BIOS. | Mémoire défectueuse : {n} blocs. Baisse la vitesse de la mémoire dans le BIOS. | Wadliwa pamięć: {n} bloków. Zmniejsz prędkość pamięci w BIOS-ie. | Memoria difettosa: {n} blocchi. Riduci la velocità della memoria nel BIOS. | Memória com defeito: {n} blocos. Reduza a velocidade da memória na BIOS. | Memorie defectă: {n} blocuri. Scade viteza memoriei în BIOS. | Vadná paměť: {n} bloků. Sniž rychlost paměti v BIOSu. | Hatalı bellek: {n} blok. BIOS'ta bellek hızını düşür. | Ошибки памяти, блоков: {n}. Снизьте скорость памяти в BIOS. | Chybná pamäť: {n} blokov. Zníž rýchlosť pamäte v BIOSe. | Несправна пам'ять, блоків: {n}. Зменште швидкість пам'яті в BIOS. | 内存有错误：{n} 个块。请在 BIOS 中降低内存速度。
Nincs hiba {n} MB-on. | No errors in {n} MB. | Kein Fehler in {n} MB. | Sin errores en {n} MB. | Aucune erreur sur {n} Mo. | Brak błędów w {n} MB. | Nessun errore su {n} MB. | Nenhum erro em {n} MB. | Nicio eroare pe {n} MB. | Žádná chyba v {n} MB. | {n} MB içinde hata yok. | Ошибок нет, проверено {n} МБ. | Žiadna chyba v {n} MB. | Помилок немає, перевірено {n} МБ. | {n} MB 内没有错误。
Másolási sebesség: {n} GB/s | Copy speed: {n} GB/s | Kopiertempo: {n} GB/s | Velocidad de copia: {n} GB/s | Vitesse de copie : {n} Go/s | Prędkość kopiowania: {n} GB/s | Velocità di copia: {n} GB/s | Velocidade de cópia: {n} GB/s | Viteză de copiere: {n} GB/s | Rychlost kopírování: {n} GB/s | Kopyalama hızı: {n} GB/s | Скорость копирования: {n} ГБ/с | Rýchlosť kopírovania: {n} GB/s | Швидкість копіювання: {n} ГБ/с | 复制速度：{n} GB/s
Belépés induláskor: | Enter at startup: | Aufruf beim Start: | Entrar al arrancar: | Accès au démarrage : | Wejście przy starcie: | Accesso all'avvio: | Entrar ao ligar: | Intrare la pornire: | Vstup při startu: | Açılışta giriş: | Вход при запуске: | Vstup pri štarte: | Вхід під час запуску: | 开机时进入：
Újraindítás a BIOS-ba | Restart into the BIOS | Neustart ins BIOS | Reiniciar en la BIOS | Redémarrer dans le BIOS | Uruchom ponownie do BIOS-u | Riavvia nel BIOS | Reiniciar na BIOS | Repornire în BIOS | Restartovat do BIOSu | BIOS'a yeniden başlat | Перезагрузка в BIOS | Reštartovať do BIOSu | Перезавантажити в BIOS | 重启到 BIOS
Most nem így van | Not set now | Jetzt nicht so | Ahora no está así | Pas réglé ainsi | Teraz jest inaczej | Ora non è così | Agora não está assim | Acum nu e așa | Teď to tak není | Şu an öyle değil | Сейчас не так | Teraz to tak nie je | Зараз не так | 当前不是这样
Ajánlott: {e} | Recommended: {e} | Empfohlen: {e} | Recomendado: {e} | Conseillé : {e} | Zalecane: {e} | Consigliato: {e} | Recomendado: {e} | Recomandat: {e} | Doporučeno: {e} | Önerilen: {e} | Рекомендуется: {e} | Odporúčané: {e} | Рекомендовано: {e} | 推荐：{e}
A gép most újraindul, és a BIOS nyílik meg. Mentsd el, amin dolgozol. | The PC will restart now and open the BIOS. Save your work. | Der PC startet jetzt neu und öffnet das BIOS. Speichere deine Arbeit. | El PC se reiniciará ahora y abrirá la BIOS. Guarda tu trabajo. | Le PC va redémarrer et ouvrir le BIOS. Enregistre ton travail. | Komputer uruchomi się teraz ponownie i otworzy BIOS. Zapisz swoją pracę. | Il PC si riavvierà ora e aprirà il BIOS. Salva il tuo lavoro. | O PC vai reiniciar agora e abrir a BIOS. Salve seu trabalho. | PC-ul repornește acum și deschide BIOS-ul. Salvează-ți munca. | Počítač se teď restartuje a otevře BIOS. Ulož si práci. | Bilgisayar şimdi yeniden başlayıp BIOS'u açacak. Çalışmanı kaydet. | Компьютер сейчас перезагрузится и откроет BIOS. Сохраните работу. | Počítač sa teraz reštartuje a otvorí BIOS. Ulož si prácu. | Комп'ютер зараз перезавантажиться і відкриє BIOS. Збережіть роботу. | 电脑即将重启并打开 BIOS。请保存你的工作。
Következő oldal | Next page | Nächste Seite | Página siguiente | Page suivante | Następna strona | Pagina successiva | Próxima página | Pagina următoare | Další stránka | Sonraki sayfa | Следующая страница | Ďalšia stránka | Наступна сторінка | 下一页
Megméri, mennyi időt visznek el a driverek az egyes magokon. A sok driveridő recsegő hangot és akadást okoz. | Measures how much time drivers take on each core. Too much driver time causes crackling sound and stutter. | Misst, wie viel Zeit Treiber auf den einzelnen Kernen brauchen. Viel Treiberzeit führt zu knackendem Ton und Rucklern. | Mide cuánto tiempo gastan los controladores en cada núcleo. Demasiado causa chasquidos en el sonido y tirones. | Mesure le temps pris par les pilotes sur chaque cœur. Trop de temps pilote provoque des grésillements et des saccades. | Mierzy, ile czasu zabierają sterowniki na każdym rdzeniu. Zbyt dużo powoduje trzaski w dźwięku i przycięcia. | Misura quanto tempo prendono i driver su ogni core. Troppo tempo dei driver causa audio gracchiante e scatti. | Mede quanto tempo os drivers gastam em cada núcleo. Tempo demais causa som estalando e travadas. | Măsoară cât timp iau driverele pe fiecare nucleu. Prea mult timp dă sunet pârâit și sacadări. | Měří, kolik času berou ovladače na jednotlivých jádrech. Příliš mnoho způsobuje praskání zvuku a záseky. | Sürücülerin her çekirdekte ne kadar zaman aldığını ölçer. Çok sürücü süresi cızırtılı sese ve takılmaya yol açar. | Измеряет, сколько времени занимают драйверы на каждом ядре. Если много, звук трещит и бывают рывки. | Zmeria, koľko času berú ovládače na jednotlivých jadrách. Priveľa spôsobuje praskanie zvuku a sekanie. | Вимірює, скільки часу забирають драйвери на кожному ядрі. Якщо забагато, звук тріщить і бувають ривки. | 测量驱动在每个核心上占用的时间。占用过多会导致爆音和卡顿。
Megjelöli a játék csomagjait (DSCP 46). Csak akkor hat, ha a router figyeli. | Marks the game's packets (DSCP 46). It only works if the router looks at it. | Markiert die Pakete des Spiels (DSCP 46). Wirkt nur, wenn der Router darauf achtet. | Marca los paquetes del juego (DSCP 46). Solo sirve si el router lo tiene en cuenta. | Marque les paquets du jeu (DSCP 46). N'agit que si le routeur en tient compte. | Oznacza pakiety gry (DSCP 46). Działa tylko, jeśli router to uwzględnia. | Contrassegna i pacchetti del gioco (DSCP 46). Funziona solo se il router ne tiene conto. | Marca os pacotes do jogo (DSCP 46). Só funciona se o roteador levar isso em conta. | Marchează pachetele jocului (DSCP 46). Merge doar dacă routerul ține cont de asta. | Označí pakety hry (DSCP 46). Působí, jen když to router sleduje. | Oyunun paketlerini işaretler (DSCP 46). Yalnızca yönlendirici buna bakıyorsa etkili olur. | Помечает пакеты игры (DSCP 46). Действует, только если роутер это учитывает. | Označí pakety hry (DSCP 46). Pôsobí, len ak to router sleduje. | Позначає пакети гри (DSCP 46). Діє, лише якщо роутер на це зважає. | 标记游戏的数据包（DSCP 46）。只有路由器识别时才有效。
A Windowszal érkező appok. Eltávolítás után az Áruházból bármelyik visszatehető, de a benne tárolt adatok elvesznek. | Apps that come with Windows. You can get any of them back from the Store, but the data stored in them is lost. | Mit Windows gelieferte Apps. Jede ist über den Store zurückholbar, aber die darin gespeicherten Daten gehen verloren. | Apps que vienen con Windows. Todas se pueden recuperar en la Tienda, pero sus datos se pierden. | Applis fournies avec Windows. Chacune se récupère dans le Store, mais les données qu'elle contient sont perdues. | Aplikacje dostarczane z Windows. Każdą można przywrócić ze Sklepu, ale zapisane w niej dane przepadną. | App fornite con Windows. Si possono riprendere tutte dallo Store, ma i dati al loro interno vanno persi. | Apps que vêm com o Windows. Todos podem ser recuperados na Loja, mas os dados neles se perdem. | Aplicații care vin cu Windows. Oricare se poate recupera din Magazin, dar datele din ea se pierd. | Aplikace dodané s Windows. Každou lze vrátit z Obchodu, ale uložená data se ztratí. | Windows ile gelen uygulamalar. Hepsi Mağaza'dan geri alınabilir, ama içlerindeki veriler kaybolur. | Приложения из комплекта Windows. Любое можно вернуть из Магазина, но его данные пропадут. | Aplikácie dodané s Windows. Každá sa dá vrátiť z Obchodu, no uložené údaje sa stratia. | Програми, що йдуть із Windows. Кожну можна повернути з Магазину, але її дані зникнуть. | Windows 自带的应用。都可以从商店重新获取，但其中保存的数据会丢失。
Gyors hibakeresés a szabad memória felén. XMP vagy EXPO bekapcsolása után érdemes lefuttatni; a hosszú tesztet nem váltja ki. | A quick error check on half of the free memory. Worth running after turning on XMP or EXPO; it does not replace a long test. | Schnelle Fehlersuche auf der Hälfte des freien Speichers. Sinnvoll nach dem Einschalten von XMP oder EXPO; ersetzt keinen langen Test. | Búsqueda rápida de errores en la mitad de la memoria libre. Útil tras activar XMP o EXPO; no sustituye a una prueba larga. | Recherche rapide d'erreurs sur la moitié de la mémoire libre. Utile après avoir activé XMP ou EXPO ; ne remplace pas un test long. | Szybkie szukanie błędów w połowie wolnej pamięci. Warto po włączeniu XMP lub EXPO; nie zastępuje długiego testu. | Ricerca rapida di errori su metà della memoria libera. Utile dopo aver attivato XMP o EXPO; non sostituisce un test lungo. | Busca rápida de erros na metade da memória livre. Vale rodar após ligar XMP ou EXPO; não substitui um teste longo. | Căutare rapidă de erori pe jumătate din memoria liberă. Utilă după pornirea XMP sau EXPO; nu înlocuiește un test lung. | Rychlé hledání chyb v polovině volné paměti. Vyplatí se po zapnutí XMP nebo EXPO; dlouhý test nenahradí. | Boş belleğin yarısında hızlı hata araması. XMP veya EXPO açtıktan sonra çalıştırmaya değer; uzun testin yerini tutmaz. | Быстрый поиск ошибок на половине свободной памяти. Полезно после включения XMP или EXPO; долгий тест не заменяет. | Rýchle hľadanie chýb v polovici voľnej pamäte. Oplatí sa po zapnutí XMP alebo EXPO; dlhý test nenahradí. | Швидкий пошук помилок на половині вільної пам'яті. Варто після ввімкнення XMP або EXPO; довгого тесту не замінює. | 在一半可用内存上快速查错。开启 XMP 或 EXPO 后值得运行；不能代替长时间测试。
1 GB szabad memória alatt üríti a készenléti gyorsítótárat. Rendszergazdai jog kell hozzá. | Clears the standby cache when less than 1 GB is free. Needs administrator rights. | Leert den Standby-Cache, wenn weniger als 1 GB frei ist. Braucht Administratorrechte. | Vacía la caché en espera si queda menos de 1 GB libre. Requiere permisos de administrador. | Vide le cache en attente sous 1 Go de mémoire libre. Nécessite les droits d'administrateur. | Czyści pamięć w rezerwie, gdy wolne jest mniej niż 1 GB. Wymaga praw administratora. | Svuota la cache in standby sotto 1 GB di memoria libera. Servono i diritti di amministratore. | Esvazia o cache em espera com menos de 1 GB livre. Precisa de direitos de administrador. | Golește cache-ul în așteptare sub 1 GB liber. Necesită drepturi de administrator. | Pod 1 GB volné paměti vyprázdní pohotovostní mezipaměť. Vyžaduje práva správce. | 1 GB'tan az boş bellek kalınca bekleme önbelleğini boşaltır. Yönetici hakkı gerekir. | Очищает резервный кэш, если свободно меньше 1 ГБ. Нужны права администратора. | Pod 1 GB voľnej pamäte vyprázdni pohotovostnú medzipamäť. Treba práva správcu. | Очищає резервний кеш, коли вільно менше 1 ГБ. Потрібні права адміністратора. | 可用内存低于 1 GB 时清空待机缓存。需要管理员权限。
Melyik régiót válaszd a játékban. Nyilvános felhőközpontokhoz mér, a játék saját szervere kicsit eltérhet. | Which region to choose in the game. It measures public cloud centres, so the game's own server may differ a little. | Welche Region du im Spiel wählen solltest. Gemessen wird zu öffentlichen Rechenzentren, der Spielserver kann etwas abweichen. | Qué región elegir en el juego. Mide centros de nube públicos; el servidor del juego puede variar un poco. | Quelle région choisir en jeu. Mesure des centres cloud publics ; le serveur du jeu peut différer un peu. | Który region wybrać w grze. Mierzy do publicznych centrów chmury, serwer gry może się trochę różnić. | Quale regione scegliere in gioco. Misura centri cloud pubblici; il server del gioco può differire un po'. | Qual região escolher no jogo. Mede centros de nuvem públicos; o servidor do jogo pode variar um pouco. | Ce regiune să alegi în joc. Măsoară centre cloud publice; serverul jocului poate diferi puțin. | Který region zvolit ve hře. Měří k veřejným cloudovým centrům, herní server se může trochu lišit. | Oyunda hangi bölgeyi seçmelisin. Genel bulut merkezlerini ölçer; oyunun kendi sunucusu biraz farklı olabilir. | Какой регион выбрать в игре. Измеряет до публичных облачных центров, сервер самой игры может немного отличаться. | Ktorý región zvoliť v hre. Meria k verejným cloudovým centrám, server hry sa môže trochu líšiť. | Який регіон вибрати у грі. Вимірює до публічних хмарних центрів, сервер самої гри може трохи відрізнятися. | 在游戏中该选哪个地区。测试的是公共云中心，游戏自己的服务器可能略有不同。
Csak olvas, a BIOS-ba semmit nem ír. Pipáld ki, amit már átállítottál. A pontos név alaplaponként kicsit eltérhet. | It only reads and writes nothing to the BIOS. Tick what you have already changed. The exact names vary a little by motherboard. | Liest nur und schreibt nichts ins BIOS. Hake ab, was du schon umgestellt hast. Die genauen Namen hängen vom Mainboard ab. | Solo lee, no escribe nada en la BIOS. Marca lo que ya cambiaste. Los nombres varían un poco según la placa. | Lecture seule, rien n'est écrit dans le BIOS. Coche ce que tu as déjà changé. Les noms varient un peu selon la carte mère. | Tylko odczytuje, nic nie zapisuje w BIOS-ie. Zaznacz, co już zmieniono. Nazwy różnią się trochę między płytami. | Legge soltanto, non scrive nulla nel BIOS. Spunta ciò che hai già cambiato. I nomi variano un po' da scheda a scheda. | Só lê, não grava nada na BIOS. Marque o que você já mudou. Os nomes variam um pouco conforme a placa-mãe. | Doar citește, nu scrie nimic în BIOS. Bifează ce ai schimbat deja. Numele diferă puțin în funcție de placa de bază. | Jen čte, do BIOSu nic nezapisuje. Odškrtni, co už je změněné. Přesné názvy se podle desky trochu liší. | Yalnızca okur, BIOS'a hiçbir şey yazmaz. Değiştirdiklerini işaretle. Adlar anakarta göre biraz değişebilir. | Только читает, в BIOS ничего не пишет. Отметьте, что уже изменили. Названия немного зависят от платы. | Len číta, do BIOSu nič nezapisuje. Odškrtni, čo už máš zmenené. Názvy sa podľa dosky trochu líšia. | Лише читає, у BIOS нічого не пише. Позначте, що вже змінили. Назви трохи залежать від плати. | 只读取，不向 BIOS 写入任何内容。勾选你已更改的项目。具体名称因主板而略有不同。
Lejjebb hűvösebb és halkabb, feljebb magasabb órajelet tart. Gyári érték: {a} W. A gép újraindításakor magától visszaáll. | Lower is cooler and quieter, higher holds higher clocks. Factory value: {a} W. It resets by itself when the PC restarts. | Niedriger ist kühler und leiser, höher hält mehr Takt. Werkswert: {a} W. Beim Neustart des PCs setzt es sich von selbst zurück. | Más bajo es más fresco y silencioso, más alto mantiene más reloj. Valor de fábrica: {a} W. Vuelve solo al reiniciar el PC. | Plus bas, c'est plus frais et silencieux ; plus haut, la fréquence tient mieux. Valeur d'usine : {a} W. Revient seul au redémarrage du PC. | Niżej: chłodniej i ciszej, wyżej: wyższy zegar. Wartość fabryczna: {a} W. Po ponownym uruchomieniu wraca sama. | Più basso è più fresco e silenzioso, più alto tiene il clock. Valore di fabbrica: {a} W. Al riavvio del PC torna da solo. | Mais baixo é mais frio e silencioso, mais alto mantém o clock. Valor de fábrica: {a} W. Volta sozinho ao reiniciar o PC. | Mai jos e mai rece și mai silențios, mai sus ține frecvența. Valoare din fabrică: {a} W. La repornirea PC-ului revine singură. | Níž je chladnější a tišší, výš drží vyšší takt. Tovární hodnota: {a} W. Po restartu počítače se vrátí sama. | Düşük değer daha serin ve sessiz, yüksek değer hızı daha iyi korur. Fabrika değeri: {a} W. Bilgisayar yeniden başlayınca kendiliğinden döner. | Ниже — прохладнее и тише, выше — лучше держится частота. Заводское значение: {a} Вт. После перезагрузки вернётся само. | Nižšie je chladnejšie a tichšie, vyššie drží vyšší takt. Výrobná hodnota: {a} W. Po reštarte počítača sa vráti sama. | Нижче прохолодніше й тихіше, вище краще тримається частота. Заводське значення: {a} Вт. Після перезавантаження повернеться саме. | 调低更凉更安静，调高能保持更高频率。出厂值：{a} W。电脑重启后自动恢复。
"""


# ==========================================================================
#  PARANCSSOR (ablak nélkül; Linuxon a rendszergazdai lépések is így futnak)
# ==========================================================================
def minden_beallitas():
    return elerheto() + (jatekfajl_beallitasok() if WIN else []) + [b for j in Beallitasok()["jatekok"] if WIN for b in jatek_beallitasok(j)]


def parancssor(a):
    m = Motor()
    if a.lista:
        for b in elerheto():
            print(f"{allapot(b):10} {b.az:20} {_(b.nev)}")
        return 0
    try:
        if a.mindent_vissza:
            m.visszavon()
            e = {"jo": [], "hibak": [], "figy": []}
        elif a.visszavon:
            for az in a.visszavon:
                m.visszavon(az)
            e = {"jo": a.visszavon, "hibak": [], "figy": []}
        else:
            d = {b.az: b for b in minden_beallitas()}
            rossz = [x for x in a.alkalmaz if x not in d]
            if rossz:
                raise MotorHiba(_("Ismeretlen beállítás: {n}", n=", ".join(rossz)))
            jo, hibak, figy = m.alkalmaz([d[x] for x in a.alkalmaz], lambda s: print(s, file=sys.stderr))
            e = {"jo": jo, "hibak": hibak, "figy": figy}
    except (MotorHiba, OSError) as h:
        e = {"jo": [], "hibak": [str(h)], "figy": []}
    print(json.dumps(e, ensure_ascii=False))
    return 1 if e["hibak"] else 0


def emelt_futtatas(*par):
    """Linux: ugyanez a script rendszergazdaként, a rendszer jelszókérő ablakával."""
    kod, ki = futtat(["pkexec", sys.executable, str(Path(__file__).resolve()), "--nyelv", _nyelv, *par], 600)
    m = re.search(r"^\{.*\}$", ki, re.M)
    if not m:
        raise MotorHiba(_("Nem kaptunk rendszergazdai jogot.") if kod in (126, 127) else ki[-300:])
    return json.loads(m[0])


# ==========================================================================
#  KEZELŐFELÜLET
# ==========================================================================
SZINEK = {
    "sotet": dict(hatter="#0f0e12", sav="#0a090c", kartya="#17161b", kartya2="#232129", keret="#2a2831",
                  szoveg="#eceaf0", halk="#a19eaa", fo="#7547f0", fo2="#8259f5", fo_szoveg="#ffffff", jel="#a688ff",
                  tiltott="#6d6a76", jo="#58c08a", figy="#e0a458", baj="#ef7076", info="#a19eaa"),
    "vilagos": dict(hatter="#fbfafc", sav="#f1eff5", kartya="#ffffff", kartya2="#e9e6ef", keret="#dcd9e3",
                    szoveg="#19171e", halk="#5d5967", fo="#6a3de0", fo2="#5b30ca", fo_szoveg="#ffffff", jel="#6a3de0",
                    tiltott="#8b8795", jo="#1d7a41", figy="#8f5200", baj="#b3261e", info="#5d5967")}
STILUS = """
* { font-size: @meretpx; color: @szoveg; }
QMainWindow, QScrollArea, #lap, QStackedWidget, QMessageBox, QDialog { background: @hatter; }
QToolTip { background: @kartya2; color: @szoveg; border: 1px solid @keret; padding: 4px 8px; }
#sav, #menusav { background: @sav; }
#sav QPushButton { text-align: left; padding: 5px 11px; border: 1px solid transparent; border-radius: 0; border-left: 3px solid transparent; background: transparent; color: @halk; }
#sav QPushButton:hover { background: @kartya; color: @szoveg; }
#sav QPushButton:checked { background: @kartya; color: @szoveg; border-left-color: @jel; }
#sav QPushButton:focus { border-color: @jel; }
#sav #jatekgomb { background: @kartya2; color: @szoveg; border: 1px solid @keret; border-radius: 6px; padding: 7px 11px; }
#sav #jatekgomb:hover { border-color: @tiltott; }
#sav #jatekgomb:checked { background: @fo; color: @fo_szoveg; border-color: @fo; }
#marka { font-size: @alcimpx; font-weight: 600; }
#cim { font-size: @cimpx; font-weight: 600; }
#alcim { font-size: @alcimpx; font-weight: 600; }
#halk { color: @halk; font-size: @kispx; }
#szakasz { color: @halk; font-size: @minipx; }
#szam { font-family: "Cascadia Mono", Consolas, "DejaVu Sans Mono", "Microsoft YaHei UI", "Noto Sans CJK SC", monospace; font-size: @nagypx; font-weight: 400; }
#kisszam { font-family: "Cascadia Mono", Consolas, "DejaVu Sans Mono", "Microsoft YaHei UI", "Noto Sans CJK SC", monospace; font-size: @cimpx; }
#figy { color: @figy; font-size: @kispx; }
#kod { color: @halk; font-family: "Cascadia Mono", Consolas, "DejaVu Sans Mono", "Microsoft YaHei UI", "Noto Sans CJK SC", monospace; font-size: @minipx; }
#billentyu { background: @kartya2; border: 1px solid @keret; border-radius: 4px; padding: 2px 6px; font-size: @minipx; }
#kartya { background: transparent; border: none; border-top: 1px solid @keret; }
#lista { background: transparent; border: none; }
#uzenet, #savalso { background: @kartya; border: none; border-left: 3px solid @jel; }
#oszlop { background: transparent; border: none; border-left: 1px solid @keret; }
#sor { background: transparent; border: none; border-top: 1px solid @kartya2; }
#sor:hover { background: @kartya; }
#vonal { background: @keret; border: none; }
QPushButton { background: @kartya2; border: 1px solid @keret; border-radius: 6px; padding: 7px 15px; }
QPushButton:hover { border-color: @tiltott; }
QPushButton:pressed { background: @keret; }
QPushButton:disabled { color: @tiltott; }
QPushButton:focus, QLineEdit:focus, QComboBox:focus { border: 1px solid @jel; }
QPushButton#fo { background: @fo; color: @fo_szoveg; border-color: @fo; }
QPushButton#fo:hover { background: @fo2; }
QPushButton#fo:focus { border-color: @szoveg; }
QPushButton#fo:disabled { background: @kartya2; color: @tiltott; border-color: @keret; }
QPushButton#csendes, QPushButton#terulet { background: transparent; border-color: transparent; }
QPushButton#csendes:hover, QPushButton#terulet:hover { background: @kartya2; }
QPushButton#csendes:focus, QPushButton#terulet:focus { border-color: @jel; }
QPushButton#terulet { text-align: left; color: @halk; padding: 7px 11px; }
QPushButton#terulet:checked { background: @kartya2; color: @szoveg; }
QSlider { background: transparent; min-height: 24px; }
QSlider::groove:horizontal { background: @kartya2; height: 4px; border-radius: 2px; }
QSlider::sub-page:horizontal { background: @fo; border-radius: 2px; }
QSlider::handle:horizontal { background: @szoveg; width: 14px; height: 14px; margin: -5px 0; border-radius: 7px; }
QSlider::handle:horizontal:focus { background: @jel; }
QSlider::handle:horizontal:disabled { background: @tiltott; }
#valto { background: @hatter; border: 1px solid @keret; border-radius: 6px; }
#valto QPushButton { background: transparent; border: 1px solid transparent; border-radius: 4px; padding: 3px 11px; color: @halk; }
#valto QPushButton:checked { background: @kartya2; color: @szoveg; border-color: @keret; }
#valto QPushButton:focus { border-color: @jel; }
QLineEdit, QComboBox { background: @kartya; border: 1px solid @keret; border-radius: 6px; padding: 7px 11px; }
QComboBox::drop-down { border: none; width: 26px; }
QComboBox::down-arrow { image: url("@nyil"); width: 12px; height: 12px; }
QComboBox QAbstractItemView { background: @kartya; border: 1px solid @keret; selection-background-color: @kartya2; selection-color: @szoveg; }
QTableWidget { background: transparent; border: none; }
QHeaderView { background: transparent; border: none; }
QHeaderView::section { background: transparent; color: @halk; font-size: @minipx; border: none; border-bottom: 1px solid @keret; padding: 6px 4px; }
QProgressBar { background: @kartya2; border: none; border-radius: 1px; max-height: 3px; }
QProgressBar::chunk { background: @jel; border-radius: 1px; }
QScrollBar:vertical { background: transparent; width: 10px; }
QScrollBar::handle:vertical { background: @keret; border-radius: 5px; min-height: 32px; }
QScrollBar::handle:vertical:hover { background: @tiltott; }
QScrollBar::add-line, QScrollBar::sub-line { height: 0; }
QCheckBox { spacing: 10px; }
QCheckBox::indicator { width: 16px; height: 16px; border: 1px solid @tiltott; border-radius: 4px; background: @hatter; }
QCheckBox::indicator:hover, QCheckBox:focus::indicator { border-color: @jel; }
QCheckBox::indicator:checked { background: @fo; border-color: @fo; image: url("@pipa"); }
QCheckBox::indicator:disabled { border-color: @keret; background: @kartya2; }
QMenu { background: @kartya; border: 1px solid @keret; padding: 4px; } QMenu::item { padding: 6px 16px; }
QMenu::item:selected { background: @kartya2; }
"""
KOCK = {1: ("Biztonságos", "jo"), 2: ("Óvatosan", "figy"), 3: ("Kockázatos", "baj")}
BIZ = {"d": "dokumentált", "k": "közösségi tapasztalat", "n": "nincs bizonyíték"}
ALLAPOT = {"be": "Bekapcsolva", "reszben": "Részben", "ki": "Kikapcsolva",
           "ismeretlen": "Csak rendszergazdaként látszik"}
MERETEK = {"Kicsi": 13, "Normál": 14, "Nagy": 17}
PRESENTMON_OLDAL = "https://github.com/GameTechDev/PresentMon/releases"
# Vonalas jelek 24×24-es rácson: v = vonal, k = kör (x, y, r), t = téglalap (x, y, sz, m, r), i = ív (x, y, sz, m, tól, fok)
JELEK = {
    "menu": (("v", 4, 7, 20, 7), ("v", 4, 12, 20, 12), ("v", 4, 17, 20, 17)),
    "attekintes": (("i", 3, 4, 18, 18, -30, 240), ("v", 12, 13, 16, 9), ("k", 12, 13, 1)),
    "beallitasok": (("v", 4, 7, 13, 7), ("k", 16, 7, 2.5), ("v", 18.5, 7, 20, 7),
                    ("v", 4, 17, 6, 17), ("k", 8.5, 17, 2.5), ("v", 11, 17, 20, 17)),
    "jatekok": (("t", 2, 6, 20, 12, 6), ("v", 6, 12, 10, 12), ("v", 8, 10, 8, 14), ("k", 15.5, 13.5, .6), ("k", 18, 10.5, .6)),
    "jatekmod": (("v", 13, 3, 5, 14, 11, 14, 11, 21, 19, 10, 13, 10, 13, 3),),
    "meresek": (("v", 2, 12, 6, 12, 9, 4, 15, 20, 18, 12, 22, 12),),
    "gep": (("t", 5, 5, 14, 14, 2), ("t", 9.5, 9.5, 5, 5, 1), ("v", 9, 2, 9, 5), ("v", 15, 2, 15, 5), ("v", 9, 19, 9, 22),
            ("v", 15, 19, 15, 22), ("v", 2, 9, 5, 9), ("v", 2, 15, 5, 15), ("v", 19, 9, 22, 9), ("v", 19, 15, 22, 15)),
    "halozat": (("k", 12, 12, 9), ("v", 3, 12, 21, 12), ("t", 8, 3, 8, 18, 9)),
    "tisztito": (("v", 4, 7, 20, 7), ("v", 6, 7, 7, 20, 17, 20, 18, 7), ("v", 9, 7, 9, 4, 15, 4, 15, 7)),
    "hardver": (("t", 2, 7, 20, 11, 1.5), ("k", 9, 12.5, 3), ("v", 15, 10.5, 19, 10.5), ("v", 15, 14.5, 19, 14.5), ("v", 5, 18, 5, 21)),
    "bios": (("t", 3, 4, 18, 16, 2), ("v", 7, 9, 10, 12, 7, 15), ("v", 12, 15, 17, 15)),
    "appok": (("t", 4, 4, 7, 7, 1.5), ("t", 13, 4, 7, 7, 1.5), ("t", 4, 13, 7, 7, 1.5), ("t", 13, 13, 7, 7, 1.5)),
    "indulas": (("v", 12, 3, 12, 12), ("i", 4, 5, 16, 16, 130, 280)),
    "vissza": (("v", 8, 4, 3, 9, 8, 14), ("v", 3, 9, 14, 9), ("i", 8.5, 9, 11, 11, -90, 180), ("v", 14, 20, 8, 20)),
    "program": (("k", 12, 12, 3), ("k", 12, 12, 7), ("v", 12, 2, 12, 5), ("v", 12, 19, 12, 22), ("v", 2, 12, 5, 12),
                ("v", 19, 12, 22, 12), ("v", 4.9, 4.9, 7, 7), ("v", 17, 17, 19.1, 19.1), ("v", 4.9, 19.1, 7, 17), ("v", 17, 7, 19.1, 4.9)),
    "pipa": (("v", 5, 12.5, 10, 17.5, 19, 7),), "ures": (("k", 12, 12, 8),),
    "kesz": (("k", 12, 12, 9), ("v", 8, 12.5, 11, 15.5, 16, 9.5)),
    "le": (("v", 6, 9, 12, 15, 18, 9),), "fel": (("v", 6, 15, 12, 9, 18, 15),), "tovabb": (("v", 9, 6, 15, 12, 9, 18),),
    "bezar": (("v", 6, 6, 18, 18), ("v", 18, 6, 6, 18)),
    "figyelj": (("v", 12, 4, 21, 20, 3, 20, 12, 4), ("v", 12, 10, 12, 14), ("k", 12, 17, .5)),
    "info": (("k", 12, 12, 9), ("v", 12, 11, 12, 16), ("k", 12, 8, .5))}
JELEK["baj"], JELEK["jo"] = JELEK["figyelj"], JELEK["kesz"]


def torheto(s):
    """Láthatatlan törési pontok a hosszú, szóköz nélküli nevekbe, hogy keskeny ablakban is kiférjenek."""
    return re.sub(r"\S{20,}", lambda m: re.sub(r"(?<=[\\/_.-])(?=\w)|(?<=[a-z])(?=[A-Z])", "\u200b", m[0]), s)


def valtozas_sor(nev, regi, uj):
    """„név:  régi → új”; ahol nincs kiolvasható régi érték (regi=None), csak az új."""
    return f"{nev}:  {uj}" if regi is None else nev if regi == uj == "–" else f"{nev}:  {regi} → {uj}"


def ertek_szoveg(x):
    if x is None or x == "":
        return "–"
    if isinstance(x, (bytes, bytearray)):
        x = x.hex(" ")
    elif isinstance(x, (list, tuple)):
        x = ", ".join(map(str, x))
    x = str(x)
    return x if len(x) <= 44 else x[:43] + "…"


def most_ertek(m):
    """Egy művelet vagy naplóbejegyzés mostani értéke; ami nem olvasható, az None."""
    nev = m.get("nev", m.get("ertek_nev"))
    if m["t"] == "reg":
        r = reg_olvas(m["gy"], m["ut"], m["ertek_nev"] if "ertek_nev" in m else m["nev"])
        return r[0] if r else None
    if m["t"] == "bcd":
        return bcd_olvas(m.get("ertek_nev", nev))
    if m["t"] == "parancs":
        return Parancsok.olvas(m.get("ertek_nev", nev))
    if m["t"] == "sysctl":
        return _lx_olvas(_sysctl_ut(m.get("ertek_nev", nev)))
    return None


def valtozasok(b, naplo):
    """[(név, régi, új)]: mit ír át egy beállítás, vagy mit írt már át."""
    try:
        mar = [n for n in naplo if n["beallitas"] == b.az]
        if mar:
            return [(str(n.get("ertek_nev") or n["t"]),
                     ertek_szoveg(dekodol(n["regi"]) if n["t"] == "reg" and n.get("volt") else n.get("regi")),
                     ertek_szoveg(most_ertek(n))) for n in mar]
        ki = []
        for m in b.muveletek():
            nev = next((str(m[k]) for k in ("nev", "ut", "fajl", "id") if m.get(k)), m["t"])
            cel = m.get("ertek")
            if m["t"] == "reg":
                cel = Motor.cel_ertek(m)
            if m["t"] in ("feladat", "egyseg"):
                ki.append((nev, None, _(ALLAPOT["be" if m.get("be") else "ki"])))
            else:
                ki.append((nev, ertek_szoveg(most_ertek(m)), ertek_szoveg(None if callable(cel) else cel)))
        return ki
    except (OSError, MotorHiba, KeyError):
        return []


def felulet():
    from collections import deque

    from PySide6.QtCore import (QEvent, QLockFile, QObject, QPoint, QPointF, QRect, QRectF, QRunnable, QSize, Qt, QThreadPool, QTimer, QUrl,
                                Signal)
    from PySide6.QtGui import (QColor, QDesktopServices, QIcon, QKeySequence, QPainter, QPalette, QPen,
                               QPixmap, QPolygonF, QShortcut)
    from PySide6.QtWidgets import (
        QApplication, QBoxLayout, QButtonGroup, QCheckBox, QComboBox, QFileDialog, QFrame, QGridLayout, QHBoxLayout,
        QHeaderView, QLabel, QLayout, QLineEdit, QMainWindow, QMenu, QMessageBox, QProgressBar, QPushButton,
        QScrollArea, QSizePolicy, QSlider, QStackedWidget, QSystemTrayIcon, QTableWidget, QTableWidgetItem, QVBoxLayout,
        QWidget)

    class Jel(QObject):
        kesz = Signal(object)
        hiba = Signal(str)
        allas = Signal(str)

    class Munka(QRunnable):
        def __init__(self, fv):
            super().__init__()
            self.fv, self.jel = fv, Jel()
            self.setAutoDelete(False)

        def run(self):
            try:
                self.jel.kesz.emit(self.fv(self.jel.allas.emit))
            except Exception as h:                       # a szálból minden hiba a felületre kerül
                self.jel.hiba.emit(str(h) or type(h).__name__)

    # --- építőelemek ---
    def rajzol(nev, szin, meret=18):
        p = QPixmap(meret * 3, meret * 3)
        p.fill(Qt.transparent)
        f = QPainter(p)
        f.setRenderHint(QPainter.Antialiasing)
        f.scale(meret / 8, meret / 8)
        f.setPen(QPen(QColor(szin), 1.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        for fajta, *a in JELEK[nev]:
            if fajta == "v":
                f.drawPolyline(QPolygonF([QPointF(*x) for x in zip(a[::2], a[1::2])]))
            elif fajta == "k":
                f.drawEllipse(QPointF(a[0], a[1]), a[2], a[2])
            elif fajta == "t":
                f.drawRoundedRect(QRectF(*a[:4]), a[4], a[4])
            else:
                f.drawArc(QRectF(*a[:4]), a[4] * 16, a[5] * 16)
        f.end()
        p.setDevicePixelRatio(3)
        return p

    def menujel(nev, szin):
        """A menü jele, jobb oldalt 4 képpont üres hellyel, hogy a felirat ne tapadjon rá."""
        p = QPixmap(66, 54)
        p.fill(Qt.transparent)
        f = QPainter(p)
        f.drawPixmap(0, 0, 54, 54, rajzol(nev, szin))
        f.end()
        return p

    def meret_szoveg(bajt):
        return f"{bajt / 2**30:.1f} GB" if bajt >= 2**30 else f"{bajt / 2**20:.0f} MB"

    def jelkep(nev, szin, meret=18):
        c = QLabel()
        c.setPixmap(rajzol(nev, szin, meret))
        c.setFixedWidth(meret)
        return c

    def pont_le(s):
        """A magában álló mondat végéről lemarad a pont; több mondatnál megmarad."""
        return s[:-1] if re.search(r"[^.]\.$", s) and not re.search(r"[.!?]\s", s) else s

    def cimke(szoveg, nev=None, tordel=True):
        szoveg = pont_le(szoveg)
        c = QLabel(torheto(szoveg) if tordel and "<" not in szoveg else szoveg)
        c.setWordWrap(tordel)
        if nev:
            c.setObjectName(nev)
        return c

    def gomb(szoveg, fv, nev=None):
        g = QPushButton(szoveg)
        if nev:
            g.setObjectName(nev if isinstance(nev, str) else "fo")
        g.setCursor(Qt.PointingHandCursor)
        g.setFocusPolicy(Qt.TabFocus)
        g.clicked.connect(lambda: fv())
        return g

    class Folyo(QLayout):
        """Egymás melletti elemek; ami nem fér ki, új sorba kerül."""

        def __init__(self, szulo):
            super().__init__(szulo)
            self.e = []

        def addItem(self, e):
            self.e.append(e)

        def count(self):
            return len(self.e)

        def itemAt(self, i):
            return self.e[i] if 0 <= i < len(self.e) else None

        def takeAt(self, i):
            return self.e.pop(i) if 0 <= i < len(self.e) else None

        def expandingDirections(self):
            return Qt.Orientation(0)

        def hasHeightForWidth(self):
            return True

        def heightForWidth(self, sz):
            return self.rak(QRect(0, 0, sz, 0), False)

        def lathato(self):
            return [e for e in self.e if not e.isEmpty()]

        def meret(self, szelesseg, magas):
            m = self.contentsMargins()
            return QSize(szelesseg + m.left() + m.right(), magas + m.top() + m.bottom())

        def sizeHint(self):
            m = [e.sizeHint() for e in self.lathato()]
            return self.meret(sum(x.width() for x in m) + self.spacing() * max(0, len(m) - 1),
                              max((x.height() for x in m), default=0))

        def minimumSize(self):
            m = [e.minimumSize() for e in self.lathato()]
            return self.meret(max((x.width() for x in m), default=0), max((x.height() for x in m), default=0))

        def setGeometry(self, r):
            super().setGeometry(r)
            self.rak(r, True)

        def rak(self, r, tenyleg):
            b = r.marginsRemoved(self.contentsMargins())
            sorok, x = [[]], 0
            for e in self.lathato():
                m = e.sizeHint().boundedTo(QSize(max(b.width(), e.minimumSize().width()), 9999))
                if sorok[-1] and x + m.width() > b.width():
                    sorok.append([])
                    x = 0
                sorok[-1].append((e, m, x))
                x += m.width() + self.spacing()
            y = b.y()
            for s in sorok:
                magas = max((m.height() for _e, m, _x in s), default=0)
                if tenyleg:
                    for e, m, x in s:
                        e.setGeometry(QRect(QPoint(b.x() + x, y + (magas - m.height()) // 2), m))
                y += magas + self.spacing()
            return y - self.spacing() - r.y() + self.contentsMargins().bottom()

    def sorba(*elemek):
        """Elemek egymás mellett, balra igazítva; keskeny helyen több sorban."""
        w = QWidget()
        s = Folyo(w)
        s.setContentsMargins(0, 8, 0, 4)
        s.setSpacing(8)
        for x in elemek:
            s.addWidget(x)
        return w

    class HosszuLista(QScrollArea):
        """Sok sornál az átméretezés végén tördel újra, nem minden képkockánál."""

        def __init__(self):
            super().__init__()
            self.ora = QTimer(self)
            self.ora.setSingleShot(True)
            self.ora.timeout.connect(self.enged)

        def resizeEvent(self, e):
            if e.size().width() != e.oldSize().width() and self.isVisible() and e.oldSize().width() > 0:
                if not self.ora.isActive():
                    self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
                    self.setWidgetResizable(False)
                self.ora.start(70)
            super().resizeEvent(e)

        def enged(self):
            self.setWidgetResizable(True)
            self.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)

    class Oszlopok(QWidget):
        """Egyforma oszlopok; ha egyre kevesebb jutna a kell képpontnál, egymás alá kerülnek."""

        def __init__(self, kell):
            super().__init__()
            self.kell, self.alatt, self.o = kell, False, []
            self.l = QBoxLayout(QBoxLayout.LeftToRight, self)
            self.l.setContentsMargins(0, 0, 0, 0)
            self.l.setSpacing(0)

        def uj(self, koz=0):
            w = QFrame()
            w.setObjectName("oszlop" if self.o else "")
            v = QVBoxLayout(w)
            v.setContentsMargins(16 if self.o else 0, 0, 16, 0)
            v.setSpacing(koz)
            self.o.append(w)
            self.l.addWidget(w, 1)
            return v

        def minimumSizeHint(self):
            return QSize(max((w.minimumSizeHint().width() for w in self.o), default=0), super().minimumSizeHint().height())

        def resizeEvent(self, e):
            super().resizeEvent(e)
            alatt = self.width() < self.kell * len(self.o)
            if alatt == self.alatt:
                return
            self.alatt = alatt
            self.l.setDirection(QBoxLayout.TopToBottom if alatt else QBoxLayout.LeftToRight)
            self.l.setSpacing(16 if alatt else 0)
            for w in self.o[1:]:
                w.setObjectName("" if alatt else "oszlop")
                w.style().unpolish(w)
                w.style().polish(w)
                w.layout().setContentsMargins(0 if alatt else 16, 0, 16, 0)
            self.updateGeometry()

    def kartya(*elemek, belso=20, koz=4):
        k = QFrame()
        k.setObjectName("kartya")
        e = QVBoxLayout(k)
        e.setContentsMargins(0, 16 if belso > 8 else 12, 0, 16 if belso > 8 else 12)
        e.setSpacing(koz)
        for x in elemek:
            e.addWidget(x)
        return k

    class Sor(QFrame):
        """Kattintható sor: a teljes felülete gomb."""
        katt = Signal()

        def __init__(self, *elemek, behuzas=0):
            super().__init__()
            self.setObjectName("sor")
            self.s = QHBoxLayout(self)
            self.s.setContentsMargins(behuzas, 8, 8, 8)
            self.s.setSpacing(12)
            self.setMinimumHeight(40)
            for x in elemek:
                self.s.addWidget(x, 1 if type(x) is QWidget else 0)

        def mouseReleaseEvent(self, e):
            if e.button() == Qt.LeftButton and self.rect().contains(e.position().toPoint()):
                self.katt.emit()

    def ketsoros(cim, leiras="", *tovabbi):
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(2)
        v.addWidget(cimke(cim))
        if leiras:
            v.addWidget(cimke(leiras, "halk"))
        for x in tovabbi:
            v.addWidget(x)
        return w

    class Kapcsolo(QCheckBox):
        """Be/ki kapcsoló a jelölőnégyzet helyett."""

        def __init__(self, nev, szinek):
            super().__init__()
            self.sz = szinek
            self.setAccessibleName(nev)
            self.setCursor(Qt.PointingHandCursor)
            self.setFixedSize(40, 24)

        def hitButton(self, p):
            return self.rect().contains(p)

        def paintEvent(self, _e):
            f = QPainter(self)
            f.setRenderHint(QPainter.Antialiasing)
            be, el = self.isChecked(), self.isEnabled()
            f.setOpacity(1 if el else .45)
            f.setPen(QPen(QColor(self.sz["szoveg"] if self.hasFocus() else self.sz["fo"] if be else self.sz["tiltott"]), 1))
            f.setBrush(QColor(self.sz["fo"] if be else self.sz["kartya2"]))
            f.drawRoundedRect(QRectF(1.5, 2.5, 37, 19), 9.5, 9.5)
            f.setPen(Qt.NoPen)
            f.setBrush(QColor("#ffffff" if be else self.sz["halk"]))
            f.drawEllipse(QPointF(28.5 if be else 11.5, 12), 6, 6)
            f.end()

    class Valaszto(QComboBox):
        """Görgetés közben véletlenül nem állítódik át."""

        def __init__(self):
            super().__init__()
            self.setFocusPolicy(Qt.TabFocus)

        def wheelEvent(self, e):
            e.ignore()

    class Grafikon(QWidget):
        """Telemetria: a videokártya kitöltött vonala, mögötte a processzor, perces osztással."""

        def __init__(self, adat, szinek):
            super().__init__()
            self.adat, self.sz = adat, szinek
            self.setMinimumHeight(160)
            self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)

        def sizeHint(self):
            return QSize(480, 200)

        def paintEvent(self, _e):
            f = QPainter(self)
            f.setRenderHint(QPainter.Antialiasing)
            sz, m = self.width() - 40, self.height() - 28
            b = f.font()
            b.setPixelSize(11)
            f.setFont(b)
            for ert in (0, 50, 100):
                y = 6 + m * (1 - ert / 100)
                f.setPen(QPen(QColor(self.sz["keret"]), 1))
                f.drawLine(QPointF(0, y), QPointF(sz, y))
                f.setPen(QColor(self.sz["halk"]))
                f.drawText(QRectF(sz + 4, y - 8, 36, 16), Qt.AlignRight | Qt.AlignVCenter, f"{ert}%")
            for i in range(0, 13):                       # 15 másodpercenként egy osztás, percenként hosszabb
                x = sz * i / 12
                f.setPen(QPen(QColor(self.sz["tiltott" if i % 4 == 0 else "keret"]), 1))
                f.drawLine(QPointF(x, 6 + m), QPointF(x, 6 + m + (6 if i % 4 == 0 else 3)))
                if i % 4 == 0:
                    f.setPen(QColor(self.sz["halk"]))
                    p = i // 4 - 3
                    f.drawText(QRectF(min(max(0, x - 30), sz - 60), 6 + m + 6, 60, 16),
                               Qt.AlignLeft if not i else Qt.AlignRight if i == 12 else Qt.AlignHCenter,
                               _("{n} perc", n=str(p).replace("-", "−")) if p else _("most"))
            veg = self.adat[-1][2] if self.adat else 0
            for i, szin, vast in ((0, self.sz["tiltott"], 1.2), (1, self.sz["jel"], 1.8)):
                szakasz, elozo = [], 0                   # szünet után (rejtett ablak) új vonal kezdődik
                for x in self.adat:
                    if x[i] is None or veg - x[2] > 180:
                        continue
                    if not szakasz or x[2] - elozo > 12:
                        szakasz.append([])
                    elozo = x[2]
                    szakasz[-1].append(QPointF(sz * (1 - (veg - x[2]) / 180), 6 + m * (1 - x[i] / 100)))
                for pontok in szakasz:
                    pont = QPolygonF(pontok)
                    if i:
                        s = QColor(szin)
                        s.setAlpha(38)
                        f.setPen(Qt.NoPen)
                        f.setBrush(s)
                        f.drawPolygon(QPolygonF([*pontok, QPointF(pontok[-1].x(), 6 + m), QPointF(pontok[0].x(), 6 + m)]))
                    f.setPen(QPen(QColor(szin), vast, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
                    f.setBrush(Qt.NoBrush)
                    f.drawPolyline(pont)
            f.end()

    class Magok(QWidget):
        """Driveridő magonként: egy oszlop egy processzorszál."""

        def __init__(self, magok, szinek):
            super().__init__()
            self.magok, self.sz = magok, szinek
            self.setFixedHeight(120)

        def paintEvent(self, _e):
            f = QPainter(self)
            f.setRenderHint(QPainter.Antialiasing)
            csucs = max(5, *(a + b for a, b in self.magok))
            w = min(48, self.width() / len(self.magok))
            b = f.font()
            b.setPixelSize(11)
            f.setFont(b)
            ritka = max(1, math.ceil(28 / w))            # sok magnál, keskeny helyen nem mindegyik kap számot
            for i, m in enumerate(self.magok):
                o = sum(m)
                h = 80 * o / csucs
                f.setPen(Qt.NoPen)
                f.setBrush(QColor(self.sz["jel" if o == max(map(sum, self.magok)) and o else "tiltott"]))
                res = min(4, w / 6)
                f.drawRect(QRectF(i * w + res, 96 - max(h, 1), w - 2 * res, max(h, 1)))
                f.setPen(QColor(self.sz["halk"]))
                if i % ritka:
                    continue
                f.drawText(QRectF(i * w, 100, w, 16), Qt.AlignCenter, str(i))
                f.drawText(QRectF(i * w, 80 - max(h, 1), w, 14), Qt.AlignCenter, f"{o:.1f}" if o >= .05 else "")
            f.end()

    class Osszevetes(QWidget):
        """Előtte és utána sávok, közös skálán."""

        def __init__(self, sorok, szinek):
            super().__init__()
            self.sorok, self.sz = sorok, szinek          # [(név, előtte, utána)]
            self.setFixedHeight(56 * len(sorok))

        def paintEvent(self, _e):
            f = QPainter(self)
            f.setRenderHint(QPainter.Antialiasing)
            csucs = max(max(a, b) for _n, a, b in self.sorok) or 1
            hely = self.width() - 220
            for i, (nev, a, b) in enumerate(self.sorok):
                y = i * 56
                f.setPen(QColor(self.sz["halk"]))
                f.drawText(QRectF(0, y, 100, 48), Qt.AlignVCenter | Qt.TextWordWrap, nev)
                for j, (x, szin) in enumerate(((a, "tiltott"), (b, "jel"))):
                    f.setPen(Qt.NoPen)
                    f.setBrush(QColor(self.sz[szin]))
                    w = max(4, hely * x / csucs)
                    f.drawRoundedRect(QRectF(108, y + 6 + j * 20, w, 12), 3, 3)
                    f.setPen(QColor(self.sz["szoveg" if j else "halk"]))
                    f.drawText(QRectF(116 + w, y + 2 + j * 20, 100, 20), Qt.AlignVCenter, f"{x:.0f} FPS")
            f.end()

    def tablazat(fejlec):
        """Csak akkor látszik, ha van benne adat; akkora, amekkora a tartalma."""
        t = QTableWidget(0, len(fejlec))
        t.setHorizontalHeaderLabels(fejlec)
        for i in range(len(fejlec)):
            t.horizontalHeaderItem(i).setTextAlignment((Qt.AlignRight if i else Qt.AlignLeft) | Qt.AlignVCenter)
        t.verticalHeader().hide()
        t.verticalHeader().setDefaultSectionSize(32)
        t.setShowGrid(False)
        t.setEditTriggers(QTableWidget.NoEditTriggers)
        t.setSelectionMode(QTableWidget.NoSelection)
        t.setFocusPolicy(Qt.NoFocus)
        t.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        t.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        t.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        t.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        t.hide()
        return t

    def tolt(t, sorok):
        t.setRowCount(len(sorok))
        for i, s in enumerate(sorok):
            for j, x in enumerate(s):
                e = QTableWidgetItem(str(x))
                e.setTextAlignment((Qt.AlignRight if j else Qt.AlignLeft) | Qt.AlignVCenter)
                t.setItem(i, j, e)
        t.setFixedHeight(36 + 32 * len(sorok))
        t.setVisible(bool(sorok))

    def urites(elr):
        while elr.count():
            e = elr.takeAt(0)
            if e.widget():
                e.widget().hide()
                e.widget().deleteLater()

    def ikon():
        p = QPixmap(64, 64)
        p.fill(Qt.transparent)
        f = QPainter(p)
        f.setRenderHint(QPainter.Antialiasing)
        f.setPen(Qt.NoPen)
        f.setBrush(QColor("#0c0b0f"))
        f.drawRoundedRect(0, 0, 64, 64, 14, 14)
        f.setBrush(QColor("#a688ff"))
        for x in (11, 30):
            f.drawPolygon(QPolygonF([QPointF(x, 14), QPointF(x + 9, 14), QPointF(x + 23, 32),
                                     QPointF(x + 9, 50), QPointF(x, 50), QPointF(x + 14, 32)]))
        f.end()
        return QIcon(p)

    class Ablak(QMainWindow):
        LAPOK = {"attekintes": "Áttekintés", "beallitasok": "Beállítások", "jatekok": "Játékok", "jatekmod": "Játék mód",
                 "hardver": "Hardver", "meresek": "Mérések", "gep": "Gép ellenőrzése", "bios": "BIOS",
                 "halozat": "Hálózat", "tisztito": "Tisztító", "indulas": "Indulás", "appok": "Alkalmazások",
                 "vissza": "Visszavonás", "program": "Program"}
        SZAKASZ = {"beallitasok": "Hangolás", "meresek": "Ellenőrzés", "tisztito": "Karbantartás"}
        if not WIN:
            del LAPOK["hardver"], LAPOK["appok"]

        def __init__(self):
            super().__init__()
            self.b = Beallitasok()
            nyelv_beallit(self.b["nyelv"])
            self.setWindowTitle(NEV)
            self.setWindowIcon(ikon())
            hely = QApplication.primaryScreen().availableGeometry()
            sz, m = self.b.get("ablak") or (1180, 800)
            self.resize(min(sz, hely.width()), min(m, hely.height()))
            self.root = rendszergazda()
            self.admin = self.root or (not WIN and bool(shutil.which("pkexec")))
            self.jm = JatekMod(self.b)
            self.homero = Homero()
            self.munkak, self.foglalt = set(), False
            self.kijelolt, self.allapotok, self.lista = set(), {}, []
            self.elozmeny = deque(maxlen=90)             # 3 perc, 2 másodpercenként
            self.gep_e = self.tiszt_e = self.fol_e = self.app_e = self.bios_e = self.gep_a = None
            self.kesz_lapok, self.lap_most = set(), "attekintes"
            self.gpu = Gpu() if WIN else None
            self.kesl_e = self.gpu_e = self.mem_e = None
            self.reg_s = []
            self.hal_s, self.dns_s, self.ido_s, self.naplo_s, self.jm_tett = [], [], [], [], []
            self.jatekfut = self.kilep = False
            self.elokeszult = self.beolvasva = False
            self.keskeny, self.oriz_ido, self.leptek = None, 0, 1
            self.figyelo = None
            self.naplohiba = self.m = None
            try:
                self.m = Motor()
            except MotorHiba as h:
                self.naplohiba = str(h)
            self.talca = QSystemTrayIcon(ikon(), self)
            self.talca.activated.connect(lambda ok: ok == QSystemTrayIcon.Trigger and self.elohoz())
            QApplication.styleHints().colorSchemeChanged.connect(
                lambda _s: self.b["tema"] == "rendszer" and self.epit(self.lap_most))
            QShortcut(QKeySequence.Find, self, self.keresesre)
            for i, k in enumerate(list(self.LAPOK)[:9]):
                QShortcut(QKeySequence(f"Ctrl+{i + 1}"), self, lambda k=k: self.lapra(k))
            QShortcut(QKeySequence("Ctrl+PgDown"), self, lambda: self.lap_lep(1))
            QShortcut(QKeySequence("Ctrl+PgUp"), self, lambda: self.lap_lep(-1))
            QShortcut(QKeySequence("Ctrl+M"), self, self.jatekmod_valt)
            self.hir_ora = QTimer(self)
            self.hir_ora.setSingleShot(True)
            self.hir_ora.timeout.connect(lambda: self.hir.hide())
            self.epit()
            self.ora = QTimer(self)
            self.ora.timeout.connect(self.utem)
            self.ora.start(2000)
            psutil.cpu_percent()
            self.hatter(self._elokeszit, self._elokeszult, zar=False)

        # --- takarékosság: rejtve, kicsinyítve és háttérben kevesebbet dolgozik ---
        def latszik(self):
            return self.isVisible() and not self.isMinimized()

        def utemez(self):
            lat = self.latszik()
            self.ora.start(2000 if lat and self.isActiveWindow() else 5000)
            if lat:
                takarekos(False)
                self.beolvas()
            else:
                QTimer.singleShot(1500, lambda: self.latszik() or takarekos(True))

        def beolvas(self):
            """A beállítások állapotát csak akkor olvassa be, amikor először látszik az ablak."""
            if self.elokeszult and not self.beolvasva:
                self.beolvasva = True
                self.hatter(lambda j: self._betolt(), self._elso, _("Beállítások beolvasása…"), zar=False)

        def showEvent(self, e):
            super().showEvent(e)
            self.utemez()
            QTimer.singleShot(50, self.utem)             # ne üres számokkal nyíljon

        def hideEvent(self, e):
            super().hideEvent(e)
            self.utemez()

        def changeEvent(self, e):
            super().changeEvent(e)
            if e.type() in (QEvent.WindowStateChange, QEvent.ActivationChange) and hasattr(self, "ora"):
                self.utemez()

        def resizeEvent(self, e):
            super().resizeEvent(e)
            self.igazit()

        def igazit(self, ujra=False):
            """Keskeny ablakban a menü felülre kerül, a területek listája legördülő lesz."""
            if not hasattr(self, "fejsav"):
                return
            sav = self.sav.sizeHint().width()
            k = self.width() < sav + 48 + 560 * self.leptek
            if ujra or k != self.keskeny:
                self.keskeny = k
                self.sav.setVisible(not k)
                self.fejsav.setVisible(k)
                self.jobb.setContentsMargins(*((16, 8, 8, 8) if k else (28, 20, 20, 12)))
            self.uz_l.setDirection(QBoxLayout.TopToBottom if self.width() < 680 * self.leptek else QBoxLayout.LeftToRight)
            if self.van("beallitasok"):
                hely = min(1200, self.width() - (24 if k else sav + 48))
                szuk = hely < self.ter_w.width() + 16 + 460 * self.leptek
                if ujra or szuk != self.ter_v.isVisibleTo(self.ter_v.parentWidget()):
                    self.ter_w.setVisible(not szuk)
                    self.ter_v.setVisible(szuk)
                    self.also_l.setDirection(QBoxLayout.TopToBottom if szuk else QBoxLayout.LeftToRight)
                    self.szurosor.setDirection(QBoxLayout.TopToBottom if szuk else QBoxLayout.LeftToRight)

        # --- váz ---
        @staticmethod
        def rajz(nev, szin, pontok):
            """Kis vonalas jel (pipa, nyíl); a stíluslap csak fájlból tud képet betölteni."""
            ut = BEALLITAS_MAPPA / f"{nev}.png"
            if not ut.exists():
                p = QPixmap(32, 32)
                p.fill(Qt.transparent)
                f = QPainter(p)
                f.setRenderHint(QPainter.Antialiasing)
                f.setPen(QPen(QColor(szin), 4.5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
                f.drawPolyline(QPolygonF([QPointF(*p_) for p_ in pontok]))
                f.end()
                p.save(str(ut))
            return ut.as_posix()

        def szin(self, n):
            return self.szinek[n]

        def tema(self):
            t = self.b["tema"]
            if t == "rendszer":
                t = "vilagos" if QApplication.styleHints().colorScheme() == Qt.ColorScheme.Light else "sotet"
            self.szinek = SZINEK[t]
            m = MERETEK.get(self.b["meret"], 14)
            self.leptek = m / 14
            ertek = {**self.szinek, "meret": m, "kis": round(m * .93), "mini": round(m * .86),
                     "alcim": round(m * 1.08), "cim": round(m * 1.5), "nagy": round(m * 2.3),
                     "pipa": self.rajz("pipa", "white", ((7, 17), (13, 23), (25, 9))),
                     "nyil": self.rajz("nyil", "#8b80a5", ((6, 11), (16, 21), (26, 11)))}
            s = re.sub(r"@(meret|kis|mini|alcim|cim|nagy)px", lambda x: f"{ertek[x[1]]}px", STILUS)
            QApplication.instance().setStyleSheet(re.sub(r"@(\w+)", lambda x: str(ertek[x[1]]), s))
            p = QPalette()
            for szerep, n in ((QPalette.Window, "hatter"), (QPalette.Base, "kartya"), (QPalette.Text, "szoveg"),
                              (QPalette.WindowText, "szoveg"), (QPalette.Button, "kartya2"),
                              (QPalette.ButtonText, "szoveg"), (QPalette.Highlight, "fo"), (QPalette.Accent, "fo"),
                              (QPalette.HighlightedText, "fo_szoveg"), (QPalette.PlaceholderText, "halk")):
                p.setColor(szerep, QColor(self.szinek[n]))
            QApplication.setPalette(p)

        def epit(self, lap="attekintes"):
            """Az egész felület (újra)építése; nyelv- és témaváltáskor is ez fut."""
            self.tema()
            hely = QApplication.primaryScreen().availableGeometry()
            self.setMinimumSize(min(round(480 * self.leptek), hely.width()), min(round(540 * self.leptek), hely.height() - 40))
            torzs = QWidget()
            torzs.setObjectName("lap")
            fo = QHBoxLayout(torzs)
            fo.setContentsMargins(0, 0, 0, 0)
            fo.setSpacing(0)
            sav = self.sav = QFrame()
            sav.setObjectName("sav")
            sl = QVBoxLayout(sav)
            sl.setContentsMargins(12, 16, 12, 16)
            sl.setSpacing(2)
            sl.addStrut(200)                             # legalább ennyi, hosszabb feliratnál több
            marka = QWidget()
            ml = QHBoxLayout(marka)
            ml.setContentsMargins(8, 0, 0, 16)
            ml.setSpacing(12)
            kep = QLabel()
            kep.setPixmap(ikon().pixmap(24, 24))
            ml.addWidget(kep)
            ml.addWidget(cimke(NEV, "marka", False), 1)
            sl.addWidget(marka)
            self.kesz_lapok = set()
            menusav = QWidget()                          # kis ablakban, nagy betűvel a menü görög
            menusav.setObjectName("menusav")
            ml = QVBoxLayout(menusav)
            ml.setContentsMargins(0, 0, 0, 0)
            ml.setSpacing(2)
            self.menu_g = self.gorgetos(menusav)
            self.menu_g.setObjectName("menusav")
            self.menu_g.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            sl.addWidget(self.menu_g, 1)
            jobb = self.jobb = QVBoxLayout()
            jobb.setSpacing(12)
            self.uzenet = QFrame()
            self.uzenet.setObjectName("uzenet")
            self.uz_l = QBoxLayout(QBoxLayout.LeftToRight, self.uzenet)
            self.uz_l.setContentsMargins(16, 8, 8, 8)
            ul = QHBoxLayout()
            ul.setSpacing(12)
            self.uz_szoveg = cimke("")
            self.uz_gomb = gomb("", lambda: self.uz_fv())
            ul.addWidget(jelkep("info", self.szin("jel")))
            ul.addWidget(self.uz_szoveg, 1)
            self.uz_l.addLayout(ul, 1)
            self.uz_l.addWidget(self.uz_gomb, 0, Qt.AlignLeft)
            self.hir = QFrame()
            self.hir.setObjectName("uzenet")
            hl = QHBoxLayout(self.hir)
            hl.setContentsMargins(16, 8, 8, 8)
            hl.setSpacing(12)
            self.hir_szoveg = cimke("")
            x = gomb("", self.hir.hide, "csendes")
            x.setIcon(QIcon(rajzol("bezar", self.szin("halk"))))
            x.setAccessibleName(_("Bezárás"))
            self.hir_jel = jelkep("kesz", self.szin("jo"))
            hl.addWidget(self.hir_jel)
            hl.addWidget(self.hir_szoveg, 1)
            hl.addWidget(x)
            self.hir.hide()
            self.lapok = QStackedWidget()
            self.csik = QProgressBar()
            self.csik.setRange(0, 0)
            self.csik.setTextVisible(False)
            self.csik.setVisible(bool(self.munkak))
            self.allas = cimke("", "halk")
            self.allas.setVisible(bool(self.munkak))
            self.fejsav = QWidget()                      # keskeny ablakban az oldalsáv helyett
            fl = QHBoxLayout(self.fejsav)
            fl.setContentsMargins(0, 0, 8, 0)
            fl.setSpacing(8)
            mg = gomb(_("Menü"), lambda: None)
            mg.setIcon(QIcon(menujel("menu", self.szin("jel"))))
            mg.setIconSize(QSize(22, 18))
            lm = QMenu(mg)
            lm.aboutToShow.connect(lambda: self.menut_tolt(lm))
            mg.clicked.connect(lambda: lm.popup(mg.mapToGlobal(QPoint(0, mg.height() + 4))))
            fl.addWidget(mg)
            fl.addStretch()
            self.jm_kis = gomb("", self.jatekmod_valt)
            self.jm_kis.setIcon(QIcon(menujel("jatekmod", self.szin("jel"))))
            self.jm_kis.setIconSize(QSize(22, 18))
            fl.addWidget(self.jm_kis)
            for w in (self.fejsav, self.uzenet, self.lapok, self.hir, self.csik, self.allas):
                jobb.addWidget(w, 1 if w is self.lapok else 0)
            fo.addWidget(sav)
            fo.addLayout(jobb, 1)
            self.csop = QButtonGroup(torzs)
            self.menu_b, self.tarto = {}, {}
            for i, (kulcs, nev) in enumerate(self.LAPOK.items()):
                self.tarto[kulcs] = QWidget()            # üres hely; a tartalom az első megnyitáskor készül el
                tl = QVBoxLayout(self.tarto[kulcs])
                tl.setContentsMargins(0, 0, 0, 0)
                self.lapok.addWidget(self.tarto[kulcs])
                if kulcs in self.SZAKASZ:
                    c = cimke(_(self.SZAKASZ[kulcs]), "szakasz", False)
                    c.setContentsMargins(14, 16, 0, 4)
                    ml.addWidget(c)
                elif kulcs == "program":
                    ml.addStretch()
                b = self.menu_b[kulcs] = QPushButton(_(nev))
                b.setCheckable(True)
                b.setFocusPolicy(Qt.TabFocus)
                b.setCursor(Qt.PointingHandCursor)
                ic = QIcon(menujel(kulcs, self.szin("halk")))
                ic.addPixmap(menujel(kulcs, self.szin("jel")), QIcon.Normal, QIcon.On)
                b.setIcon(ic)
                b.setIconSize(QSize(22, 18))
                if i < 9:
                    b.setToolTip(f"Ctrl+{i + 1}")
                b.clicked.connect(lambda _b=False, k=kulcs: self.lapra(k))
                self.csop.addButton(b, i)
                ml.addWidget(b)
            sl.addSpacing(8)
            self.jm_gomb = gomb("", self.jatekmod_valt, "jatekgomb")
            self.jm_gomb.setCheckable(True)
            ic = QIcon(menujel("jatekmod", self.szin("jel")))
            ic.addPixmap(menujel("jatekmod", self.szin("fo_szoveg")), QIcon.Normal, QIcon.On)
            self.jm_gomb.setIcon(ic)
            self.jm_gomb.setIconSize(QSize(22, 18))
            self.jm_gomb.setToolTip("Ctrl+M")
            sl.addWidget(self.jm_gomb)
            self.setCentralWidget(torzs)
            menu = QMenu(self)
            menu.addAction(_("Megnyitás"), self.elohoz)
            self.jm_menu = menu.addAction("", self.jatekmod_valt)
            menu.addSeparator()
            menu.addAction(_("Kilépés"), self.kilepes)
            self.talca.setContextMenu(menu)
            self.talca.setVisible(self.b["talcara"])
            self.jm_felirat()
            self.uzenet_frissit()
            self.menu_g.setMinimumWidth(menusav.sizeHint().width())
            self.lapra(lap)
            torzs.setFocusPolicy(Qt.ClickFocus)
            torzs.setFocus()
            self.igazit(True)

        def menut_tolt(self, menu):
            menu.clear()
            for kulcs, nev in self.LAPOK.items():
                if kulcs in self.SZAKASZ or kulcs == "program":
                    menu.addSeparator()
                a = menu.addAction(QIcon(menujel(kulcs, self.szin("jel" if kulcs == self.lap_most else "halk"))), _(nev),
                                   lambda k=kulcs: self.lapra(k))
                if kulcs == self.lap_most:
                    menu.setActiveAction(a)

        def van(self, kulcs):
            return kulcs in self.kesz_lapok

        def lapot_epit(self, kulcs):
            """Egy oldal tartalma; a már felépítettet nem bántja."""
            if self.van(kulcs):
                return
            belso = QWidget()
            belso.setObjectName("lap")
            l = QVBoxLayout(belso)
            l.setContentsMargins(0, 0, 12, 0)
            l.setSpacing(12)
            l.addWidget(cimke(_(self.LAPOK[kulcs]), "cim"))
            self.kesz_lapok.add(kulcs)
            belso.setMaximumWidth(1200)
            getattr(self, f"lap_{kulcs}")(l)
            if kulcs == "beallitasok":                   # itt csak a lista görög, a sáv alul marad
                self.tarto[kulcs].layout().addWidget(belso)
                self.igazit(True)
                if self.lista:
                    self.lista_epit()
            else:
                l.addStretch()
                self.tarto[kulcs].layout().addWidget(self.gorgetos(belso))

        @staticmethod
        def gorgetos(w, g=None):
            g = g or QScrollArea()
            g.setWidgetResizable(True)
            g.setFrameShape(QFrame.NoFrame)
            g.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
            g.setFocusPolicy(Qt.NoFocus)
            g.setWidget(w)
            return g

        def lapra(self, kulcs):
            self.lapot_epit(kulcs)
            self.lap_most = kulcs
            self.lapok.setCurrentWidget(self.tarto[kulcs])
            self.menu_b[kulcs].setChecked(True)
            self.menu_g.ensureWidgetVisible(self.menu_b[kulcs], 0, 8)
            if not self.isVisible():
                return
            for k, adat, fv in (("gep", self.gep_e, "gep_ellenoriz"), ("tisztito", self.tiszt_e, "tiszt_felmer"),
                                ("indulas", self.fol_e, "indulas_rajzol"), ("appok", self.app_e, "app_felmer"),
                                ("bios", self.bios_e, "bios_felmer")):
                if k == kulcs and adat is None:          # amit úgyis meg kellene nyomni, az magától fut
                    getattr(self, fv)()

        def lap_lep(self, merre):
            k = list(self.LAPOK)
            self.lapra(k[(k.index(self.lap_most) + merre) % len(k)])

        def keresesre(self):
            self.lapra("beallitasok")
            self.keres.setFocus()
            self.keres.selectAll()

        def elohoz(self):
            self.showNormal()
            self.raise_()
            self.activateWindow()

        def ertesit(self, szoveg, fajta="jo"):
            """Rövid visszajelzés alul; nem állít meg semmit. fajta: jo, info vagy figyelj."""
            self.hir_jel.setPixmap(rajzol(fajta, self.szin("figy" if fajta == "figyelj" else fajta)))
            self.hir_szoveg.setText(pont_le(szoveg))
            self.hir.show()
            self.hir_ora.start(9000)

        def hatter(self, fv, kesz=None, szoveg="", zar=True):
            """Hosszú művelet külön szálon; egyszerre egy módosító művelet futhat."""
            if zar and self.foglalt:
                self.ertesit(_("Várd meg, amíg az előző művelet befejeződik."), "info")
                return
            m = Munka(fv)
            volt = set(self.kesz_lapok)                  # nyelvváltás közben újraépül a felület: az eredménynek legyen helye
            self.munkak.add(m)
            self.foglalt |= zar
            self.csik.show()
            self.allas.setText(szoveg)
            self.allas.show()

            def vege():
                self.munkak.discard(m)
                if zar:
                    self.foglalt = False
                if not self.munkak:
                    self.csik.hide()
                    self.allas.hide()

            def jo(e):
                vege()
                for k in volt:
                    self.lapot_epit(k)
                if kesz:
                    kesz(e)

            def baj(h):
                vege()
                QMessageBox.warning(self, NEV, h)
                if zar:
                    self.frissit()
            m.jel.kesz.connect(jo)
            m.jel.hiba.connect(baj)
            m.jel.allas.connect(lambda s: self.allas.setText(s))
            QThreadPool.globalInstance().start(m)

        def kerdez(self, szoveg, igen):
            d = QMessageBox(self)
            d.setWindowTitle(NEV)
            d.setText(szoveg)
            i = d.addButton(igen, QMessageBox.AcceptRole)
            i.setObjectName("fo")
            d.addButton(_("Mégse"), QMessageBox.RejectRole)
            d.exec()
            return d.clickedButton() is i

        def uzenet_frissit(self):
            def mutat(sz, g, fv):
                self.uz_szoveg.setText(sz)
                self.uz_gomb.setText(g)
                self.uz_fv = fv
                self.uzenet.show()
            if self.naplohiba:
                mutat(self.naplohiba, _("Kilépés"), self.kilepes)
            elif not self.admin:
                mutat(_("Most csak nézelődhetsz. A módosításhoz rendszergazdai jog kell."),
                      _("Újraindítás rendszergazdaként"), self.adminkent)
                self.uz_gomb.setVisible(WIN)
            elif self.m.fuggo() and self.m.ujraindult():
                mutat(_("Újraindult a gép a módosítások után. Minden rendben működik? Ha az indulástól {p} "
                        "percig nem erősíted meg, a program mindet visszavonja, és újraindít.",
                        p=MEGEROSITES_PERC), _("Minden rendben"), self.megerosit)
            elif self.m.fuggo():
                mutat(_("A módosításokhoz újraindítás kell. Utána erősítsd meg, hogy minden működik."),
                      _("Újraindítás most"), self.ujraindit)
            else:
                self.uzenet.hide()

        def adminkent(self):
            """Újraindítás emelt joggal; a kijelölés megmarad."""
            par = "" if getattr(sys, "frozen", False) else f'"{Path(__file__).resolve()}"'
            self.b["kijelolt"] = sorted(self.kijelolt)
            self.b.ment()
            self.zar.unlock()
            if ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, par, None, 1) > 32:
                self.kilepes()
            else:
                self.b["kijelolt"] = []
                self.b.ment()
                self.zar.tryLock(0)

        def ujraindit(self):
            if self.kerdez(_("A gép most újraindul. Mentsd el, amin dolgozol."), _("Újraindítás")):
                futtat(["shutdown", "/r", "/t", "5"] if WIN else ["systemctl", "reboot"])

        def megerosit(self):
            self.hatter(lambda j: self.m.megerosit(), lambda _e: (self.uzenet_frissit(), self.osszegzes()))

        def _elokeszit(self, _j):
            """Ami rejtett indulásnál is kell: a félbemaradt visszavonás és játék mód rendezése."""
            if self.m and self.root and WIN:
                self.m.orseg_utan()
            self.jm.vissza_ha_maradt()

        def _elokeszult(self, _e):
            self.elokeszult = True
            self.utemez()

        def _betolt(self):
            with kozos_olvasas():
                lista = elerheto()
                return lista, {b.az: allapot(b) for b in lista}

        def _elso(self, e):
            self._betoltve(e)
            regi = set(self.b.get("kijelolt") or []) & {b.az for b in self.lista}
            if regi:
                self.b["kijelolt"] = []
                self.b.ment()
                self.kijelol(regi)

        def _betoltve(self, e):
            self.lista, self.allapotok = e
            if self.van("beallitasok"):
                self.lista_epit()
            self.osszegzes()

        def frissit(self):
            self.uzenet_frissit()
            self.vissza_rajzol()
            self.jatek_rajzol()
            self.hatter(lambda j: self._betolt(), self._betoltve, _("Állapot frissítése…"), zar=False)

        # --- áttekintés ---
        def lap_attekintes(self, l):
            self.csempe, self.csempe_al = {}, {}
            fej = Oszlopok(150 * self.leptek)
            for n, szin in (("Videokártya", "jel"), ("Processzor", "tiltott"), ("Memória", None)):
                v = fej.uj()
                v.addWidget(cimke((f"<span style='color:{self.szin(szin)}'>▬</span>&nbsp; " if szin else "") + _(n),
                                  "halk", False))
                self.csempe[n] = cimke("–", "szam", False)
                self.csempe_al[n] = cimke("", "szakasz")
                v.addWidget(self.csempe[n])
                v.addWidget(self.csempe_al[n])
            self.graf = Grafikon(self.elozmeny, self.szinek)
            l.addWidget(fej)
            l.addWidget(self.graf)
            self.elcs_sz = cimke("")
            self.elcsuszott = kartya(self.elcs_sz, sorba(gomb(_("Kijelölés újra"), self.elcsuszott_kijelol)))
            self.elcsuszott.hide()
            l.addWidget(self.elcsuszott)
            self.lepes_k = kartya(belso=8)
            self.lepesek = QVBoxLayout()
            self.lepes_k.layout().addLayout(self.lepesek)
            l.addWidget(self.lepes_k)
            k = kartya(cimke(_("Profilok"), "alcim"))
            self.ossz = cimke(_("Beállítások beolvasása…"), "halk")
            k.layout().addWidget(self.ossz)
            r = Oszlopok(190 * self.leptek)
            r.l.setContentsMargins(0, 12, 0, 0)
            self.prof_sz = {}
            for nev, sz in PROFILOK.items():
                v = r.uj(4)
                v.addWidget(cimke(_(nev)))
                self.prof_sz[nev] = cimke("–", "kisszam", False)
                v.addWidget(self.prof_sz[nev])
                v.addWidget(cimke(_(sz), "halk"))
                v.addStretch()
                v.addWidget(sorba(gomb(_("Kijelölés"), lambda n=nev: self.profilt(n), nev == "Kiegyensúlyozott")))
            k.layout().addWidget(r)
            l.addWidget(k)
            self.csempe_felirat()
            if self.lista:
                self.osszegzes()

        def csempe_felirat(self):
            """A gép valódi alkatrészei a számok alatt."""
            cpu = ""
            if WIN:
                r = reg_olvas("HKLM", r"HARDWARE\DESCRIPTION\System\CentralProcessor\0", "ProcessorNameString")
                cpu = re.sub(r"\((R|TM)\)|CPU|@.*|\d+th Gen|\d+-Core Processor", "", r[0]) if r else ""
            else:
                cpu = bios_adatok()["cpu"]
            g = self.gpu.adat() if self.gpu else None
            m = psutil.virtual_memory()
            self.csempe_al["Processzor"].setText(" ".join(cpu.split()))
            self.csempe_al["Videokártya"].setText(g["nev"].replace("NVIDIA ", "") if g else "")
            self.csempe_al["Memória"].setText(f"{m.total / 2**30:.0f} GB")

        def lepes_rajzol(self):
            """Mindig csak a következő teendő látszik, és hogy hányadik."""
            if not self.van("attekintes"):
                return
            urites(self.lepesek)
            alk = bool(self.m and self.m.alkalmazott())
            ab = self.b.get("ab")
            lep = [("Ellenőrizd a gépet", bool(self.b.get("gep_nezve")), lambda: self.lapra("gep")),
                   ("Alkalmazz egy profilt", alk, lambda: self.profilt("Kiegyensúlyozott")),
                   ("Indítsd újra, és erősítsd meg", alk and not self.m.fuggo(), None),
                   ("Mérd meg, segített-e", bool(ab and ab["utana"]), lambda: self.lapra("meresek"))]
            n = next((i for i, x in enumerate(lep) if not x[1]), None)
            self.lepes_k.setVisible(n is not None)
            if n is None:
                return
            sz, _k, fv = lep[n]
            s = Sor(cimke(f"{n + 1}/4", "kisszam", False), ketsoros(_("Következő lépés"), _(sz)))
            s.setObjectName("")
            if fv:
                s.s.addWidget(gomb(_("Megnyitás"), fv))
            self.lepesek.addWidget(s)

        def osszegzes(self):
            if not self.van("attekintes"):
                return
            for n, c in self.prof_sz.items():
                db = sum(self.allapotok.get(a) != "be" for a in profil(n, self.lista))
                c.setText(_("{n} módosítás", n=db) if db else _("Kész"))
            gy = [b for b in self.lista if b.gyors]
            self.ossz.setText(_("{a} ajánlott beállításból {b} már be van állítva. Összesen {c} illik erre a gépre.",
                                a=len(gy), b=sum(self.allapotok.get(b.az) == "be" for b in gy), c=len(self.lista)))
            alk = self.m.alkalmazott() if self.m else set()
            self.elcs = {b.az for b in self.lista if b.az in alk and self.allapotok.get(b.az) in ("ki", "reszben")}
            var = self.m and WIN and self.m.fuggo()
            self.elcsuszott.setVisible(bool(self.elcs) and not var)
            self.elcs_sz.setText(_("{n} beállításodat egy frissítés vagy más program visszaírta.", n=len(self.elcs)))
            self.lepes_rajzol()

        def elcsuszott_kijelol(self):
            self.kijelol(self.elcs)

        def profilt(self, nev):
            self.kijelol({a for a in profil(nev, self.lista) if self.allapotok.get(a) != "be"})

        def kijelol(self, azok):
            self.kijelolt = set(azok)
            megvolt = self.van("beallitasok")
            self.lapot_epit("beallitasok")
            self.keres.clear()
            self.terulet = None
            self.szur.setCurrentIndex(3)
            if megvolt:
                self.lista_epit()
            self.lapra("beallitasok")

        def utem(self):
            most = time.monotonic()
            if self.latszik() and (self.isActiveWindow() or not self.jm.aktiv):   # játék közben nem mér a grafikonhoz
                cpu, g = psutil.cpu_percent(), self.homero.olvas()
                self.elozmeny.append((cpu, g[1] if g else None, most))
                if self.lap_most == "attekintes" and self.van("attekintes"):
                    self.csempe["Processzor"].setText(f"{cpu:.0f}%")
                    self.csempe["Memória"].setText(f"{psutil.virtual_memory().percent:.0f}%")
                    self.csempe["Videokártya"].setText(f"{g[1]}%  {g[0]} °C" if g else "–")
                    meleg = bool(g and g[0] >= 85)
                    if meleg != self.csempe["Videokártya"].property("meleg"):
                        self.csempe["Videokártya"].setProperty("meleg", meleg)
                        self.csempe["Videokártya"].setStyleSheet(f"color:{self.szin('baj')}" if meleg else "")
                    self.graf.update()
                elif self.lap_most == "hardver" and self.van("hardver"):
                    self.gpu_mutat()
            if self.figyelo is None and (self.jm.aktiv or self.b["jatekok"] and self.b["figyel"]):
                oriz = self.jm.aktiv and most - self.oriz_ido >= 10
                if oriz:
                    self.oriz_ido = most
                m = self.figyelo = Munka(lambda _j: (self.jm.futo_jatek() if self.b["figyel"] else None,
                                                     oriz and self.jm.oriz())[0])
                m.jel.kesz.connect(self.jatek_figyel)
                m.jel.hiba.connect(lambda _h: setattr(self, "figyelo", None))
                QThreadPool.globalInstance().start(m)

        def jatek_figyel(self, fut):
            """A folyamatlista átnézése külön szálon megy, hogy a felület ne akadjon."""
            self.figyelo = None
            if self.foglalt or not self.b["figyel"]:
                return
            if fut and not self.jatekfut:
                self.jatekfut = True
                if not self.jm.aktiv:
                    self.jatekmod_valt()
            elif not fut and self.jatekfut:
                self.jatekfut = False
                if self.jm.aktiv:
                    self.jatekmod_valt()

        # --- beállítások ---
        def lap_beallitasok(self, l):
            s = self.szurosor = QBoxLayout(QBoxLayout.LeftToRight)
            s.setSpacing(8)
            self.keres = QLineEdit()
            self.keres.setPlaceholderText(_("Keresés"))
            self.keres.setToolTip("Ctrl+F")
            self.keres.setClearButtonEnabled(True)
            self.szur = Valaszto()
            self.szur.addItems([_(x) for x in ("Minden állapot", "Még nincs beállítva", "Bekapcsolva",
                                               "Kijelölve", "Csak biztonságos")])
            self.ter_v = Valaszto()
            self.ter_v.setAccessibleName(_("Minden terület"))
            sz = sorba(self.ter_v, self.szur, gomb(_("Kijelölés betöltése"), self.importal))
            sz.layout().setContentsMargins(0, 0, 0, 0)
            s.addWidget(self.keres, 1)
            s.addWidget(sz)
            self.keres.textChanged.connect(lambda: self.lista_szur())
            self.szur.currentIndexChanged.connect(lambda: self.lista_szur())
            l.addLayout(s)
            torzs = QHBoxLayout()
            torzs.setSpacing(16)
            self.terulet = None
            self.ter_g = {}
            tw = QWidget()
            tw.setObjectName("lap")
            tl = QVBoxLayout(tw)
            tl.setContentsMargins(0, 0, 0, 0)
            tl.setSpacing(2)
            for t in (None, *(TERULETEK if WIN else dict.fromkeys(b.terulet for b in LINUX_BEALLITASOK))):
                g = gomb(_(t or "Minden terület"), lambda t=t: self.teruletre(t), "terulet")
                g.setCheckable(True)
                self.ter_g[t] = g
                g.db = cimke("", "szakasz", False)
                g.db.setAttribute(Qt.WA_TransparentForMouseEvents)
                gl = QHBoxLayout(g)
                gl.setContentsMargins(0, 0, 12, 0)
                gl.addWidget(g.db, 0, Qt.AlignRight | Qt.AlignVCenter)
                g.setMinimumWidth(g.sizeHint().width() + 32)
                tl.addWidget(g)
                self.ter_v.addItem(_(t or "Minden terület"))
            self.ter_v.activated.connect(lambda i: self.teruletre(list(self.ter_g)[i]))
            tl.addStretch()
            self.ter_w = self.gorgetos(tw)               # alacsony ablakban a területek is görögnek
            self.ter_w.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            self.ter_w.setFixedWidth(tw.sizeHint().width() + 12)
            torzs.addWidget(self.ter_w)
            belso = QWidget()
            belso.setObjectName("lap")
            bl = QVBoxLayout(belso)
            bl.setContentsMargins(0, 0, 8, 0)
            self.nincs = cimke(_("Nincs találat. Próbálj más szűrőt."), "halk")
            bl.addWidget(self.nincs)
            self.lh = QVBoxLayout()
            self.lh.setSpacing(12)
            bl.addLayout(self.lh)
            bl.addStretch()
            self.lista_g = self.gorgetos(belso, HosszuLista())
            torzs.addWidget(self.lista_g, 1)
            l.addLayout(torzs, 1)
            self.also = QFrame()
            self.also.setObjectName("savalso")
            self.also_l = QBoxLayout(QBoxLayout.LeftToRight, self.also)
            self.also_l.setContentsMargins(8, 8, 8, 8)
            al = QHBoxLayout()
            al.setSpacing(8)
            self.also_sz = cimke("")
            self.alk = gomb("", self.alkalmaz_gomb, True)
            x = gomb("", self.kijelol_torles, "csendes")
            x.setIcon(QIcon(rajzol("bezar", self.szin("halk"))))
            x.setToolTip(_("Kijelölés törlése"))
            x.setAccessibleName(_("Kijelölés törlése"))
            al.addWidget(x)
            al.addWidget(self.also_sz, 1)
            self.also_l.addLayout(al, 1)
            sz = sorba(gomb(_("Kijelölés mentése"), self.export, "csendes"), self.alk)
            sz.layout().setContentsMargins(0, 0, 0, 0)
            self.also_l.addWidget(sz)
            l.addWidget(self.also)
            self.sorok, self.csoportok = {}, {}
            self.gomb_frissit()

        def teruletre(self, t):
            self.terulet = t
            self.lista_szur()
            self.lista_g.verticalScrollBar().setValue(0)

        def kijelol_torles(self):
            self.kijelolt.clear()
            self.szur.setCurrentIndex(0)
            for s in self.sorok.values():
                s.jel.setChecked(False)
            self.lista_szur()

        def lista_epit(self):
            """Területenként egy csoport; az első azonnal, a többi egyesével, hogy a felület ne álljon meg."""
            hely = self.lista_g.verticalScrollBar().value()
            urites(self.lh)
            self.sorok, self.csoportok = {}, {}
            alk = self.m.alkalmazott() if self.m else set()
            reszek = {}
            for b in self.lista:
                reszek.setdefault(b.terulet, []).append(b)
            varo = self.epites = iter(reszek.items())    # újabb építés a régit abbahagyja

            def kovetkezo():
                if varo is not self.epites:
                    return
                nev, elemek = next(varo, (None, None))
                if nev is None:
                    self.lista_szur()
                    QTimer.singleShot(0, lambda: self.lista_g.verticalScrollBar().setValue(hely))
                    return
                k = kartya(belso=8, koz=0)
                c = cimke(_(nev), "alcim")
                c.setContentsMargins(0, 4, 0, 8)
                k.layout().addWidget(c)
                k.hide()
                for b in elemek:
                    self.sorok[b.az] = self.sor(b, self.allapotok.get(b.az), alk)
                    k.layout().addWidget(self.sorok[b.az])
                self.csoportok[nev] = k
                self.lh.addWidget(k)
                self.lista_szur()
                QTimer.singleShot(0, kovetkezo)
            kovetkezo()

        def lista_szur(self):
            """Csak megmutat és elrejt, így gépelés közben is gyors."""
            q, sz = self.keres.text().lower(), self.szur.currentIndex()
            db = dict.fromkeys(self.ter_g, 0)
            for b in self.lista:
                a = self.allapotok.get(b.az)
                jo = ((not q or q in f"{_(b.nev)} {_(b.leiras)} {b.az}".lower())
                      and not (sz == 1 and a == "be") and not (sz == 2 and a != "be")
                      and not (sz == 3 and b.az not in self.kijelolt) and not (sz == 4 and b.kock > 1))
                db[None] += jo
                db[b.terulet] = db.get(b.terulet, 0) + jo
                if b.az in self.sorok:
                    self.sorok[b.az].setVisible(jo)
            for t, k in self.csoportok.items():
                k.setVisible(bool(db[t]) and self.terulet in (None, t))
            for i, (t, g) in enumerate(self.ter_g.items()):
                self.ter_v.setItemText(i, f"{_(t or 'Minden terület')} ({db[t]})")
                if t == self.terulet:
                    self.ter_v.setCurrentIndex(i)
                g.db.setText(str(db[t]))
                g.setAccessibleName(f"{_(t or 'Minden terület')}: {db[t]}")
                g.setChecked(t == self.terulet)
            self.nincs.setVisible(bool(self.lista) and not db[self.terulet])
            self.gomb_frissit()

        def gomb_frissit(self):
            n = len(self.kijelolt)
            self.also.setVisible(bool(n))
            self.also_sz.setText(f"{_('Kijelölve')}: {n}")
            emel = WIN and not self.admin
            self.alk.setText(_("Újraindítás rendszergazdaként") if emel else _("{n} beállítás alkalmazása", n=n))
            self.alk.setEnabled(emel or self.admin and self.m is not None)

        def alkalmaz_gomb(self):
            if self.admin:
                self.alkalmaz()
            else:
                self.adminkent()

        def sor(self, b, a, alk):
            jel = QCheckBox()
            jel.setAccessibleName(_(b.nev))
            jel.setChecked(b.az in self.kijelolt)
            jel.setEnabled(a != "be")

            def valt(be):
                (self.kijelolt.add if be else self.kijelolt.discard)(b.az)
                if be and b.csoport:
                    for x in self.lista:
                        if x.csoport == b.csoport and x.az != b.az and x.az in self.kijelolt:
                            self.kijelolt.discard(x.az)
                            if x.az in self.sorok:
                                self.sorok[x.az].jel.setChecked(False)
                self.gomb_frissit()
            jel.toggled.connect(valt)
            kulso = QFrame()
            kulso.jel = jel
            v = QVBoxLayout(kulso)
            v.setContentsMargins(0, 0, 0, 0)
            v.setSpacing(0)
            s = Sor(jel, ketsoros(_(b.nev), _(b.leiras)))
            if b.kock > 1:
                nev, szin = KOCK[b.kock]
                s.s.addWidget(cimke(f"<span style='color:{self.szin(szin)}'>{_(nev)}</span>", "szakasz", False))
            if b.az in alk:
                g = gomb(_("Visszavonás"), lambda: self.visszavon(b.az))
                g.setEnabled(self.admin)
                s.s.addWidget(g)
            elif a in ("be", "reszben"):
                s.s.addWidget(cimke(f"<span style='color:{self.szin('jo' if a == 'be' else 'halk')}'>"
                                    f"{_(ALLAPOT[a])}</span>", "szakasz", False))
            nyit = gomb("", lambda: self.reszletek(b, kulso, nyit), "csendes")
            nyit.setIcon(QIcon(rajzol("le", self.szin("halk"))))
            nyit.setFixedWidth(36)
            nyit.setToolTip(_("Részletek"))
            nyit.setAccessibleName(f"{_('Részletek')}: {_(b.nev)}")
            s.s.addWidget(nyit)
            s.katt.connect(lambda: jel.toggle() if jel.isEnabled() else self.reszletek(b, kulso, nyit))
            v.addWidget(s)
            kulso.resz = None
            return kulso

        def reszletek(self, b, kulso, nyit):
            """Lenyíló rész: figyelmeztetés, bizonyíték, és pontosan mi mire változik."""
            if kulso.resz:
                kulso.resz.setVisible(kulso.resz.isHidden())
            else:
                w = kulso.resz = QWidget()
                v = QVBoxLayout(w)
                v.setContentsMargins(28, 0, 48, 12)
                v.setSpacing(4)
                if b.figy:
                    v.addWidget(cimke(_(b.figy), "figy"))
                nev, szin = KOCK[b.kock]
                a = self.allapotok.get(b.az)
                v.addWidget(cimke("  ·  ".join(filter(None, (
                    f"<span style='color:{self.szin(szin)}'>{_(nev)}</span>", _(BIZ[b.biz]),
                    _("újraindítás kell") if b.ujraindit else "", _(ALLAPOT[a]) if a else ""))), "halk"))
                for n, regi, uj in valtozasok(b, self.m.naplo if self.m else [])[:12]:
                    c = cimke(valtozas_sor(n, regi, uj), "kod")
                    c.setTextFormat(Qt.PlainText)
                    v.addWidget(c)
                kulso.layout().addWidget(w)
            nyit.setIcon(QIcon(rajzol("le" if kulso.resz.isHidden() else "fel", self.szin("halk"))))

        def export(self):
            f, _t = QFileDialog.getSaveFileName(self, _("Kijelölés mentése"), "khetafps.json", "JSON (*.json)")
            if f:
                Path(f).write_text(json.dumps({"khetafps": 1, "beallitasok": sorted(self.kijelolt)}, indent=1), "utf-8")

        def importal(self):
            f, _t = QFileDialog.getOpenFileName(self, _("Kijelölés betöltése"), "", "JSON (*.json)")
            if not f:
                return
            try:
                azok = set(json.loads(Path(f).read_text("utf-8"))["beallitasok"])
            except (OSError, ValueError, KeyError, TypeError):
                QMessageBox.warning(self, NEV, _("Ez nem KhetaFPS-kijelölés."))
                return
            self.kijelol(azok & {b.az for b in self.lista})

        def alkalmaz(self, lista=None):
            lista = lista or [b for b in self.lista if b.az in self.kijelolt]
            sz = _("{n} beállítás módosul. Bármelyik visszavonható.", n=len(lista))
            ovat = [_(b.nev) for b in lista if b.kock > 1]
            if ovat:
                sz += "\n\n" + _("Ezekre figyelj:") + "\n• " + "\n• ".join(ovat[:12])
            if any(b.ujraindit for b in lista):
                sz += "\n\n" + _("A végén újra kell indítani a gépet.")
            if not self.kerdez(sz, _("Alkalmazás")):
                return

            def fut(j):
                if WIN or self.root:
                    jo, hibak, figy = self.m.alkalmaz(lista, j)
                    return {"jo": jo, "hibak": hibak, "figy": figy}
                e = emelt_futtatas("--alkalmaz", *(b.az for b in lista))
                self.m.betolt()
                return e

            def kesz(e):
                self.kijelolt.clear()
                if self.van("beallitasok"):
                    self.szur.setCurrentIndex(0)
                self.frissit()
                self.ertesit(" ".join([_("{n} beállítás kész.", n=len(e["jo"]))] + e["figy"]), "figyelj" if e["hibak"] else "jo")
                if e["hibak"]:
                    QMessageBox.warning(self, NEV, _("Nem sikerült:") + "\n• " + "\n• ".join(e["hibak"]))
            self.hatter(fut, kesz, _("Alkalmazás…"))

        def visszavon(self, az=None):
            def fut(j):
                if WIN or self.root:
                    return self.m.visszavon(az)
                e = emelt_futtatas(*(["--visszavon", az] if az else ["--mindent-vissza"]))
                self.m.betolt()
                if e["hibak"]:
                    raise MotorHiba("\n".join(e["hibak"]))

            def kesz(_e):
                self.frissit()
                self.ertesit(_("Visszaállt az eredeti érték."))
            self.hatter(fut, kesz, _("Visszavonás…"))

        # --- játékok ---
        def lap_jatekok(self, l):
            l.addWidget(cimke(_("Add hozzá a játékaid programfájlját. A Játék mód is ezt a listát figyeli."), "halk"))
            l.addWidget(sorba(gomb(_("Játék hozzáadása"), self.jatek_hozzaad, True)))
            if not WIN:
                p = "gamemoderun mangohud %command%"
                l.addWidget(kartya(cimke(_("Steam indítási beállítás"), "alcim"), cimke(p, "kod"),
                                   cimke(_("Másold be a játék tulajdonságainál az indítási beállításokhoz."), "halk"),
                                   sorba(gomb(_("Másolás"), lambda: self.vagolapra(p)))))
            self.jl = QVBoxLayout()
            self.jl.setSpacing(12)
            l.addLayout(self.jl)
            self.jatek_rajzol()

        def vagolapra(self, s):
            QApplication.clipboard().setText(s)
            self.ertesit(_("A vágólapra másolva."))

        def jatek_hozzaad(self):
            f, _t = QFileDialog.getOpenFileName(self, _("A játék programfájlja"), "", "*.exe" if WIN else "")
            f = str(Path(f)) if f else ""
            if f and f not in self.b["jatekok"]:
                self.b["jatekok"].append(f)
                self.b.ment()
                self.jatek_rajzol()

        def jatek_torol(self, exe):
            self.b["jatekok"].remove(exe)
            self.b.ment()
            self.jatek_rajzol()

        def jatek_rajzol(self):
            if hasattr(self, "jvalaszt") and self.van("meresek"):
                self.jvalaszt.clear()
                self.jvalaszt.addItems([Path(j).name for j in self.b["jatekok"]])
            if not self.van("jatekok"):
                return
            urites(self.jl)
            for exe in self.b["jatekok"]:
                k = kartya(belso=8)
                k.layout().addWidget(Sor(ketsoros(Path(exe).stem, exe),
                                         gomb(_("Törlés a listából"), lambda e=exe: self.jatek_torol(e), "csendes")))
                if WIN:
                    for b in jatek_beallitasok(exe):
                        k.layout().addWidget(self.jatek_sor(b))
                self.jl.addWidget(k)
            ismert = jatekfajl_beallitasok() if WIN else []
            if ismert:
                c = cimke(_("A gépen talált játékbeállítások"), "alcim")
                c.setContentsMargins(0, 4, 0, 8)
                k = kartya(c, belso=8)
                for b in ismert:
                    k.layout().addWidget(self.jatek_sor(b, True))
                self.jl.addWidget(k)

        def jatek_sor(self, b, nevvel=False):
            a = allapot(b)
            sajat = self.m and b.az in self.m.alkalmazott()
            sz = ketsoros((f"{b.terulet}: " if nevvel else "") + _(b.nev), _(b.leiras),
                          *([cimke(_(b.figy), "figy")] if b.figy else []))
            if a == "be" and not sajat:
                return Sor(sz, cimke(_("Már így van"), "szakasz", False))
            g = (gomb(_("Visszavonás"), lambda: self.visszavon(b.az)) if sajat else
                 gomb(_("Bekapcsolás"), lambda: self.alkalmaz([b])))
            g.setEnabled(self.admin)
            return Sor(sz, g)

        def kapcsolo_sor(self, nev, leiras, be, fv, behuzas=0):
            k = Kapcsolo(nev, self.szinek)
            k.setChecked(be)
            k.toggled.connect(fv)
            s = Sor(ketsoros(nev, leiras), k, behuzas=behuzas)
            s.setCursor(Qt.PointingHandCursor)
            s.katt.connect(k.click)
            return s

        # --- játék mód ---
        def lap_jatekmod(self, l):
            l.addWidget(cimke(_("Ideiglenes gyorsítás játék közbenre. Kikapcsoláskor minden visszaáll, "
                                "és nem kell hozzá újraindítás."), "halk"))
            self.jm_ered = cimke("", "halk")
            self.jm_lapgomb = gomb("", self.jatekmod_valt, True)
            s = QHBoxLayout()
            v = QVBoxLayout()
            v.addWidget(cimke(_("Állapot"), "alcim"))
            v.addWidget(self.jm_ered)
            s.addLayout(v, 1)
            s.addWidget(self.jm_lapgomb, 0, Qt.AlignTop)
            k = kartya()
            k.layout().addLayout(s)
            l.addWidget(k)
            k = kartya(belso=8, koz=0)
            k.setObjectName("lista")
            for kulcs, nev, sz in JATEKMOD_KAPCSOLOK:
                if not WIN and kulcs in ("hatter", "eco", "szolgaltatasok", "idozito", "fojto", "memoria"):
                    continue
                k.layout().addWidget(self.kapcsolo_sor(
                    _(nev), _(sz), self.b[kulcs], lambda be, n=kulcs: (self.b.__setitem__(n, be), self.b.ment())))
            l.addWidget(k)
            self.jm_felirat()
            if WIN:
                l.addWidget(cimke(_("Windows Update, Defender, tűzfal, hang, hálózat és csalásvédelem: "
                                    "ezekhez soha nem nyúl."), "halk"))

        def jm_felirat(self):
            s = _("Játék mód leállítása") if self.jm.aktiv else _("Játék mód indítása")
            for x in (self.jm_gomb, self.jm_kis, self.jm_menu, *([self.jm_lapgomb] if self.van("jatekmod") else [])):
                x.setText(s)
            self.jm_gomb.setChecked(self.jm.aktiv)
            if self.van("jatekmod"):
                self.jm_ered.setText("\n".join(self.jm_tett) if self.jm.aktiv else _("Nincs bekapcsolva.").rstrip("."))

        def jatekmod_valt(self):
            be = not self.jm.aktiv
            self.jm_gomb.setChecked(self.jm.aktiv)       # csak a tényleges váltás után változik

            def kesz(e):
                self.jm_tett = e
                self.jm_felirat()
                if not self.jm.aktiv:
                    self.ertesit(*((_("Nem állt vissza: {n}", n=", ".join(e)), "figyelj") if e
                                   else (_("Minden visszaállt."),)))
            self.hatter(lambda j: self.jm.be() if be else self.jm.ki(), kesz, _("Játék mód…"))

        # --- mérések ---
        def lap_meresek(self, l):
            self.jvalaszt = Valaszto()
            self.jvalaszt.addItems([Path(j).name for j in self.b["jatekok"]])
            self.jvalaszt.setPlaceholderText(_("Előbb adj hozzá játékot a Játékok oldalon"))
            self.fps_ered = cimke("")
            self.fps_h = QVBoxLayout()
            if WIN:
                van = presentmon() is not None
                k = kartya(cimke(_("Előtte és utána teszt"), "alcim"),
                           cimke(_("5 × 40 másodperc ugyanabban a jelenetben. Mérj egyszer, módosíts, indíts újra, "
                                   "majd mérj megint. Indulás után 10 másodperced van visszaváltani a játékra."),
                                 "halk"))
                k.layout().setSpacing(8)
                if van:
                    k.layout().addWidget(self.jvalaszt)
                    k.layout().addWidget(sorba(gomb(_("Mérés módosítás előtt"), lambda: self.ab_mer("elotte"), True),
                                               gomb(_("Mérés módosítás után"), lambda: self.ab_mer("utana"))))
                else:
                    k.layout().addWidget(cimke(_("A méréshez az Intel ingyenes PresentMon programja kell. "
                                                 "Töltsd le, majd válaszd ki a fájlt."), "figy"))
                    k.layout().addWidget(sorba(
                        gomb(_("Letöltési oldal"), lambda: QDesktopServices.openUrl(QUrl(PRESENTMON_OLDAL)), True),
                        gomb(_("Fájl kiválasztása"), self.pm_valaszt)))
                k.layout().addWidget(self.fps_ered)
                k.layout().addLayout(self.fps_h)
                l.addWidget(k)
            self.naplo_t = tablazat([_("Mérés"), _("Átlag"), "1% low", "0.1% low", _("Akadás")])
            l.addWidget(kartya(cimke(_("Elmentett mérések összevetése"), "alcim"),
                               cimke(_("MangoHud, CapFrameX vagy PresentMon CSV fájl."), "halk"),
                               sorba(gomb(_("Fájlok megnyitása"), self.naplo_nyit)), self.naplo_t))
            tolt(self.naplo_t, self.naplo_s)
            if WIN:
                self.ido_t = tablazat([_("Időzítő"), _("Átlagos késés"), _("Legrosszabb 1%")])
                l.addWidget(kartya(cimke(_("Időzítőteszt"), "alcim"),
                                   cimke(_("Megméri, melyik érték ébreszti a legpontosabban a programokat ezen a "
                                           "gépen. A Játék mód ezt használja."), "halk"),
                                   sorba(gomb(_("Időzítő mérése"), self.idozito_mer)), self.ido_t))
                tolt(self.ido_t, self.ido_s)
                self.kesl_sz = cimke("", "halk")
                self.kesl_h = QVBoxLayout()
                k = kartya(cimke(_("Késleltetésteszt"), "alcim"),
                           cimke(_("Megméri, mennyi időt visznek el a driverek az egyes magokon. A sok driveridő "
                                   "recsegő hangot és akadást okoz."), "halk"),
                           sorba(gomb(_("Késleltetés mérése"), self.kesl_mer)), self.kesl_sz)
                k.layout().addLayout(self.kesl_h)
                l.addWidget(k)
                self.kesl_mutat()
                self.ab_mutat()

        def pm_valaszt(self):
            f, _t = QFileDialog.getOpenFileName(self, _("Fájl kiválasztása"), "", "PresentMon*.exe")
            if f:
                def fut(j):
                    self.m.elokeszit()
                    shutil.copyfile(f, ADATMAPPA / "PresentMon.exe")
                self.hatter(fut, lambda _e: self.epit("meresek"))

        def naplo_nyit(self):
            fk, _t = QFileDialog.getOpenFileNames(self, _("Fájlok megnyitása"), "", "CSV (*.csv)")
            for f in fk:
                try:
                    e = fps_fajlbol(f)
                except (MotorHiba, OSError) as h:
                    QMessageBox.warning(self, NEV, f"{Path(f).name}: {h}")
                    continue
                self.naplo_s.append((Path(f).stem, f"{e['fps']:.1f}", f"{e['low1']:.1f}",
                                     f"{e['low01']:.1f}", e["akadas"]))
            tolt(self.naplo_t, self.naplo_s)

        def ab_mer(self, mikor):
            jatek, ab = self.jvalaszt.currentText(), self.b.get("ab")
            if not jatek:
                self.fps_ered.setText(_("Előbb adj hozzá játékot a Játékok oldalon"))
                return
            if mikor == "utana" and not (ab and ab["jatek"] == jatek):
                self.fps_ered.setText(_("Ehhez a játékhoz még nincs módosítás előtti mérés."))
                return
            if mikor == "utana" and self.m and self.m.fuggo():
                self.fps_ered.setText(_("Előbb indítsd újra a gépet, és erősítsd meg az előző módosításokat."))
                return

            def fut(j):
                ki = []
                j(_("Válts a játékra. A mérés 10 másodperc múlva indul."))
                time.sleep(10)
                for i in range(5):
                    j(_("{i}. mérés az 5-ből. Játssz ugyanúgy.", i=i + 1))
                    ki.append(fps_mer(jatek))
                    time.sleep(4)
                return ki

            def kesz(e):
                if mikor == "elotte":
                    self.b["ab"] = {"jatek": jatek, "elotte": e, "utana": []}
                else:
                    self.b["ab"]["utana"] = e
                self.b.ment()
                self.ab_mutat()
                self.lepes_rajzol()
            self.hatter(fut, kesz)

        def ab_mutat(self):
            if not self.van("meresek"):
                return
            ab = self.b.get("ab")
            urites(self.fps_h)
            self.fps_ered.setVisible(bool(ab))
            if not ab:
                return
            if not ab["utana"]:
                self.fps_ered.setText(_("{j}: előtte {f} FPS. Jöhet a módosítás, aztán a második mérés.",
                                        j=ab["jatek"], f=round(st.median(x["fps"] for x in ab["elotte"]))))
                return
            r = ab_ertekel(ab["elotte"], ab["utana"])
            self.fps_ered.setText(f"{ab['jatek']}: {_(r['szoveg'])}")
            sorok = [(f"{n}\n{r[k]['valtozas']:+.1%}", r[k]["elotte"], r[k]["utana"])
                     for k, n in (("fps", _("Átlag")), ("low1", "1% low")) if k in r]
            if sorok:
                self.fps_h.addWidget(Osszevetes(sorok, self.szinek))

        def kesl_mer(self):
            def kesz(e):
                self.kesl_e = e
                self.kesl_mutat()
            self.hatter(lambda j: kesleltetes_teszt(10, j), kesz)

        def kesl_mutat(self):
            if not self.van("meresek"):
                return
            urites(self.kesl_h)
            e = self.kesl_e
            self.kesl_sz.setVisible(bool(e))
            if e:
                o = [a + b for a, b in e["magok"]]
                i = o.index(max(o))
                sz = (_("A driverek rendben vannak.") if o[i] < 5 else
                      _("A {i}. szálon {n}% driveridő van. Frissítsd a videokártya, a hálókártya és a hang driverét.", i=i, n=round(o[i])))
                self.kesl_sz.setText(f"{sz}\n{_('Késői ébredés')}: {e['atlag']:.2f} ms  ·  99%: {e['p99']:.2f} ms  ·  max: {e['max']:.2f} ms")
                self.kesl_h.addWidget(cimke(_("Driveridő processzorszálanként (%)"), "szakasz"))
                self.kesl_h.addWidget(Magok(e["magok"], self.szinek))

        def idozito_mer(self):
            def kesz(e):
                legj = min(e, key=lambda x: x[1])[0]
                self.b["idozito_ms"] = legj
                self.b.ment()
                self.ido_s = [(f"{ms:.3f} ms" + (f"  ({_('ezt használja')})" if ms == legj else ""),
                               f"{a:.3f} ms", f"{r:.3f} ms") for ms, a, r in e]
                if self.van("meresek"):
                    tolt(self.ido_t, self.ido_s)
            self.hatter(lambda j: idozito_teszt(jelez=j), kesz)

        # --- gép ellenőrzése ---
        def lap_gep(self, l):
            l.addWidget(cimke(_("Olyan dolgokat keres, amiket egy program nem tud helyetted megjavítani, "
                                "pedig sok FPS múlhat rajtuk."), "halk"))
            self.jel_g = gomb(_("Eredmény másolása"), self.jelentes)
            self.gep_ossz = cimke("", "halk")
            l.addWidget(sorba(gomb(_("Újraellenőrzés"), self.gep_ellenoriz), self.jel_g))
            l.addWidget(self.gep_ossz)
            self.gep_k = kartya(belso=8, koz=0)
            self.gep_k.setObjectName("lista")
            l.addWidget(self.gep_k)
            self.gep_mutat()

        def gep_mutat(self):
            if not self.van("gep"):
                return
            e = self.gep_e or []
            self.jel_g.setEnabled(bool(e))
            self.gep_k.setVisible(bool(e))
            urites(self.gep_k.layout())
            jel = {"baj": "Javítsd", "figyelj": "Nézd meg", "info": "Tudnivaló", "jo": "Rendben"}
            db = {sz: sum(x[0] == sz for x in e) for sz in jel}
            self.gep_ossz.setText("  ·  ".join(f"{_(jel[sz])}: {n}" for sz, n in db.items() if n))
            for sz, cim, m in sorted(e, key=lambda x: list(jel).index(x[0])):
                szin = self.szin("figy" if sz == "figyelj" else sz)
                self.gep_k.layout().addWidget(Sor(jelkep(sz, szin), ketsoros(cim, m), cimke(
                    f"<span style='color:{szin}'>{_(jel[sz])}</span>", "szakasz", False)))

        def gep_ellenoriz(self):
            def kesz(e):
                self.gep_e = e
                self.b["gep_nezve"] = True
                self.b.ment()
                self.gep_mutat()
                self.lepes_rajzol()
            self.hatter(lambda j: gepellenorzes(), kesz, _("A gép ellenőrzése…"), zar=False)

        def jelentes(self):
            self.vagolapra("\n".join(f"[{sz}] {c}: {m}" for sz, c, m in self.gep_e))

        # --- hálózat ---
        def lap_halozat(self, l):
            self.hal_t = tablazat([_("Mérés"), _("Eredmény"), _("Értékelés")])
            self.dns_t = tablazat([_("DNS-kiszolgáló"), _("Válaszidő")])
            l.addWidget(kartya(cimke(_("Kapcsolat"), "alcim"),
                               cimke(_("Kb. 45 másodperc. A terheléses méréshez közben letölt, ami gyors neten "
                                       "több száz MB lehet."), "halk"),
                               sorba(gomb(_("Hálózat mérése"), self.halo_mer, True)), self.hal_t))
            l.addWidget(kartya(cimke("DNS", "alcim"),
                               cimke(_("A weboldalak és belépések gyorsaságára hat, a játék pingjére nem."), "halk"),
                               sorba(gomb(_("DNS-kiszolgálók mérése"), self.dns_mer)), self.dns_t))
            self.reg_t = tablazat([_("Régió"), _("Válaszidő")])
            l.addWidget(kartya(cimke(_("Szerverek távolsága"), "alcim"),
                               cimke(_("Melyik régiót válaszd a játékban. Nyilvános felhőközpontokhoz mér, a játék "
                                       "saját szervere kicsit eltérhet."), "halk"),
                               sorba(gomb(_("Régiók mérése"), self.regio_mer)), self.reg_t))
            tolt(self.hal_t, self.hal_s)
            tolt(self.dns_t, self.dns_s)
            self.regio_mutat()
            if WIN:
                self.dns_g = gomb(_("Leggyorsabb beállítása"), self.dns_beallit)
                self.dns_g.setEnabled(False)
                self.dns_t.parentWidget().layout().addWidget(sorba(
                    self.dns_g, gomb(_("DNS-gyorsítótár ürítése"), self.dns_urit)))

        def halo_mer(self):
            def fut(j):
                j(_("Ping mérése…"))
                p = ping("1.1.1.1")
                j(_("Ping mérése letöltés közben…"))
                t, seb = ping_terhelve()
                return p, t, seb, mtu()

            def kesz(e):
                p, t, seb, m = e
                jo, s = _("Jó"), []
                if p:
                    s += [("Ping", f"{p[0]:.0f} ms", jo if p[0] < 30 else _("Elfogadható") if p[0] < 60 else _("Magas")),
                          (_("Ingadozás"), f"{p[1]:.1f} ms", jo if p[1] < 5 else _("Magas")),
                          (_("Csomagvesztés"), f"{p[2]:.0f}%", jo if not p[2] else _("Ellenőrizd a kábelt"))]
                else:
                    s.append(("Ping", "–", _("Ellenőrizd az internetet")))
                if p and t:
                    s.append((_("Ping letöltés közben"), f"{t[0]:.0f} ms", jo if t[0] - p[0] < 30 else
                              _("Letöltés közben akadhat a játék. A routeren kapcsold be a QoS-t")))
                self.hal_s = s + [(_("Letöltés"), f"{seb:.0f} Mbit/s", ""), ("MTU", m or "–", "")]
                if self.van("halozat"):
                    tolt(self.hal_t, self.hal_s)
            self.hatter(fut, kesz)

        def dns_mer(self):
            def kesz(e):
                self.dns_legj = e[0][0]
                if WIN and self.van("halozat"):
                    self.dns_g.setEnabled(self.admin and bool(e[0][1]))
                self.dns_s = [(f"{n} ({DNS[n]})", f"{v:.0f} ms" if v else "–") for n, v in e]
                if self.van("halozat"):
                    tolt(self.dns_t, self.dns_s)
            self.hatter(lambda j: sorted(((n, dns_ido(a)) for n, a in DNS.items()), key=lambda x: x[1] or 9999), kesz)

        def regio_mutat(self):
            tolt(self.reg_t, [(_(n), v) for n, v in self.reg_s])

        def regio_mer(self):
            def fut(j):
                ki = []
                for n, k in REGIOK.items():
                    j(_(n) + "…")
                    ki.append((n, regio_ido(k)))
                return sorted(ki, key=lambda x: x[1] or 9999)

            def kesz(e):
                self.reg_s = [(n, f"{v:.0f} ms" if v else "–") for n, v in e]
                if self.van("halozat"):
                    self.regio_mutat()
            self.hatter(fut, kesz, zar=False)

        def dns_beallit(self):
            b = next((b for b in self.lista if b.az == f"dns-{self.dns_legj.lower()}"), None)
            if b:
                self.alkalmaz([b])

        def dns_urit(self):
            self.hatter(lambda j: futtat(["ipconfig", "/flushdns"], ellenoriz=True),
                        lambda _e: self.ertesit(_("A DNS-gyorsítótár üres.")))

        # --- tisztító ---
        def lap_tisztito(self, l):
            l.addWidget(cimke(_("Csak olyan fájlt töröl, amihez egy órája nem nyúlt senki. A törlés végleges. "
                                "A shader-gyorsítótár törlése után a játékok első indítása lassabb."), "halk"))
            self.tiszt_g = gomb("", self.tiszt_torol, True)
            l.addWidget(sorba(self.tiszt_g, gomb(_("Méretek felmérése"), self.tiszt_felmer)))
            self.tiszt_k = kartya(belso=8, koz=0)
            self.tiszt_k.setObjectName("lista")
            l.addWidget(self.tiszt_k)
            if WIN:
                g = gomb(_("Ürítés"), self.mem_urit)
                g.setEnabled(self.root)
                l.addWidget(kartya(Sor(ketsoros(_("Készenléti memória"), _(
                    "A Windows gyorsítótára. Csak akkor ürítsd, ha kevés a szabad memória; FPS-t magában nem ad.")), g), belso=8))
            self.tiszt_mutat()

        def tiszt_mutat(self):
            if not self.van("tisztito"):
                return
            urites(self.tiszt_k.layout())
            self.tj = {}
            for n, (mappak, meret) in (self.tiszt_e or {}).items():
                c = QCheckBox()
                c.setAccessibleName(_(n))
                c.toggled.connect(lambda _be: self.tiszt_ossz())
                self.tj[n] = (c, mappak, meret)
                s = Sor(c, ketsoros(_(n), "\n".join(map(str, mappak))), cimke(meret_szoveg(meret), None, False))
                s.setCursor(Qt.PointingHandCursor)
                s.katt.connect(c.toggle)
                self.tiszt_k.layout().addWidget(s)
            self.tiszt_k.setVisible(bool(self.tj))
            self.tiszt_ossz()

        def tiszt_ossz(self):
            v = [m for c, _mp, m in self.tj.values() if c.isChecked()]
            self.tiszt_g.setText(_("Kijelöltek törlése") + (f": {meret_szoveg(sum(v))}" if v else ""))
            self.tiszt_g.setEnabled(bool(v))

        def tiszt_felmer(self):
            def kesz(e):
                self.tiszt_e = e
                self.tiszt_mutat()
            self.hatter(lambda j: {n: (m, tisztito_meret(m)) for n, m in tisztito_helyek().items()}, kesz, zar=False)

        def tiszt_torol(self):
            v = {n: m for n, (c, m, _s) in self.tj.items() if c.isChecked()}
            if not v or not self.kerdez(_("Véglegesen törlődik, nem vonható vissza:") + "\n• "
                                        + "\n• ".join(_(n) for n in v), _("Törlés")):
                return

            def kesz(e):
                self.ertesit(_("{a} MB felszabadult. {b} fájl használatban volt, az megmaradt.",
                               a=round(e[0] / 2**20), b=e[1]))
                self.tiszt_felmer()
            self.hatter(lambda j: tisztit([m for l in v.values() for m in l]), kesz)

        def mem_urit(self):
            self.hatter(lambda j: memoria_urit(), lambda e: self.ertesit(
                _("{n} MB felszabadult.", n=round(e / 2**20))))

        # --- indulás ---
        def lap_indulas(self, l):
            l.addWidget(sorba(gomb(_("Lista frissítése"), self.indulas_rajzol)))
            self.ind_k = kartya(belso=8, koz=0)
            self.fol_t = tablazat([_("Most fut"), _("Példány"), _("Processzor"), _("Memória")])
            self.fol_k = kartya(self.fol_t)
            self.hsz_k = kartya(belso=8, koz=0)
            l.addWidget(self.ind_k)
            if WIN:
                l.addWidget(self.hsz_k)
            l.addWidget(self.fol_k)
            self.indulas_mutat()

        def indulas_mutat(self):
            if not self.van("indulas"):
                return
            e = self.fol_e
            self.ind_k.setVisible(e is not None)
            self.fol_k.setVisible(e is not None)
            if e is None:
                return
            urites(self.ind_k.layout())
            c = cimke(_("Bejelentkezéskor indul"), "alcim")
            c.setContentsMargins(0, 4, 0, 8)
            self.ind_k.layout().addWidget(c)
            for i in sorted(e[0], key=lambda x: (not x["be"], x["nev"].lower())):
                nev = re.sub(r"\.lnk$", "", i["nev"], flags=re.I)
                b = indito_beallitas(i) if WIN else None
                sajat = bool(b and self.m and b.az in self.m.alkalmazott())
                if WIN and not sajat and not i["be"]:    # nem mi kapcsoltuk ki, ezért nincs mit visszaállítani
                    s = Sor(ketsoros(nev), cimke(_("Nem indul"), "szakasz", False))
                else:
                    s = self.kapcsolo_sor(nev, "", i["be"], (lambda _be, b=b, s=sajat: self.indulas_valt(b, s))
                                          if WIN else (lambda be, i=i: (linux_indito_valt(i["ut"], be),
                                                                        self.indulas_rajzol())))
                    s.setEnabled(self.admin or not WIN)
                self.ind_k.layout().addWidget(s)
            urites(self.hsz_k.layout())
            self.hsz_k.layout().addWidget(cimke(_("Más programok a háttérben"), "alcim"))
            c = cimke(_("Kikapcsolva a szolgáltatás csak akkor indul el, ha a programja kéri; a feladat egyáltalán nem."), "halk")
            c.setContentsMargins(0, 0, 0, 8)
            self.hsz_k.layout().addWidget(c)
            ismert = {f"hatter-{h['tipus']}-{h['kulcs']}" for h in e[2]}
            for h in e[2]:
                b = hatter_beallitas(h)
                sz = _("Szolgáltatás") if h["tipus"] == "sz" else _("Ütemezett feladat")
                sz += f"  ·  {meret_szoveg(h['mem'])}" if h["mem"] else ""
                if h["vedett"]:
                    s = Sor(ketsoros(h["nev"], sz), cimke(_("Védett"), "szakasz", False))
                else:
                    s = self.kapcsolo_sor(h["nev"], sz, True, lambda _be, b=b: self.indulas_valt(b, False))
                    s.setEnabled(self.admin)
                s.s.insertWidget(1, cimke("▮" * h["pont"] + f"<span style='color:{self.szin('keret')}'>{'▮' * (5 - h['pont'])}</span>",
                                          "szakasz", False))
                self.hsz_k.layout().addWidget(s)
            for az in sorted(a for a in (self.m.alkalmazott() if self.m else ()) if a.startswith("hatter-") and a not in ismert):
                nev = next(n["nev"] for n in self.m.naplo if n["beallitas"] == az)
                s = self.kapcsolo_sor(nev, _(ALLAPOT["ki"]), False,
                                      lambda _be, az=az, nev=nev: self.indulas_valt(Beallitas(az, "", nev, "", []), True))
                s.setEnabled(self.admin)
                self.hsz_k.layout().addWidget(s)
            tolt(self.fol_t, [(n, d, f"{c:.1f}%", f"{m:.0f} MB") for n, d, c, m in e[1][:15]])

        def indulas_rajzol(self):
            def kesz(e):
                self.fol_e = e
                self.indulas_mutat()
            self.hatter(lambda j: (list(inditolista() if WIN else linux_inditolista()), folyamatok(),
                                   hatterszolgaltatasok() if WIN else []), kesz, zar=False)

        def indulas_valt(self, b, sajat):
            def fut(j):
                if sajat:
                    self.m.visszavon(b.az)
                    return []
                return self.m.alkalmaz([b], j, kihagy_mentes=True)[1]

            def kesz(hibak):
                if hibak:
                    QMessageBox.warning(self, NEV, "\n".join(hibak))
                self.vissza_rajzol()
                self.indulas_rajzol()
            self.hatter(fut, kesz)

        # --- visszavonás ---
        def lap_vissza(self, l):
            l.addWidget(cimke(_("Minden módosítás itt van a régi értékével együtt."), "halk"))
            self.mind_g = gomb(_("Minden visszavonása"), self.mindent_vissza)
            l.addWidget(sorba(self.mind_g))
            self.vissza_k = kartya(belso=8, koz=0)
            self.vissza_k.setObjectName("lista")
            l.addWidget(self.vissza_k)
            f = str(ADATMAPPA / ("mindent-visszavon.cmd" if WIN else "mindent-visszavon.sh"))
            k = kartya(cimke(_("Ha a rendszer nem indul rendesen"), "alcim"))
            if WIN:
                k.layout().addWidget(cimke(_("Várj {p} percet: a program magától visszavonja az utolsó "
                                             "módosításokat, és újraindít.", p=MEGEROSITES_PERC), "halk"))
                k.layout().addWidget(cimke(_("Az NVIDIA-profil és a játékok beállításfájljai csak a programból "
                                             "állíthatók vissza."), "halk"))
            k.layout().addWidget(cimke(_("Kézzel: futtasd rendszergazdaként ezt a fájlt: {f}", f=f), "halk"))
            l.addWidget(k)
            self.vissza_rajzol()

        def vissza_rajzol(self):
            if not self.van("vissza"):
                return
            urites(self.vissza_k.layout())
            d = {}
            for n in self.m.naplo if self.m else []:
                d.setdefault(n["beallitas"], []).append(n)
            for az, nk in reversed(d.items()):
                valt = valtozasok(Beallitas(az, "", nk[0]["nev"], "", []), nk)
                sz = [cimke(valtozas_sor(n, r, u), "kod") for n, r, u in valt[:3]]
                for c in sz:
                    c.setTextFormat(Qt.PlainText)
                g = gomb(_("Visszavonás"), lambda a=az: self.visszavon(a))
                g.setEnabled(self.admin)
                s = Sor(ketsoros(_(nk[0]["nev"]), f"{nk[0]['ido'][:16]}  ·  {_('Lépés')}: {len(nk)}", *sz), g)
                self.vissza_k.layout().addWidget(s)
            if not d:
                self.vissza_k.layout().addWidget(Sor(jelkep("kesz", self.szin("tiltott")),
                                                     ketsoros(_("Még nincs módosítás."))))
            self.mind_g.setEnabled(bool(d) and self.admin)

        def mindent_vissza(self):
            if self.kerdez(_("Minden módosítás visszaáll az eredeti értékre. Utána indítsd újra a gépet."),
                           _("Minden visszavonása")):
                self.visszavon()

        # --- alkalmazások ---
        def lap_appok(self, l):
            l.addWidget(cimke(_("A Windowszal érkező appok. Eltávolítás után az Áruházból bármelyik visszatehető, "
                                "de a benne tárolt adatok elvesznek."), "halk"))
            l.addWidget(sorba(gomb(_("Lista frissítése"), self.app_felmer)))
            self.app_k = kartya(belso=8, koz=0)
            self.app_k.setObjectName("lista")
            l.addWidget(self.app_k)
            self.app_mutat()

        def app_mutat(self):
            if not self.van("appok"):
                return
            urites(self.app_k.layout())
            self.app_k.setVisible(self.app_e is not None)
            for csomag, csalad, nev, mi in self.app_e or []:
                self.app_k.layout().addWidget(Sor(
                    ketsoros(_(nev), _(mi)),
                    gomb(_("Áruház"), lambda c=csalad: QDesktopServices.openUrl(QUrl(f"ms-windows-store://pdp/?PFN={c}")),
                         "csendes"), gomb(_("Eltávolítás"), lambda c=csomag, n=nev: self.app_ki(c, n))))
            if self.app_e == []:
                self.app_k.layout().addWidget(cimke(_("Nincs eltávolítható beépített app."), "halk"))

        def app_felmer(self):
            def kesz(e):
                self.app_e = e
                self.app_mutat()
            self.hatter(lambda j: app_lista(), kesz, zar=False)

        def app_ki(self, csomag, nev):
            if self.kerdez(_("Eltávolítod ezt: {n}? A benne tárolt adatok elvesznek. Az app az Áruházból visszatehető.",
                             n=_(nev)), _("Eltávolítás")):
                self.hatter(lambda j: app_torol(csomag), lambda _e: (self.ertesit(_("{n} eltávolítva.", n=_(nev))),
                                                                     self.app_felmer()), _("Eltávolítás…"))

        # --- hardver ---
        def lap_hardver(self, l):
            g = self.gpu.adat() if self.gpu else None
            if g:
                k = kartya(cimke(g["nev"], "alcim"))
                r = Oszlopok(128 * self.leptek)
                r.l.setContentsMargins(0, 8, 0, 8)
                self.gpu_c = {}
                for kulcs, nev in (("orajel", _("Órajel")), ("fogyaszt", _("Fogyasztás")),
                                   ("ho", _("Hőmérséklet")), ("mem", _("Videomemória"))):
                    v = r.uj()
                    v.addWidget(cimke(nev, "halk", False))
                    self.gpu_c[kulcs] = cimke("–", "kisszam", False)
                    v.addWidget(self.gpu_c[kulcs])
                k.layout().addWidget(r)
                l.addWidget(k)
                self.gpu_ered = cimke("", "halk")
                l.addWidget(kartya(cimke(_("Mi fogja vissza a kártyát"), "alcim"),
                                   cimke(_("30 másodpercig figyeli a kártyát. Indítsd el, és közben játssz."), "halk"),
                                   sorba(gomb(_("Figyelés indítása"), self.gpu_teszt, True)), self.gpu_ered))
                self.gpu_ered.hide()
                if g["max"]:
                    self.pl = QSlider(Qt.Horizontal)
                    self.pl.setRange(int(g["min"]), int(g["max"]))
                    self.pl.setValue(int(g["korlat"]))
                    self.pl.setAccessibleName(_("Teljesítménykorlát"))
                    self.pl.setEnabled(self.root)
                    self.pl_sz = cimke(f"{g['korlat']:.0f} W", "kisszam", False)
                    self.pl_sz.setMinimumWidth(84)
                    self.pl.valueChanged.connect(lambda x: self.pl_sz.setText(f"{x} W"))
                    s = QHBoxLayout()
                    s.setSpacing(16)
                    s.addWidget(self.pl, 1)
                    s.addWidget(self.pl_sz)
                    k = kartya(cimke(_("Teljesítménykorlát"), "alcim"),
                               cimke(_("Lejjebb hűvösebb és halkabb, feljebb magasabb órajelet tart. Gyári érték: {a} W. "
                                       "A gép újraindításakor magától visszaáll.", a=round(g["gyari"])), "halk"))
                    k.layout().addLayout(s)
                    a = gomb(_("Alkalmazás"), lambda: self.gpu_korlat(self.pl.value()))
                    v = gomb(_("Gyári érték"), lambda: self.gpu_korlat(round(g["gyari"])), "csendes")
                    a.setEnabled(self.root)
                    v.setEnabled(self.root)
                    k.layout().addWidget(sorba(a, v))
                    l.addWidget(k)
                self.gpu_mutat()
            else:
                l.addWidget(kartya(cimke(_("A videokártya adatai csak NVIDIA kártyánál látszanak."), "halk")))
            self.mem_ered = cimke("", "halk")
            self.mem_ered.hide()
            l.addWidget(kartya(cimke(_("Memóriateszt"), "alcim"),
                               cimke(_("Gyors hibakeresés a szabad memória felén. XMP vagy EXPO bekapcsolása után érdemes "
                                       "lefuttatni; a hosszú tesztet nem váltja ki."), "halk"),
                               sorba(gomb(_("Memória tesztelése"), self.mem_teszt)), self.mem_ered))
            self.ered_mutat()

        def gpu_mutat(self):
            g = self.gpu.adat() if self.gpu else None
            if g and hasattr(self, "gpu_c"):
                self.gpu_c["orajel"].setText(f"{g['orajel'] or 0} MHz")
                self.gpu_c["fogyaszt"].setText(f"{g['fogyaszt']:.0f} W")
                self.gpu_c["ho"].setText(f"{g['ho']} °C")
                self.gpu_c["mem"].setText(f"{g['mem_hasznalt'] / 2**30:.1f}/{g['mem'] / 2**30:.0f} GB")

        def gpu_teszt(self):
            def kesz(e):
                self.gpu_e = e
                self.ered_mutat()
            self.hatter(lambda j: gpu_figyel(self.gpu, 30, j), kesz)

        def ered_mutat(self):
            """A két hardverteszt utolsó eredménye szövegesen."""
            if not self.van("hardver"):
                return
            e = self.gpu_e
            if e and hasattr(self, "gpu_ered"):
                if e["terheles"] < 50:
                    s = _("A kártya alig dolgozott ({n}%). Futtasd játék közben.", n=round(e["terheles"]))
                else:
                    ok = [f"{_(n)}: {p:.0f}%" for n, p in e["okok"] if n != "Nincs terhelés" and p >= 5]
                    s = (_("Az idő ennyi részében fogta vissza:") + " " + ", ".join(ok) if ok else
                         _("Semmi nem fogta vissza a kártyát."))
                    s += "\n" + (_("A kártya a szűk keresztmetszet, ez játékban jó.") if e["terheles"] > 93 else
                                 _("A kártyának maradt tartaléka: a processzor vagy egy FPS-korlát a szűk keresztmetszet."))
                self.gpu_ered.setText(f"{s}\n{e['terheles']:.0f}%  ·  {e['orajel']:.0f} MHz  ·  "
                                      f"{e['fogyaszt']:.0f} W  ·  {e['ho']:.0f} °C")
                self.gpu_ered.show()
            if self.mem_e:
                hiba, seb, mb = self.mem_e
                self.mem_ered.setText(
                    (_("Hibás memória: {n} blokk. Vedd vissza a memória sebességét a BIOS-ban.", n=hiba) if hiba else
                     _("Nincs hiba {n} MB-on.", n=mb)) + "  " + _("Másolási sebesség: {n} GB/s", n=f"{seb:.1f}"))
                self.mem_ered.show()

        def gpu_korlat(self, w):
            def kesz(_e):
                self.pl.setValue(w)
                self.ertesit(_("Teljesítménykorlát: {n} W", n=w))
            self.hatter(lambda j: self.gpu.korlatoz(w), kesz)

        def mem_teszt(self):
            def kesz(e):
                self.mem_e = e
                self.ered_mutat()
            self.hatter(lambda j: memoria_teszt(2**20, 2, j), kesz)

        # --- BIOS ---
        def lap_bios(self, l):
            l.addWidget(cimke(_("Csak olvas, a BIOS-ba semmit nem ír. Pipáld ki, amit már átállítottál. A pontos "
                                "név alaplaponként kicsit eltérhet."), "halk"))
            self.bios_k = QVBoxLayout()
            self.bios_k.setSpacing(12)
            l.addLayout(self.bios_k)
            self.bios_mutat()

        def bios_mutat(self):
            if not self.van("bios") or not self.bios_e:
                return
            urites(self.bios_k)
            d, gpu = self.bios_e
            teendok, billentyu = bios_tanacs(d, gpu)
            k = kartya(cimke(f"{d['gyarto']} {d['lap']}", "alcim"),
                       cimke(f"BIOS {d['bios']}, {d['datum']}  ·  {d['cpu']}", "halk"))
            s = [cimke(_("Belépés induláskor:"), None, False),
                 *(cimke(x, "billentyu", False) for x in billentyu.split(" / "))]
            if WIN and d["uefi"]:
                g = gomb(_("Újraindítás a BIOS-ba"), self.biosba)
                g.setEnabled(self.root)
                s.append(g)
            k.layout().addWidget(sorba(*s))
            self.bios_k.addWidget(k)
            for csop in dict.fromkeys(x[1] for x in teendok):
                c = cimke(_(csop), "alcim")
                c.setContentsMargins(0, 4, 0, 8)
                k = kartya(c, belso=8, koz=0)
                for az, cs, nev, ertek, miert, kesz in teendok:
                    if cs != csop:
                        continue
                    j = QCheckBox()
                    j.setAccessibleName(nev)
                    j.setChecked(kesz is True or az in self.b["bios"])
                    j.setEnabled(kesz is None)
                    j.toggled.connect(lambda be, az=az: self.bios_pipa(az, be))
                    s = Sor(j, ketsoros(nev, miert), cimke(
                        f"<span style='color:{self.szin('jo' if kesz else 'figy')}'>{_('Rendben') if kesz else _('Most nem így van')}</span>"
                        if kesz is not None else "", "szakasz", False), cimke(_("Ajánlott: {e}", e=ertek), None, False))
                    s.katt.connect(lambda j=j: j.isEnabled() and j.toggle())
                    k.layout().addWidget(s)
                self.bios_k.addWidget(k)

        def bios_pipa(self, az, be):
            self.b["bios"] = sorted(set(self.b["bios"]) - {az} | ({az} if be else set()))
            self.b.ment()

        def bios_felmer(self):
            def kesz(e):
                self.bios_e = e
                self.bios_mutat()
            self.hatter(lambda j: (bios_adatok(), self.gpu.adat() if self.gpu else None), kesz, zar=False)

        def biosba(self):
            if self.kerdez(_("A gép most újraindul, és a BIOS nyílik meg. Mentsd el, amin dolgozol."), _("Újraindítás")):
                futtat(["shutdown", "/r", "/fw", "/t", "5"])

        # --- program ---
        def lap_program(self, l):
            def valt(kulcs, ertek):
                self.b[kulcs] = ertek
                self.b.ment()
                QTimer.singleShot(0, self.nyelvvalt)

            def valto(kulcs, elemek):
                w = QFrame()
                w.setObjectName("valto")
                s = QHBoxLayout(w)
                s.setContentsMargins(4, 4, 4, 4)
                s.setSpacing(4)
                for adat, nev in elemek:
                    g = gomb(nev, lambda a=adat: valt(kulcs, a))
                    g.setCheckable(True)
                    g.setAutoExclusive(True)
                    g.setChecked(self.b[kulcs] == adat)
                    s.addWidget(g)
                return w
            ny = Valaszto()
            for adat, nev in [(None, _("Rendszer szerint")), *NYELVEK.items()]:
                ny.addItem(nev, adat)
            ny.setCurrentIndex(max(0, ny.findData(self.b["nyelv"])))
            ny.currentIndexChanged.connect(lambda i: valt("nyelv", ny.itemData(i)))
            ny.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
            k = kartya(belso=8, koz=0)
            k.setObjectName("lista")
            for nev, w in ((_("Nyelv"), ny),
                           (_("Megjelenés"), valto("tema", [("rendszer", _("Rendszer szerint")), ("sotet", _("Sötét")),
                                                            ("vilagos", _("Világos"))])),
                           (_("Betűméret"), valto("meret", [(m, _(m)) for m in MERETEK]))):
                k.layout().addWidget(Sor(ketsoros(nev), w))
            k.layout().addWidget(self.kapcsolo_sor(
                _("Bezáráskor maradjon a tálcán"), "", self.b["talcara"],
                lambda be: (self.b.__setitem__("talcara", be), self.b.ment(), self.talca.setVisible(be))))
            k.layout().addWidget(self.kapcsolo_sor(_("Induljon a rendszerrel, a tálcán"), "", onindulas(), onindulas))
            l.addWidget(k)
            k = kartya(cimke(_("Gyorsbillentyűk"), "alcim"))
            r = QGridLayout()
            r.setContentsMargins(0, 8, 0, 0)
            r.setSpacing(8)
            r.setColumnStretch(2, 1)
            for i, (bill, nev) in enumerate((("1–9", _("Oldalak")), ("PgDn", _("Következő oldal")), ("F", _("Keresés")), ("M", _("Játék mód")))):
                r.addWidget(cimke("Ctrl", "billentyu", False), i, 0)
                r.addWidget(cimke(bill, "billentyu", False), i, 1, Qt.AlignLeft)
                r.addWidget(cimke(nev, "halk"), i, 2)
            k.layout().addLayout(r)
            l.addWidget(k)
            l.addWidget(kartya(cimke(f"{NEV} {VERZIO}", "alcim"),
                               cimke(_("Nem gyűjt és nem küld adatot. Internetet csak a hálózati mérések használnak."), "halk"),
                               sorba(gomb(_("Program beállításainak alaphelyzete"), self.alaphelyzet))))

        def nyelvvalt(self):
            """Újraépíti a felületet; a régi nyelven megfogalmazott eredményeket eldobja."""
            regi = nyelv()
            nyelv_beallit(self.b["nyelv"])
            if nyelv() != regi:
                self.gep_e, self.hal_s = None, []
            self.epit(self.lap_most)

        def alaphelyzet(self):
            if self.kerdez(_("A nyelv, a megjelenés, a játéklista és a mérések törlődnek. A rendszer módosításai "
                             "megmaradnak."), _("Alaphelyzet")):
                self.b.alap()
                self.nyelvvalt()

        def kilepes(self):
            self.kilep = True
            self.close()

        def closeEvent(self, e):
            if not self.isMaximized():
                self.b["ablak"] = [self.width(), self.height()]
                self.b.ment()
            if self.b["talcara"] and not self.kilep and QSystemTrayIcon.isSystemTrayAvailable():
                e.ignore()
                self.hide()
                return
            if self.foglalt:
                self.ertesit(_("Várd meg, amíg az előző művelet befejeződik."), "info")
                self.kilep = False
                e.ignore()
                return
            if self.jm.aktiv:
                self.jm.ki()
            self.talca.hide()
            e.accept()
            QApplication.quit()

    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setApplicationName(NEV)
    app.setDesktopFileName("khetafps")
    app.setStyle("Fusion")
    betu = app.font()                                    # a kínai írásjegyeknek külön betűtípus kell
    betu.setFamilies([betu.family(), "Microsoft YaHei UI", "Noto Sans CJK SC"])
    app.setFont(betu)
    app.setQuitOnLastWindowClosed(False)
    BEALLITAS_MAPPA.mkdir(parents=True, exist_ok=True)
    zar = QLockFile(str(BEALLITAS_MAPPA / "fut.lock"))
    zar.setStaleLockTime(0)
    a = Ablak()
    a.zar = zar
    return app, a


def onindulas(be=None):
    """Automatikus indulás lekérdezése vagy beállítása."""
    fagy = getattr(sys, "frozen", False)
    par = f'"{sys.executable}"' + ("" if fagy else f' "{Path(__file__).resolve()}"') + " --rejtve"
    if WIN:
        kulcs = CV + r"\Run"
        if be is not None:
            reg_ir("HKCU", kulcs, NEV, par, winreg.REG_SZ) if be else reg_torol("HKCU", kulcs, NEV)
        return reg_olvas("HKCU", kulcs, NEV) is not None
    f = BEALLITAS_MAPPA.parent / "autostart/khetafps.desktop"
    if be:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f"[Desktop Entry]\nType=Application\nName={NEV}\nExec={par}\n", "utf-8")
    elif be is False:
        f.unlink(missing_ok=True)
    return f.is_file()


def fo():
    p = argparse.ArgumentParser(prog="khetafps", description=NEV)
    p.add_argument("--lista", action="store_true")
    p.add_argument("--alkalmaz", nargs="+", metavar="AZ")
    p.add_argument("--visszavon", nargs="+", metavar="AZ")
    p.add_argument("--mindent-vissza", action="store_true")
    p.add_argument("--nyelv", choices=list(NYELVEK))
    p.add_argument("--rejtve", action="store_true", help="indulás a tálcán")
    p.add_argument("--version", action="version", version=VERZIO)
    a = p.parse_args()
    nyelv_beallit(a.nyelv or Beallitasok()["nyelv"])
    if a.lista or a.alkalmaz or a.visszavon or a.mindent_vissza:
        return parancssor(a)
    app, ablak = felulet()
    if not ablak.zar.tryLock(3000):
        return 0                       # már fut egy példány
    if a.rejtve:
        ablak.talca.show()
    else:
        ablak.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(fo())
