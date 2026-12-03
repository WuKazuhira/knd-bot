package skranking

import (
	"math"
	"time"
)

func CalculateSpeed(latest Ranking, older *Ranking, periodSeconds int) *float64 {
	if older == nil || latest.Score < older.Score {
		return nil
	}
	elapsed := latest.Time.Sub(older.Time).Seconds()
	if elapsed <= 0 {
		return nil
	}
	v := float64(latest.Score-older.Score) * float64(periodSeconds) / elapsed / 10000
	return &v
}

// CalculateIntensity 根据当前周期与上一周期速度变化返回竞争激烈程度标签。
func CalculateIntensity(curSpeed, prevSpeed *float64) string {
	if curSpeed == nil || prevSpeed == nil {
		return ""
	}
	cur, prev := *curSpeed, *prevSpeed
	delta := cur - prev
	if math.Abs(delta) < 0.05 {
		return "-增长平缓-"
	}
	if prev <= 0 {
		if delta >= 1.0 {
			return "竞争激烈↑↑"
		}
		if delta > 0 {
			return "增速上升↑"
		}
		return "-增长平缓-"
	}
	ratio := delta / prev
	switch {
	case ratio >= 0.30:
		return "竞争激烈↑↑"
	case ratio >= 0.10:
		return "增速上升↑"
	case ratio <= -0.30:
		return "增速骤降↓↓"
	case ratio <= -0.10:
		return "增速下降↓"
	default:
		return "-增长平缓-"
	}
}

type RankTableRow struct {
	Rank      int      `json:"rank"`
	Score     int64    `json:"score"`
	Speed     *float64 `json:"speed"`
	Intensity string   `json:"intensity"`
}

func BuildRankTableData(latest, older []Ranking, periodSeconds int) []RankTableRow {
	return BuildRankTableDataWithPrev(latest, older, nil, periodSeconds)
}

func BuildRankTableDataWithPrev(latest, older, prevOlder []Ranking, periodSeconds int) []RankTableRow {
	olderByRank := make(map[int]*Ranking, len(older))
	for i := range older {
		olderByRank[older[i].Rank] = &older[i]
	}
	prevByRank := make(map[int]*Ranking, len(prevOlder))
	for i := range prevOlder {
		prevByRank[prevOlder[i].Rank] = &prevOlder[i]
	}
	minPrevSpan := time.Duration(max(60, periodSeconds/4)) * time.Second
	rows := make([]RankTableRow, 0, len(latest))
	for _, l := range latest {
		o := olderByRank[l.Rank]
		var spd *float64
		if o != nil && l.Time.Sub(o.Time) >= time.Minute {
			spd = CalculateSpeed(l, o, periodSeconds)
		}
		var prevSpd *float64
		if po := prevByRank[l.Rank]; o != nil && po != nil && o.Time.Sub(po.Time) >= minPrevSpan {
			prevSpd = CalculateSpeed(*o, po, periodSeconds)
		}
		rows = append(rows, RankTableRow{
			Rank:      l.Rank,
			Score:     l.Score,
			Speed:     spd,
			Intensity: CalculateIntensity(spd, prevSpd),
		})
	}
	return rows
}
