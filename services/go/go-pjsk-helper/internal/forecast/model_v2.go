package forecast

import (
	"encoding/json"
	"math"
	"os"
	"path/filepath"
	"sort"
	"sync"
	"time"
)

const (
	modelV2Features = 47
	modelV2TrajSegs = 16
)

type lgbTreeNode struct {
	Feature int     `json:"f"`
	Thresh  float64 `json:"t"`
	DefLeft bool    `json:"d"`
	Left    int     `json:"l"`
	Right   int     `json:"r"`
	Value   float64 `json:"v"`
}

type lgbFoldModel struct {
	Strict bool            `json:"strict,omitempty"`
	Trees  [][]lgbTreeNode `json:"trees"`
}

type resnetFoldModel struct {
	Mean   []float64   `json:"mean"`
	Std    []float64   `json:"std"`
	InpW   [][]float64 `json:"inp_w"`
	InpB   []float64   `json:"inp_b"`
	B1W1   [][]float64 `json:"b1_w1"`
	B1B1   []float64   `json:"b1_b1"`
	B1W2   [][]float64 `json:"b1_w2"`
	B1B2   []float64   `json:"b1_b2"`
	B2W1   [][]float64 `json:"b2_w1"`
	B2B1   []float64   `json:"b2_b1"`
	B2W2   [][]float64 `json:"b2_w2"`
	B2B2   []float64   `json:"b2_b2"`
	HeadW  []float64   `json:"head_w"`
	HeadB  float64     `json:"head_b"`
	TrajW1 [][]float64 `json:"traj_w1"`
	TrajB1 []float64   `json:"traj_b1"`
	TrajW2 [][]float64 `json:"traj_w2"`
	TrajB2 []float64   `json:"traj_b2"`
}

type forecastModelV2 struct {
	SchemaVersion int                  `json:"schema_version"`
	NFeatures     int                  `json:"n_features"`
	NTraj         int                  `json:"n_traj"`
	LGBWeight     float64              `json:"lgb_weight"`
	ResNetWeight  float64              `json:"resnet_weight"`
	Diurnal       map[string][]float64 `json:"diurnal"`
	LGBFolds      []lgbFoldModel       `json:"lgb_folds"`
	ResNetFolds   []resnetFoldModel    `json:"resnet_folds"`
}

type modelV2Cache struct {
	mu      sync.Mutex
	path    string
	modTime time.Time
	model   *forecastModelV2
}

