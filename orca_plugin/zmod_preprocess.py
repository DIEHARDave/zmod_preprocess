# /// script
# requires-python = ">=3.10"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "Zmod Preprocess"
# description = "Prepares G-code exported from OrcaSlicer for Zmod: thins out EXCLUDE_OBJECT_DEFINE outlines, moves the ETA/filament metadata and config to the top for the FlashForge screen, optionally makes the prime tower a cancellable object, adds the zmod_color_data line and the MD5 header. Replaces the zmod_preprocess post-processing script."
# author = "ghzserg, Namida Verasche aka ninjamida"
# version = "1.3.0"
# ///
# (C) Namida Verasche aka ninjamida
# (C) ghzserg https://zmod.link
# MD5 aspects copied (with changes) from addMD5.py
#
# OrcaSlicer plugin port of zmod-preprocess. Output matches the Go binary
# (zmod_preprocess-*): LF line endings, simplified object outlines,
# "; zmod_color_data" inserted before "; HEADER_BLOCK_END", and
# "; MD5:<hash>" over the rest of the file prepended. With -no-flashforge-layout
# it matches the Go binary byte for byte; by default it also moves the ETA and
# filament metadata, config and thumbnails to the top (orca2flashforge).
#
# Enable it in Process profile -> Others -> Slicing Pipeline Plugin, and remove
# the old zmod_preprocess entry from Post-processing Scripts.
#
# Config (Plugins dialog -> Config tab), the equivalents of the script keys:
#   "simplify_objects": true   - false is -no-simplify-objects
#   "tolerance": 0.2           - -simplify-objects=<mm>; 0 leaves the bounding rectangle
#   "flashforge_layout": true  - false is -no-flashforge-layout
#   "exclude_prime_tower": false - true is -exclude-prime-tower
#   "review": "off"            - "on" shows the print window at export: the
#                                IFS slot (Creator 5: head, full AFC: lane)
#                                for each tool,
#                                bed mesh, timelapse, Auto PA (Creator 5).
#                                Continue renumbers the tools onto the picks,
#                                stores the choices on the printer and lets
#                                OrcaSlicer export, upload or print as usual;
#                                Print now sends and starts the file itself
#                                and stops OrcaSlicer's own upload
#   "printer_url": ""          - "http://<printer-ip>", used only when the
#                                printer preset has no host
#   "timeout": 3               - seconds for each printer request
#
# The window needs an OrcaSlicer with plugin windows (orca.host.ui) and asks
# once for network access to the printer.
#
# The file still works as a classic post-processing script too:
#   python zmod_preprocess.py [-simplify-objects=0.2] [-no-simplify-objects]
#                             [-no-flashforge-layout] [-exclude-prime-tower]
#                             <file.gcode>

import argparse
import hashlib
import json
import math
import os
import re
import sys

try:
    import orca
except ImportError:  # running outside OrcaSlicer
    orca = None

DEFAULT_CONFIG = {
    'simplify_objects': True,
    'tolerance': 0.2,
    'flashforge_layout': True,
    'exclude_prime_tower': False,
    'review': 'off',
    'printer_url': '',
    'timeout': 3,
}


# Object outline simplification

def format_coord(value):
    # Go writes coordinates with strconv.FormatFloat(v, 'f', -1, 64): the shortest
    # form that round-trips, never exponential. repr() picks the same digits, but
    # keeps a trailing '.0' and falls back to an exponent on very small values.
    text = repr(value)
    if 'e' in text or 'E' in text:
        text = ('%.17f' % value).rstrip('0').rstrip('.')
        if text in ('', '-'):
            text = '-0' if math.copysign(1, value) < 0 else '0'
    elif text.endswith('.0'):
        text = text[:-2]
    return text


def douglas_peucker(pts, tolerance):
    # Keeps the points of an arc that stray from its chord further than the
    # tolerance. Both ends are always kept.
    #
    # Split with an explicit stack rather than recursion: an outline holds
    # thousands of points and nothing bounds the depth of the split, while
    # Python stops at a thousand frames.
    if len(pts) < 3:
        return list(pts)
    keep = [False] * len(pts)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        first, last = stack.pop()
        if last - first < 2:
            continue
        ax, ay = pts[first]
        bx, by = pts[last]
        dx, dy = bx - ax, by - ay
        chord = math.hypot(dx, dy)
        worst, at = 0.0, 0
        for i in range(first + 1, last):
            px, py = pts[i]
            if chord == 0:
                dist = math.hypot(px - ax, py - ay)
            else:
                dist = abs(dx * (ay - py) - dy * (ax - px)) / chord
            if dist > worst:
                worst, at = dist, i
        if worst > tolerance:
            keep[at] = True
            stack.append((first, at))
            stack.append((at, last))
    return [pts[i] for i in range(len(pts)) if keep[i]]


def simplify_ring(pts, tolerance):
    # Thins out a closed outline. The points extreme along each axis are pinned,
    # so the bounding box never moves. A zero tolerance leaves that box alone.
    min_x = max_x = min_y = max_y = 0
    for i, (x, y) in enumerate(pts):
        if x < pts[min_x][0]:
            min_x = i
        if x > pts[max_x][0]:
            max_x = i
        if y < pts[min_y][1]:
            min_y = i
        if y > pts[max_y][1]:
            max_y = i
    if tolerance <= 0:
        x0, y0 = pts[min_x][0], pts[min_y][1]
        x1, y1 = pts[max_x][0], pts[max_y][1]
        return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]

    anchors = sorted(set([min_x, max_x, min_y, max_y]))
    if len(anchors) < 2:
        return pts

    out = []
    for i, a in enumerate(anchors):
        b = anchors[(i + 1) % len(anchors)]
        if b > a:
            arc = pts[a:b + 1]
        else:
            arc = pts[a:] + pts[:b + 1]  # the last arc runs through the start
        kept = douglas_peucker(arc, tolerance)
        out += kept[:-1]  # the end of an arc is the start of the next one
    return out


POLYGON_DECODER = json.JSONDecoder()


def simplify_polygon(line, tolerance):
    # Thins out the outline in EXCLUDE_OBJECT_DEFINE. The slicer writes the whole
    # first-layer outline of every object, and on a plate of many small parts that
    # runs to thousands of points - parsing them stalls Klipper on the printer.
    # Cancelling an object goes by name and centre, and KAMP and LINE_PURGE take
    # only the bounding box from the polygon, so the box is kept exact at any
    # tolerance. Returns None when there is nothing to replace.
    start = line.find('POLYGON=')
    if start < 0:
        return None
    start += len('POLYGON=')

    # The value is plain JSON, and raw_decode also reports where it ended - the
    # line carries the rest of the command after it. Anything that does not parse
    # is left alone: an untouched outline beats one rebuilt from points we failed
    # to read.
    try:
        raw, end = POLYGON_DECODER.raw_decode(line, start)
    except ValueError:
        return None
    if not isinstance(raw, list) or len(raw) < 5:
        return None
    pts = []
    for pair in raw:
        if not isinstance(pair, list) or len(pair) != 2:
            return None
        for value in pair:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None
        pts.append((float(pair[0]), float(pair[1])))

    simple = simplify_ring(pts, tolerance)
    if len(simple) >= len(pts):
        return None

    body = '[' + ','.join('[%s,%s]' % (format_coord(x), format_coord(y))
                          for x, y in simple) + ']'
    return line[:start] + body + line[end:]


# FlashForge layout (from GhostTypes/orca2flashforge)

# The lines the stock FlashForge firmware and its HTTP API read the ETA, filament
# use and layer count from. Orca writes them at the end of the file, and the
# firmware only looks at the top, so the screen shows no ETA or filament use.
METADATA_PREFIXES = (
    '; filament used [mm]', '; filament used [cm3]', '; filament used [g]',
    '; filament cost', '; total filament used [g]', '; total filament cost',
    '; total layers count', '; estimated printing time (normal mode)',
    '; estimated first layer printing time (normal mode)',
)

BLOCK_ENDS = {
    '; HEADER_BLOCK_START': '; HEADER_BLOCK_END',
    '; THUMBNAIL_BLOCK_START': '; THUMBNAIL_BLOCK_END',
    '; CONFIG_BLOCK_START': '; CONFIG_BLOCK_END',
    '; EXECUTABLE_BLOCK_START': '; EXECUTABLE_BLOCK_END',
}


