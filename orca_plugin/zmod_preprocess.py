# /// script
# requires-python = ">=3.10"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "Zmod Preprocess"
# description = "Prepares G-code exported from OrcaSlicer for Zmod: thins out EXCLUDE_OBJECT_DEFINE outlines, moves the ETA/filament metadata and config to the top for the FlashForge screen, adds the zmod_color_data line and the MD5 header. Replaces the zmod_preprocess post-processing script."
# author = "ghzserg, Namida Verasche aka ninjamida"
# version = "1.0.0"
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
#
# The file still works as a classic post-processing script too:
#   python zmod_preprocess.py [-simplify-objects=0.2] [-no-simplify-objects]
#                             [-no-flashforge-layout] <file.gcode>

import argparse
import hashlib
import json
import math
import sys

try:
    import orca
except ImportError:  # running outside OrcaSlicer
    orca = None

DEFAULT_CONFIG = {
    'simplify_objects': True,
    'tolerance': 0.2,
    'flashforge_layout': True,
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


def process_gcode(data, simplify=True, tolerance=0.2, flashforge_layout=True):
    """Return the processed G-code bytes for the given G-code bytes."""
    # surrogateescape keeps any non-UTF-8 bytes intact through the round trip
    lines = data.decode('utf-8', 'surrogateescape').splitlines()

    if lines and lines[0].strip().casefold().startswith('; md5'):
        lines.pop(0)

    # Drop an earlier zmod_color_data line so reprocessing a file is idempotent
    lines = [l for l in lines if not l.strip().casefold().startswith('; zmod_color_data =')]

    if flashforge_layout:
        lines = restructure(lines)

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


def process_file(path, simplify=True, tolerance=0.2, flashforge_layout=True):
    with open(path, 'rb') as f:
        data = f.read()
    with open(path, 'wb') as f:
        f.write(process_gcode(data, simplify, tolerance, flashforge_layout))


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

            process_file(ctx.gcode_path, bool(config['simplify_objects']), tolerance,
                         bool(config['flashforge_layout']))
            return orca.ExecutionResult.success("zmod_color_data and MD5 added")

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
    args = parser.parse_args()

    if args.tolerance < 0:
        sys.stderr.write('Bad tolerance: %s\n' % args.tolerance)
        sys.exit(1)
    if not args.file_path:
        sys.stderr.write('Usage: zmod_preprocess.py [-simplify-objects=0.2] [-no-simplify-objects] [-no-flashforge-layout] <gcode_file>\n')
        sys.exit(1)
    process_file(args.file_path, not args.no_simplify, args.tolerance, not args.no_layout)
