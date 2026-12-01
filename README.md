# Preprocessing files in the slicer

## OrcaSlicer plugin (OrcaSlicer newer than 2.4.2)
OrcaSlicer builds with the Python plugin system can run the preprocessing as a plugin, with no external executable or Python install.

1. Download [orca_plugin/zmod_preprocess.py](orca_plugin/zmod_preprocess.py).
2. In Orca open **Plugins** from the main menu → **Browse plugins** ▾ → **Install local plugin**, and pick the file.
3. In `Process Profile` -> `Others` set **Slicing Pipeline Plugin** to `Zmod Preprocess`, and remove any zmod_preprocess entry from `Post Processing Scripts` so it doesn't run twice.

Object outline simplification is set in the plugin's **Config** tab: `{"simplify_objects": true, "tolerance": 0.2}` — `"simplify_objects": false` is the same as `-no-simplify-objects`, `"tolerance"` the same as `-simplify-objects=<mm>`.

The same file also works as a classic post-processing script, with the same keys: `"C:\python_folder\python.exe" "C:\Scripts\zmod_preprocess.py" -simplify-objects=0.2;`

## Post-processing script
1. Select and download the file for your architecture and operating system:
- [zmod_preprocess-windows-amd64.exe](https://github.com/ghzserg/zmod_preprocess/releases/latest/download/zmod_preprocess-windows-amd64.exe) - Windows
- [zmod_preprocess-linux-amd64](https://github.com/ghzserg/zmod_preprocess/releases/latest/download/zmod_preprocess-linux-amd64) - Linux. Don't forget to chmod +x zmod_preprocess-linux-amd64
- [zmod_preprocess-darwin-arm64](https://github.com/ghzserg/zmod_preprocess/releases/latest/download/zmod_preprocess-darwin-arm64) - MacOS (Intel). Don't forget to run ```chmod +x zmod_preprocess-darwin-arm64```
- [zmod_preprocess-darwin-amd64](https://github.com/ghzserg/zmod_preprocess/releases/latest/download/zmod_preprocess-darwin-amd64) - MacOS Silicon. Don't forget to run ```chmod +x zmod_preprocess-darwin-amd64```
- [zmod-preprocess.py](https://github.com/ghzserg/zmod_preprocess/releases/latest/download/zmod-preprocess.py) - General-Python. Don't forget to run ```chmod +x zmod-preprocess.py```
- [zmod-preprocess.sh](https://github.com/ghzserg/zmod_preprocess/releases/latest/download/zmod-preprocess.sh) - Linux/MacOS Bash. Don't forget to run ```chmod +x zmod-preprocess.sh```

2. In Orca, you need to specify: `Process Profile` -> `Other` -> `Post Processing Scripts`.

Here are the options for adding:

- ```"С:\path_to_file\zmod_preprocess-windows-amd64.exe";```
- ```"C:\python_folder\python.exe" "C:\Scripts\zmod-preprocess.py";```
- ```"/usr/bin/python3" "/home/user/zmod-preprocess.py";```
- ```"/home/user/zmod-preprocess.py";```
- ```"/home/user/zmod_preprocess-darwin-amd64";```
- ```"/home/user/zmod_preprocess-darwin-arm64";```
- ```"/home/user/zmod_preprocess-linux-amd64";```

## Simplifying object outlines

The outline of every `EXCLUDE_OBJECT_DEFINE` is thinned out. To turn it off:

- ```"/home/user/zmod_preprocess-linux-amd64" -no-simplify-objects;```
- ```"/home/user/zmod-preprocess.py" -no-simplify-objects;```

The slicer writes the full first-layer outline of every object. On a plate with many small parts this adds up to thousands of points, and parsing them stalls Klipper on the printer — the host event loop blocks and the board reports `Timer too close`.

Points are dropped by Douglas-Peucker, tolerance in millimetres: `-simplify-objects=0.5`. Default is `0.2`, which keeps the part recognisable in the web interface; `-simplify-objects=0` replaces the outline with its bounding rectangle. The bounding box is preserved exactly at any tolerance, so KAMP and LINE_PURGE are unaffected.

## ETA and filament use on the FlashForge screen

OrcaSlicer writes the estimated time, filament use, layer count and config at the end of the file, and the stock FlashForge screen and HTTP API only read the top, so they show no ETA. The file is reordered the way FlashForge's own Orca build writes it (based on [orca2flashforge](https://github.com/GhostTypes/orca2flashforge)): header, metadata, config, thumbnails, then the G-code. To turn it off:

- ```"/home/user/zmod_preprocess-linux-amd64" -no-flashforge-layout;```
- ```"/home/user/zmod-preprocess.py" -no-flashforge-layout;```
- ```"/home/user/zmod-preprocess.sh" -no-flashforge-layout;```
- Orca plugin: `{"flashforge_layout": false}`

## Cancelling a fallen prime tower

Orca prints the prime tower outside any object, so when it falls over it cannot be cancelled like a part. With this option it becomes the object `PRIME_TOWER`, cancellable from Mainsail, Fluidd or the screen like any other. It is off by default:

- ```"/home/user/zmod_preprocess-linux-amd64" -exclude-prime-tower;```
- ```"/home/user/zmod-preprocess.py" -exclude-prime-tower;```
- ```"/home/user/zmod-preprocess.sh" -exclude-prime-tower;```
- Orca plugin: `{"exclude_prime_tower": true}`

Only the moves onto the tower are wrapped. The tool change, macros, travel and retraction around it stay outside, because Klipper drops every move made while a cancelled object is current, the moves of a macro included. A cancelled tower therefore still changes tools. Its outline is taken from the extrusions on the tower, brim included.

Once the tower is cancelled, the new tool is no longer primed on it. Klipper restores the retraction difference on the first move after the skipped tower, so expect a short string or a small blob where each new color starts.

## Print window (Orca plugin only)

With `{"review": "on"}` in the plugin's **Config** tab, the plugin shows a window each time a file is exported or uploaded. The window lists:

- each tool of the file, with the IFS slot it goes to (on the Creator 5, the head). The plugin picks by material, then color, from what Zmod reports for each slot. You can change each pick.
- **Bed mesh before printing** (Zmod's `print_leveling`), with **Full bed mesh** or **Adaptive mesh (KAMP)** (Zmod's `use_kamp`).
- **Timelapse**, when Zmod's Timelapse plugin (moonraker-timelapse) runs. It adds `TIMELAPSE_TAKE_FRAME` after every layer change, or removes those lines.
- **Auto PA** on the Creator 5 (`print_autopa`).
- **Cancellable prime tower (experimental)**, when the file has a prime tower. It is the same as `"exclude_prime_tower"` (see above), and the window remembers the last choice.

Zmod applies the slot map, bed mesh and Auto PA when the print starts, before the first line of the file runs, from the start command and from its saved settings. The window has two ways out:

- **Continue** (the usual one) lets OrcaSlicer export, upload or print as it always does. Before that, the plugin:
  - renumbers the tools in the file so that Zmod's default map (T0 to slot 1, T1 to slot 2, ...) puts each one on the slot you picked. For example, T2 on slot 4 becomes T3. The `T` commands, the `T` of `M104`/`M109`, and the per-tool lists (colors, materials, filament use) follow.
  - saves `print_leveling`, `print_autopa` and the timelapse setting on the printer.
  - saves `silent=1` and `auto_assign_colors=0` on the printer, if they are set otherwise. With these, a print that starts without a map takes the default map with no dialog. Prints started from Mainsail, Fluidd or the screen follow these settings too.

  Two tools on one slot can't be renumbered; use Print now for that.
- **Print now** sends the file to the printer and starts it with these choices. It works like Zmod's own Moonraker `print/start tools=`: upload, `SAVE_VARIABLE print_leveling` / `print_autopa`, the timelapse setting, then the start with the slot of each tool. OrcaSlicer's own upload is then stopped on purpose, so Orca shows a message instead of uploading the file a second time.

The choices stay saved on the printer, as with Zmod's own dialog, even when the file is only exported.

Other settings: `"printer_url": "http://<printer-ip>"` (used only when the printer preset has no host) and `"timeout": 3` (seconds per request). The window needs an OrcaSlicer build with plugin windows. Orca asks once for network access to the printer. If the printer can't be read, the file is processed without the window. With Print now, a Moonraker older than Zmod's `tools=` support ignores the map, and Zmod's dialog appears on the printer instead. On printers with full AFC (zmod_afc_full), the window lists the AFC lanes with the tool AFC maps to each; Zmod passes the pick on as that tool, so AFC's own map is not changed. Continue relies on Zmod's default map (tool n to the n-th loaded slot), which skips empty slots; when that would miss a pick, Continue is off and Print now, which sends the map with the print, still works.


## Использовались наработки
- Igor Polunovskiy
- [@asd2003ru](https://github.com/asd2003ru/addmd5/releases/)
- [Namida Verasche aka ninjamida](https://github.com/ninjamida)

# Препроцессинг файлов в слайсере
1. Нужно подобрать и скачать к себе на компьютер файл для вашей архитектуры и операционной системы:
- [zmod_preprocess-windows-amd64.exe](https://github.com/ghzserg/zmod_preprocess/releases/latest/download/zmod_preprocess-windows-amd64.exe) - Windows
- [zmod_preprocess-linux-amd64](https://github.com/ghzserg/zmod_preprocess/releases/latest/download/zmod_preprocess-linux-amd64) - Linux. Не забудьте выполнить ```chmod +x zmod_preprocess-linux-amd64```
- [zmod_preprocess-darwin-arm64](https://github.com/ghzserg/zmod_preprocess/releases/latest/download/zmod_preprocess-darwin-arm64) - MacOS Intel. Не забудьте выполнить ```chmod +x zmod_preprocess-darwin-arm64```
- [zmod_preprocess-darwin-amd64](https://github.com/ghzserg/zmod_preprocess/releases/latest/download/zmod_preprocess-darwin-amd64) - MacOS Silicon. Не забудьте выполнить ```chmod +x zmod_preprocess-darwin-amd64```
- [zmod-preprocess.py](https://github.com/ghzserg/zmod_preprocess/releases/latest/download/zmod-preprocess.py) - Универсальный Python. Не забудьте выполнить ```chmod +x zmod-preprocess.py```
- [zmod-preprocess.sh](https://github.com/ghzserg/zmod_preprocess/releases/latest/download/zmod-preprocess.sh) - Linux/MacOS Bash. Не забудьте выполнить ```chmod +x zmod-preprocess.sh```

2. В Orca нужно прописать. `Профиль процесса` -> `Прочее` -> `Скрипты пост обработки`.

Вот варианты добавления:

- ```"С:\путь_до_файла\zmod_preprocess-windows-amd64.exe";```
- ```"C:\python_folder\python.exe" "C:\Scripts\zmod-preprocess.py";```
- ```"/usr/bin/python3" "/home/user/zmod-preprocess.py";```
- ```"/home/user/zmod-preprocess.py";```
- ```"/home/user/zmod_preprocess-darwin-amd64";```
- ```"/home/user/zmod_preprocess-darwin-arm64";```
- ```"/home/user/zmod_preprocess-linux-amd64";```

## Упрощение контуров объектов

Контур каждого `EXCLUDE_OBJECT_DEFINE` прореживается. Чтобы отключить:

- ```"/home/user/zmod_preprocess-linux-amd64" -no-simplify-objects;```
- ```"/home/user/zmod-preprocess.py" -no-simplify-objects;```

Слайсер пишет контур первого слоя целиком для каждого объекта. На плите из множества мелких деталей набираются тысячи точек, и их разбор подвешивает Klipper на принтере — цикл событий встаёт, плата отдаёт `Timer too close`.

Точки отбрасываются методом Дугласа-Пекера, допуск задаётся в миллиметрах: `-simplify-objects=0.5`. По умолчанию `0.2` — деталь в вебморде остаётся узнаваемой; `-simplify-objects=0` заменяет контур габаритным прямоугольником. Габарит сохраняется точно при любом допуске, так что KAMP и LINE_PURGE не затрагиваются.

## Отмена упавшей черновой башни

Orca печатает черновую башню вне всякого объекта, поэтому, когда она падает, её нельзя отменить как деталь. С этим ключом она становится объектом `PRIME_TOWER` и отменяется из Mainsail, Fluidd или с экрана, как любой другой. По умолчанию выключено:

- ```"/home/user/zmod_preprocess-linux-amd64" -exclude-prime-tower;```
- ```"/home/user/zmod-preprocess.py" -exclude-prime-tower;```
- ```"/home/user/zmod-preprocess.sh" -exclude-prime-tower;```
- Плагин Orca: `{"exclude_prime_tower": true}`

Оборачиваются только движения на башню. Смена инструмента, макросы, переезды и ретракты вокруг неё остаются снаружи: Klipper выбрасывает любое движение, пока текущий объект отменён, в том числе движения макросов. Поэтому и при отменённой башне инструменты меняются. Контур башни берётся по выдавливаниям на неё, вместе с каймой.

После отмены башни новый инструмент на ней больше не прочищается. Klipper восстанавливает разницу ретракта на первом движении после пропущенной башни, поэтому там, где начинается каждый новый цвет, возможна короткая нить или небольшая капля.