def restructure(lines):
    # Reorders the file the way FlashForge's own Orca build writes it: header,
    # metadata, config, thumbnails, then the G-code. Metadata lines inside the
    # executable block stay put, they belong to the end G-code. A file without
    # a header block is not from Orca and is returned unchanged.
    sections = {start: [] for start in BLOCK_ENDS}
    metadata, rest = [], []
    start = end = None
    for line in lines:
        s = line.strip()
        if start is None:
            if s in BLOCK_ENDS:
                start, end = s, BLOCK_ENDS[s]
                if start == '; EXECUTABLE_BLOCK_START':
                    target = rest
                else:
                    target = sections[start]
                    if target:  # a second thumbnail block
                        target.append('')
            elif s.startswith(METADATA_PREFIXES):
                metadata.append(line)
                continue
            else:
                rest.append(line)
                continue
        target.append(line)
        if s == end:
            start = end = None

    header = sections['; HEADER_BLOCK_START']
    if not header:
        return lines
    while rest and not rest[0].strip():
        rest.pop(0)
    while rest and not rest[-1].strip():
        rest.pop()
    out = []
    for part in (header, metadata, sections['; CONFIG_BLOCK_START'],
                 sections['; THUMBNAIL_BLOCK_START']):
        if part:
            out += part + ['']
    return out + rest


# Prime tower as a cancellable object

TOWER_NAME = 'PRIME_TOWER'

# Commands that never move the head by themselves. Everything else - the tool
# change, a macro - is kept out of the cancelled region: Klipper drops every move
# made while a cancelled object is current, the moves of a macro included.
TOWER_SAFE = {
    'G0', 'G1', 'G2', 'G3', 'G4', 'G17', 'G18', 'G19', 'G90', 'G91', 'G92',
    'M73', 'M82', 'M83', 'M106', 'M107', 'M204', 'M220', 'M221',
    'SET_VELOCITY_LIMIT',
}

# How far outside the printed tower a move may end and still count as a move
# onto it: Orca parks the nozzle just off the edge before a wipe.
TOWER_MARGIN = 2.0


def _tower_marker(s, cmd):
    # 'open' when the line starts tower G-code, 'close' when it starts anything
    # else, None when it changes nothing.
    if s.startswith(';TYPE:'):
        return 'open' if s[6:] in ('Prime tower', 'Wipe tower') else 'close'
    if s in ('; CP TOOLCHANGE START', '; WIPE_TOWER_START', '; WIPE_TOWER_BRIM_START'):
        return 'open'
    if s.startswith(('; printing object', ';LAYER_CHANGE', '; EXECUTABLE_BLOCK_END')):
        return 'close'
    if cmd in ('EXCLUDE_OBJECT_START', 'EXCLUDE_OBJECT_END'):
        return 'close'
    return None


def _object_name(code):
    # 'EXCLUDE_OBJECT_START NAME=part_1' -> 'part_1'
    for word in code.split()[1:]:
        if word.upper().startswith('NAME='):
            return word[5:]
    return None


def _tower_scan(lines):
    # Walks the G-code once, yielding for every line its stripped text, command,
    # whether it lies in tower G-code, the move's end point (None for a line
    # that does not move in XY) and whether it is an extrusion on the tower
    # itself, which is what the tower's outline is taken from.
    x = y = e = 0.0
    abs_coord = abs_extrude = True  # G90/G91 and M82/M83, kept apart as Klipper does
    tower = in_change = False
    for line in lines:
        s = line.strip()
        code = s.split(';', 1)[0].strip()
        words = code.split()
        cmd = words[0].upper() if words else None
        marker = _tower_marker(s, cmd)
        if marker == 'open':
            tower = True
            if s in ('; CP TOOLCHANGE START', '; WIPE_TOWER_START'):
                in_change = True
        elif marker == 'close':
            tower = in_change = False
        elif s == '; CP TOOLCHANGE WIPE':
            in_change = False

        params = {}
        if cmd in ('G0', 'G1', 'G2', 'G3', 'G92'):
            for word in words[1:]:
                try:
                    params[word[0].upper()] = float(word[1:])
                except (ValueError, IndexError):
                    pass
        point = None
        extruded = False
        if cmd == 'G90':
            abs_coord = True
        elif cmd == 'G91':
            abs_coord = False
        elif cmd == 'M82':
            abs_extrude = True
        elif cmd == 'M83':
            abs_extrude = False
        elif cmd == 'G92':
            x = params.get('X', x)
            y = params.get('Y', y)
            e = params.get('E', e)
        elif cmd in ('G0', 'G1', 'G2', 'G3'):
            if 'X' in params or 'Y' in params:
                if abs_coord:
                    x = params.get('X', x)
                    y = params.get('Y', y)
                else:
                    x += params.get('X', 0.0)
                    y += params.get('Y', 0.0)
                point = (x, y)
            if 'E' in params:
                abs_e = abs_coord and abs_extrude
                delta = params['E'] - e if abs_e else params['E']
                e += delta
                extruded = delta > 0
        on_tower = tower and not in_change and extruded and point is not None
        yield s, code, cmd, tower, point, on_tower


def exclude_prime_tower(lines):
    """Wraps the prime tower in EXCLUDE_OBJECT_START/END so it can be cancelled.

    Orca prints the tower outside any object, so Klipper cannot skip it when it
    falls over. Only the moves onto the tower are wrapped: the tool change in
    the middle of it, and the travel and retraction around it, stay outside, so
    a cancelled tower still changes tools. The model block Orca leaves open over
    the tower is closed before it, so cancelling the model does not skip a tool
    change either. Lines keep their line endings.
    """
    if any('NAME=' + TOWER_NAME in line.upper() for line in lines):
        return lines  # processed before

    scan = list(_tower_scan(lines))
    x0 = y0 = math.inf
    x1 = y1 = -math.inf
    last_define = None
    for i, (s, code, cmd, tower, point, on_tower) in enumerate(scan):
        if cmd == 'EXCLUDE_OBJECT_DEFINE':
            last_define = i
        if on_tower:
            x0, y0 = min(x0, point[0]), min(y0, point[1])
            x1, y1 = max(x1, point[0]), max(y1, point[1])
    if x0 > x1:
        return lines  # no tower

    def on_tower_area(point):
        return (x0 - TOWER_MARGIN <= point[0] <= x1 + TOWER_MARGIN
                and y0 - TOWER_MARGIN <= point[1] <= y1 + TOWER_MARGIN)

    # After a layer change Orca travels onto the tower before its first marker.
    # Walking back from where the tower G-code starts, the moves that end on the
    # tower belong to it too; the first one that ends elsewhere, an unsafe
    # command or the start of other G-code ends the walk.
    tower = [t for (_, _, _, t, _, _) in scan]
    for i in range(1, len(scan)):
        if not tower[i] or tower[i - 1]:
            continue
        start = None
        for j in range(i - 1, -1, -1):
            s, code, cmd, _, point, _ = scan[j]
            if _tower_marker(s, cmd) is not None or (cmd is not None and cmd not in TOWER_SAFE):
                break
            if point is not None:
                if not on_tower_area(point):
                    break
                start = j
        if start is not None:
            tower[start:i] = [True] * (i - start)

    # Leaving it, Orca may write "; printing object" and the model's late
    # EXCLUDE_OBJECT_END and next START before the retraction, wipe and lift
    # that still end on the tower. Those moves join the tower, and the model
    # lines wait until the head has left it.
    deferred = set()
    for i in range(1, len(scan)):
        if tower[i] or not tower[i - 1]:
            continue
        end = None
        held = []
        for j in range(i, len(scan)):
            s, code, cmd, _, point, _ = scan[j]
            if cmd in ('EXCLUDE_OBJECT_START', 'EXCLUDE_OBJECT_END'):
                held.append(j)
                continue
            if s.startswith('; printing object'):
                continue
            if _tower_marker(s, cmd) is not None or (cmd is not None and cmd not in TOWER_SAFE):
                break
            if point is not None:
                if not on_tower_area(point):
                    break
                end = j
        if end is not None:
            tower[i:end + 1] = [True] * (end + 1 - i)
            deferred.update(j for j in held if j < end)

    first_tower = tower.index(True)
    first = lines[0]
    nl = first[len(first.rstrip('\r\n')):]  # empty when the lines carry no endings
    define_at = first_tower if last_define is None else last_define + 1
    define = ('EXCLUDE_OBJECT_DEFINE NAME=%s CENTER=%.3f,%.3f '
              'POLYGON=[[%.3f,%.3f],[%.3f,%.3f],[%.3f,%.3f],[%.3f,%.3f]]'
              % (TOWER_NAME, (x0 + x1) / 2, (y0 + y1) / 2,
                 x0, y0, x1, y0, x1, y1, x0, y1))

    out = []
    excluding = False
    was_tower = False
    open_model = None  # the model block Orca has not closed yet
    ended_model = None  # a model block closed here, whose own END is dropped
    waiting = []  # model lines held back until the head leaves the tower

    def model_line(line, code, cmd):
        nonlocal open_model, ended_model
        if cmd == 'EXCLUDE_OBJECT_START':
            open_model = _object_name(code)
            ended_model = None
        elif cmd == 'EXCLUDE_OBJECT_END':
            name = _object_name(code)
            if (open_model is None and ended_model is not None
                    and (name is None or name.upper() == ended_model.upper())):
                ended_model = None
                return  # already closed before the tower
            open_model = None
        out.append(line)

    for i, (s, code, cmd, _, point, _) in enumerate(scan):
        line = lines[i]
        in_tower = tower[i]
        if i == define_at:
            out.append(define + nl)
        if i in deferred:
            waiting.append((line, code, cmd))
            continue

        if in_tower and cmd is not None:
            if cmd not in TOWER_SAFE:
                exclude = False
            elif point is not None:
                exclude = on_tower_area(point)
            else:
                exclude = excluding  # a Z, E or feed rate change stays where it is
        else:
            exclude = excluding and in_tower

        if excluding and not exclude:
            out.append('EXCLUDE_OBJECT_END NAME=%s%s' % (TOWER_NAME, nl))
            excluding = False
        if waiting and not in_tower:
            for held in waiting:
                model_line(*held)
            waiting = []
        if in_tower and not was_tower and open_model is not None:
            out.append('EXCLUDE_OBJECT_END NAME=%s%s' % (open_model, nl))
            ended_model, open_model = open_model, None
        if exclude and not excluding:
            out.append('EXCLUDE_OBJECT_START NAME=%s%s' % (TOWER_NAME, nl))
            excluding = True
        was_tower = in_tower
        model_line(line, code, cmd)

    if excluding:
        out.append('EXCLUDE_OBJECT_END NAME=%s%s' % (TOWER_NAME, nl))
    return out


