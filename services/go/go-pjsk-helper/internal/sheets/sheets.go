package sheets

import (
	"context"
	"encoding/csv"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"
	"unicode"

	"github.com/kazuhira/go-pjsk-helper/internal/masterdata"
	"github.com/kazuhira/go-pjsk-helper/internal/shared"
)

const (
	defaultPrimary = "https://docs.google.com/spreadsheets/d/1Yv3GXnCIgEIbHL72EuZ-d5q_l-auPgddWi4Efa14jq0/export?format=csv&gid=182216"
	defaultMaster  = "https://docs.google.com/spreadsheets/d/1rtkwNcfqQFoe8wAtD8tOVtm-u7SRGNUeX6faNi51tQI/export?format=csv&gid=1631453602"
	defaultAppend  = "https://docs.google.com/spreadsheets/d/1rtkwNcfqQFoe8wAtD8tOVtm-u7SRGNUeX6faNi51tQI/export?format=csv&gid=1826906157"
	defaultB30     = "https://pjskb30.app/api/charts"
)

type Syncer struct {
	cfg     masterdata.Config
	dataDir string
	client  *http.Client
	primary string
	master  string
	append  string
	b30     string
}

func NewSyncer(cfg masterdata.Config, dataDir string) *Syncer {
	primary := os.Getenv("PJSK_DIFFICULTY_SHEET_URL")
	if primary == "" {
		primary = defaultPrimary
	}
	master := os.Getenv("PJSK_MASTER_DIFFICULTY_SHEET_URL")
	if master == "" {
		master = defaultMaster
	}
	appendURL := os.Getenv("PJSK_APPEND_DIFFICULTY_SHEET_URL")
	if appendURL == "" {
		appendURL = defaultAppend
	}
	b30URL := os.Getenv("PJSK_B30_CHARTS_URL")
	if b30URL == "" {
		b30URL = defaultB30
	} else if strings.EqualFold(b30URL, "off") || strings.EqualFold(b30URL, "none") {
		b30URL = ""
	}
	return &Syncer{
		cfg:     cfg,
		dataDir: dataDir,
		client:  &http.Client{Timeout: 45 * time.Second},
		primary: primary,
		master:  master,
		append:  appendURL,
		b30:     b30URL,
	}
}

func (s *Syncer) Run(ctx context.Context, interval time.Duration) {
	if interval <= 0 {
		interval = 24 * time.Hour
	}
	retryDelay := time.Minute
	if interval < retryDelay {
		retryDelay = interval
	}
	for {
		next := interval
		changed, err := s.Sync(ctx)
		if err != nil {
			log.Printf("[sheets] 同步定数表失败，%s 后重试: %v", retryDelay, err)
			next = retryDelay
		} else if changed {
			log.Printf("[sheets] 定数表已更新 constants.csv")
		}
		timer := time.NewTimer(next)
		select {
		case <-ctx.Done():
			timer.Stop()
			return
		case <-timer.C:
		}
	}
}

func (s *Syncer) Sync(ctx context.Context) (bool, error) {
	primaryRaw, err := s.fetchRetry(ctx, s.primary, nil)
	if err != nil {
		return false, err
	}
	primaryRows := parsePrimary(primaryRaw)
	if len(primaryRows) == 0 {
		return false, fmt.Errorf("primary sheet contains no constants")
	}

	var merged []constantRow
	// 1) pjskb30 作为基础定数源，重点补全全量 EXPERT/HARD 及腐食表未覆盖的新曲/限定曲
	if s.b30 != "" {
		if b30Rows := s.syncB30Charts(ctx); len(b30Rows) > 0 {
			merged = mergeOverrides(merged, b30Rows)
		}
	}
	// 2) 腐食 難易度表(MAS/APD) 覆盖对应 MASTER/APPEND 定数，保持原有日系标尺
	if s.master != "" {
		raw, err := s.fetchRetry(ctx, s.master, nil)
		if err != nil {
			return false, fmt.Errorf("fetch master sheet: %w", err)
		}
		masterRows := parseDifficultySheet(raw, "master", s.dataDir)
		if len(masterRows) == 0 {
			return false, fmt.Errorf("master sheet contains no constants")
		}
		merged = mergeOverrides(merged, masterRows)
	}
	if s.append != "" {
		raw, err := s.fetchRetry(ctx, s.append, nil)
		if err != nil {
			return false, fmt.Errorf("fetch append sheet: %w", err)
		}
		appendRows := parseDifficultySheet(raw, "append", s.dataDir)
		if len(appendRows) == 0 {
			return false, fmt.Errorf("append sheet contains no constants")
		}
		merged = mergeOverrides(merged, appendRows)
	}

	// 3) Constant Overrides 表明确最高优先覆盖（含纠偏与新曲补充）
	rows := mergeOverrides(merged, primaryRows)
	rows = fillMissingMaster(rows, filepath.Join(s.dataDir, "ondemand", "jp", "musicDifficulties.json"))
	path := filepath.Join(s.dataDir, "ondemand", "jp", "realtime", "constants.csv")
	data := encodeRows(rows)
	if old, e := os.ReadFile(path); e == nil && string(old) == string(data) {
		return false, nil
	}
	if err := shared.WriteAtomic(path, data); err != nil {
		return false, err
	}
	return true, nil
}

