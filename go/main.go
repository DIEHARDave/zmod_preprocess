// (C) Namida Verasche aka ninjamida
// (C) ghzserg https://zmod.link
// MD5 aspects copied (with changes) from addMD5.py

package main

import (
	"bufio"
	"crypto/md5"
	"encoding/json"
	"flag"
	"fmt"
	"math"
	"os"
	"slices"
	"strconv"
	"strings"
)

func main() {
	// Путь к файлу остаётся позиционным, ключи необязательные. Слайсер
	// дописывает путь последним, поэтому ключи всегда идут до него.
	toleranceFlag := flag.Float64("simplify-objects", 0.2,
		"outline tolerance in mm; 0 leaves the bounding rectangle")
	noSimplify := flag.Bool("no-simplify-objects", false, "keep the full outline")
	noLayout := flag.Bool("no-flashforge-layout", false,
		"leave the metadata and config at the end of the file")
	primeTower := flag.Bool("exclude-prime-tower", false,
		"make the prime tower an object that can be cancelled")
	flag.Usage = func() {
		fmt.Fprintln(os.Stderr, "Usage: addColorAndMD5 [-simplify-objects=tolerance_mm] [-no-simplify-objects] [-no-flashforge-layout] [-exclude-prime-tower] <file_path>")
		flag.PrintDefaults()
	}
	flag.Parse()

	tolerance := *toleranceFlag
	if tolerance < 0 {
		fmt.Fprintf(os.Stderr, "Bad tolerance: %v\n", tolerance)
		os.Exit(1)
	}
	simplify := !*noSimplify
	filePath := flag.Arg(0)
	if filePath == "" {
		flag.Usage()
		os.Exit(1)
	}

	// Чтение файла построчно
	var lines []string
	file, err := os.Open(filePath)
	if err != nil {
		fmt.Fprintf(os.Stderr, "Error reading file: %v\n", err)
		os.Exit(1)
	}
	defer file.Close()

	scanner := bufio.NewScanner(file)
	for scanner.Scan() {
		lines = append(lines, scanner.Text())
	}
	if err := scanner.Err(); err != nil {
		fmt.Fprintf(os.Stderr, "Error reading file: %v\n", err)
		os.Exit(1)
	}

	// Удаляем первую строку, если она содержит '; MD5' (case-insensitive)
	if len(lines) > 0 && strings.HasPrefix(strings.ToLower(strings.TrimSpace(lines[0])), "; md5") {
		lines = lines[1:]
	}

	if !*noLayout {
		lines = flashforgeLayout(lines)
	}

	if *primeTower {
		lines = excludePrimeTower(lines)
	}

	// Переменные для сбора данных
	// Индексы в порядке первого появления, как в Python-версии
	var colorIndexes []int
	highestResultColor := -1
	var filamentColorLine, filamentTypeLine string
	headerEndLine := -1
	removeExistingLine := -1
	foundHeaderEndLine := false
	foundExistingLine := false

	// Парсим содержимое
	for i, lineRaw := range lines {
		if simplify && strings.Contains(lineRaw, "EXCLUDE_OBJECT_DEFINE") {
			if simplified, ok := simplifyPolygon(lineRaw, tolerance); ok {
				lines[i] = simplified
				lineRaw = simplified
			}
		}

		line := strings.ToLower(strings.TrimSpace(lineRaw))

		if !foundHeaderEndLine {
			headerEndLine = i
		}
		if !foundExistingLine {
			removeExistingLine = i
		}

		if line == "" {
			continue
		}

		// Поиск команд вида T0, T1 и т.д.
		if strings.HasPrefix(line, "t") {
		    // Делим строку на части до комментария
		    parts := strings.SplitN(line, ";", 2)
		    mainPart := parts[0]

		    // Делим на части до пробела или других символов
		    mainParts := strings.SplitN(mainPart, " ", 2)
		    toolCommand := strings.TrimSpace(mainParts[0])

		    // Проверяем, что это действительно команда T с числом
		    if len(toolCommand) > 1 && toolCommand[0] == 't' {
		        if idx, err := strconv.Atoi(toolCommand[1:]); err == nil {
		            if !slices.Contains(colorIndexes, idx) {
		                colorIndexes = append(colorIndexes, idx)
		            }
		            if idx > highestResultColor {
		                highestResultColor = idx
		            }
		        }
		    }
		}

		// Извлечение данных о цвете и типе филамента
		if strings.HasPrefix(line, "; filament_colour =") {
			parts := strings.SplitN(line, "=", 2)
			if len(parts) > 1 {
				filamentColorLine = strings.TrimSpace(parts[1])
			}
		} else if strings.HasPrefix(line, "; filament_type =") {
			parts := strings.SplitN(line, "=", 2)
			if len(parts) > 1 {
				filamentTypeLine = strings.TrimSpace(parts[1])
			}
		} else if strings.HasPrefix(line, "; zmod_color_data =") {
			foundExistingLine = true
		} else if strings.HasPrefix(line, "; header_block_end") {
			foundHeaderEndLine = true
		}
	}

	if len(colorIndexes) == 0 {
		colorIndexes = []int{0}
		highestResultColor = 0
	}

	// Парсим цвета и типы филамента
	filamentColors := strings.Split(filamentColorLine, ";")
	filamentTypes := strings.Split(filamentTypeLine, ";")

	if len(filamentColors) > 0 && filamentColors[0] == "" {
		filamentColors = []string{}
	}
	if len(filamentTypes) > 0 && filamentTypes[0] == "" {
		filamentTypes = []string{}
	}

	// Дополняем массивы до нужной длины
	for len(filamentColors) <= highestResultColor {
		filamentColors = append(filamentColors, "")
	}
	for len(filamentTypes) <= highestResultColor {
		filamentTypes = append(filamentTypes, "")
	}

	// Формируем строку данных БЕЗ завершающего \r\n
	toolIndexesStr := make([]string, len(colorIndexes))
	for i, idx := range colorIndexes {
		toolIndexesStr[i] = strconv.Itoa(idx)
	}
	filamentColorStr := strings.Join(filamentColors, ",")
	filamentTypeStr := strings.Join(filamentTypes, ",")

	colorDataLine := fmt.Sprintf("; zmod_color_data = %s|%s|%s",
		strings.Join(toolIndexesStr, ","),
		filamentColorStr,
		filamentTypeStr)

	// Вставка/замена строки с цветовыми данными
	if !foundHeaderEndLine {
		headerEndLine = 0
	}

	// Удаляем существующую строку, если найдена. Удаление идёт до вставки, поэтому
	// строка выше header_block_end сдвигает место вставки на одну вверх.
	if foundExistingLine {
		if removeExistingLine < headerEndLine {
			headerEndLine--
		}
		lines = append(lines[:removeExistingLine], lines[removeExistingLine+1:]...)
	}

	// Вставляем новую строку перед header_block_end
	lines = append(lines[:headerEndLine], append([]string{colorDataLine}, lines[headerEndLine:]...)...)

	// Формируем окончательное содержимое с \r\n как разделителем (стандарт для G-code)
	finalContent := strings.Join(lines, "\n") + "\n"
	finalContentBytes := []byte(finalContent)

	// Вычисляем MD5
	hash := md5.Sum(finalContentBytes)
	md5Line := fmt.Sprintf("; MD5:%x\n", hash)

	// Записываем результат
	output := md5Line + finalContent
	if err := os.WriteFile(filePath, []byte(output), 0644); err != nil {
		fmt.Fprintf(os.Stderr, "Error writing file: %v\n", err)
		os.Exit(1)
	}
}