# Color info and MD5

def _tool_index(line):
    # "t3 ; comment" -> 3, anything else -> None
    command = line.split(';', 1)[0].split(' ', 1)[0].strip()
    if len(command) > 1 and command[0] == 't':
        try:
            return int(command[1:])
        except ValueError:
            return None
    return None


def process_gcode(data, simplify=True, tolerance=0.2, flashforge_layout=True,
                  prime_tower=False):
    """Return the processed G-code bytes for the given G-code bytes."""
    # surrogateescape keeps any non-UTF-8 bytes intact through the round trip
    lines = data.decode('utf-8', 'surrogateescape').splitlines()

    if lines and lines[0].strip().casefold().startswith('; md5'):
        lines.pop(0)

    # Drop an earlier zmod_color_data line so reprocessing a file is idempotent
    lines = [l for l in lines if not l.strip().casefold().startswith('; zmod_color_data =')]

    if flashforge_layout:
        lines = restructure(lines)

    if prime_tower:
        lines = exclude_prime_tower(lines)

    tool_indexes = []
    highest_tool = -1
    filament_color_line = ''
    filament_type_line = ''
    header_end_line = -1

    for i, line_raw in enumerate(lines):
        if simplify and 'EXCLUDE_OBJECT_DEFINE' in line_raw:
            simplified = simplify_polygon(line_raw, tolerance)
            if simplified is not None:
                lines[i] = line_raw = simplified

        line = line_raw.strip().casefold()
        if not line:
            continue
        if line[0] == 't':
            index = _tool_index(line)
            if index is not None:
                if index not in tool_indexes:
                    tool_indexes.append(index)
                highest_tool = max(highest_tool, index)
        elif line[0] == ';':
            if line.startswith('; filament_colour ='):
                filament_color_line = line.partition('=')[2].strip()
            elif line.startswith('; filament_type ='):
                filament_type_line = line.partition('=')[2].strip()
            elif line.startswith('; header_block_end') and header_end_line < 0:
                header_end_line = i

    if not tool_indexes:
        tool_indexes = [0]
        highest_tool = 0

    filament_colors = filament_color_line.split(';') if filament_color_line else []
    filament_types = filament_type_line.split(';') if filament_type_line else []
    filament_colors += [''] * (highest_tool + 1 - len(filament_colors))
    filament_types += [''] * (highest_tool + 1 - len(filament_types))

    color_data_line = '; zmod_color_data = {}|{}|{}'.format(
        ','.join(str(i) for i in tool_indexes),
        ','.join(filament_colors),
        ','.join(filament_types))

    lines.insert(max(header_end_line, 0), color_data_line)

    body = ('\n'.join(lines) + '\n').encode('utf-8', 'surrogateescape')
    md5_line = '; MD5:{}\n'.format(hashlib.md5(body).hexdigest()).encode('ascii')
    return md5_line + body


def process_file(path, simplify=True, tolerance=0.2, flashforge_layout=True,
                 prime_tower=False):
    with open(path, 'rb') as f:
        data = f.read()
    with open(path, 'wb') as f:
        f.write(process_gcode(data, simplify, tolerance, flashforge_layout, prime_tower))


# Print window (OrcaSlicer only)
#
# Zmod picks the slot of each tool, the bed mesh and the Creator 5's Auto PA
# when the print starts, in PRINT_ZCOLOR, before the first line of the file
# runs, so nothing in the file can set them. With "review": "on" the plugin
# shows a window at export: the slot for each tool (IFS slot, or head on the
# Creator 5, AFC lane with full AFC), bed mesh, timelapse and Auto PA.
# "Continue" renumbers the tools so Zmod's default map lands on the picks
# (where it can: see zmod_default_slot), stores print_leveling / print_autopa, the timelapse
# setting and, when needed, silent=1 and auto_assign_colors=0 (a print that
# comes without a map then takes the default map with no dialog), and lets
# OrcaSlicer carry on with its own export, upload or print.
# "Print now" sends the file itself the way Zmod's own Moonraker does
# (upload, the settings, /printer/print/start with tools=), then stops
# OrcaSlicer's own upload so the file is not sent twice.

HTTP_ERRORS = (OSError, ValueError, KeyError, LookupError)
FRAME_CMD = 'TIMELAPSE_TAKE_FRAME'
# Redmean RGB distance above which two colors count as different
FAR_COLOR = 150


def _rgb(text):
    text = (text or '').strip().lstrip('#')
    if len(text) not in (6, 8):
        return None
    try:
        v = int(text[:6], 16)
    except ValueError:
        return None
    return (v >> 16 & 0xff, v >> 8 & 0xff, v & 0xff)


def _hex(rgb):
    return '#%02X%02X%02X' % rgb if rgb else ''


def _color_gap(a, b):
    if a is None or b is None:
        return None
    mean = (a[0] + b[0]) / 2.0
    dr, dg, db = a[0] - b[0], a[1] - b[1], a[2] - b[2]
    return math.sqrt((2 + mean / 256) * dr * dr + 4 * dg * dg
                     + (2 + (255 - mean) / 256) * db * db)


def _base_material(name):
    # 'PLA-CF' and 'PLA+' are kinds of PLA, 'PETG-HF' of PETG
    name = (name or '').strip().upper()
    for sep in '-+ _':
        name = name.split(sep, 1)[0]
    return name


def material_fit(want, have):
    """0 same material, 1 same base material, 2 slot material unknown,
    3 different."""
    want, have = (want or '').strip().upper(), (have or '').strip().upper()
    if not have:
        return 2
    if not want or want == have:
        return 0
    if _base_material(want) == _base_material(have):
        return 1
    return 3


def pick_slots(filaments, slots):
    """tool -> slot id: for each tool the loaded slot whose material fits
    best, then the nearest color. A close color of the same base material
    beats a far color of the exact material. The slot with the tool's own
    number wins a tie, like Zmod's default map.
    filaments: tool -> (material, rgb); slots: list of slot dicts."""
    picks = {}
    for tool, (material, color) in filaments.items():
        best = None
        for slot in slots:
            if not slot['loaded']:
                continue
            fit = material_fit(material, slot['material'])
            gap = _color_gap(color, slot['rgb'])
            key = (0 if fit <= 1 else fit,
                   gap is not None and gap > FAR_COLOR, fit,
                   gap if gap is not None else 1000.0,
                   slot['id'] != tool + 1)
            if best is None or key < best[0]:
                best = (key, slot['id'])
        if best is not None:
            picks[tool] = best[1]
    return picks