func (s *Syncer) syncB30Charts(ctx context.Context) []constantRow {
	cachePath := filepath.Join(s.dataDir, "ondemand", "jp", "realtime", "pjskb30_charts.json")
	headers := map[string]string{
		"User-Agent": "Mozilla/5.0",
		"Accept":     "application/json",
	}
	raw, err := s.fetchRetry(ctx, s.b30, headers)
	if err == nil {
		if rows := parseB30Charts(raw); len(rows) > 0 {
			_ = shared.WriteAtomic(cachePath, raw)
			return rows
		}
		err = fmt.Errorf("pjskb30 response contains no constants")
	}
	if cached, readErr := os.ReadFile(cachePath); readErr == nil {
		if rows := parseB30Charts(cached); len(rows) > 0 {
			log.Printf("[sheets] 拉取 pjskb30 失败，回退使用本地缓存: %v", err)
			return rows
		}
	}
	log.Printf("[sheets] 拉取 pjskb30 失败（跳过本次 EX 补充）: %v", err)
	return nil
}

func parseB30Charts(raw []byte) []constantRow {
	var payload struct {
		Charts []struct {
			SongID     int      `json:"song_id"`
			Difficulty string   `json:"difficulty"`
			Constant   *float64 `json:"constant"`
		} `json:"charts"`
	}
	if json.Unmarshal(raw, &payload) != nil {
		return nil
	}
	out := make([]constantRow, 0, len(payload.Charts))
	for _, ch := range payload.Charts {
		diff := strings.ToLower(strings.TrimSpace(ch.Difficulty))
		if ch.SongID <= 0 || diff == "" || ch.Constant == nil || *ch.Constant <= 0 {
			continue
		}
		out = append(out, constantRow{ID: ch.SongID, Difficulty: diff, Value: *ch.Constant})
	}
	return out
}

