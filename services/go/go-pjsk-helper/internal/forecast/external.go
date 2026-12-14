package forecast

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/kazuhira/go-pjsk-helper/internal/shared"
	"gopkg.in/yaml.v3"
)

type SourceConfig struct {
	Enabled   bool
	Regions   map[string]bool
	URL       string
	EventsURL string
	LatestURL string
	Ranks     map[int]bool
}

func loadSourceConfig(settingsPath ...string) map[string]SourceConfig {
	cfg := map[string]SourceConfig{
		"33kit":   {Enabled: true, Regions: map[string]bool{"jp": true}, URL: "https://sekai-data.3-3.dev/predict.json"},
		"moe":     {Enabled: false, Regions: map[string]bool{"jp": true, "cn": true}, Ranks: rankSet([]int{50, 100, 200, 300, 400, 500, 1000, 2000, 3000, 4000, 5000, 10000})},
		"sekarun": {Enabled: true, Regions: map[string]bool{"jp": true, "tw": true}, URL: "https://jiiku831.github.io/{region}data/sekarun.js", Ranks: rankSet([]int{10, 30, 50, 100, 200, 300, 500, 1000, 2000, 3000, 5000, 10000, 50000, 100000})},
	}
	kit := cfg["33kit"]
	kit.Ranks = rankSet(ranks)
	cfg["33kit"] = kit
	if len(settingsPath) > 0 {
		if raw, err := os.ReadFile(settingsPath[0]); err == nil {
			var settings struct {
				Endpoints struct {
					Events string `yaml:"forecast_events_api_url"`
					Latest string `yaml:"forecast_latest_api_url"`
				} `yaml:"endpoints"`
			}
			if yaml.Unmarshal(raw, &settings) == nil && settings.Endpoints.Events != "" && settings.Endpoints.Latest != "" {
				item := cfg["moe"]
				item.Enabled = true
				item.EventsURL = settings.Endpoints.Events
				item.LatestURL = settings.Endpoints.Latest
				cfg["moe"] = item
			}
		}
	}
	if v := os.Getenv("PJSK_FORECAST_33KIT_URL"); v != "" {
		item := cfg["33kit"]
		item.URL = v
		cfg["33kit"] = item
	}
	if v := os.Getenv("PJSK_FORECAST_MOE_EVENTS_URL"); v != "" {
		item := cfg["moe"]
		item.EventsURL = v
		item.Enabled = item.LatestURL != ""
		cfg["moe"] = item
	}
	if v := os.Getenv("PJSK_FORECAST_MOE_LATEST_URL"); v != "" {
		item := cfg["moe"]
		item.LatestURL = v
		item.Enabled = item.EventsURL != ""
		cfg["moe"] = item
	}
	if v := os.Getenv("PJSK_FORECAST_SEKARUN_URL"); v != "" {
		item := cfg["sekarun"]
		item.URL = v
		cfg["sekarun"] = item
	}
	return cfg
}

func rankSet(values []int) map[int]bool {
	out := make(map[int]bool, len(values))
	for _, value := range values {
		out[value] = true
	}
	return out
}

func (g *Generator) GenerateExternal(ctx context.Context, source, region string, eventID int64) (int, error) {
	cfg, ok := g.sources[source]
	if !ok || !cfg.Enabled || !cfg.Regions[region] {
		return 0, nil
	}
	key := source + "/" + region
	g.errMu.Lock()
	last := g.lastErr[key]
	g.errMu.Unlock()
	if !last.IsZero() && time.Since(last) < 10*time.Minute {
		return 0, fmt.Errorf("source retry cooldown")
	}
	var data map[string]any
	var err error
	switch source {
	case "33kit":
		data, err = g.fetch33Kit(ctx, cfg, region, eventID)
	case "moe":
		data, err = g.fetchMoe(ctx, cfg, region, eventID)
	case "sekarun":
		data, err = g.fetchSekaRun(ctx, cfg, region, eventID)
	default:
		err = fmt.Errorf("unknown source %q", source)
	}
	if err != nil {
		g.errMu.Lock()
		g.lastErr[key] = time.Now()
		g.errMu.Unlock()
		return 0, err
	}
	if err := g.saveExternal(source, region, eventID, data); err != nil {
		return 0, err
	}
	g.errMu.Lock()
	delete(g.lastErr, key)
	g.errMu.Unlock()
	rankData, _ := data["rank_data"].(map[string]any)
	return len(rankData), nil
}