def file_filaments(lines):
    """(tools used in order of the T lines, tool -> (material, rgb))."""
    tools, colors, types = [], [], []
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if line[0] in 'Tt':
            index = _tool_index(line.casefold())
            if index is not None and index not in tools:
                tools.append(index)
        elif line.startswith('; filament_colour ='):
            colors = [c.strip() for c in line.partition('=')[2].split(';')]
        elif line.startswith('; filament_type ='):
            types = [t.strip() for t in line.partition('=')[2].split(';')]
    tools = sorted(tools) or [0]
    return tools, {t: (types[t] if t < len(types) else '',
                       _rgb(colors[t]) if t < len(colors) else None)
                   for t in tools}


def file_facts(lines):
    """Thumbnail (largest PNG as a data URL), print time, grams per tool
    and in all, for the window."""
    facts = {'thumbnail': None, 'time': None, 'total': None, 'grams': [],
             'tower': False}
    best, buf, size = 0, None, 0
    for line in lines:
        s = line.strip()
        if s.startswith('; thumbnail begin '):
            dims = s.split()[3].split('x') if len(s.split()) > 3 else []
            try:
                size = int(dims[0]) * int(dims[1])
            except (ValueError, IndexError):
                size = 0
            buf = [] if 0 < size <= 1024 * 1024 else None
        elif buf is not None:
            if s.startswith('; thumbnail end'):
                data = ''.join(buf)
                if size > best and data.startswith('iVBORw0KGgo'):
                    facts['thumbnail'], best = 'data:image/png;base64,' + data, size
                buf = None
            elif len(buf) < 20000:
                buf.append(s[1:].strip())
            else:
                buf = None
        elif s in (';TYPE:Prime tower', ';TYPE:Wipe tower'):
            facts['tower'] = True
        elif s.startswith('; estimated printing time (normal mode) ='):
            facts['time'] = s.partition('=')[2].strip()
        elif s.startswith('; total filament used [g] ='):
            try:
                facts['total'] = float(s.partition('=')[2])
            except ValueError:
                pass
        elif s.startswith('; filament used [g] ='):
            for v in s.partition('=')[2].replace(';', ',').split(','):
                try:
                    facts['grams'].append(float(v))
                except ValueError:
                    facts['grams'].append(None)
    return facts


def set_timelapse_frames(lines, on):
    """Adds TIMELAPSE_TAKE_FRAME after each ;LAYER_CHANGE (on) or removes
    the frame lines (off). A file that has frames already keeps them."""
    def is_frame(line):
        return line.strip().upper().startswith(FRAME_CMD)
    if not on:
        return [l for l in lines if not is_frame(l)]
    if any(is_frame(l) for l in lines):
        return lines
    out = []
    for line in lines:
        out.append(line)
        if line.startswith(';LAYER_CHANGE'):
            out.append(FRAME_CMD)
    return out


# Per-tool lists that printer-side readers use (Zmod's color scan, Moonraker
# metadata, Spoolman, screens). They follow the tools when tools are
# renumbered; other per-extruder settings describe the head and stay put.
TOOL_LIST_KEYS = (
    'filament_colour', 'extruder_colour', 'filament_type', 'filament_settings_id',
    'filament_ids', 'filament_vendor', 'filament_density', 'filament_diameter',
    'filament_cost', 'nozzle_temperature', 'nozzle_temperature_initial_layer',
    'filament used [mm]', 'filament used [cm3]', 'filament used [g]', 'filament cost')
_T_COMMAND = re.compile(r'^(\s*)[Tt](\d+)(?=\s|;|$)')
_T_PARAM = re.compile(r'(?<=\s)[Tt](\d+)(?=\s|$)')
_GM_COMMAND = re.compile(r'^\s*[GgMm]\d')


def tool_permutation(mapping, count):
    """mapping: old tool -> new tool for the tools in use (no two on one
    new tool). The unused tools fill the free numbers in order, so every
    tool reference stays unique. Returns (old -> new for 0..n-1, n)."""
    size = max([count, 1] + [o + 1 for o in mapping] + [n + 1 for n in mapping.values()])
    perm = dict(mapping)
    free_new = [n for n in range(size) if n not in set(mapping.values())]
    free_old = [o for o in range(size) if o not in mapping]
    perm.update(zip(free_old, free_new))
    return perm, size


def _permute_list(value, perm, size):
    sep = ';' if ';' in value else ','
    items = value.split(sep)
    if len(items) < 2:
        return None
    lead = ' ' if value.startswith(' ') else ''
    items = [i.strip() for i in items]
    items += [items[-1]] * (size - len(items))
    out = list(items)
    for old, new in perm.items():
        out[new] = items[old]
    joiner = sep + ' ' if (sep + ' ') in value else sep
    return lead + joiner.join(out)


def renumber_tools(lines, mapping):
    """Renames tool old to tool new everywhere the printer reads a tool:
    T commands, the T parameter of G/M commands (M104 S210 T1) and the
    per-tool lists in TOOL_LIST_KEYS. With Zmod's default map (tool n to
    slot n+1) the file then lands on the picked slots."""
    colors = next((l.partition('=')[2] for l in lines
                   if l.startswith('; filament_colour =')), '')
    count = len(colors.split(';')) if colors.strip() else 1
    perm, size = tool_permutation(mapping, count)
    if all(o == n for o, n in perm.items()):
        return lines
    out = []
    for line in lines:
        s = line.lstrip()
        if s.startswith(';'):
            key, eq, value = line[1:].partition('=')
            sep = '='
            if not eq:
                key, eq, value = line[1:].partition(':')
                sep = ':'
            if eq and key.strip() in TOOL_LIST_KEYS:
                new = _permute_list(value, perm, size)
                if new is not None:
                    line = ';%s%s%s' % (key, sep, new)
            out.append(line)
            continue
        code, semi, comment = line.partition(';')
        m = _T_COMMAND.match(code)
        if m:
            old = int(m.group(2))
            code = '%sT%d%s' % (m.group(1), perm.get(old, old), code[m.end():])
        elif _GM_COMMAND.match(code):
            code = _T_PARAM.sub(lambda t: 'T%d' % perm.get(int(t.group(1)), int(t.group(1))),
                                code)
        out.append(code + semi + comment)
    return out


def printer_url(config, ctx=None):
    # The plugin config is shared by every printer preset, so the preset's
    # own host wins; printer_url only fills in for a preset without one.
    url = ''
    if ctx is not None:
        try:
            url = (ctx.config_value('print_host') or '').strip()
        except Exception:
            url = ''
    if not url:
        url = (config.get('printer_url') or '').strip()
    if url and '://' not in url:
        url = 'http://' + url
    return url.rstrip('/')


def ask_host_access(url):
    """OrcaSlicer asks the user once per URL it has not seen; a grant for
    the bare scheme://host covers every path on it. Asking for that first
    means one prompt per printer. Does nothing outside OrcaSlicer."""
    import urllib.parse
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ''
    if ':' in host:
        host = '[%s]' % host
    sys.audit('urllib.Request', '%s://%s' % (parts.scheme, host), None, {}, 'GET')


def http_json(url, timeout, data=None, headers=None):
    import urllib.request
    req = urllib.request.Request(url, data=data, headers=headers or {},
                                 method='POST' if data is not None else 'GET')
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r).get('result')


def query_zmod(url, timeout, get=http_json):
    """What the window needs from the printer:
    {"slots": [{"id", "material", "rgb", "loaded"}], "display": the
     Flashforge screen runs, "c5": Creator 5 (Auto PA), "leveling",
     "autopa": the saved settings, "state": print_stats state,
     "afc": full AFC maps the tools itself, "timelapse": None (no
     moonraker-timelapse) or its "enabled" setting}."""
    import urllib.parse
    names = ('zmod_color', 'save_variables', 'print_stats',
             'gcode_macro _CLIENT_VARIABLE', 'AFC_extruder extruder')
    status = get('%s/printer/objects/query?%s' % (url, '&'.join(
        urllib.parse.quote(n) for n in names)), timeout)['status']
    zc = status.get('zmod_color')
    if not zc:
        raise LookupError('the printer reports no zmod_color; is it on Zmod?')
    saved = (status.get('save_variables') or {}).get('variables') or {}
    client = status.get('gcode_macro _CLIENT_VARIABLE') or {}
    slots = []
    for slot in zc.get('slots') or []:
        try:
            sid = int(slot.get('ID'))
        except (TypeError, ValueError):
            continue
        slots.append({'id': sid, 'material': (slot.get('Material') or '').strip(),
                      'rgb': _rgb(slot.get('HEX')),
                      'loaded': bool(slot.get('hasFilament', True))})
    printer = {
        'slots': slots, 'display': bool(zc.get('display')),
        'c5': bool(client.get('c5pro')),
        'leveling': 1 if saved.get('print_leveling') == 1 else 0,
        'autopa': 1 if saved.get('print_autopa') == 1 else 0,
        # Zmod's mesh type: 0 full BED_MESH_CALIBRATE, 1 adaptive (KAMP)
        'kamp': 1 if saved.get('use_kamp') == 1 else 0,
        # How Zmod starts a print that comes without a map (OrcaSlicer's own
        # upload): silent 0 dialog, 1 default map, 2 IFS off; a non-zero
        # auto_assign_colors picks by color instead of the default map.
        'silent': saved.get('silent', 0),
        'auto_assign': saved.get('auto_assign_colors', 0),
        'color_limit': zc.get('color_limit') or 4,
        'state': (status.get('print_stats') or {}).get('state') or '',
        # Klipper answers {} for an object that doesn't exist; Zmod's own
        # AFC panel (zmod_afc) has no AFC_extruder, full AFC fills it.
        'afc': bool(status.get('AFC_extruder extruder')),
        'timelapse': None,
    }
    try:
        printer['timelapse'] = bool(get(url + '/machine/timelapse/settings',
                                        timeout).get('enabled'))
    except Exception:
        pass  # no moonraker-timelapse: no timelapse box
    if printer['afc']:
        printer['lanes'] = query_afc_lanes(url, timeout, get)
    return printer


