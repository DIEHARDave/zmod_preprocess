#!/bin/bash

# The slicer appends the path last. Keys of the other versions this script
# has no use for (-simplify-objects) are ignored.
FILE_PATH=""
LAYOUT=1
TOWER=0
for ARG in "$@"; do
    case "$ARG" in
        -no-flashforge-layout|--no-flashforge-layout) LAYOUT=0 ;;
        -exclude-prime-tower|--exclude-prime-tower) TOWER=1 ;;
        -*) ;;
        *) FILE_PATH="$ARG" ;;
    esac
done

if [[ -z "$FILE_PATH" || ! -f "$FILE_PATH" ]]; then
    echo "Usage: $0 [-no-flashforge-layout] [-exclude-prime-tower] <gcode_file>"
    exit 1
fi

TEMP_CONTENT=$(mktemp)
FINAL_TEMP=$(mktemp)

# 1. Remove existing MD5/zmod lines and strip CR for processing
grep -viE '^; (MD5:|zmod_color_data =)' "$FILE_PATH" | tr -d '\r' > "$TEMP_CONTENT"

# 1a. FlashForge layout (from GhostTypes/orca2flashforge). The stock FlashForge
# firmware and its HTTP API read the ETA, filament use and layer count from the
# top of the file, but Orca writes them at the end. Reorder the way FlashForge's
# own Orca build does: header, metadata, config, thumbnails, then the G-code.
# Metadata inside the executable block stays put, it belongs to the end G-code.
# A file without a header block is not from Orca and is left alone.
if [[ "$LAYOUT" == 1 ]]; then
    awk '
    function is_meta(s,    i) {
        for (i = 1; i <= np; i++)
            if (index(s, P[i]) == 1) return 1
        return 0
    }
    BEGIN {
        np = split("; filament used [mm]|; filament used [cm3]|; filament used [g]|" \
                   "; filament cost|; total filament used [g]|; total filament cost|" \
                   "; total layers count|; estimated printing time (normal mode)|" \
                   "; estimated first layer printing time (normal mode)", P, "|")
    }
    {
        L[++nl] = $0
        s = $0
        gsub(/^[ \t]+|[ \t]+$/, "", s)
        if (cur == "") {
            if (s == "; HEADER_BLOCK_START") { cur = "h"; stop = "; HEADER_BLOCK_END" }
            else if (s == "; CONFIG_BLOCK_START") { cur = "c"; stop = "; CONFIG_BLOCK_END" }
            else if (s == "; THUMBNAIL_BLOCK_START") {
                cur = "t"; stop = "; THUMBNAIL_BLOCK_END"
                if (N["t"]) B["t", ++N["t"]] = ""  # a second thumbnail block
            }
            else if (s == "; EXECUTABLE_BLOCK_START") { cur = "r"; stop = "; EXECUTABLE_BLOCK_END" }
            else if (is_meta(s)) { B["m", ++N["m"]] = $0; next }
            else { B["r", ++N["r"]] = $0; next }
        }
        B[cur, ++N[cur]] = $0
        if (s == stop) cur = ""
    }
    END {
        if (!N["h"]) { for (i = 1; i <= nl; i++) print L[i]; exit }
        split("h m c t", order, " ")
        for (k = 1; k <= 4; k++) {
            p = order[k]
            if (!N[p]) continue
            for (i = 1; i <= N[p]; i++) print B[p, i]
            print ""
        }
        first = 1; last = N["r"]
        while (first <= last && B["r", first] ~ /^[ \t]*$/) first++
        while (last >= first && B["r", last] ~ /^[ \t]*$/) last--
        for (i = first; i <= last; i++) print B["r", i]
    }' "$TEMP_CONTENT" > "$FINAL_TEMP" && mv "$FINAL_TEMP" "$TEMP_CONTENT"
fi

