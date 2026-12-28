"""A KhetaFPS weboldal építője: python epit.py -> kesz/  (csak a Python kell hozzá)

adatok.json: cim (pl. https://khetafps.pages.dev), hatalyos (az ÁSZF dátuma),
adatvedelem (true: külön adatvédelmi oldal is készül).
"""
import hashlib, html, json, re, shutil, zipfile
from pathlib import Path

ITT = Path(__file__).resolve().parent
KI, PROGRAM = ITT / "kesz", ITT.parent / "khetafps.py"
NYELVEK = {"hu": "Magyar", "en": "English", "de": "Deutsch", "es": "Español", "fr": "Français", "pl": "Polski",
           "it": "Italiano", "pt": "Português (Brasil)", "ro": "Română", "cs": "Čeština", "tr": "Türkçe",
           "ru": "Русский", "sk": "Slovenčina", "uk": "Українська", "zh": "简体中文"}
HTML_NYELV = {"pt": "pt-BR", "zh": "zh-Hans"}
KEPEK = ("attekintes", "bios")
FUNKCIOK = ("Beállítások", "Játék mód", "Mérések", "Gép ellenőrzése", "BIOS", "Hálózat", "Tisztító", "Visszavonás")
# Valódi beállítások a visszavonás bemutatójához: név, registry-érték, Windows alapértéke, új érték
PROBA = (("Egérgyorsítás ki", "MouseSpeed", 1, 0), ("Háttérfelvétel ki", "GameDVR_Enabled", 1, 0),
         ("Kevesebb tartalék a háttérnek", "SystemResponsiveness", 20, 10),
         ("Áttetszőség ki", "EnableTransparency", 1, 0))
JEL = ('<svg viewBox="0 0 24 24" width="24" height="24" fill="none" stroke="#a688ff" stroke-width="3" '
       'aria-hidden="true"><path d="M4 5l7 7-7 7M12 5l7 7-7 7"/></svg>')

adat = json.loads((ITT / "adatok.json").read_text("utf-8"))
forras = PROGRAM.read_text("utf-8")
VERZIO = re.search(r'^VERZIO = "(.+?)"', forras, re.M)[1]
e = html.escape


def programbol(magyar):
    """A program saját fordítása egy feliratra: {nyelv: szöveg}."""
    if magyar == "BIOS":
        return dict.fromkeys(NYELVEK, magyar)
    sor = re.search(rf"^{re.escape(magyar)} \| .+$", forras, re.M)[0].split(" | ")
    return dict(zip(NYELVEK, sor, strict=True))


NEVEK = {n: programbol(n) for n in (*FUNKCIOK, "Alkalmazás", *(p[0] for p in PROBA))}


def szovegek(ny):
    sorok = (ITT / "nyelvek" / f"{ny}.txt").read_text("utf-8").splitlines()
    return dict(s.split(": ", 1) for s in sorok if s)