def query_afc_lanes(url, timeout, get=http_json):
    """Full AFC: [{"name", "material", "rgb", "loaded", "tools"}] per lane,
    tools = the T numbers AFC's map sends to the lane."""
    import urllib.parse
    names = get('%s/printer/objects/query?AFC=lanes' % url,
                timeout)['status'].get('AFC', {}).get('lanes') or []
    if not names:
        return []
    status = get('%s/printer/objects/query?%s' % (url, '&'.join(
        urllib.parse.quote('AFC_lane ' + n) for n in names)), timeout)['status']
    lanes = []
    for n in names:
        lane = status.get('AFC_lane ' + n) or {}
        tools = []
        for m in lane.get('map') or []:
            m = str(m).strip().upper()
            if m[:1] == 'T' and m[1:].isdigit():
                tools.append(int(m[1:]))
        lanes.append({'name': n, 'material': (lane.get('material') or '').strip(),
                      'rgb': _rgb(lane.get('color')),
                      'loaded': bool(lane.get('prep') or lane.get('tool_loaded')),
                      'tools': tools})
    return lanes


def afc_slots(lanes, color_limit):
    """The lanes as picks for Zmod's map. Zmod passes slot s on to AFC as
    T(s-1), and AFC's map puts that tool on the lane, so a lane's slot is its
    first mapped tool + 1. Lanes without a tool within Zmod's slot limit
    can't be picked."""
    slots, seen = [], set()
    for lane in lanes:
        tool = lane['tools'][0] if lane['tools'] else None
        if tool is None or tool + 1 > color_limit or tool + 1 in seen:
            continue
        seen.add(tool + 1)
        slots.append({'id': tool + 1, 'material': lane['material'], 'rgb': lane['rgb'],
                      'loaded': lane['loaded'], 'lane': lane['name']})
    return slots


def zmod_default_slot(tool, slots):
    """The slot Zmod gives a tool when a print comes without a map and
    without its dialog (silent=1, auto_assign_colors=0): the tool-th loaded
    slot in order, else the last loaded one (zmod_color.py SET_ZCOLOR)."""
    loaded = [s['id'] for s in slots if s['loaded']]
    if not loaded:
        return 1
    return loaded[tool] if tool < len(loaded) else loaded[-1]


def window_job(title, tools, filaments, facts, printer, config):
    """What the window shows: the file's tools, the printer's slots, the
    pick per tool, how well each slot fits each tool, and the options."""
    head = printer['c5']
    afc = printer['afc']
    if afc:
        slots = afc_slots(printer.get('lanes') or [], printer.get('color_limit') or 4)
        source = 'AFC lanes'
    else:
        slots = printer['slots']
        source = 'heads' if head else 'IFS slots'
    job = {
        'title': title, 'thumbnail': facts['thumbnail'], 'time': facts['time'],
        'total': facts['total'], 'source': source,
        'map': bool(slots) or not afc, 'display': printer['display'],
        'busy': printer['state'] in ('printing', 'paused'),
        'filaments': [], 'slots': [], 'fit': {}, 'picks': {}, 'options': {},
        'zmod': map_settings_needed(printer),
        # Zmod's own default map (see zmod_default_slot): Continue only
        # lands on the picks where it agrees
        'default': [zmod_default_slot(t, printer['slots']) for t in range(64)],
    }
    for s in slots:
        if afc:
            label = '%s (T%d)' % (s['lane'], s['id'] - 1)
        else:
            label = ('Head T%d' % (s['id'] - 1)) if head else 'Slot %d' % s['id']
        job['slots'].append({
            'id': str(s['id']), 'label': label,
            'material': s['material'], 'color': _hex(s['rgb']),
            'loaded': s['loaded']})
    picks = pick_slots(filaments, slots)
    grams = facts['grams']
    for t in tools:
        material, color = filaments[t]
        job['filaments'].append({'tool': t, 'material': material, 'color': _hex(color),
                                 'grams': grams[t] if t < len(grams) else None})
        job['fit'][str(t)] = {}
        for s in slots:
            gap = _color_gap(color, s['rgb'])
            job['fit'][str(t)][str(s['id'])] = [material_fit(material, s['material']),
                                                gap is not None and gap > FAR_COLOR]
        job['picks'][str(t)] = str(picks[t]) if t in picks else None
    job['options']['level'] = {'value': bool(printer['leveling'])}
    job['options']['kamp'] = {'value': bool(printer.get('kamp'))}
    if printer['timelapse'] is not None:
        last = config.get('timelapse')
        job['options']['timelapse'] = {
            'value': bool(printer['timelapse'] if last is None else last)}
    if head:
        job['options']['autopa'] = {'value': bool(printer['autopa'])}
    if facts.get('tower'):
        job['options']['tower'] = {'value': bool(config.get('exclude_prime_tower'))}
    return job


def upload_file(url, name, data, timeout, post=http_json):
    """Moonraker upload into gcodes/ without starting it."""
    import uuid
    boundary = 'zmod' + uuid.uuid4().hex
    safe = name.replace('"', '')
    body = b''.join((
        ('--%s\r\nContent-Disposition: form-data; name="root"\r\n\r\ngcodes\r\n'
         % boundary).encode(),
        ('--%s\r\nContent-Disposition: form-data; name="file"; filename="%s"\r\n'
         'Content-Type: application/octet-stream\r\n\r\n' % (boundary, safe)).encode('utf-8'),
        data, ('\r\n--%s--\r\n' % boundary).encode()))
    post(url + '/server/files/upload', timeout, body,
         {'Content-Type': 'multipart/form-data; boundary=' + boundary})


def map_settings_needed(printer):
    """The Zmod settings Continue changes so a print OrcaSlicer starts
    follows the renumbered tools: no dialog, default map."""
    changes = {}
    if printer['silent'] != 1:
        changes['silent'] = 1
    if printer['auto_assign'] != 0:
        changes['auto_assign_colors'] = 0
    return changes


def save_settings(url, choice, printer, timeout, post=http_json):
    """Stores the window's choices on the printer, where Zmod reads them
    when the print starts; choice["zmod"] adds other saved variables."""
    import urllib.parse
    values = {'print_leveling': int(bool(choice['level']))}
    if choice['level'] and choice.get('kamp') is not None:
        values['use_kamp'] = int(bool(choice['kamp']))
    if printer['c5']:
        values['print_autopa'] = int(bool(choice['autopa']))
    values.update(choice.get('zmod') or {})
    script = ['SAVE_VARIABLE VARIABLE=%s VALUE=%d' % kv for kv in values.items()]
    post(url + '/printer/gcode/script?script=' + urllib.parse.quote('\n'.join(script)),
         timeout, b'')
    if printer['timelapse'] is not None and choice['timelapse'] is not None:
        try:
            post(url + '/machine/timelapse/settings', timeout,
                 json.dumps({'enabled': bool(choice['timelapse'])}).encode(),
                 {'Content-Type': 'application/json'})
        except Exception:
            pass  # a timelapse is not worth stopping the print over