# 1b. Prime tower as a cancellable object. Orca prints the tower outside any
# object, so Klipper cannot skip it when it falls over. Only the moves onto the
# tower are wrapped in EXCLUDE_OBJECT_START/END NAME=PRIME_TOWER: the tool
# change in the middle of it, a macro, the travel and retraction around it stay
# outside, since Klipper drops every move made while a cancelled object is
# current. The model block Orca leaves open over the tower is closed before it.
if [[ "$TOWER" == 1 ]]; then
    awk '
    function trim(s) {
        gsub(/^[ \t\r\n]+|[ \t\r\n]+$/, "", s)
        return s
    }
    # "open" when the line starts tower G-code, "close" when it starts anything
    # else, "" when it changes nothing
    function marker(s, cmd,    r) {
        if (substr(s, 1, 6) == ";TYPE:") {
            r = substr(s, 7)
            return (r == "Prime tower" || r == "Wipe tower") ? "open" : "close"
        }
        if (s == "; CP TOOLCHANGE START" || s == "; WIPE_TOWER_START" || s == "; WIPE_TOWER_BRIM_START")
            return "open"
        if (index(s, "; printing object") == 1 || index(s, ";LAYER_CHANGE") == 1 || index(s, "; EXECUTABLE_BLOCK_END") == 1)
            return "close"
        if (cmd == "EXCLUDE_OBJECT_START" || cmd == "EXCLUDE_OBJECT_END")
            return "close"
        return ""
    }
    # Commands that never move the head by themselves
    function safe(cmd) {
        return cmd ~ /^(G0|G1|G2|G3|G4|G17|G18|G19|G90|G91|G92|M73|M82|M83|M106|M107|M204|M220|M221|SET_VELOCITY_LIMIT)$/
    }
    function unsafe(i) { return CMD[i] != "" && !safe(CMD[i]) }
    # "EXCLUDE_OBJECT_START NAME=part_1" -> "part_1", NONAME without a name
    function objname(code,    n, w, k) {
        n = split(code, w, /[ \t]+/)
        for (k = 2; k <= n; k++)
            if (toupper(substr(w[k], 1, 5)) == "NAME=") return substr(w[k], 6)
        return NONAME
    }
    # How far outside the printed tower a move may end and still count as a
    # move onto it: Orca parks the nozzle just off the edge before a wipe
    function near(i) {
        return x0 - 2 <= PX[i] && PX[i] <= x1 + 2 && y0 - 2 <= PY[i] && PY[i] <= y1 + 2
    }
    function emit_model(i,    name) {
        if (CMD[i] == "EXCLUDE_OBJECT_START") {
            open_model = objname(C[i]); has_open = 1; has_ended = 0
        } else if (CMD[i] == "EXCLUDE_OBJECT_END") {
            name = objname(C[i])
            if (!has_open && has_ended && (name == NONAME || toupper(name) == toupper(ended_model))) {
                has_ended = 0
                return  # already closed before the tower
            }
            has_open = 0
        }
        print L[i]
    }
    { L[++n] = $0 }
    END {
        NONAME = "\001"
        for (i = 1; i <= n; i++)
            if (index(toupper(L[i]), "NAME=PRIME_TOWER")) {  # processed before
                for (i = 1; i <= n; i++) print L[i]
                exit
            }

        # Walk the G-code: tower flag, end point of every XY move, and the
        # extrusions on the tower itself, which give its outline
        x = y = e = 0; abs_coord = abs_extrude = 1; tw = ch = 0
        x0 = y0 = 1e300; x1 = y1 = -1e300; last_define = 0
        for (i = 1; i <= n; i++) {
            s = trim(L[i]); c = s
            p = index(c, ";"); if (p) c = substr(c, 1, p - 1)
            c = trim(c)
            nw = (c == "") ? 0 : split(c, w, /[ \t]+/)
            cmd = nw ? toupper(w[1]) : ""
            S[i] = s; C[i] = c; CMD[i] = cmd
            mk = marker(s, cmd)
            if (mk == "open") {
                tw = 1
                if (s == "; CP TOOLCHANGE START" || s == "; WIPE_TOWER_START") ch = 1
            } else if (mk == "close") {
                tw = ch = 0
            } else if (s == "; CP TOOLCHANGE WIPE") {
                ch = 0
            }
            T[i] = tw; HP[i] = 0; extruded = 0
            split("", P)
            if (cmd ~ /^G(0|1|2|3|92)$/)
                for (k = 2; k <= nw; k++) {
                    v = substr(w[k], 2)
                    if (v ~ /^[-+]?([0-9]+\.?[0-9]*|\.[0-9]+)([eE][-+]?[0-9]+)?$/)
                        P[toupper(substr(w[k], 1, 1))] = v + 0
                }
            if (cmd == "G90") abs_coord = 1
            else if (cmd == "G91") abs_coord = 0
            else if (cmd == "M82") abs_extrude = 1
            else if (cmd == "M83") abs_extrude = 0
            else if (cmd == "G92") {
                if ("X" in P) x = P["X"]
                if ("Y" in P) y = P["Y"]
                if ("E" in P) e = P["E"]
            } else if (cmd ~ /^G[0-3]$/) {
                if (("X" in P) || ("Y" in P)) {
                    if (abs_coord) {
                        if ("X" in P) x = P["X"]
                        if ("Y" in P) y = P["Y"]
                    } else {
                        x += P["X"]; y += P["Y"]
                    }
                    HP[i] = 1; PX[i] = x; PY[i] = y
                }
                if ("E" in P) {
                    delta = (abs_coord && abs_extrude) ? P["E"] - e : P["E"]
                    e += delta
                    extruded = delta > 0
                }
            }
            if (cmd == "EXCLUDE_OBJECT_DEFINE") last_define = i
            if (tw && !ch && extruded && HP[i]) {
                if (x < x0) x0 = x
                if (y < y0) y0 = y
                if (x > x1) x1 = x
                if (y > y1) y1 = y
            }
        }
        if (x0 > x1) {  # no tower
            for (i = 1; i <= n; i++) print L[i]
            exit
        }

        # After a layer change Orca travels onto the tower before its first
        # marker: walking back from where the tower starts, the moves that end
        # on it belong to it too
        for (i = 2; i <= n; i++) {
            if (!T[i] || T[i - 1]) continue
            start = 0
            for (j = i - 1; j >= 1; j--) {
                if (marker(S[j], CMD[j]) != "" || unsafe(j)) break
                if (HP[j]) {
                    if (!near(j)) break
                    start = j
                }
            }
            if (start) for (k = start; k < i; k++) T[k] = 1
        }

        # Leaving it, Orca may write "; printing object" and the model late
        # END and next START before the retraction, wipe and lift that still end
        # on the tower: those moves join it, the model lines wait
        for (i = 2; i <= n; i++) {
            if (T[i] || !T[i - 1]) continue
            end = 0; nh = 0
            for (j = i; j <= n; j++) {
                if (CMD[j] == "EXCLUDE_OBJECT_START" || CMD[j] == "EXCLUDE_OBJECT_END") { H[++nh] = j; continue }
                if (index(S[j], "; printing object") == 1) continue
                if (marker(S[j], CMD[j]) != "" || unsafe(j)) break
                if (HP[j]) {
                    if (!near(j)) break
                    end = j
                }
            }
            if (end) {
                for (k = i; k <= end; k++) T[k] = 1
                for (k = 1; k <= nh; k++) if (H[k] < end) D[H[k]] = 1
            }
        }

        define_at = last_define ? last_define + 1 : 0
        if (!define_at) for (i = 1; i <= n && !define_at; i++) if (T[i]) define_at = i
        define = sprintf("EXCLUDE_OBJECT_DEFINE NAME=PRIME_TOWER CENTER=%.3f,%.3f POLYGON=[[%.3f,%.3f],[%.3f,%.3f],[%.3f,%.3f],[%.3f,%.3f]]",
                         (x0 + x1) / 2, (y0 + y1) / 2, x0, y0, x1, y0, x1, y1, x0, y1)

        excluding = was_tower = has_open = has_ended = nwait = 0
        for (i = 1; i <= n; i++) {
            if (i == define_at) print define
            if (i in D) { WAIT[++nwait] = i; continue }

            exclude = excluding && T[i]
            if (T[i] && CMD[i] != "") {
                if (!safe(CMD[i])) exclude = 0
                else if (HP[i]) exclude = near(i)
                else exclude = excluding  # a Z, E or feed rate change stays where it is
            }
            if (excluding && !exclude) { print "EXCLUDE_OBJECT_END NAME=PRIME_TOWER"; excluding = 0 }
            if (nwait && !T[i]) {
                for (k = 1; k <= nwait; k++) emit_model(WAIT[k])
                nwait = 0
            }
            if (T[i] && !was_tower && has_open) {
                print "EXCLUDE_OBJECT_END NAME=" open_model
                ended_model = open_model; has_ended = 1; has_open = 0
            }
            if (exclude && !excluding) { print "EXCLUDE_OBJECT_START NAME=PRIME_TOWER"; excluding = 1 }
            was_tower = T[i]
            emit_model(i)
        }
        if (excluding) print "EXCLUDE_OBJECT_END NAME=PRIME_TOWER"
    }' "$TEMP_CONTENT" > "$FINAL_TEMP" && mv "$FINAL_TEMP" "$TEMP_CONTENT"