// Строки, из которых штатная прошивка FlashForge и её HTTP API берут время печати,
// расход филамента и число слоёв. Orca пишет их в конец файла, а прошивка читает
// только начало, поэтому экран не показывает ни времени, ни расхода.
var metadataPrefixes = []string{
	"; filament used [mm]", "; filament used [cm3]", "; filament used [g]",
	"; filament cost", "; total filament used [g]", "; total filament cost",
	"; total layers count", "; estimated printing time (normal mode)",
	"; estimated first layer printing time (normal mode)",
}

// flashforgeLayout переставляет файл так, как его пишет сборка Orca от самой
// FlashForge (по мотивам GhostTypes/orca2flashforge): заголовок, метаданные,
// конфиг, миниатюры, затем G-код. Метаданные внутри исполняемого блока остаются
// на месте — они относятся к конечному G-коду. Файл без блока заголовка не от
// Orca и возвращается как есть.
func flashforgeLayout(lines []string) []string {
	var header, metadata, config, thumbs, rest []string
	var target *[]string
	end := ""
	for _, line := range lines {
		s := strings.TrimSpace(line)
		if target == nil {
			switch s {
			case "; HEADER_BLOCK_START":
				target, end = &header, "; HEADER_BLOCK_END"
			case "; CONFIG_BLOCK_START":
				target, end = &config, "; CONFIG_BLOCK_END"
			case "; THUMBNAIL_BLOCK_START":
				target, end = &thumbs, "; THUMBNAIL_BLOCK_END"
				if len(thumbs) > 0 { // второй блок миниатюр
					thumbs = append(thumbs, "")
				}
			case "; EXECUTABLE_BLOCK_START":
				target, end = &rest, "; EXECUTABLE_BLOCK_END"
			default:
				if slices.ContainsFunc(metadataPrefixes, func(p string) bool { return strings.HasPrefix(s, p) }) {
					metadata = append(metadata, line)
				} else {
					rest = append(rest, line)
				}
				continue
			}
		}
		*target = append(*target, line)
		if s == end {
			target = nil
		}
	}

	if len(header) == 0 {
		return lines
	}
	for len(rest) > 0 && strings.TrimSpace(rest[0]) == "" {
		rest = rest[1:]
	}
	for len(rest) > 0 && strings.TrimSpace(rest[len(rest)-1]) == "" {
		rest = rest[:len(rest)-1]
	}
	var out []string
	for _, part := range [][]string{header, metadata, config, thumbs} {
		if len(part) > 0 {
			out = append(append(out, part...), "")
		}
	}
	return append(out, rest...)
}