def start_print(url, name, data, choice, printer, timeout, post=http_json):
    """Sends the file and starts it with the window's choices, as Zmod's
    Moonraker does for /printer/print/start tools=. Returns a summary."""
    import urllib.parse
    upload_file(url, name, data, max(timeout, 60), post)
    save_settings(url, choice, printer, timeout, post)
    query = {'filename': name}
    slots = choice['slots']
    if slots:
        query['tools'] = ','.join(str(slots.get(t, ''))
                                  for t in range(max(slots) + 1))
    start = url + '/printer/print/start?' + urllib.parse.urlencode(query)
    # Zmod answers once PRINT_ZCOLOR has homed, heated and run Auto PA,
    # which outlasts any sane timeout: no answer in time means it started.
    import socket
    try:
        post(start, max(timeout, 10), b'')
    except socket.timeout:
        pass
    except OSError as e:
        if 'timed out' not in str(e):
            raise
    return ', '.join('T%d->%d' % (t, s) for t, s in sorted(slots.items()))


WINDOW_HTML = r"""<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
:root{--bg:#f6f7f8;--card:#fff;--fg:#1d2125;--dim:#5f6b76;--line:#d9dee3;
--accent:#009688;--warn:#b26a00;--bad:#c62828;--btn:#e9edf0}
@media (prefers-color-scheme:dark){:root{--bg:#232629;--card:#2d3135;
--fg:#e8eaed;--dim:#9aa4ad;--line:#41474d;--accent:#26a69a;--warn:#ffb74d;
--bad:#ef5350;--btn:#393e43}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
font:14px/1.4 system-ui,"Segoe UI",sans-serif;display:flex;
flex-direction:column;height:100vh}
header{display:flex;gap:14px;align-items:center;padding:16px 18px 8px}
header img{width:96px;height:96px;object-fit:contain;border-radius:8px;
background:var(--card);border:1px solid var(--line)}
h1{font-size:17px;margin:0 0 4px;word-break:break-word}
.facts{color:var(--dim);font-size:13px}
main{flex:1;overflow:auto;padding:4px 18px}
.row{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.4fr);
gap:10px;align-items:center;background:var(--card);border:1px solid
var(--line);border-radius:8px;padding:10px 12px;margin:8px 0}
.tool{display:flex;gap:10px;align-items:center;min-width:0}
.sw{width:22px;height:22px;border-radius:50%;flex:none;border:1px solid
var(--line);background:repeating-linear-gradient(45deg,var(--line) 0 3px,
transparent 3px 6px)}
.t{font-weight:600}.sub{color:var(--dim);font-size:12px}
.pick{display:flex;gap:8px;align-items:center;min-width:0}
select{flex:1;min-width:0;padding:6px 8px;border-radius:6px;border:1px solid
var(--line);background:var(--bg);color:var(--fg);font:inherit}
.note{grid-column:1/-1;font-size:12px;color:var(--warn)}
.note.bad{color:var(--bad)}.note:empty{display:none}
.info{background:var(--card);border:1px solid var(--line);border-radius:8px;
padding:10px 12px;margin:8px 0;color:var(--dim);font-size:13px}
footer{padding:10px 18px 16px;border-top:1px solid var(--line)}
#status{min-height:18px;font-size:13px;color:var(--dim);margin-bottom:10px;
white-space:pre-line}#status.bad{color:var(--bad)}
.opts{display:flex;gap:18px;flex-wrap:wrap;margin-bottom:10px}
.opts:empty{display:none}
.opt{display:flex;gap:6px;align-items:flex-start;cursor:pointer}
.opt .sub{display:block}
select.mesh{flex:none;margin:6px 0 0 22px;padding:4px 8px}
.buttons{display:flex;gap:8px;flex-wrap:wrap}
.off{display:flex;gap:6px;align-items:center;font-size:13px;color:var(--dim);
margin-bottom:10px;cursor:pointer}
button{padding:8px 14px;border-radius:6px;border:1px solid var(--line);
background:var(--btn);color:var(--fg);font:inherit;cursor:pointer}
button.primary{background:var(--accent);border-color:var(--accent);
color:#fff}#print{margin-left:auto}button:disabled{opacity:.5;cursor:default}
</style></head><body>
<header><img id="thumb" alt="" hidden><div><h1 id="title"></h1>
<div class="facts" id="facts"></div></div></header>
<main id="rows"></main>
<footer><div class="opts" id="opts"></div>
<div id="status">Reading the printer...</div>
<label class="off"><input type="checkbox" id="off"> Don't show this window
again (turn it back on in the plugin's Config)</label>
<div class="buttons">
<button id="cancel">Cancel</button><button id="refresh">Refresh</button>
<button id="print" disabled title="The plugin sends the file and starts it; OrcaSlicer's own upload is stopped">Print now</button>
<button id="cont" class="primary" disabled title="Renumber the tools onto the picks, store the choices on the printer, and let OrcaSlicer export, upload or print as usual">Continue</button></div>
</footer>
<script>
let job=null,sel={},opt={},busy=true;
const $=id=>document.getElementById(id);
function post(m){window.orca.postMessage(m);}
function el(tag,cls,text){const e=document.createElement(tag);
if(cls)e.className=cls;if(text!==undefined)e.textContent=text;return e;}
function sw(c){const e=el('span','sw');if(c)e.style.background=c;return e;}
function slot(id){return job.slots.find(s=>s.id===id);}
function slotText(s){return s.label+' · '+(s.material||'type not set')+
(s.color?' '+s.color:'')+(s.loaded?'':' · empty');}
function render(){
 if(!job)return;
 $('title').textContent=job.title;
 const f=[];if(job.time)f.push(job.time);
 if(job.total!=null)f.push(job.total.toFixed(1)+' g');
 f.push(job.filaments.length+' tool'+(job.filaments.length>1?'s':'')+
 (job.map?' → '+job.source:''));$('facts').textContent=f.join(' · ');
 if(job.thumbnail){$('thumb').src=job.thumbnail;$('thumb').hidden=false;}
 const rows=$('rows');rows.replaceChildren();
 let ok=true;
 const unit=job.source==='heads'?'head':job.source==='AFC lanes'?'lane':'slot';
 if(!job.map)rows.append(el('div','info','AFC lanes not read: AFC maps the tools on this printer.'));
 if(job.map&&job.display)rows.append(el('div','info',
  'Flashforge screen is on: Zmod hands the print and the map to its app.'));
 if(job.map&&job.filaments.some(f=>f.tool>3)&&job.display){ok=false;
  rows.append(el('div','info','The Flashforge screen takes only T0-T3.'));}
 for(const f of (job.map?job.filaments:[])){
  const t=String(f.tool),row=el('div','row'),tool=el('div','tool');
  const info=el('div');info.append(el('div','t','T'+f.tool),
  el('div','sub',(f.material||'?')+(f.color?' '+f.color:'')+
  (f.grams!=null?' · '+f.grams.toFixed(1)+' g':'')));
  tool.append(sw(f.color),info);
  const pick=el('div','pick'),s=el('select');
  const none=el('option',null,'Choose...');none.value='';s.append(none);
  for(const l of job.slots){const o=el('option',null,slotText(l));o.value=l.id;
   o.disabled=!l.loaded;s.append(o);}
  s.value=sel[t]||'';s.disabled=busy;
  s.onchange=()=>{sel[t]=s.value||null;render();};
  const cur=sel[t]?slot(sel[t]):null;pick.append(sw(cur&&cur.color),s);
  const note=el('div','note');
  if(!cur){note.textContent='Pick a loaded '+unit;
   note.className='note bad';ok=false;}
  else{const fit=job.fit[t][sel[t]]||[0,false],w=[];
   if(fit[0]===3)w.push('Material differs: '+(f.material||'?')+' → '+cur.material);
   else if(fit[0]===1)w.push('Same family: '+cur.material);
   else if(fit[0]===2)w.push('Material not set on the printer');
   if(fit[1])w.push('Color differs');note.textContent=w.join(' · ');}
  row.append(tool,pick,note);rows.append(row);}
 const box=$('opts');box.replaceChildren();
 const o=job.options||{};
 function check(key,text,sub){const l=el('label','opt'),c=el('input');
  c.type='checkbox';c.checked=!!opt[key];c.disabled=busy;
  c.onchange=()=>{opt[key]=c.checked;render();};
  const t=el('span',null,text);t.append(el('span','sub',sub));
  l.append(c,t);box.append(l);}
 if(o.level){check('level','Bed mesh before printing','Zmod\u2019s print_leveling');
  const l=box.lastChild,wrap=el('div'),m=el('select','mesh');
  for(const [v,t] of [['0','Full bed mesh'],['1','Adaptive mesh (KAMP)']]){
   const x=el('option',null,t);x.value=v;m.append(x);}
  m.value=opt.kamp?'1':'0';m.disabled=busy||!opt.level;
  m.onchange=()=>{opt.kamp=m.value==='1';};
  box.removeChild(l);wrap.append(l,m);box.append(wrap);}
 if(o.timelapse)check('timelapse','Timelapse','A frame at every layer');
 if(o.autopa)check('autopa','Auto PA','Calibrate pressure advance per head');
 if(o.tower)check('tower','Cancellable prime tower (experimental)',
  'Object PRIME_TOWER; after a cancel, a small blob where each color starts');
 let dup=false;if(job.map){const used={};
  for(const f of job.filaments){const s=sel[String(f.tool)];
   if(s&&used[s])dup=true;if(s)used[s]=1;}}
 if(dup)rows.append(el('div','info','Two tools share one '+unit+
  ': Continue can’t renumber them, Print now can.'));
 // Continue relies on Zmod's default map, which skips empty slots
 let off=false;if(job.map&&!dup)for(const f of job.filaments){const s=sel[String(f.tool)];
  if(s&&job.default&&String(job.default[Number(s)-1])!==s)off=true;}
 if(off)rows.append(el('div','info','Zmod’s default map skips empty slots, so Continue '+
  'can’t reach these picks. Print now sends the map with the print.'));
 const z=Object.keys(job.zmod||{});
 if(job.map&&z.length)rows.append(el('div','info','Continue also sets Zmod to start '+
  'prints without its color dialog, on the default map ('+
  z.map(k=>k+'='+job.zmod[k]).join(', ')+'). Prints started on the printer follow it too.'));
 const printOk=ok&&!job.busy,contOk=ok&&!dup&&!off;
 $('print').disabled=busy||!printOk;$('cont').disabled=busy||!contOk;
 $('refresh').disabled=busy;
 if(!busy)$('status').textContent=!ok?'Fix the marked tools first.':
  (job.busy?'The printer is busy, so Print now is off. ':'')+
  'Continue lets OrcaSlicer export, upload or print as usual'+
  (dup?' (not with two tools on one '+unit+')':off?' (not with these picks)':'')+'.';
}
window.orca.onMessage(m=>{
 if(m.kind==='job'){job=m.job;sel=Object.assign({},job.picks);
  opt={};for(const k in (job.options||{}))opt[k]=job.options[k].value;busy=false;
  $('status').className='';render();}
 else if(m.kind==='progress'){$('status').className='';$('status').textContent=m.text;}
 else if(m.kind==='error'){busy=false;render();$('status').textContent=m.text;
  $('status').className='bad';}
});
function answer(action){busy=true;render();
 post({action:action,selection:job&&job.map?sel:{},options:opt,review_off:$('off').checked});}
$('print').onclick=()=>{answer('print');$('status').textContent='Sending to the printer...';};
$('cont').onclick=()=>{answer('continue');$('status').textContent='Writing the settings...';};
$('cancel').onclick=()=>post({action:'cancel'});
$('refresh').onclick=()=>{busy=true;render();$('status').textContent='Reading the printer...';
 post({action:'refresh'});};
post({action:'ready'});setInterval(()=>post({action:'heartbeat'}),1000);
</script></body></html>
"""