fi

# 2. Extract Tool Numbers (T0, T1, etc.)
TOOL_IDS=$(grep -iE '^T[0-9]+' "$TEMP_CONTENT" | sed -E 's/^[Tt]([0-9]+).*/\1/' | sort -nu | paste -sd "," -)
[[ -z "$TOOL_IDS" ]] && TOOL_IDS="0"

# 3. Extract Filament Data (stripping spaces and formatting as comma-separated)
FILAMENT_COLOURS=$(grep -i "^; filament_colour =" "$TEMP_CONTENT" | cut -d'=' -f2- | tr -d ' ' | tr ';' ',')
FILAMENT_TYPES=$(grep -i "^; filament_type =" "$TEMP_CONTENT" | cut -d'=' -f2- | tr -d ' ' | tr ';' ',')

# 4. Construct the zmod_color_data line
ZMOD_LINE="; zmod_color_data = ${TOOL_IDS}|${FILAMENT_COLOURS}|${FILAMENT_TYPES}"

# 5. Insert the zmod line
if grep -qi "; HEADER_BLOCK_END" "$TEMP_CONTENT"; then
    sed "/; HEADER_BLOCK_END/i $ZMOD_LINE" "$TEMP_CONTENT" > "$FINAL_TEMP"
else
    cp "$TEMP_CONTENT" "$FINAL_TEMP"
    echo "$ZMOD_LINE" >> "$FINAL_TEMP"