func (g *Generator) fetchJSON(ctx context.Context, endpoint string) ([]byte, error) {
	return shared.FetchRetry(ctx, g.client, endpoint, 32<<20, nil)
}

func (g *Generator) fetch33Kit(ctx context.Context, cfg SourceConfig, region string, eventID int64) (map[string]any, error) {
	raw, err := g.fetchJSON(ctx, cfg.URL)
	if err != nil {
		return nil, err
	}
	var payload struct {
		Status string `json:"status"`
		Event  struct {
			ID int64 `json:"id"`
		} `json:"event"`
		Data map[string]json.RawMessage `json:"data"`
	}
	if err := json.Unmarshal(raw, &payload); err != nil {
		return nil, err
	}
	if payload.Status != "success" || payload.Event.ID != eventID {
		return nil, fmt.Errorf("33kit event mismatch")
	}
	entries := map[string]any{}
	var forecastTS int64
	for key, value := range payload.Data {
		if key == "ts" {
			_ = json.Unmarshal(value, &forecastTS)
			forecastTS = normalizeUnixSeconds(forecastTS)
			continue
		}
		rank, e := strconv.Atoi(key)
		if e != nil || (cfg.Ranks != nil && !cfg.Ranks[rank]) {
			continue
		}
		var score int64
		if json.Unmarshal(value, &score) == nil {
			entries[key] = map[string]any{"final_score": score, "history_final_score": nil, "future_rankings": nil}
		}
	}
	if len(entries) == 0 {
		return nil, fmt.Errorf("33kit returned no configured ranks")
	}
	return map[string]any{"source": "33kit", "region": region, "event_id": eventID, "forecast_ts": forecastTS, "rank_data": entries}, nil
}

func (g *Generator) fetchMoe(ctx context.Context, cfg SourceConfig, region string, eventID int64) (map[string]any, error) {
	eventsURL := strings.ReplaceAll(cfg.EventsURL, "{region}", region)
	latestURL := strings.ReplaceAll(strings.ReplaceAll(cfg.LatestURL, "{region}", region), "{event_id}", strconv.FormatInt(eventID, 10))
	raw, err := g.fetchJSON(ctx, eventsURL)
	if err != nil {
		return nil, err
	}
	var events []map[string]any
	if json.Unmarshal(raw, &events) != nil {
		return nil, fmt.Errorf("invalid moe events")
	}
	present := false
	for _, item := range events {
		if id, ok := number(item["event_id"]); ok && int64(id) == eventID {
			present = true
			break
		}
	}
	if !present {
		return nil, fmt.Errorf("moe event unavailable")
	}
	raw, err = g.fetchJSON(ctx, latestURL)
	if err != nil {
		return nil, err
	}
	var payload struct {
		EventID   int64            `json:"event_id"`
		UpdatedAt string           `json:"updated_at"`
		Items     []map[string]any `json:"items"`
	}
	if err := json.Unmarshal(raw, &payload); err != nil {
		return nil, err
	}
	if payload.EventID != eventID {
		return nil, fmt.Errorf("moe event mismatch")
	}
	ts, err := time.Parse(time.RFC3339, payload.UpdatedAt)
	if err != nil {
		return nil, err
	}
	entries := map[string]any{}
	for _, item := range payload.Items {
		rankN, ok := number(item["rank"])
		if !ok || !cfg.Ranks[int(rankN)] {
			continue
		}
		score, ok := number(item["prediction"])
		if !ok {
			score, ok = number(item["score"])
		}
		if ok {
			entries[strconv.Itoa(int(rankN))] = map[string]any{"final_score": int64(score), "history_final_score": nil, "future_rankings": nil}
		}
	}
	if len(entries) == 0 {
		return nil, fmt.Errorf("moe returned no configured ranks")
	}
	return map[string]any{"source": "moe", "region": region, "event_id": eventID, "forecast_ts": ts.Unix(), "rank_data": entries}, nil
}

