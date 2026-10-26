#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# (C) Namida Verasche aka ninjamida
# MD5 aspects copied (with changes) from addMD5.py

import sys
import json
import argparse
import math
import hashlib
import os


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
    # a header block is not from Orca and is returned unchanged. Lines keep
    # their line endings.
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
                        target.append('\n')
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
            out += part + ['\n']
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


# Arguments: the file path stays positional, the keys are optional. The slicer
# appends the path last, so the keys always come before it.

parser = argparse.ArgumentParser(add_help=False)
parser.add_argument('file_path', nargs='?')
parser.add_argument('-simplify-objects', '--simplify-objects', type=float,
                    default=0.2, dest='tolerance',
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

file_path = args.file_path
simplify = not args.no_simplify
tolerance = args.tolerance

if not file_path:
    sys.exit()

# Color info

with open(file_path, 'r', encoding='utf-8') as f:
    content = f.readlines()

if content[0].strip().casefold().startswith('; md5'):
    content.pop(0)

if not args.no_layout:
    # Moved lines must not run into the next one
    if not content[-1].endswith('\n'):
        content[-1] += '\n'
    content = restructure(content)

if args.prime_tower:
    content = exclude_prime_tower(content)

result_colors = []
highest_result_color = -1
filament_color_line = ''
filament_type_line = ''

color_data_line = ''

header_end_line = -1
remove_existing_line = -1
found_header_end_line = False
found_existing_line = False
old_color_data_line = -1

for line_index, line_raw in enumerate(content):
    if simplify and 'EXCLUDE_OBJECT_DEFINE' in line_raw:
        simplified = simplify_polygon(line_raw, tolerance)
        if simplified is not None:
            content[line_index] = simplified
            line_raw = simplified

    line = line_raw.strip().casefold()
    if not found_header_end_line:
        header_end_line += 1
    if not found_existing_line:
        remove_existing_line += 1
    if len(line) == 0:
        continue
    if line[0] == 't':
        main_part = line.split(';', 1)[0].split(' ', 1)[0].strip()
        try:
            index = int(main_part[1:])
            if index not in result_colors:
                result_colors += [index]
            highest_result_color = max(highest_result_color, index)
        except:
            pass
    if line[0] == ';':
        if line.startswith('; filament_colour ='):
            _, _, filament_color_line = line.partition('=')
        if line.startswith('; filament_type ='):
            _, _, filament_type_line = line.partition('=')
        if line.startswith('; zmod_color_data ='):
            found_existing_line = True
        if line.startswith('; header_block_end'):
            found_header_end_line = True

filament_colors = filament_color_line.strip().split(';')
filament_types = filament_type_line.strip().split(';')

if filament_colors[0] == '':
    filament_colors = []
if filament_types[0] == '':
    filament_types = []

if len(result_colors) == 0:
    result_colors = [0]
    highest_result_color = 0

if len(filament_colors) <= highest_result_color:
    filament_colors += [''] * (highest_result_color + 1 - len(filament_colors))

if len(filament_types) <= highest_result_color:
    filament_types += [''] * (highest_result_color + 1 - len(filament_types))

tool_indexes_string = ','.join([str(result_color) for result_color in result_colors])
filament_color_string = ','.join(filament_colors)
filament_type_string = ','.join(filament_types)

if not found_header_end_line:
    header_end_line = 0

content.insert(header_end_line, f"; zmod_color_data = {tool_indexes_string}|{filament_color_string}|{filament_type_string}\r\n")

if found_existing_line:
    if remove_existing_line > header_end_line: # Should never happen but just in case
        remove_existing_line += 1
    content.pop(remove_existing_line)

# MD5

content = "".join(content).encode('utf-8')

md5_hash = hashlib.md5(content).hexdigest()

md5_line = b'; MD5:' + md5_hash.encode('ascii') + b'\r\n'

new_content = md5_line + content

with open(file_path, 'wb') as f:
    f.write(new_content)