def letoltesek():
    cel = KI / "letoltes"
    cel.mkdir(parents=True)
    kesz = ITT.parent / "kesz"
    arch = cel / f"khetafps-{VERZIO}-arch.zip"
    with zipfile.ZipFile(arch, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted((kesz / "arch").iterdir()):
            adat_ = zipfile.ZipInfo(f"khetafps/{f.name}", (2026, 1, 1, 0, 0, 0))   # a gép ideje ne kerüljön bele
            adat_.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(adat_, f.read_bytes())
    exe = shutil.copy2(kesz / "KhetaFPS.exe", cel)
    deb = shutil.copy2(kesz / f"khetafps_{VERZIO}_all.deb", cel)
    return [(nev, Path(f).name, Path(f).stat().st_size, hashlib.sha256(Path(f).read_bytes()).hexdigest())
            for nev, f in (("Windows 10, 11", exe), ("Debian 13+", deb), ("Arch Linux", arch))]


def keret(ny, sz, lap, cim, leiras, torzs, fooldal=False):
    kezd = "" if fooldal else "./"
    adatved = f'<a href="privacy.html">{e(sz["vt"])}</a>' if adat["adatvedelem"] else ""
    alt = "".join(f'<link rel="alternate" hreflang="{HTML_NYELV.get(k, k)}" href="{adat["cim"]}/{k}/{lap}">'
                  for k in NYELVEK) if adat["cim"] else ""
    if adat["cim"]:
        alt += f'<link rel="canonical" href="{adat["cim"]}/{ny}/{lap}">' \
               f'<meta property="og:image" content="{adat["cim"]}/kepek/{ny}-attekintes.webp">'
    valaszto = "".join(f'<option value="../{k}/{lap}" lang="{HTML_NYELV.get(k, k)}"{" selected" if k == ny else ""}>{v}</option>'
                       for k, v in NYELVEK.items())
    linkek = "".join(f'<a href="{kezd}#{h}">{e(sz[k])}</a>' for h, k in
                     (("funkciok", "n1"), ("geptest", "n3"), ("kerdesek", "n4")))
    nyelvsor = "".join(f'<a href="../{k}/{lap}" lang="{HTML_NYELV.get(k, k)}" hreflang="{HTML_NYELV.get(k, k)}"'
                       f'{" aria-current=true" if k == ny else ""}>{v}</a>' for k, v in NYELVEK.items())
    return f"""<!DOCTYPE html>
<html lang="{HTML_NYELV.get(ny, ny)}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(cim)}</title>
<meta name="description" content="{e(leiras)}">
<meta property="og:title" content="{e(cim)}"><meta property="og:description" content="{e(leiras)}">
<meta name="theme-color" content="#000000">
<link rel="icon" href="../jel.svg" type="image/svg+xml">
<link rel="stylesheet" href="../stil.css">{alt}
<script src="../kod.js" defer></script>
</head>
<body>
<header class="fej"><div class="szel">
<a class="jel" href="./">{JEL}<span>KhetaFPS</span></a>
<nav class="linkek" aria-label="{e(sz['n1'])}">{linkek}</nav>
<select id="nyelv" aria-label="{e(sz['ln'])}">{valaszto}</select>
<a class="gomb kicsi" href="{kezd}#letoltes">{e(sz['dl'])}</a>
</div></header>
<main id="tartalom">
{torzs}
</main>
<footer class="lab"><div class="szel">
<p>{e(sz['ft'])}</p>
<nav class="lablinkek"><a href="./">{e(sz['hm'])}</a><a href="terms.html">{e(sz['at'])}</a>{adatved}</nav>
<nav class="nyelvsor" aria-label="{e(sz['ln'])}">{nyelvsor}</nav>
</div></footer>
</body>
</html>
"""


def kep(ny, nev, felirat, lusta=True):
    alt = f"KhetaFPS, {felirat}" if felirat else "KhetaFPS"
    return (f'<div class="kep"><img src="../kepek/{ny}-{nev}.webp" width="1652" height="1064" '
            f'alt="{e(alt)}"{" loading=lazy" if lusta else ""}></div>')


def fooldal(ny, sz, fajlok):
    t = {k: e(v) for k, v in sz.items()}
    nev = lambda n: e(NEVEK[n][ny])
    elvek = "".join(f"<li><h3>{t[f'p{i}']}</h3><p>{t[f'p{i}s']}</p></li>" for i in range(2, 5))
    funkciok = "".join(f"<div><dt>{nev(n)}</dt><dd>{t[f'f{i}']}</dd></div>" for i, n in enumerate(FUNKCIOK, 1))
    sorok = "".join(
        f'<li><div><h3>{r}</h3><p>{f}, {m / 1048576:.1f} MB</p></div>'
        f'<a class="gomb{" masod" if i else ""}" href="../letoltes/{f}" download aria-label="{t["dl"]}, {r}">{t["dl"]}</a></li>'
        for i, (r, f, m, _h) in enumerate(fajlok))
    osszegek = "".join(f"<dt>{f}</dt><dd>{h}</dd>" for _r, f, _m, h in fajlok)
    proba = "".join(f'<li><div><h3>{nev(n)}</h3><code>{r}</code></div><span class="ertek"><span>{a}</span><span aria-hidden="true">{b}</span></span></li>'
                    for n, r, a, b in PROBA)
    lepesek = "".join(f"<li><h3>{t[f's{i}']}</h3><p>{t[f's{i}s']}</p></li>" for i in range(1, 5))
    adatsor = "".join(f'<div><dt>{t[f"c{i}"]}</dt><dd data-ertek="{k}">–</dd></div>' for i, k in
                      enumerate(("hz", "kocka", "szal", "mem", "gpu", "kijelzo"), 1))
    kerdesek = "".join(f"<details><summary>{t[f'q{i}']}</summary><p>{t[f'a{i}']}</p></details>" for i in range(1, 7))
    tippek = "".join(f"<li><h3>{t[f't{i}']}</h3><p>{t[f't{i}s']}</p></li>" for i in range(1, 5))
    torzs = f"""<section class="nyito"><div class="szinpad"><canvas id="mezo" aria-hidden="true"></canvas><div class="szel">
<h1>{t['h1']}</h1>
<p class="bevezeto">{t['hs']}</p>
<p class="gombok"><a class="gomb" href="#letoltes">{t['dl']}</a><a class="gomb masod" href="#geptest">{t['h2']}</a></p>
<p id="kijelzom" data-minta="{t['tr']}"></p>
</div></div>
<div class="szel">{kep(ny, "attekintes", "", False)}</div></section>
<section class="szel"><div class="vissza"><div><h2>{t['p1']}</h2><p>{t['p1s']}</p>
<button class="gomb" type="button" id="valto" data-be="{nev('Alkalmazás')}" data-vissza="{nev('Visszavonás')}">{nev('Alkalmazás')}</button></div>
<ul id="proba">{proba}</ul></div><ul class="elvek harom">{elvek}</ul></section>
<section class="sav" id="utem"><div class="szel"><div class="savfej"><h2>{t['e0']}</h2><p>{t['es']}</p></div>
<h3>{t['e1']}</h3><canvas data-sav="egyenetlen" aria-hidden="true"></canvas>
<h3>{t['e2']}</h3><canvas data-sav="egyenletes" aria-hidden="true"></canvas>
<div class="savlab"><button class="gomb vilagos" type="button" id="ujra">{t['e3']}</button><p>{t['e4']}</p></div></div></section>
<section class="szel ketto" id="funkciok"><h2>{t['f0']}</h2><dl class="funkciok">{funkciok}</dl></section>
<section class="szel ketto" id="letoltes"><div><h2>{t['d0']}</h2><p>{t['ds']}</p><p class="halk">KhetaFPS {VERZIO}</p></div>
<div><ul class="fajlok">{sorok}</ul><p class="halk">{t['dw']}</p>
<details class="osszeg"><summary>{t['d1']}</summary><dl>{osszegek}</dl></details></div></section>
<section class="szel" id="kepek"><div class="kepfej"><h2>{t['k0']}</h2><p>{t['f5']}</p></div>{kep(ny, "bios", "BIOS")}</section>
<section class="szel"><h2>{t['s0']}</h2><ol class="lepesek">{lepesek}</ol></section>
<section class="szel ketto" id="geptest"><div><h2>{t['c0']}</h2><p>{t['cs']}</p><button class="gomb" type="button" id="teszt">{t['cb']}</button></div>
<div><canvas id="grafikon" aria-hidden="true"></canvas><dl class="meres" data-nincs="{t['cn']}">{adatsor}</dl>
<p id="itelet" role="status" data-lassu="{t['ca']}" data-jo="{t['co']}" data-akadt="{t['cl']}"></p></div></section>
<section class="szel ketto" id="kerdesek"><h2>{t['q0']}</h2><div class="kerdesek">{kerdesek}</div></section>
<section class="szel"><h2>{t['t0']}</h2><ul class="elvek">{tippek}</ul></section>"""
    return keret(ny, sz, "", f"KhetaFPS: {sz['h1']}", sz["ld"], torzs, True)


def jogi(ny, sz, lap, cim, elotag, db):
    t = {k: e(v) for k, v in sz.items()}
    reszek = "".join(f"<li><h2>{t[f'{elotag}{i}']}</h2><p>{t[f'{elotag}{i}s']}</p></li>" for i in range(1, db + 1))
    datum = t["up"].format(d=f'<time datetime="{adat["hatalyos"]}">{adat["hatalyos"]}</time>')
    torzs = (f'<article class="szel jogi"><h1>{e(sz[cim])}</h1><p class="halk">{datum}</p><ol>{reszek}</ol></article>')
    return keret(ny, sz, lap, f"{sz[cim]}, KhetaFPS", sz[f"{elotag}1s"], torzs)


def gyoker(ugrik=True):
    lista = "".join(f'<li><a href="/{k}/" lang="{HTML_NYELV.get(k, k)}">{v}</a></li>' for k, v in NYELVEK.items())
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>KhetaFPS</title><link rel="icon" href="/jel.svg" type="image/svg+xml"><link rel="stylesheet" href="/stil.css">
{'<script src="/nyelv.js"></script>' if ugrik else ""}</head>
<body><main class="szel jogi"><p class="jel">{JEL}<span>KhetaFPS</span></p><ul class="nyelvlista">{lista}</ul></main></body></html>
"""


def main():
    shutil.rmtree(KI, ignore_errors=True)
    KI.mkdir()
    fajlok = letoltesek()
    (KI / "kepek").mkdir()
    for nev in (f"{ny}-{k}.webp" for ny in NYELVEK for k in KEPEK):
        shutil.copy2(ITT / "kepek" / nev, KI / "kepek")
    for f in ("stil.css", "kod.js", "nyelv.js", "_headers"):
        shutil.copy2(ITT / f, KI)
    (KI / "jel.svg").write_text(JEL.replace("<svg ", '<svg xmlns="http://www.w3.org/2000/svg" '), "utf-8")
    (KI / "index.html").write_text(gyoker(), "utf-8")
    (KI / "404.html").write_text(gyoker(False), "utf-8")
    kulcsok = set(szovegek("hu"))
    for ny in NYELVEK:
        sz = szovegek(ny)
        assert set(sz) == kulcsok, (ny, set(sz) ^ kulcsok)
        (KI / ny).mkdir()
        lapok = {"index.html": fooldal(ny, sz, fajlok), "terms.html": jogi(ny, sz, "terms.html", "at", "b", 11)}
        if adat["adatvedelem"]:
            lapok["privacy.html"] = jogi(ny, sz, "privacy.html", "vt", "v", 4)
        for nev, tartalom in lapok.items():
            (KI / ny / nev).write_text(tartalom, "utf-8")
    print(f"Kész: {KI} ({len(NYELVEK)} nyelv, {VERZIO})")
    if not adat["cim"]:
        print("Közzététel előtt írd be a webcímet az adatok.json fájlba: cim")


if __name__ == "__main__":
    main()