fi

# 6. Calculate MD5
# Note: We calculate on the clean file before adding the MD5 header
if command -v md5sum >/dev/null; then
    MD5_HASH=$(md5sum "$FINAL_TEMP" | awk '{print $1}')
else
    MD5_HASH=$(md5 -q "$FINAL_TEMP")
fi

# 7. Final Assembly with CRLF line endings
# We build the body FIRST, convert to CRLF, THEN hash it.
{
    if grep -qi "; HEADER_BLOCK_END" "$TEMP_CONTENT"; then
        sed "/; HEADER_BLOCK_END/i $ZMOD_LINE" "$TEMP_CONTENT"
    else
        cat "$TEMP_CONTENT"
        echo "$ZMOD_LINE"
    fi
} | sed 's/$/\r/' > "$FINAL_TEMP"

# 8. Calculate MD5 of the actual FINAL bytes
if command -v md5sum >/dev/null; then
    MD5_HASH=$(md5sum "$FINAL_TEMP" | awk '{print $1}')
else
    MD5_HASH=$(md5 -q "$FINAL_TEMP")
fi

# 9. Prepend the MD5 and write to the original file
# We add \r to the MD5 line too to keep the whole file consistent
echo -e "; MD5:${MD5_HASH}\r" > "$FILE_PATH"
cat "$FINAL_TEMP" >> "$FILE_PATH"

# Cleanup
rm "$TEMP_CONTENT" "$FINAL_TEMP"