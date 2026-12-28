# KhetaFPS

## Magyar

Játékra hangolja a gépet, és minden módosítást vissza tud vonni. Windows 10/11, Arch és Debian (13+).
Nyelvek: magyar, angol, német, spanyol, francia, lengyel, olasz,
portugál (brazil), román, cseh, török, orosz, szlovák, ukrán, kínai (egyszerűsített).

| Rendszer | Indítás |
|---|---|
| Windows | `KhetaFPS.exe`, vagy `pip install PySide6 psutil` után `python khetafps.py` |
| Arch, CachyOS, Manjaro | az `arch` mappában: `makepkg -si` |
| Debian 13+ | `sudo apt install ./khetafps_1.3.0_all.deb` |

Minden módosítás előtt elmenti a régi értéket. Windowson, ha újraindítás után 15 percen belül nem erősíted meg,
hogy minden működik, magától visszavonja az utolsó módosításokat.

Nyílt forráskódú. Az itt lévő kód a [GPL-3.0](LICENSE) licenc szerint használható, módosítható és továbbadható.
Copyright (C) 2026 Khetaforlife

## English

Tunes the PC for games and can undo every change. Windows 10/11, Arch and Debian (13+).
Languages: Hungarian, English, German, Spanish, French, Polish, Italian,
Portuguese (Brazil), Romanian, Czech, Turkish, Russian, Slovak, Ukrainian, Chinese (Simplified).

| System | How to start |
|---|---|
| Windows | `KhetaFPS.exe`, or `pip install PySide6 psutil`, then `python khetafps.py` |
| Arch, CachyOS, Manjaro | in the `arch` folder: `makepkg -si` |
| Debian 13+ | `sudo apt install ./khetafps_1.3.0_all.deb` |

The old value is saved before every change. On Windows, if you do not confirm within 15 minutes of a restart that
everything works, it undoes the last changes by itself.

Open source. You may use, change and share the code in this repository under the [GPL-3.0](LICENSE) license.
Copyright (C) 2026 Khetaforlife

## Fejlesztőknek / For developers

`python -m unittest teszt_khetafps` · `python csomag.py`