func (s *Syncer) HandleRefresh(w http.ResponseWriter, r *http.Request) {
	changed, err := s.Sync(r.Context())
	if err != nil {
		http.Error(w, err.Error(), http.StatusBadGateway)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	_, _ = fmt.Fprintf(w, `{"ok":true,"changed":%v}\n`, changed)
}

func (s *Syncer) fetchRetry(ctx context.Context, endpoint string, headers map[string]string) ([]byte, error) {
	return shared.FetchRetry(ctx, s.client, endpoint, 8<<20, headers)
}

type constantRow struct {
	ID         int
	Difficulty string
	Value      float64
}

func parsePrimary(raw []byte) []constantRow {
	reader := csv.NewReader(strings.NewReader(string(raw)))
	reader.FieldsPerRecord = -1
	var out []constantRow
	constCol, diffCol, idCol := 2, 5, 6
	first := true
	for {
		row, err := reader.Read()
		if err == io.EOF {
			break
		}
		if err != nil {
			break
		}
		if first {
			first = false
			for i, col := range row {
				switch strings.ToLower(strings.TrimSpace(col)) {
				case "constant":
					constCol = i
				case "difficulty":
					diffCol = i
				case "song id":
					idCol = i
				}
			}
			continue
		}
		if len(row) <= constCol || len(row) <= diffCol || len(row) <= idCol {
			continue
		}
		value, e1 := strconv.ParseFloat(strings.TrimSpace(row[constCol]), 64)
		id, e2 := strconv.Atoi(strings.TrimSpace(row[idCol]))
		diff := strings.ToLower(strings.TrimSpace(row[diffCol]))
		if e1 != nil || e2 != nil || diff == "" {
			continue
		}
		out = append(out, constantRow{ID: id, Difficulty: diff, Value: value})
	}
	return out
}

type musicCandidate struct {
	id        int
	norm      string
	runeCount int
}

func parseDifficultySheet(raw []byte, difficulty string, dataDir string) []constantRow {
	candidates := loadMusicCandidates(dataDir, difficulty)
	if len(candidates) == 0 {
		return nil
	}
	exactMap := make(map[string]int, len(candidates))
	for _, cand := range candidates {
		if _, exists := exactMap[cand.norm]; !exists {
			exactMap[cand.norm] = cand.id
		}
	}

	reader := csv.NewReader(strings.NewReader(string(raw)))
	reader.FieldsPerRecord = -1
	titleCol, constCol := 2, 7
	checkCheckboxCol := false
	first := true
	var out []constantRow
	for {
		row, err := reader.Read()
		if err == io.EOF {
			break
		}
		if err != nil {
			break
		}
		if first {
			first = false
			foundTitle, foundConst := -1, -1
			for i, col := range row {
				trimmed := strings.TrimSpace(col)
				if strings.HasPrefix(trimmed, "曲名") && foundTitle < 0 {
					foundTitle = i
				} else if strings.Contains(trimmed, "定数") && foundConst < 0 {
					foundConst = i
				}
			}
			if foundTitle >= 0 && foundConst >= 0 {
				titleCol = foundTitle
				constCol = foundConst
				checkCheckboxCol = titleCol+1 < constCol
				continue
			}
			// 兼容旧版 gviz range=C2:H 无表头导出格式
			if len(row) == 6 {
				titleCol = 0
				constCol = 5
			}
		}
		if checkCheckboxCol {
			checkCheckboxCol = false
			if len(row) > titleCol+1 {
				v := strings.ToUpper(strings.TrimSpace(row[titleCol]))
				if v == "FALSE" || v == "TRUE" {
					// B1:C1 合并表头导致“曲名”落在复选框列，下一列才是曲名
					titleCol++
				}
			}
		}
		if len(row) <= titleCol || len(row) <= constCol {
			continue
		}
		value := firstNumber(row[constCol])
		if value == 0 {
			continue
		}
		name := normalize(row[titleCol])
		if name == "" {
			continue
		}
		if id, ok := exactMap[name]; ok {
			out = append(out, constantRow{ID: id, Difficulty: difficulty, Value: value})
			continue
		}
		nameRunes := float64(len([]rune(name)))
		best, score := 0, 0.0
		for _, cand := range candidates {
			var v float64
			if cand.runeCount >= 3 && strings.Contains(name, cand.norm) {
				v = 0.9 + 0.1*(float64(cand.runeCount)/nameRunes)
			} else {
				v = similarity(name, cand.norm)
			}
			if v > score {
				best, score = cand.id, v
			}
		}
		if best != 0 && score >= 0.92 {
			out = append(out, constantRow{ID: best, Difficulty: difficulty, Value: value})
		}
	}
	return out
}

func fillMissingMaster(rows []constantRow, path string) []constantRow {
	raw, err := os.ReadFile(path)
	if err != nil {
		return rows
	}
	var items []map[string]any
	if json.Unmarshal(raw, &items) != nil {
		return rows
	}
	seen := make(map[string]bool, len(rows))
	for _, row := range rows {
		seen[key(row)] = true
	}
	out := append([]constantRow(nil), rows...)
	for _, item := range items {
		id, ok := masterdata.IntField(item, "musicId")
		level, levelOK := numberValue(item["playLevel"])
		if !ok || !levelOK || strings.ToLower(fmt.Sprint(item["musicDifficulty"])) != "master" {
			continue
		}
		row := constantRow{ID: int(id), Difficulty: "master", Value: level}
		if !seen[key(row)] {
			out = append(out, row)
			seen[key(row)] = true
		}
	}
	return out
}

func numberValue(value any) (float64, bool) {
	return shared.NumberValue(value)
}

func mergeOverrides(base, overrides []constantRow) []constantRow {
	m := make(map[string]constantRow, len(base)+len(overrides))
	for _, row := range base {
		m[key(row)] = row
	}
	for _, row := range overrides {
		m[key(row)] = row
	}
	out := make([]constantRow, 0, len(m))
	for _, row := range m {
		out = append(out, row)
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].ID != out[j].ID {
			return out[i].ID < out[j].ID
		}
		return out[i].Difficulty < out[j].Difficulty
	})
	return out
}