type point struct{ x, y float64 }

// Праймтауэр как отменяемый объект

const towerName = "PRIME_TOWER"

// Команды, которые сами голову не двигают. Всё остальное — смена инструмента,
// макрос — остаётся вне отменяемого участка: Klipper выбрасывает любое движение,
// пока текущий объект отменён, в том числе движения макросов.
var towerSafe = map[string]bool{
	"G0": true, "G1": true, "G2": true, "G3": true, "G4": true, "G17": true,
	"G18": true, "G19": true, "G90": true, "G91": true, "G92": true,
	"M73": true, "M82": true, "M83": true, "M106": true, "M107": true,
	"M204": true, "M220": true, "M221": true, "SET_VELOCITY_LIMIT": true,
}

// Насколько за напечатанной башней может закончиться движение, чтобы всё ещё
// считаться движением на неё: перед вытиранием Orca ставит сопло у самого края.
const towerMargin = 2.0

// towerMarker возвращает "open", если строка начинает G-код башни, "close",
// если начинает что-то другое, и "" — если ничего не меняет.
func towerMarker(s, cmd string) string {
	if rest, ok := strings.CutPrefix(s, ";TYPE:"); ok {
		if rest == "Prime tower" || rest == "Wipe tower" {
			return "open"
		}
		return "close"
	}
	switch s {
	case "; CP TOOLCHANGE START", "; WIPE_TOWER_START", "; WIPE_TOWER_BRIM_START":
		return "open"
	}
	for _, p := range []string{"; printing object", ";LAYER_CHANGE", "; EXECUTABLE_BLOCK_END"} {
		if strings.HasPrefix(s, p) {
			return "close"
		}
	}
	if cmd == "EXCLUDE_OBJECT_START" || cmd == "EXCLUDE_OBJECT_END" {
		return "close"
	}
	return ""
}

// objectName: "EXCLUDE_OBJECT_START NAME=part_1" -> "part_1"
func objectName(code string) (string, bool) {
	words := strings.Fields(code)
	for _, w := range words[min(1, len(words)):] {
		if strings.HasPrefix(strings.ToUpper(w), "NAME=") {
			return w[5:], true
		}
	}
	return "", false
}

// towerLine — то, что towerScan узнаёт о строке: текст без пробелов по краям,
// команда, лежит ли строка в G-коде башни, куда приходит движение (hasPoint
// false, если оно не двигает по XY) и выдавливает ли оно на саму башню — по
// таким движениям берётся её контур.
type towerLine struct {
	s, code, cmd string
	tower        bool
	pt           point
	hasPoint     bool
	onTower      bool
}

