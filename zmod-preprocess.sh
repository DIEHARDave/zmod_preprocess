#!/bin/bash

# The slicer appends the path last. Keys of the other versions this script
# has no use for (-simplify-objects) are ignored.
FILE_PATH=""
LAYOUT=1
for ARG in "$@"; do
    case "$ARG" in
        -no-flashforge-layout|--no-flashforge-layout) LAYOUT=0 ;;
        -*) ;;
        *) FILE_PATH="$ARG" ;;
    esac
done

if [[ -z "$FILE_PATH" || ! -f "$FILE_PATH" ]]; then
    echo "Usage: $0 [-no-flashforge-layout] <gcode_file>"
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