func (g *Generator) fetchSekaRun(ctx context.Context, cfg SourceConfig, region string, eventID int64) (map[string]any, error) {
	endpoint := strings.ReplaceAll(cfg.URL, "{region}", region+"/")
	if region == "jp" {
		endpoint = strings.ReplaceAll(cfg.URL, "{region}", "")
	}
	raw, err := g.fetchJSON(ctx, endpoint)
	if err != nil {
		return nil, err
	}
	text := string(raw)
	rows := parseJSRows(text)
	entries := map[string]any{}
	var forecastTS int64
	for _, row := range rows {
		if len(row) <= 9 || strings.Trim(row[0], " '\"") != strconv.FormatInt(eventID, 10) || strings.Trim(row[1], " '\"") != "p" {
			continue
		}
		rank, e1 := strconv.Atoi(strings.Trim(row[5], " '\""))
		ts, e2 := strconv.ParseInt(strings.Trim(row[6], " '\""), 10, 64)
		ts = normalizeUnixSeconds(ts)
		lower, e3 := strconv.ParseFloat(strings.Trim(row[8], " '\""), 64)
		upper, e4 := strconv.ParseFloat(strings.Trim(row[9], " '\""), 64)
		if e1 != nil || e2 != nil || e3 != nil || e4 != nil || !cfg.Ranks[rank] {
			continue
		}
		if ts > forecastTS {
			forecastTS = ts
		}
		score := int64((lower + upper) / 2)
		key := strconv.Itoa(rank)
		old, exists := entries[key]
		if !exists || score > old.(map[string]any)["final_score"].(int64) {
			entries[key] = map[string]any{"final_score": score, "history_final_score": nil, "future_rankings": nil}
		}
	}
	if forecastTS == 0 || len(entries) == 0 {
		return nil, fmt.Errorf("sekarun returned no configured ranks")
	}
	return map[string]any{"source": "sekarun", "region": region, "event_id": eventID, "forecast_ts": forecastTS, "rank_data": entries}, nil
}

func parseJSRows(text string) [][]string {
	start := strings.Index(text, "[[")
	end := strings.LastIndex(text, "]]")
	if start < 0 || end <= start {
		return nil
	}
	body := text[start : end+2]
	var rows [][]string
	depth, begin := 0, -1
	quote := rune(0)
	for i, r := range body {
		if quote != 0 {
			if r == quote {
				quote = 0
			}
			continue
		}
		if r == '\'' || r == '"' {
			quote = r
			continue
		}
		if r == '[' {
			depth++
			if depth == 2 {
				begin = i + 1
			}
		}
		if r == ']' {
			if depth == 2 && begin >= 0 {
				rows = append(rows, splitJSFields(body[begin:i]))
				begin = -1
			}
			depth--
		}
	}
	return rows
}
func splitJSFields(s string) []string {
	var out []string
	start := 0
	quote := rune(0)
	for i, r := range s {
		if quote != 0 {
			if r == quote {
				quote = 0
			}
			continue
		}
		if r == '\'' || r == '"' {
			quote = r
		} else if r == ',' {
			out = append(out, strings.TrimSpace(s[start:i]))
			start = i + 1
		}
	}
	out = append(out, strings.TrimSpace(s[start:]))
	return out
}
func number(value any) (float64, bool) {
	return shared.NumberValue(value)
}

type externalForecastPoint struct {
	Score int64 `json:"score"`
	TS    int64 `json:"ts"`
}

type externalRankEntry struct {
	FinalScore        *int64                  `json:"final_score"`
	HistoryFinalScore []externalForecastPoint `json:"history_final_score"`
	FutureRankings    []externalForecastPoint `json:"future_rankings"`
}

type externalForecastFile struct {
	Source      string                       `json:"source"`
	Region      string                       `json:"region"`
	EventID     int64                        `json:"event_id"`
	ForecastTS  int64                        `json:"forecast_ts"`
	HistoryMode string                       `json:"history_mode,omitempty"`
	RankData    map[string]externalRankEntry `json:"rank_data"`
}

func normalizeUnixSeconds(ts int64) int64 {
	if ts > 10_000_000_000 {
		return ts / 1000
	}
	return ts
}

func int64Value(value any) (int64, bool) {
	switch v := value.(type) {
	case int64:
		return v, true
	case int:
		return int64(v), true
	case *int64:
		if v == nil {
			return 0, false
		}
		return *v, true
	default:
		if n, ok := shared.NumberValue(value); ok {
			return int64(n), true
		}
		return 0, false
	}
}

func loadExistingExternalForecast(path string) (externalForecastFile, int64, bool) {
	info, err := os.Stat(path)
	if err != nil {
		return externalForecastFile{}, 0, false
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		return externalForecastFile{}, 0, false
	}
	var old externalForecastFile
	if json.Unmarshal(raw, &old) != nil {
		return externalForecastFile{}, 0, false
	}
	fallbackTS := normalizeUnixSeconds(old.ForecastTS)
	if fallbackTS <= 0 {
		fallbackTS = info.ModTime().Unix()
	}
	return old, fallbackTS, true
}