func towerScan(lines []string) []towerLine {
	var x, y, e float64
	absCoord, absExtrude := true, true // G90/G91 и M82/M83 раздельно, как в Klipper
	tower, inChange := false, false
	scan := make([]towerLine, len(lines))
	for i, line := range lines {
		s := strings.TrimSpace(line)
		code, _, _ := strings.Cut(s, ";")
		code = strings.TrimSpace(code)
		words := strings.Fields(code)
		cmd := ""
		if len(words) > 0 {
			cmd = strings.ToUpper(words[0])
		}
		switch towerMarker(s, cmd) {
		case "open":
			tower = true
			if s == "; CP TOOLCHANGE START" || s == "; WIPE_TOWER_START" {
				inChange = true
			}
		case "close":
			tower, inChange = false, false
		default:
			if s == "; CP TOOLCHANGE WIPE" {
				inChange = false
			}
		}

		params := map[string]float64{}
		switch cmd {
		case "G0", "G1", "G2", "G3", "G92":
			for _, w := range words[1:] {
				if v, err := strconv.ParseFloat(w[1:], 64); err == nil {
					params[strings.ToUpper(w[:1])] = v
				}
			}
		}
		l := towerLine{s: s, code: code, cmd: cmd, tower: tower}
		extruded := false
		switch cmd {
		case "G90":
			absCoord = true
		case "G91":
			absCoord = false
		case "M82":
			absExtrude = true
		case "M83":
			absExtrude = false
		case "G92":
			if v, ok := params["X"]; ok {
				x = v
			}
			if v, ok := params["Y"]; ok {
				y = v
			}
			if v, ok := params["E"]; ok {
				e = v
			}
		case "G0", "G1", "G2", "G3":
			px, hasX := params["X"]
			py, hasY := params["Y"]
			if hasX || hasY {
				if absCoord {
					if hasX {
						x = px
					}
					if hasY {
						y = py
					}
				} else {
					x += px
					y += py
				}
				l.pt, l.hasPoint = point{x, y}, true
			}
			if v, ok := params["E"]; ok {
				delta := v
				if absCoord && absExtrude {
					delta = v - e
				}
				e += delta
				extruded = delta > 0
			}
		}
		l.onTower = tower && !inChange && extruded && l.hasPoint
		scan[i] = l
	}
	return scan
}