func encodeRows(rows []constantRow) []byte {
	sort.Slice(rows, func(i, j int) bool {
		if rows[i].ID != rows[j].ID {
			return rows[i].ID < rows[j].ID
		}
		return rows[i].Difficulty < rows[j].Difficulty
	})
	var b strings.Builder
	w := csv.NewWriter(&b)
	_ = w.Write([]string{"id", "difficulty", "constant"})
	for _, row := range rows {
		_ = w.Write([]string{strconv.Itoa(row.ID), row.Difficulty, strconv.FormatFloat(row.Value, 'f', -1, 64)})
	}
	w.Flush()
	return []byte(b.String())
}

var firstNumberRe = regexp.MustCompile(`\d+(?:\.\d+)?`)

func key(row constantRow) string { return strconv.Itoa(row.ID) + ":" + row.Difficulty }
func firstNumber(s string) float64 {
	m := firstNumberRe.FindString(s)
	if m == "" {
		return 0
	}
	v, _ := strconv.ParseFloat(m, 64)
	return v
}

// normalize 折叠全角 ASCII（如「１」→「1」）并仅保留小写字母和数字用于曲名精确比对
func normalize(s string) string {
	var b strings.Builder
	for _, r := range s {
		if r >= 0xFF01 && r <= 0xFF5E {
			r -= 0xFEE0
		} else if r == 0x3000 {
			r = ' '
		}
		r = unicode.ToLower(r)
		if unicode.IsLetter(r) || unicode.IsDigit(r) {
			b.WriteRune(r)
		}
	}
	return b.String()
}

// similarity 计算有序 Levenshtein 相似度，避免无序字符集把不同短曲名误判为高相似
func similarity(a, b string) float64 {
	if a == b {
		return 1
	}
	ra, rb := []rune(a), []rune(b)
	la, lb := len(ra), len(rb)
	if la == 0 || lb == 0 {
		return 0
	}
	prev := make([]int, lb+1)
	curr := make([]int, lb+1)
	for j := 0; j <= lb; j++ {
		prev[j] = j
	}
	for i := 1; i <= la; i++ {
		curr[0] = i
		for j := 1; j <= lb; j++ {
			cost := 1
			if ra[i-1] == rb[j-1] {
				cost = 0
			}
			del := prev[j] + 1
			ins := curr[j-1] + 1
			sub := prev[j-1] + cost
			best := del
			if ins < best {
				best = ins
			}
			if sub < best {
				best = sub
			}
			curr[j] = best
		}
		prev, curr = curr, prev
	}
	maxLen := la
	if lb > maxLen {
		maxLen = lb
	}
	return 1.0 - float64(prev[lb])/float64(maxLen)
}

func loadMusicCandidates(dataDir, difficulty string) []musicCandidate {
	musicsRaw, err := os.ReadFile(filepath.Join(dataDir, "ondemand", "jp", "musics.json"))
	if err != nil {
		return nil
	}
	var list []map[string]any
	if json.Unmarshal(musicsRaw, &list) != nil {
		return nil
	}
	eligible := loadEligibleMusicIDs(filepath.Join(dataDir, "ondemand", "jp", "musicDifficulties.json"), difficulty)
	out := make([]musicCandidate, 0, len(list))
	for _, item := range list {
		id, ok := masterdata.IntField(item, "id")
		title, okTitle := item["title"].(string)
		if !ok || !okTitle {
			continue
		}
		if len(eligible) > 0 && !eligible[int(id)] {
			continue
		}
		n := normalize(title)
		if n == "" {
			continue
		}
		out = append(out, musicCandidate{id: int(id), norm: n, runeCount: len([]rune(n))})
	}
	sort.Slice(out, func(i, j int) bool { return out[i].id < out[j].id })
	return out
}

func loadEligibleMusicIDs(path, difficulty string) map[int]bool {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil
	}
	var items []map[string]any
	if json.Unmarshal(raw, &items) != nil {
		return nil
	}
	out := make(map[int]bool)
	for _, item := range items {
		id, ok := masterdata.IntField(item, "musicId")
		if ok && strings.EqualFold(fmt.Sprint(item["musicDifficulty"]), difficulty) {
			out[int(id)] = true
		}
	}
	return out
}