func parseExternalPoints(raw any) []externalForecastPoint {
	items, ok := raw.([]map[string]int64)
	if ok {
		out := make([]externalForecastPoint, 0, len(items))
		for _, item := range items {
			if ts := normalizeUnixSeconds(item["ts"]); ts > 0 {
				out = append(out, externalForecastPoint{Score: item["score"], TS: ts})
			}
		}
		return out
	}
	list, ok := raw.([]any)
	if !ok {
		return nil
	}
	out := make([]externalForecastPoint, 0, len(list))
	for _, item := range list {
		m, ok := item.(map[string]any)
		if !ok {
			continue
		}
		score, ok1 := int64Value(m["score"])
		ts, ok2 := int64Value(m["ts"])
		ts = normalizeUnixSeconds(ts)
		if ok1 && ok2 && ts > 0 {
			out = append(out, externalForecastPoint{Score: score, TS: ts})
		}
	}
	return out
}

func mergeExternalRankEntry(oldEntry *externalRankEntry, oldTS int64, rawEntry map[string]any, newTS int64) externalRankEntry {
	historyByTS := make(map[int64]int64)
	var finalScore *int64
	var future []externalForecastPoint

	if oldEntry != nil {
		finalScore = oldEntry.FinalScore
		future = oldEntry.FutureRankings
		for _, p := range oldEntry.HistoryFinalScore {
			if ts := normalizeUnixSeconds(p.TS); ts > 0 {
				historyByTS[ts] = p.Score
			}
		}
		// 兼容旧单点缓存：若尚未积累 history_final_score，把旧 final_score 补成首条历史点
		if len(historyByTS) == 0 && oldEntry.FinalScore != nil && oldTS > 0 {
			historyByTS[oldTS] = *oldEntry.FinalScore
		}
	}

	if rawEntry != nil {
		if score, ok := int64Value(rawEntry["final_score"]); ok {
			s := score
			finalScore = &s
			if newTS > 0 {
				historyByTS[newTS] = score
			}
		}
		for _, p := range parseExternalPoints(rawEntry["history_final_score"]) {
			historyByTS[p.TS] = p.Score
		}
		if nextFuture := parseExternalPoints(rawEntry["future_rankings"]); len(nextFuture) > 0 {
			future = nextFuture
		}
	}

	var history []externalForecastPoint
	if len(historyByTS) > 0 {
		history = make([]externalForecastPoint, 0, len(historyByTS))
		for ts, score := range historyByTS {
			history = append(history, externalForecastPoint{Score: score, TS: ts})
		}
		sort.Slice(history, func(i, j int) bool {
			return history[i].TS < history[j].TS
		})
	}

	return externalRankEntry{
		FinalScore:        finalScore,
		HistoryFinalScore: history,
		FutureRankings:    future,
	}
}

func (g *Generator) saveExternal(source, region string, eventID int64, data map[string]any) error {
	path := filepath.Join(g.dataDir, "ondemand", "forecast", source, region, "forecast", strconv.FormatInt(eventID, 10)+".json")
	g.saveMu.Lock()
	defer g.saveMu.Unlock()

	oldFile, oldTS, hasOld := loadExistingExternalForecast(path)
	newTS, ok := int64Value(data["forecast_ts"])
	newTS = normalizeUnixSeconds(newTS)
	if !ok || newTS <= 0 {
		newTS = time.Now().Unix()
	}

	newRankData, _ := data["rank_data"].(map[string]any)
	merged := externalForecastFile{
		Source:     source,
		Region:     region,
		EventID:    eventID,
		ForecastTS: newTS,
		RankData:   make(map[string]externalRankEntry),
	}

	allRanks := make(map[string]struct{})
	if hasOld {
		for rankStr := range oldFile.RankData {
			allRanks[rankStr] = struct{}{}
		}
	}
	for rankStr := range newRankData {
		allRanks[rankStr] = struct{}{}
	}

	for rankStr := range allRanks {
		var oldPtr *externalRankEntry
		if hasOld {
			if entry, ok := oldFile.RankData[rankStr]; ok {
				copyEntry := entry
				oldPtr = &copyEntry
			}
		}
		var rawEntry map[string]any
		if newRankData != nil {
			rawEntry, _ = newRankData[rankStr].(map[string]any)
		}
		merged.RankData[rankStr] = mergeExternalRankEntry(oldPtr, oldTS, rawEntry, newTS)
	}

	raw, err := json.MarshalIndent(merged, "", "  ")
	if err != nil {
		return err
	}
	raw = append(raw, '\n')
	return shared.WriteAtomic(path, raw)
}