// excludePrimeTower оборачивает праймтауэр в EXCLUDE_OBJECT_START/END, чтобы его
// можно было отменить. Orca печатает башню вне всякого объекта, и Klipper не
// может пропустить её, когда она упала. Оборачиваются только движения на башню:
// смена инструмента посреди неё, а также переезды и ретракты вокруг остаются
// снаружи, так что и при отменённой башне инструменты меняются. Блок модели,
// который Orca оставляет открытым поверх башни, закрывается перед ней, поэтому
// отмена модели тоже не пропускает смену инструмента.
func excludePrimeTower(lines []string) []string {
	for _, line := range lines {
		if strings.Contains(strings.ToUpper(line), "NAME="+towerName) {
			return lines // уже обработан
		}
	}

	scan := towerScan(lines)
	x0, y0 := math.Inf(1), math.Inf(1)
	x1, y1 := math.Inf(-1), math.Inf(-1)
	lastDefine := -1
	for i, l := range scan {
		if l.cmd == "EXCLUDE_OBJECT_DEFINE" {
			lastDefine = i
		}
		if l.onTower {
			x0, y0 = math.Min(x0, l.pt.x), math.Min(y0, l.pt.y)
			x1, y1 = math.Max(x1, l.pt.x), math.Max(y1, l.pt.y)
		}
	}
	if x0 > x1 {
		return lines // башни нет
	}

	onTowerArea := func(p point) bool {
		return x0-towerMargin <= p.x && p.x <= x1+towerMargin &&
			y0-towerMargin <= p.y && p.y <= y1+towerMargin
	}
	unsafe := func(l towerLine) bool {
		return l.cmd != "" && !towerSafe[l.cmd]
	}

	// После смены слоя Orca переезжает на башню ещё до её первой метки. Идём
	// назад от начала G-кода башни: движения, которые кончаются на башне, тоже
	// её; первое, что кончается в другом месте, небезопасная команда или начало
	// другого G-кода останавливают проход.
	tower := make([]bool, len(scan))
	for i, l := range scan {
		tower[i] = l.tower
	}
	for i := 1; i < len(scan); i++ {
		if !tower[i] || tower[i-1] {
			continue
		}
		start := -1
		for j := i - 1; j >= 0; j-- {
			l := scan[j]
			if towerMarker(l.s, l.cmd) != "" || unsafe(l) {
				break
			}
			if l.hasPoint {
				if !onTowerArea(l.pt) {
					break
				}
				start = j
			}
		}
		if start >= 0 {
			for k := start; k < i; k++ {
				tower[k] = true
			}
		}
	}

	// Уходя с башни, Orca может написать "; printing object", запоздалый
	// EXCLUDE_OBJECT_END модели и следующий START раньше ретракта, вытирания и
	// подъёма, которые ещё кончаются на башне. Эти движения тоже её, а строки
	// модели ждут, пока голова с неё уйдёт.
	deferred := map[int]bool{}
	for i := 1; i < len(scan); i++ {
		if tower[i] || !tower[i-1] {
			continue
		}
		end := -1
		var held []int
		for j := i; j < len(scan); j++ {
			l := scan[j]
			if l.cmd == "EXCLUDE_OBJECT_START" || l.cmd == "EXCLUDE_OBJECT_END" {
				held = append(held, j)
				continue
			}
			if strings.HasPrefix(l.s, "; printing object") {
				continue
			}
			if towerMarker(l.s, l.cmd) != "" || unsafe(l) {
				break
			}
			if l.hasPoint {
				if !onTowerArea(l.pt) {
					break
				}
				end = j
			}
		}
		if end >= 0 {
			for k := i; k <= end; k++ {
				tower[k] = true
			}
			for _, j := range held {
				if j < end {
					deferred[j] = true
				}
			}
		}
	}

	defineAt := slices.Index(tower, true)
	if lastDefine >= 0 {
		defineAt = lastDefine + 1
	}
	define := fmt.Sprintf("EXCLUDE_OBJECT_DEFINE NAME=%s CENTER=%.3f,%.3f "+
		"POLYGON=[[%.3f,%.3f],[%.3f,%.3f],[%.3f,%.3f],[%.3f,%.3f]]",
		towerName, (x0+x1)/2, (y0+y1)/2, x0, y0, x1, y0, x1, y1, x0, y1)

	var out []string
	excluding, wasTower := false, false
	// Блок модели, который Orca ещё не закрыла, и закрытый здесь, чей
	// собственный END выбрасывается
	openModel, endedModel := "", ""
	hasOpen, hasEnded := false, false
	var waiting []int // строки модели, ждущие, пока голова уйдёт с башни

	modelLine := func(i int) {
		l := scan[i]
		switch l.cmd {
		case "EXCLUDE_OBJECT_START":
			openModel, hasOpen = objectName(l.code)
			hasEnded = false
		case "EXCLUDE_OBJECT_END":
			name, named := objectName(l.code)
			if !hasOpen && hasEnded && (!named || strings.EqualFold(name, endedModel)) {
				hasEnded = false
				return // уже закрыт перед башней
			}
			hasOpen = false
		}
		out = append(out, lines[i])
	}

	for i, l := range scan {
		inTower := tower[i]
		if i == defineAt {
			out = append(out, define)
		}
		if deferred[i] {
			waiting = append(waiting, i)
			continue
		}

		exclude := excluding && inTower
		if inTower && l.cmd != "" {
			switch {
			case !towerSafe[l.cmd]:
				exclude = false
			case l.hasPoint:
				exclude = onTowerArea(l.pt)
			default:
				exclude = excluding // смена Z, E или скорости остаётся, где была
			}
		}

		if excluding && !exclude {
			out = append(out, "EXCLUDE_OBJECT_END NAME="+towerName)
			excluding = false
		}
		if len(waiting) > 0 && !inTower {
			for _, j := range waiting {
				modelLine(j)
			}
			waiting = nil
		}
		if inTower && !wasTower && hasOpen {
			out = append(out, "EXCLUDE_OBJECT_END NAME="+openModel)
			endedModel, hasEnded, hasOpen = openModel, true, false
		}
		if exclude && !excluding {
			out = append(out, "EXCLUDE_OBJECT_START NAME="+towerName)
			excluding = true
		}
		wasTower = inTower
		modelLine(i)
	}

	if excluding {
		out = append(out, "EXCLUDE_OBJECT_END NAME="+towerName)
	}
	return out
}