func (c *modelV2Cache) get(dataDir string) *forecastModelV2 {
	path := filepath.Join(dataDir, "ondemand", "forecast", "models", "model_v2", "forecast_model_v2.json")
	info, err := os.Stat(path)
	if err != nil {
		return nil
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.model != nil && c.path == path && info.ModTime().Equal(c.modTime) {
		return c.model
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		return c.model
	}
	var m forecastModelV2
	if err := json.Unmarshal(raw, &m); err != nil {
		return c.model
	}
	if m.NFeatures != modelV2Features || len(m.LGBFolds) == 0 || len(m.ResNetFolds) == 0 {
		return c.model
	}
	c.path = path
	c.modTime = info.ModTime()
	c.model = &m
	return c.model
}

func tzOffsetSeconds(region string) int64 {
	if region == "jp" {
		return 9 * 3600
	}
	return 8 * 3600
}

func localDTParts(ts int64, region string) (hour int, minute int, weekend bool) {
	t := time.Unix(ts+tzOffsetSeconds(region), 0).UTC()
	wd := t.Weekday()
	return t.Hour(), t.Minute(), wd == time.Saturday || wd == time.Sunday
}

func interpPointScore(pts []point, t int64) float64 {
	n := len(pts)
	if n == 0 {
		return 0
	}
	idx := sort.Search(n, func(i int) bool { return pts[i].ts > t }) - 1
	if idx < 0 {
		return float64(pts[0].score)
	}
	if idx >= n-1 {
		return float64(pts[n-1].score)
	}
	t0, t1 := pts[idx].ts, pts[idx+1].ts
	if t1 <= t0 {
		return float64(pts[idx].score)
	}
	w := float64(t-t0) / float64(t1-t0)
	return float64(pts[idx].score)*(1.0-w) + float64(pts[idx+1].score)*w
}

func weightIntegral(a, b int64, region string, wHour []float64) (totalW, weekendFrac, eveningFrac float64) {
	if b <= a {
		return 0, 0, 0
	}
	var weekendSec, eveningSec int64
	cur := a
	const step int64 = 1800
	for cur < b {
		nxt := cur + step
		if nxt > b {
			nxt = b
		}
		dt := nxt - cur
		h, _, wk := localDTParts((cur+nxt)/2, region)
		w := 1.0
		if h >= 0 && h < len(wHour) {
			w = wHour[h]
		}
		totalW += w * (float64(dt) / 3600.0)
		if wk {
			weekendSec += dt
		}
		if h >= 19 && h <= 23 {
			eveningSec += dt
		}
		cur = nxt
	}
	if totalW < 1e-4 {
		totalW = 1e-4
	}
	dur := float64(b - a)
	return totalW, float64(weekendSec) / dur, float64(eveningSec) / dur
}

func extractModelV2Features(pts []point, rank int, region, eventType string, startTS, endTS, t0 int64, diurnal map[string][]float64) (tab []float64, segW []float64, curScore float64, diurnalPred float64, ok bool) {
	if len(pts) < 2 || endTS <= startTS || t0 <= startTS || t0 >= endTS {
		return nil, nil, 0, 0, false
	}
	wHour := diurnal[region]
	if len(wHour) != 24 {
		wHour = diurnal["jp"]
		if len(wHour) != 24 {
			return nil, nil, 0, 0, false
		}
	}

	curS := interpPointScore(pts, t0)
	if curS <= 0 {
		return nil, nil, 0, 0, false
	}

	dur := float64(endTS - startTS)
	elapsed := float64(t0 - startTS)
	rem := float64(endTS - t0)
	prog := elapsed / dur
	durH := dur / 3600.0
	elapsedH := elapsed / 3600.0
	remH := rem / 3600.0

	wEl, elWkFrac, elEveFrac := weightIntegral(startTS, t0, region, wHour)
	wRem, remWkFrac, remEveFrac := weightIntegral(t0, endTS, region, wHour)
	avgDRate := curS / wEl
	diurnalAllPred := curS + avgDRate*wRem

	hNow, mNow, wkNow := localDTParts(t0, region)
	rad := 2.0 * math.Pi * (float64(hNow) + float64(mNow)/60.0) / 24.0

	winRelRate := func(winH float64) (float64, float64) {
		ta := t0 - int64(winH*3600)
		if ta < startTS {
			ta = startTS
		}
		if t0-ta < 900 || ta < pts[0].ts {
			return 1.0, 0.0
		}
		sa := interpPointScore(pts, ta)
		wWin, _, _ := weightIntegral(ta, t0, region, wHour)
		rate := math.Max(0.0, curS-sa) / wWin
		denom := math.Max(avgDRate, 1.0)
		rel := math.Min(10.0, rate/denom)
		cov := math.Min(1.0, float64(t0-ta)/(winH*3600.0))
		return rel, cov
	}

	rel1, cov1 := winRelRate(1)
	rel3, cov3 := winRelRate(3)
	rel6, cov6 := winRelRate(6)
	rel12, cov12 := winRelRate(12)
	rel24, cov24 := winRelRate(24)
	rel48, cov48 := winRelRate(48)

	yestRatio, hasYest := 1.0, 0.0
	minHist := startTS
	if pts[0].ts > minHist {
		minHist = pts[0].ts
	}
	if t0-27*3600 >= minHist {
		sY1 := interpPointScore(pts, t0-24*3600)
		sY0 := interpPointScore(pts, t0-27*3600)
		wY, _, _ := weightIntegral(t0-27*3600, t0-24*3600, region, wHour)
		yestRate := math.Max(0.0, sY1-sY0) / wY
		wN3, _, _ := weightIntegral(t0-3*3600, t0, region, wHour)
		now3hRate := math.Max(0.0, curS-interpPointScore(pts, t0-3*3600)) / wN3
		if yestRate > 10.0 {
			yestRatio = math.Min(10.0, now3hRate/yestRate)
			hasYest = 1.0
		}
	}

	s25 := interpPointScore(pts, startTS+int64(0.25*elapsed)) / curS
	s50 := interpPointScore(pts, startTS+int64(0.50*elapsed)) / curS
	s75 := interpPointScore(pts, startTS+int64(0.75*elapsed)) / curS
	s90 := interpPointScore(pts, startTS+int64(0.90*elapsed)) / curS

	d12Pred := curS + (rel12*avgDRate)*wRem
	d24Pred := curS + (rel24*avgDRate)*wRem

	boolFloat := func(b bool) float64 {
		if b {
			return 1.0
		}
		return 0.0
	}

	tab = []float64{
		prog,
		math.Log(math.Max(prog, 1e-4)),
		math.Log(math.Max(1.0-prog, 1e-4)),
		durH / 24.0,
		elapsedH / 24.0,
		remH / 24.0,
		math.Log(float64(rank)),
		boolFloat(region == "jp"),
		boolFloat(region == "cn"),
		boolFloat(region == "tw"),
		boolFloat(eventType == "world_bloom"),
		boolFloat(eventType == "cheerful_carnival"),
		math.Log(math.Max(curS, 1.0)),
		math.Log(math.Max(curS/math.Max(elapsedH, 0.1), 1.0)),
		wRem / wEl,
		wHour[hNow],
		math.Sin(rad),
		math.Cos(rad),
		boolFloat(wkNow),
		elWkFrac,
		remWkFrac,
		elEveFrac,
		remEveFrac,
		rel1, cov1,
		rel3, cov3,
		rel6, cov6,
		rel12, cov12,
		rel24, cov24,
		rel48, cov48,
		math.Min(10.0, rel1/math.Max(rel6, 0.05)),
		math.Min(10.0, rel3/math.Max(rel12, 0.05)),
		math.Min(10.0, rel6/math.Max(rel24, 0.05)),
		yestRatio,
		hasYest,
		s25, s50, s75, s90,
		math.Log(math.Max(d12Pred, curS) / curS),
		math.Log(math.Max(d24Pred, curS) / curS),
		math.Log(math.Max(diurnalAllPred, curS) / curS),
	}

	segW = make([]float64, modelV2TrajSegs)
	var segSum float64
	for k := 0; k < modelV2TrajSegs; k++ {
		ka := t0 + int64(float64(k)*rem/float64(modelV2TrajSegs))
		kb := t0 + int64(float64(k+1)*rem/float64(modelV2TrajSegs))
		wk, _, _ := weightIntegral(ka, kb, region, wHour)
		segW[k] = wk
		segSum += wk
	}
	if segSum < 1e-4 {
		segSum = 1e-4
	}
	for k := range segW {
		segW[k] /= segSum
	}
	return tab, segW, curS, diurnalAllPred, true
}

func evalLGBTrees(trees [][]lgbTreeNode, x []float64) float64 {
	return evalTreesWithMode(trees, x, false)
}

func evalTreesWithMode(trees [][]lgbTreeNode, x []float64, strict bool) float64 {
	var sum float64
	for _, nodes := range trees {
		idx := 0
		for idx >= 0 && idx < len(nodes) {
			nd := nodes[idx]
			if nd.Feature < 0 {
				sum += nd.Value
				break
			}
			v := x[nd.Feature]
			if math.IsNaN(v) {
				if nd.DefLeft {
					idx = nd.Left
				} else {
					idx = nd.Right
				}
				continue
			}
			goLeft := v <= nd.Thresh
			if strict {
				goLeft = float32(v) < float32(nd.Thresh)
			}
			if goLeft {
				idx = nd.Left
			} else {
				idx = nd.Right
			}
		}
	}
	return sum
}

func silu(v float64) float64 {
	if v < -60 {
		v = -60
	} else if v > 60 {
		v = 60
	}
	return v / (1.0 + math.Exp(-v))
}

func linearVec(x []float64, w [][]float64, b []float64, applySiLU bool) []float64 {
	out := make([]float64, len(w))
	for i, row := range w {
		acc := b[i]
		for j, wVal := range row {
			acc += wVal * x[j]
		}
		if applySiLU {
			acc = silu(acc)
		}
		out[i] = acc
	}
	return out
}

func applyResBlock(h []float64, w1 [][]float64, b1 []float64, w2 [][]float64, b2 []float64) {
	z := linearVec(h, w1, b1, true)
	z = linearVec(z, w2, b2, false)
	for i := range h {
		h[i] = silu(h[i] + z[i])
	}
}

func trajProbsFromHidden(h, headW []float64, headB float64, trajW1 [][]float64, trajB1 []float64, trajW2 [][]float64, trajB2, segW []float64) (float64, []float64) {
	res := headB
	for i, wVal := range headW {
		res += wVal * h[i]
	}
	th := linearVec(h, trajW1, trajB1, true)
	logits := linearVec(th, trajW2, trajB2, false)

	raw := make([]float64, len(logits))
	maxLogit := math.Inf(-1)
	for k, l := range logits {
		sw := segW[k]
		if sw < 1e-5 {
			sw = 1e-5
		}
		v := math.Log(sw) + l
		raw[k] = v
		if v > maxLogit {
			maxLogit = v
		}
	}
	probs := make([]float64, len(raw))
	var sumExp float64
	for k, v := range raw {
		e := math.Exp(v - maxLogit)
		probs[k] = e
		sumExp += e
	}
	if sumExp > 0 {
		for k := range probs {
			probs[k] /= sumExp
		}
	}
	return res, probs
}

func evalResNetFold(m *resnetFoldModel, tab, segW []float64) (float64, []float64) {
	xn := make([]float64, len(tab))
	for i, v := range tab {
		xn[i] = (v - m.Mean[i]) / m.Std[i]
	}
	h := linearVec(xn, m.InpW, m.InpB, true)
	applyResBlock(h, m.B1W1, m.B1B1, m.B1W2, m.B1B2)
	applyResBlock(h, m.B2W1, m.B2B1, m.B2W2, m.B2B2)
	return trajProbsFromHidden(h, m.HeadW, m.HeadB, m.TrajW1, m.TrajB1, m.TrajW2, m.TrajB2, segW)
}

func expandFutureTrajectory(curS, finalF float64, finalScore, t0, endTS int64, trajSum []float64) []map[string]int64 {
	nSegs := len(trajSum)
	norm := make([]float64, nSegs)
	var trajNorm float64
	for _, v := range trajSum {
		trajNorm += v
	}
	if trajNorm <= 0 {
		for k := range norm {
			norm[k] = 1.0 / float64(nSegs)
		}
	} else {
		for k, v := range trajSum {
			norm[k] = v / trajNorm
		}
	}

	const subSteps = 4
	totalPts := nSegs * subSteps
	future := make([]map[string]int64, 0, totalPts)
	rem := float64(endTS - t0)
	deltaTotal := finalF - curS
	if deltaTotal < 0 {
		deltaTotal = 0
	}
	cumPrev := 0.0
	prevScore := int64(math.Round(curS))
	for k := 0; k < nSegs; k++ {
		segShare := norm[k]
		for s := 1; s <= subSteps; s++ {
			fracInSeg := float64(s) / float64(subSteps)
			cum := cumPrev + segShare*fracInSeg
			idx := k*subSteps + s
			ts := t0 + int64(math.Round(rem*float64(idx)/float64(totalPts)))
			if idx == totalPts || ts > endTS {
				ts = endTS
			}
			sc := int64(math.Round(curS + deltaTotal*cum))
			if idx == totalPts {
				sc = finalScore
			}
			if sc < prevScore {
				sc = prevScore
			}
			prevScore = sc
			future = append(future, map[string]int64{"score": sc, "ts": ts})
		}
		cumPrev += segShare
	}
	return future
}

func (m *forecastModelV2) predict(pts []point, rank int, region, eventType string, startTS, endTS, t0 int64) (finalScore int64, future []map[string]int64, ok bool) {
	tab, segW, curS, diurnalPred, ok := extractModelV2Features(pts, rank, region, eventType, startTS, endTS, t0, m.Diurnal)
	if !ok {
		return 0, nil, false
	}

	var lgbSum float64
	for i := range m.LGBFolds {
		lgbSum += evalLGBTrees(m.LGBFolds[i].Trees, tab)
	}
	lgbRes := lgbSum / float64(len(m.LGBFolds))

	var mlpSum float64
	trajSum := make([]float64, modelV2TrajSegs)
	for i := range m.ResNetFolds {
		res, probs := evalResNetFold(&m.ResNetFolds[i], tab, segW)
		mlpSum += res
		for k, p := range probs {
			trajSum[k] += p
		}
	}
	mlpRes := mlpSum / float64(len(m.ResNetFolds))

	wLGB := m.LGBWeight
	wRes := m.ResNetWeight
	if wLGB <= 0 && wRes <= 0 {
		wLGB, wRes = 0.45, 0.55
	}
	ensRes := (wLGB*lgbRes + wRes*mlpRes) / (wLGB + wRes)
	finalF := diurnalPred * math.Exp(ensRes)
	if finalF < curS {
		finalF = curS
	}
	finalScore = int64(math.Round(finalF))
	return finalScore, expandFutureTrajectory(curS, finalF, finalScore, t0, endTS, trajSum), true
}
