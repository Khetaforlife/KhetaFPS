"""Csomagoló: python csomag.py [exe] [linux]  ->  kesz/"""
import gzip
import hashlib
import io
import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

import khetafps as k

ITT = Path(__file__).resolve().parent
KI = ITT / "kesz"
V = k.VERZIO
KARB = "KhetaFPS <khetafps@localhost>"
DESKTOP = """[Desktop Entry]
Type=Application
Name=KhetaFPS
Comment=Tune the PC for games, with full undo
Comment[hu]=Játékra hangolja a gépet, és mindent vissza tud vonni
Exec=khetafps
Icon=khetafps
Categories=Game;Settings;
"""
INDITO = '#!/bin/sh\nexec /usr/bin/python3 /usr/share/khetafps/khetafps.py "$@"\n'


def ikon(ut):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QPointF, Qt
    from PySide6.QtGui import QColor, QGuiApplication, QPainter, QPixmap, QPolygonF
    app = QGuiApplication.instance() or QGuiApplication([])
    p = QPixmap(256, 256)
    p.fill(Qt.transparent)
    f = QPainter(p)
    f.setRenderHint(QPainter.Antialiasing)
    f.scale(4, 4)
    f.setPen(Qt.NoPen)
    f.setBrush(QColor("#0c0b0f"))
    f.drawRoundedRect(0, 0, 64, 64, 14, 14)
    f.setBrush(QColor("#a688ff"))
    for x in (11, 30):
        f.drawPolygon(QPolygonF([QPointF(x + a, b) for a, b in
                                 ((0, 14), (9, 14), (23, 32), (9, 50), (0, 50), (14, 32))]))
    f.end()
    assert p.save(str(ut)), ut
    app.processEvents()


# A Qt fölösleges részei: enélkül fele akkora az exe, és gyorsabban indul
KELL_PLUGIN = r"plugins[\\/]platforms[\\/]qwindows\.dll$"
KIHAGY = (r"opengl32sw|Qt6(Quick|Qml|Pdf|VirtualKeyboard|Network|Svg|OpenGL)|QtNetwork|[\\/]translations[\\/]"
          r"|[\\/]plugins[\\/]")
SPEC = """import re
a = Analysis([{py!r}], excludes=["PySide6.QtNetwork", "tkinter", "unittest", "pydoc", "sqlite3"])
marad = lambda x: re.search({kell!r}, x[0]) or not re.search({ki!r}, x[0])
exe = EXE(PYZ(a.pure), a.scripts, [x for x in a.binaries if marad(x)], [x for x in a.datas if marad(x)],
          name="KhetaFPS", icon={ico!r}, console=False, upx=False)
"""


def exe():
    with tempfile.TemporaryDirectory() as d:
        ico, spec = Path(d) / "khetafps.ico", Path(d) / "KhetaFPS.spec"
        ikon(ico)
        spec.write_text(SPEC.format(py=str(ITT / "khetafps.py"), kell=KELL_PLUGIN, ki=KIHAGY, ico=str(ico)), "utf-8")
        subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--log-level", "WARN",
                        "--distpath", str(KI), "--workpath", d, str(spec)], check=True)


def tar(fajlok):
    ki = io.BytesIO()
    with tarfile.open(fileobj=ki, mode="w", format=tarfile.GNU_FORMAT) as t:
        mappak = sorted({str(m.as_posix()) for n in fajlok for m in Path(n).parents if str(m) != "."})
        for m in mappak:
            i = tarfile.TarInfo("./" + m)
            i.type, i.mode, i.uname, i.gname = tarfile.DIRTYPE, 0o755, "root", "root"
            t.addfile(i)
        for n, (adat, mod) in fajlok.items():
            i = tarfile.TarInfo("./" + n)
            i.size, i.mode, i.uname, i.gname = len(adat), mod, "root", "root"
            t.addfile(i, io.BytesIO(adat))
    return gzip.compress(ki.getvalue(), mtime=0)


def linux():
    arch = KI / "arch"
    arch.mkdir(parents=True, exist_ok=True)
    ikon(arch / "khetafps.png")
    forras = {"khetafps.py": (ITT / "khetafps.py").read_bytes().replace(b"\r\n", b"\n"),
              "khetafps.desktop": DESKTOP.encode(), "khetafps.sh": INDITO.encode(),
              "khetafps.png": (arch / "khetafps.png").read_bytes()}
    for n, a in forras.items():
        (arch / n).write_bytes(a)
    osszeg = "\n            ".join(f"'{hashlib.sha256(a).hexdigest()}'" for a in forras.values())
    (arch / "PKGBUILD").write_text(f"""pkgname=khetafps
pkgver={V}
pkgrel=1
pkgdesc="Tune the PC for games, with full undo"
arch=('any')
license=('GPL-3.0-only')
depends=('python' 'pyside6' 'python-psutil' 'polkit' 'ttf-font')
optdepends=('gamemode: faster mode while playing' 'mangohud: FPS display and measuring' 'noto-fonts-cjk: Chinese text')
source=({" ".join(f"'{n}'" for n in forras)})
sha256sums=({osszeg})

package() {{
  install -Dm644 khetafps.py "$pkgdir/usr/share/khetafps/khetafps.py"
  install -Dm755 khetafps.sh "$pkgdir/usr/bin/khetafps"
  install -Dm644 khetafps.desktop "$pkgdir/usr/share/applications/khetafps.desktop"
  install -Dm644 khetafps.png "$pkgdir/usr/share/icons/hicolor/256x256/apps/khetafps.png"
}}
""", "utf-8", newline="\n")
    adat = {"usr/share/khetafps/khetafps.py": (forras["khetafps.py"], 0o644),
            "usr/bin/khetafps": (forras["khetafps.sh"], 0o755),
            "usr/share/applications/khetafps.desktop": (forras["khetafps.desktop"], 0o644),
            "usr/share/icons/hicolor/256x256/apps/khetafps.png": (forras["khetafps.png"], 0o644)}
    meret = sum(len(a) for a, _m in adat.values()) // 1024 + 1
    control = f"""Package: khetafps
Version: {V}
Section: games
Priority: optional
Architecture: all
Maintainer: {KARB}
Installed-Size: {meret}
Depends: python3 (>= 3.11), python3-psutil, python3-pyside6.qtcore, python3-pyside6.qtgui, python3-pyside6.qtwidgets, fonts-dejavu-core | fonts-noto-core, pkexec | policykit-1
Recommends: gamemode, mangohud
Suggests: fonts-noto-cjk
Description: Tune the PC for games, with full undo
 Every change is logged with its old value and can be undone.
"""
    md5 = "".join(f"{hashlib.md5(a).hexdigest()}  {n}\n" for n, (a, _m) in adat.items())
    with open(KI / f"khetafps_{V}_all.deb", "wb") as f:
        f.write(b"!<arch>\n")
        for n, a in (("debian-binary", b"2.0\n"),
                     ("control.tar.gz", tar({"control": (control.encode(), 0o644), "md5sums": (md5.encode(), 0o644)})),
                     ("data.tar.gz", tar(adat))):
            f.write(f"{n:<16}{0:<12}{0:<6}{0:<6}{100644:<8}{len(a):<10}`\n".encode() + a + b"\n" * (len(a) % 2))


if __name__ == "__main__":
    KI.mkdir(exist_ok=True)
    mit = sys.argv[1:] or ["exe", "linux"]
    if "linux" in mit:
        linux()
    if "exe" in mit:
        exe()