def screen_room():
    """Height of the screen's work area in window units, less the title
    bar and a margin (Windows); None elsewhere."""
    try:
        import ctypes
        import ctypes.wintypes
        user32 = ctypes.windll.user32
        area = ctypes.wintypes.RECT()
        user32.SystemParametersInfoW(0x30, 0, ctypes.byref(area), 0)  # SPI_GETWORKAREA
        scale = (user32.GetDpiForSystem() or 96) / 96.0
        return int((area.bottom - area.top) / scale) - 40
    except Exception:
        return None


def window_height(job):
    """Fits the window to what it shows: header, one row per tool, the
    notes, the options and the buttons. Past the screen height, the tool
    list scrolls. Sizes are the window's CSS pixels."""
    opts = job.get('options') or {}
    # title bar 32, header 160, list padding 16, status/box/buttons 110
    height = 32 + 160 + 16 + 110
    if job.get('map'):
        height += 66 * len(job['filaments'])
        height += 60 * sum(bool(x) for x in (job.get('zmod'), job.get('display')))
        height += 50                        # room for the Continue note
    else:
        height += 50                        # "AFC lanes not read"
    others = sum(k in opts for k in ('timelapse', 'autopa', 'tower'))
    # the first two options share a row; the mesh type adds to the first
    if 'level' in opts:
        height += 90 + 56 * max(0, others - 1)
    else:
        height += 56 * ((others + 1) // 2)
    room = screen_room() or 860
    return max(420, min(height, room))


def run_window(ui, job, refresh, on_answer, cancelled=lambda: False, stall=20.0,
               save=None):
    """Shows the window on the plugin's worker thread (its callbacks only
    queue messages). Returns ("print", summary), ("continue", summary) or
    ("cancel", reason).
    on_answer(action, answer, progress) carries out "print" or "continue";
    an exception is shown in the window, which stays open.
    save(changes) stores plugin settings."""
    import queue
    import threading
    import time
    messages = queue.Queue()
    closed = threading.Event()
    beat = [time.monotonic()]

    def on_message(m):
        if isinstance(m, dict) and m.get('action') in ('ready', 'heartbeat'):
            beat[0] = time.monotonic()
            if m['action'] == 'heartbeat':
                return
        messages.put(m)
    win = ui.create_window(
        html=WINDOW_HTML, title='Zmod print', width=600, height=window_height(job),
        style=ui.WINDOW_MODAL, on_message=on_message, on_close=closed.set)
    try:
        while True:
            if closed.is_set() or not win.is_open():
                return 'cancel', 'window closed'
            if cancelled():
                return 'cancel', 'export cancelled'
            if time.monotonic() - beat[0] > stall:
                return 'cancel', 'the window stopped responding'
            try:
                m = messages.get(timeout=0.15)
            except queue.Empty:
                continue
            action = m.get('action') if isinstance(m, dict) else None
            if action == 'ready':
                win.post({'kind': 'job', 'job': job})
            elif action == 'refresh':
                try:
                    job = refresh()
                    win.post({'kind': 'job', 'job': job})
                except Exception as e:
                    win.post({'kind': 'error', 'text': 'Printer not read: %s' % e})
            elif action == 'cancel':
                return 'cancel', 'cancelled in the window'
            elif action in ('print', 'continue'):
                opts = m.get('options') if isinstance(m.get('options'), dict) else {}
                sel = m.get('selection') if isinstance(m.get('selection'), dict) else {}
                answer = {'options': opts, 'selection': sel}
                changes = {}
                if m.get('review_off'):
                    changes['review'] = 'off'
                if 'timelapse' in opts:
                    changes['timelapse'] = bool(opts['timelapse'])
                if 'tower' in opts:
                    changes['exclude_prime_tower'] = bool(opts['tower'])
                try:
                    summary = on_answer(action, answer, lambda text: win.post(
                        {'kind': 'progress', 'text': text}))
                except Exception as e:
                    win.post({'kind': 'error', 'text': '%s: %s' % (
                        'Not sent' if action == 'print' else 'Not done', e)})
                    continue
                if changes and save is not None:
                    try:
                        save(changes)
                    except Exception:
                        pass  # the file still goes out
                return action, summary
    finally:
        win.close()
        # The window goes away later on the GUI thread; don't wait long.
        end = time.monotonic() + 2
        while win.is_open() and time.monotonic() < end:
            time.sleep(0.05)


def export_with_window(path, config, process_args, ui_window, ctx=None,
                       query=None, send=None, store=None):
    """The export with the window. Returns (outcome, message):
    "print"    the file was written, sent and started;
    "continue" the file was written with the tools renumbered onto the
               picks and the choices stored on the printer; OrcaSlicer
               goes on with its own export, upload or print;
    "cancel"   nothing written, stop the export;
    "fail"     stop the export (OrcaSlicer blocked a network request);
    "plain"    no window (printer not read): process the file as before.
    process_args: the process_gcode arguments after the data.
    ui_window(job, refresh, on_answer) runs the window (see run_window);
    query, send and store stand in for query_zmod, start_print and
    save_settings in tests."""
    query = query or query_zmod
    send = send or start_print
    store = store or save_settings
    with open(path, 'rb') as f:
        lines = f.read().decode('utf-8', 'surrogateescape').splitlines()
    tools, filaments = file_filaments(lines)
    facts = file_facts(lines)
    url = printer_url(config, ctx)
    timeout = float(config.get('timeout') or 3)
    name = os.path.basename(getattr(ctx, 'output_name', '') or path)
    title = name[:-6] if name.lower().endswith('.gcode') else name
    if not url:
        return 'plain', 'no printer address (plugin Config printer_url or the printer preset)'
    state = {}

    def read():
        state['printer'] = query(url, timeout)
        state['job'] = window_job(title, tools, filaments, facts, state['printer'], config)
        return state['job']
    try:
        ask_host_access(url)
        job = read()
    except Exception as e:
        if 'permission' in str(e).lower():
            # OrcaSlicer blocks a request that needs a new network permission
            # even when it is granted in the prompt; the next export passes.
            return 'fail', ('OrcaSlicer asked for network access to the printer (%s). '
                            'Allow it, then export again' % e)
        if not isinstance(e, HTTP_ERRORS):
            raise
        return 'plain', 'printer %s not read (%s)' % (url, e)

    def write(options, renumber=None):
        out = lines
        if 'timelapse' in options and 'timelapse' in state['job']['options']:
            out = set_timelapse_frames(out, bool(options['timelapse']))
        if renumber:
            out = renumber_tools(out, renumber)
        body = ('\n'.join(out) + '\n').encode('utf-8', 'surrogateescape')
        args = list(process_args)
        if 'tower' in options and 'tower' in dict(state['job'].get('options') or {}):
            # process_gcode(data, simplify, tolerance, flashforge_layout, prime_tower)
            args = (args + [True, 0.2, True, False][len(args):])[:4]
            args[3] = bool(options['tower'])
        final = process_gcode(body, *args)
        with open(path, 'wb') as f:
            f.write(final)
        return final

    def on_answer(action, answer, progress):
        printer = state['printer']
        if action == 'print' and printer['state'] in ('printing', 'paused'):
            raise RuntimeError('the printer is %s' % printer['state'])
        opts = answer['options']
        slots = {}
        if state['job']['map']:
            for t in tools:
                s = answer['selection'].get(str(t))
                if not s:
                    raise ValueError('T%d has no slot' % t)
                slots[t] = int(s)
        choice = {'level': bool(opts.get('level', printer['leveling'])),
                  'autopa': bool(opts.get('autopa', printer['autopa'])),
                  'kamp': bool(opts.get('kamp', printer.get('kamp'))),
                  'timelapse': opts.get('timelapse'), 'slots': slots}
        notes = ['bed mesh ' + (('adaptive' if choice['kamp'] else 'full')
                                if choice['level'] else 'off')]
        if printer['c5']:
            notes.append('Auto PA ' + ('on' if choice['autopa'] else 'off'))
        if choice['timelapse'] is not None and printer['timelapse'] is not None:
            notes.append('timelapse ' + ('on' if choice['timelapse'] else 'off'))
        if action == 'print':
            final = write(opts)
            progress('Uploading %s...' % name)
            summary = send(url, name, final, choice, printer, timeout)
            return '%s started on %s (%s)' % (name, url, '; '.join(
                ([summary] if summary else []) + notes))
        # Continue: the file carries the map as tool numbers, Zmod's default
        # map (tool n to slot n+1) puts them on the picks.
        if len(set(slots.values())) < len(slots):
            raise ValueError('two tools share one slot; use Print now')
        renumber = {t: s - 1 for t, s in slots.items()}
        for t, n in renumber.items():
            got = zmod_default_slot(n, printer['slots'])
            if got != slots[t]:
                raise ValueError("Zmod's default map would put T%d on slot %d, not %d "
                                 '(it skips empty slots); use Print now' % (t, got, slots[t]))
        if slots:
            choice['zmod'] = map_settings_needed(printer)
        progress('Writing the settings to the printer...')
        store(url, choice, printer, timeout)
        write(opts, renumber)
        moved = ['T%d->T%d' % (t, n) for t, n in sorted(renumber.items()) if t != n]
        if choice.get('zmod'):
            notes.append('Zmod set to ' + ', '.join(
                '%s=%s' % kv for kv in sorted(choice['zmod'].items())))
        return 'settings stored on %s (%s)' % (url, '; '.join(
            (['tools renumbered ' + ', '.join(moved)] if moved else []) + notes))

    return ui_window(job, read, on_answer)


if orca is not None:
    class ZmodPreprocess(orca.slicing.SlicingPipelineCapabilityBase):
        def get_name(self):
            return "Zmod Preprocess"

        def get_default_config(self):
            return dict(DEFAULT_CONFIG)

        def execute(self, ctx):
            if ctx.step != orca.slicing.Step.psGCodePostProcess:
                return orca.ExecutionResult.success()
            if not ctx.gcode_path:
                return orca.ExecutionResult.skipped("no G-code path")

            # Stored config may be sparse ("{}" until first saved), defaults fill the rest
            config = dict(DEFAULT_CONFIG)
            config.update(json.loads(self.get_config() or '{}'))
            try:
                tolerance = float(config['tolerance'])
            except (TypeError, ValueError):
                tolerance = -1
            if tolerance < 0:
                return orca.ExecutionResult.failure(
                    orca.PluginResult.FatalError, 'Bad tolerance: %s' % config['tolerance'])

            args = (bool(config['simplify_objects']), tolerance,
                    bool(config['flashforge_layout']),
                    bool(config['exclude_prime_tower']))
            window = self._window(config, ctx)
            import threading
            if window is not None and threading.current_thread() is threading.main_thread():
                # Some exports (Print 3MF, for one) run the plugin on the GUI
                # thread; the window would only open after the plugin returns.
                window, note = None, ('; no print window: OrcaSlicer ran the plugin on its '
                                      'GUI thread (turn off "Print 3MF" to get the window)')
            else:
                note = ''
            if window is not None:
                outcome, msg = export_with_window(ctx.gcode_path, config, args, window, ctx)
                if outcome == 'print':
                    # Stops OrcaSlicer's own upload: the plugin sent the file.
                    return orca.ExecutionResult.failure(
                        orca.PluginResult.RecoverableError,
                        'Zmod: %s. OrcaSlicer\'s own upload was stopped on '
                        'purpose, the file is on the printer.' % msg)
                if outcome in ('cancel', 'fail'):
                    return orca.ExecutionResult.failure(
                        orca.PluginResult.RecoverableError, 'Zmod: ' + msg)
                if outcome == 'continue':
                    return orca.ExecutionResult.success('Zmod: ' + msg)
                note = '; ' + msg  # 'plain': printer not read, no window
            process_file(ctx.gcode_path, *args)
            return orca.ExecutionResult.success("zmod_color_data and MD5 added" + note)

        def _window(self, config, ctx):
            """The print window when it is on and this OrcaSlicer has plugin
            windows (orca.host.ui); None processes the file silently."""
            if str(config.get('review', 'off')).lower() not in ('on', 'true', 'yes', '1'):
                return None
            ui = getattr(getattr(orca, 'host', None), 'ui', None)
            if ui is None or not hasattr(ui, 'create_window'):
                return None

            def cancelled():
                try:
                    return bool(ctx.cancelled())
                except Exception:
                    return False

            def save(changes):
                self.save_config(json.dumps(dict(config, **changes)))
            return lambda job, refresh, on_answer: run_window(
                ui, job, refresh, on_answer, cancelled, save=save)

    @orca.plugin
    class ZmodPreprocessPlugin(orca.base):
        def register_capabilities(self):
            orca.register_capability(ZmodPreprocess)


if __name__ == '__main__':
    # Same keys as zmod-preprocess.py. The slicer appends the path last, so the
    # keys always come before it.
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument('file_path', nargs='?')
    parser.add_argument('-simplify-objects', '--simplify-objects', type=float,
                        default=DEFAULT_CONFIG['tolerance'], dest='tolerance',
                        help='outline tolerance in mm; 0 leaves the bounding rectangle')
    parser.add_argument('-no-simplify-objects', '--no-simplify-objects',
                        action='store_true', dest='no_simplify',
                        help='keep the full outline')
    parser.add_argument('-no-flashforge-layout', '--no-flashforge-layout',
                        action='store_true', dest='no_layout',
                        help='leave the metadata and config at the end of the file')
    parser.add_argument('-exclude-prime-tower', '--exclude-prime-tower',
                        action='store_true', dest='prime_tower',
                        help='make the prime tower an object that can be cancelled')
    args = parser.parse_args()

    if args.tolerance < 0:
        sys.stderr.write('Bad tolerance: %s\n' % args.tolerance)
        sys.exit(1)
    if not args.file_path:
        sys.stderr.write('Usage: zmod_preprocess.py [-simplify-objects=0.2] [-no-simplify-objects] [-no-flashforge-layout] [-exclude-prime-tower] <gcode_file>\n')
        sys.exit(1)
    process_file(args.file_path, not args.no_simplify, args.tolerance, not args.no_layout,
                 args.prime_tower)