// simplifyPolygon прореживает контур детали в EXCLUDE_OBJECT_DEFINE. Слайсер пишет
// контур первого слоя целиком, и на плите из полусотни мелких деталей набирается
// больше десяти тысяч точек — их разбор подвешивает Klipper. Отмена детали идёт по
// имени и центру, а KAMP и LINE_PURGE берут из полигона только габарит, поэтому он
// сохраняется точно при любом допуске.
func simplifyPolygon(line string, tolerance float64) (string, bool) {
	start := strings.Index(line, "POLYGON=")
	if start < 0 {
		return line, false
	}
	start += len("POLYGON=")

	// Значение — обычный JSON, а декодер сам сообщает, где оно кончилось: дальше
	// в строке идёт остаток команды. Всё, что не разобралось, оставляем как есть:
	// нетронутый контур лучше собранного из неверно прочитанных точек.
	dec := json.NewDecoder(strings.NewReader(line[start:]))
	var raw [][]float64
	if err := dec.Decode(&raw); err != nil || len(raw) < 5 {
		return line, false
	}
	end := start + int(dec.InputOffset())

	pts := make([]point, 0, len(raw))
	for _, pair := range raw {
		if len(pair) != 2 {
			return line, false
		}
		pts = append(pts, point{pair[0], pair[1]})
	}

	simple := simplifyRing(pts, tolerance)
	if len(simple) >= len(pts) {
		return line, false
	}

	var b strings.Builder
	b.WriteByte('[')
	for i, p := range simple {
		if i > 0 {
			b.WriteByte(',')
		}
		fmt.Fprintf(&b, "[%s,%s]",
			strconv.FormatFloat(p.x, 'f', -1, 64), strconv.FormatFloat(p.y, 'f', -1, 64))
	}
	b.WriteByte(']')
	return line[:start] + b.String() + line[end:], true
}

// simplifyRing прореживает замкнутый контур методом Дугласа-Пекера. Крайние по осям
// точки объявлены неудаляемыми, поэтому габарит не меняется. Нулевой допуск даёт
// сам габаритный прямоугольник.
func simplifyRing(pts []point, tolerance float64) []point {
	minX, maxX, minY, maxY := 0, 0, 0, 0
	for i, p := range pts {
		if p.x < pts[minX].x {
			minX = i
		}
		if p.x > pts[maxX].x {
			maxX = i
		}
		if p.y < pts[minY].y {
			minY = i
		}
		if p.y > pts[maxY].y {
			maxY = i
		}
	}
	if tolerance <= 0 {
		x0, y0, x1, y1 := pts[minX].x, pts[minY].y, pts[maxX].x, pts[maxY].y
		return []point{{x0, y0}, {x1, y0}, {x1, y1}, {x0, y1}}
	}

	anchors := []int{minX, maxX, minY, maxY}
	slices.Sort(anchors)
	anchors = slices.Compact(anchors)
	if len(anchors) < 2 {
		return pts
	}

	var out []point
	for i, a := range anchors {
		b := anchors[(i+1)%len(anchors)]
		var arc []point
		if b > a {
			arc = pts[a : b+1]
		} else {
			arc = append(slices.Clone(pts[a:]), pts[:b+1]...) // последняя дуга через начало
		}
		kept := douglasPeucker(arc, tolerance)
		out = append(out, kept[:len(kept)-1]...) // конец дуги — начало следующей
	}
	return out
}

// douglasPeucker оставляет из дуги те точки, что отходят от хорды дальше допуска.
// Концы дуги сохраняются всегда.
func douglasPeucker(pts []point, tolerance float64) []point {
	if len(pts) < 3 {
		return slices.Clone(pts)
	}
	a, b := pts[0], pts[len(pts)-1]
	dx, dy := b.x-a.x, b.y-a.y
	chord := math.Hypot(dx, dy)
	dist := func(p point) float64 {
		if chord == 0 {
			return math.Hypot(p.x-a.x, p.y-a.y)
		}
		return math.Abs(dx*(a.y-p.y)-dy*(a.x-p.x)) / chord
	}

	worst, at := 0.0, 0
	for i := 1; i < len(pts)-1; i++ {
		if d := dist(pts[i]); d > worst {
			worst, at = d, i
		}
	}
	if worst <= tolerance {
		return []point{a, b}
	}
	head := douglasPeucker(pts[:at+1], tolerance)
	return append(head[:len(head)-1], douglasPeucker(pts[at:], tolerance)...)
}
