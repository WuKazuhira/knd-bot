package forecast

import (
	"encoding/json"
	"math"
	"os"
	"path/filepath"
	"sync"
	"time"
)

const (
	modelV3Features = 65
	modelV3SeqLen   = 32
	modelV3SeqCh    = 4
	modelV3TrajSegs = 16
)

type modelV3Priors struct {
	Diurnal     map[string][]float64   `json:"diurnal"`
	DiurnalTier map[string][][]float64 `json:"diurnal_tier"`
	ProgPrior   map[string][][]float64 `json:"prog_prior"`
}

type tabFoldModelV3 struct {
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
	B3W1   [][]float64 `json:"b3_w1"`
	B3B1   []float64   `json:"b3_b1"`
	B3W2   [][]float64 `json:"b3_w2"`
	B3B2   []float64   `json:"b3_b2"`
	HeadW  []float64   `json:"head_w"`
	HeadB  float64     `json:"head_b"`
	TrajW1 [][]float64 `json:"traj_w1"`
	TrajB1 []float64   `json:"traj_b1"`
	TrajW2 [][]float64 `json:"traj_w2"`
	TrajB2 []float64   `json:"traj_b2"`
}

type seqFoldModelV3 struct {
	tabFoldModelV3
	C1W [][][]float64 `json:"c1_w"`
	C1B []float64     `json:"c1_b"`
	C2W [][][]float64 `json:"c2_w"`
	C2B []float64     `json:"c2_b"`
	C3W [][][]float64 `json:"c3_w"`
	C3B []float64     `json:"c3_b"`
}

type forecastModelV3 struct {
	SchemaVersion int              `json:"schema_version"`
	NFeatures     int              `json:"n_features"`
	SeqLen        int              `json:"seq_len"`
	SeqCh         int              `json:"seq_ch"`
	NTraj         int              `json:"n_traj"`
	BlendWeights  [][]float64      `json:"blend_weights"`
	Priors        modelV3Priors    `json:"priors"`
	LGBFolds      []lgbFoldModel   `json:"lgb_folds"`
	XGBFolds      []lgbFoldModel   `json:"xgb_folds"`
	SeqFolds      []seqFoldModelV3 `json:"seq_folds"`
	MLPFolds      []tabFoldModelV3 `json:"mlp_folds"`
}

type modelV3Cache struct {
	mu      sync.Mutex
	path    string
	modTime time.Time
	model   *forecastModelV3
}

func (c *modelV3Cache) get(dataDir string) *forecastModelV3 {
	path := filepath.Join(dataDir, "ondemand", "forecast", "models", "model_v3", "forecast_model_v3.json")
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
	var m forecastModelV3
	if err := json.Unmarshal(raw, &m); err != nil {
		return c.model
	}
	if m.NFeatures != modelV3Features || len(m.LGBFolds) == 0 || len(m.XGBFolds) == 0 || len(m.SeqFolds) == 0 || len(m.MLPFolds) == 0 {
		return c.model
	}
	c.path = path
	c.modTime = info.ModTime()
	c.model = &m
	return c.model
}

func rankToTier(rank int) int {
	switch {
	case rank <= 100:
		return 0
	case rank <= 1000:
		return 1
	case rank <= 10000:
		return 2
	default:
		return 3
	}
}

func interpPrior(arr []float64, p float64) float64 {
	if len(arr) == 0 {
		return p
	}
	if p <= 0 {
		return arr[0]
	}
	if p >= 1 {
		return arr[len(arr)-1]
	}
	pos := p * float64(len(arr)-1)
	idx := int(pos)
	if idx > len(arr)-2 {
		idx = len(arr) - 2
	}
	if idx < 0 {
		idx = 0
	}
	frac := pos - float64(idx)
	return arr[idx]*(1.0-frac) + arr[idx+1]*frac
}

// curveWeightPrefix precomputes exact hour-aligned diurnal weight, weekend, and evening prefix sums
// over [startTS, endTS] so repeated window queries run in O(1) while matching Python's CurveWeightPrefix.
type curveWeightPrefix struct {
	tzOff int64
	wHour []float64
	h0    int64
	cw    []float64
	cwk   []int64
	ceve  []int64
}

func newCurveWeightPrefix(startTS, endTS int64, region string, wHour []float64) *curveWeightPrefix {
	tzOff := tzOffsetSeconds(region)
	h0 := (startTS + tzOff) / 3600
	h1 := (endTS+tzOff)/3600 + 2
	n := int(h1-h0) + 1
	cw := make([]float64, n)
	cwk := make([]int64, n)
	ceve := make([]int64, n)

	var accW float64
	var accWk, accEve int64
	for i := 0; i < n-1; i++ {
		lh := h0 + int64(i)
		h := int(lh % 24)
		wk := ((lh/24 + 3) % 7) >= 5
		accW += wHour[h]
		if wk {
			accWk += 3600
		}
		if h >= 19 && h <= 23 {
			accEve += 3600
		}
		cw[i+1] = accW
		cwk[i+1] = accWk
		ceve[i+1] = accEve
	}
	return &curveWeightPrefix{tzOff: tzOff, wHour: wHour, h0: h0, cw: cw, cwk: cwk, ceve: ceve}
}

func (p *curveWeightPrefix) prefix(ts int64) (float64, int64, int64) {
	lt := ts + p.tzOff
	lh := lt / 3600
	idx := int(lh - p.h0)
	if idx < 0 {
		idx = 0
	} else if idx >= len(p.cw) {
		idx = len(p.cw) - 1
	}
	fracSec := lt % 3600
	h := int(lh % 24)
	wk := ((lh/24 + 3) % 7) >= 5
	pw := p.cw[idx] + p.wHour[h]*(float64(fracSec)/3600.0)
	pwk := p.cwk[idx]
	if wk {
		pwk += fracSec
	}
	peve := p.ceve[idx]
	if h >= 19 && h <= 23 {
		peve += fracSec
	}
	return pw, pwk, peve
}

func (p *curveWeightPrefix) integral(a, b int64) (totalW, wkFrac, eveFrac float64) {
	if b <= a {
		return 0, 0, 0
	}
	wa, wka, eva := p.prefix(a)
	wb, wkb, evb := p.prefix(b)
	totalW = wb - wa
	if totalW < 1e-4 {
		totalW = 1e-4
	}
	dur := float64(b - a)
	return totalW, float64(wkb-wka) / dur, float64(evb-eva) / dur
}

func regionSliceOrFallback[T any](m map[string][]T, region string) ([]T, bool) {
	if v := m[region]; len(v) > 0 {
		return v, true
	}
	if v := m["jp"]; len(v) > 0 {
		return v, true
	}
	return nil, false
}

func extractModelV3Features(pts []point, rank int, region, eventType string, startTS, endTS, t0 int64, priors *modelV3Priors) (tab []float64, seq [][]float64, segW []float64, curScore float64, diurnalPred float64, ok bool) {
	if len(pts) < 2 || endTS <= startTS || t0 <= startTS || t0 >= endTS || rank <= 0 {
		return nil, nil, nil, 0, 0, false
	}
	wHour, hasHour := regionSliceOrFallback(priors.Diurnal, region)
	dtRegion, hasTier := regionSliceOrFallback(priors.DiurnalTier, region)
	ppRegion, hasPrior := regionSliceOrFallback(priors.ProgPrior, region)
	tier := rankToTier(rank)
	if !hasHour || len(wHour) != 24 || !hasTier || len(dtRegion) <= tier || len(dtRegion[tier]) != 24 || !hasPrior || len(ppRegion) <= tier {
		return nil, nil, nil, 0, 0, false
	}
	wTier := dtRegion[tier]
	priorCurve := ppRegion[tier]

	curS := interpPointScore(pts, t0)
	if curS <= 0 {
		return nil, nil, nil, 0, 0, false
	}

	wp := newCurveWeightPrefix(startTS, endTS, region, wHour)
	dur := float64(endTS - startTS)
	elapsed := float64(t0 - startTS)
	rem := float64(endTS - t0)
	prog := elapsed / dur
	durH := dur / 3600.0
	elapsedH := elapsed / 3600.0
	remH := rem / 3600.0

	wEl, elWkFrac, elEveFrac := wp.integral(startTS, t0)
	wRem, remWkFrac, remEveFrac := wp.integral(t0, endTS)
	avgDRate := curS / wEl
	avgRawRate := curS / math.Max(elapsedH, 0.1)
	diurnalAllPred := curS + avgDRate*wRem

	priorFrac := math.Max(0.02, interpPrior(priorCurve, prog))
	shapePred := math.Max(curS, curS/priorFrac)

	hNow, mNow, wkNow := localDTParts(t0, region)
	rad := 2.0 * math.Pi * (float64(hNow) + float64(mNow)/60.0) / 24.0
	hs, ms, _ := localDTParts(startTS, region)
	sRad := 2.0 * math.Pi * (float64(hs) + float64(ms)/60.0) / 24.0
	he, me, _ := localDTParts(endTS, region)
	eRad := 2.0 * math.Pi * (float64(he) + float64(me)/60.0) / 24.0

	winRelRate := func(winH int64) (float64, float64) {
		ta := startTS
		if cand := t0 - winH*3600; cand > ta {
			ta = cand
		}
		if t0-ta < 900 || ta < pts[0].ts {
			return 1.0, 0.0
		}
		sa := interpPointScore(pts, ta)
		wWin, _, _ := wp.integral(ta, t0)
		rate := math.Max(0.0, curS-sa) / wWin
		rel := math.Min(10.0, rate/math.Max(avgDRate, 1.0))
		cov := math.Min(1.0, float64(t0-ta)/float64(winH*3600))
		return rel, cov
	}

	rel1, cov1 := winRelRate(1)
	rel2, cov2 := winRelRate(2)
	rel3, cov3 := winRelRate(3)
	rel6, cov6 := winRelRate(6)
	rel12, cov12 := winRelRate(12)
	rel24, cov24 := winRelRate(24)
	rel48, cov48 := winRelRate(48)

	yestRatio, hasYest := 1.0, 0.0
	minHistTS := startTS
	if pts[0].ts > minHistTS {
		minHistTS = pts[0].ts
	}
	if t0-27*3600 >= minHistTS {
		sY1 := interpPointScore(pts, t0-24*3600)
		sY0 := interpPointScore(pts, t0-27*3600)
		wY, _, _ := wp.integral(t0-27*3600, t0-24*3600)
		yestRate := math.Max(0.0, sY1-sY0) / wY
		wN3, _, _ := wp.integral(t0-3*3600, t0)
		now3hRate := math.Max(0.0, curS-interpPointScore(pts, t0-3*3600)) / wN3
		if yestRate > 10.0 {
			yestRatio = math.Min(10.0, now3hRate/yestRate)
			hasYest = 1.0
		}
	}

	s10 := interpPointScore(pts, startTS+int64(0.10*elapsed)) / curS
	s25 := interpPointScore(pts, startTS+int64(0.25*elapsed)) / curS
	s50 := interpPointScore(pts, startTS+int64(0.50*elapsed)) / curS
	s75 := interpPointScore(pts, startTS+int64(0.75*elapsed)) / curS
	s90 := interpPointScore(pts, startTS+int64(0.90*elapsed)) / curS
	t12h := startTS + 12*3600
	if t12h > t0 {
		t12h = t0
	}
	first12hShare := interpPointScore(pts, t12h) / curS

	d12Pred := curS + (rel12*avgDRate)*wRem
	d24Pred := curS + (rel24*avgDRate)*wRem

	remWindowFrac := func(winSec int64) float64 {
		ws := endTS - winSec
		if t0 > ws {
			ws = t0
		}
		return math.Max(0.0, float64(endTS-ws)) / math.Max(rem, 1.0)
	}

	b2f := func(v bool) float64 {
		if v {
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
		float64(tier) / 3.0,
		b2f(region == "jp"),
		b2f(region == "cn"),
		b2f(region == "tw"),
		b2f(eventType == "world_bloom"),
		b2f(eventType == "cheerful_carnival"),
		b2f(eventType == "marathon"),
		math.Log(math.Max(curS, 1.0)),
		math.Log(math.Max(avgRawRate, 1.0)),
		wRem / wEl,
		wHour[hNow],
		wTier[hNow],
		math.Sin(rad),
		math.Cos(rad),
		b2f(wkNow),
		elWkFrac,
		remWkFrac,
		elEveFrac,
		remEveFrac,
		remWindowFrac(24 * 3600),
		remWindowFrac(6 * 3600),
		remWindowFrac(2 * 3600),
		math.Sin(sRad),
		math.Cos(sRad),
		math.Sin(eRad),
		math.Cos(eRad),
		rel1, cov1,
		rel2, cov2,
		rel3, cov3,
		rel6, cov6,
		rel12, cov12,
		rel24, cov24,
		rel48, cov48,
		math.Min(10.0, rel1/math.Max(rel6, 0.05)),
		math.Min(10.0, rel2/math.Max(rel12, 0.05)),
		math.Min(10.0, rel3/math.Max(rel12, 0.05)),
		math.Min(10.0, rel6/math.Max(rel24, 0.05)),
		math.Min(10.0, rel12/math.Max(rel48, 0.05)),
		yestRatio,
		hasYest,
		s10, s25, s50, s75, s90, first12hShare,
		math.Log(math.Max(d12Pred, curS) / curS),
		math.Log(math.Max(d24Pred, curS) / curS),
		math.Log(math.Max(diurnalAllPred, curS) / curS),
		math.Log(math.Max(shapePred, curS) / curS),
		priorFrac,
	}

	seq = make([][]float64, modelV3SeqCh)
	for ch := range seq {
		seq[ch] = make([]float64, modelV3SeqLen)
	}
	sliceH := math.Max(elapsedH/float64(modelV3SeqLen), 1e-4)
	for k := 0; k < modelV3SeqLen; k++ {
		ka := startTS + int64(float64(k)*elapsed/float64(modelV3SeqLen))
		kb := startTS + int64(float64(k+1)*elapsed/float64(modelV3SeqLen))
		var sa float64
		if k > 0 {
			sa = interpPointScore(pts, ka)
		}
		sb := curS
		if k < modelV3SeqLen-1 {
			sb = interpPointScore(pts, kb)
		}
		gain := math.Max(0.0, sb-sa)
		wk, _, _ := wp.integral(ka, kb)
		seq[0][k] = math.Log1p(gain / math.Max(avgRawRate*sliceH, 1.0))
		seq[1][k] = wk / sliceH
		seq[2][k] = math.Log(gain/math.Max(wk*avgDRate, 1.0) + 0.1)
		seq[3][k] = ((float64(k) + 0.5) / float64(modelV3SeqLen)) * prog
	}

	segW = make([]float64, modelV3TrajSegs)
	var segSum float64
	for k := 0; k < modelV3TrajSegs; k++ {
		ka := t0 + int64(float64(k)*rem/float64(modelV3TrajSegs))
		kb := t0 + int64(float64(k+1)*rem/float64(modelV3TrajSegs))
		wk, _, _ := wp.integral(ka, kb)
		segW[k] = wk
		segSum += wk
	}
	if segSum < 1e-4 {
		segSum = 1e-4
	}
	for k := range segW {
		segW[k] /= segSum
	}
	return tab, seq, segW, curS, diurnalAllPred, true
}

func normalizeClipped(tab, mean, std []float64) []float64 {
	xn := make([]float64, len(tab))
	for i, v := range tab {
		z := (v - mean[i]) / std[i]
		if z < -10.0 {
			z = -10.0
		} else if z > 10.0 {
			z = 10.0
		}
		xn[i] = z
	}
	return xn
}

func conv1dSame(in [][]float64, w [][][]float64, b []float64, dilation int) [][]float64 {
	cOut := len(w)
	L := len(in[0])
	kSize := len(w[0][0])
	half := kSize / 2
	out := make([][]float64, cOut)
	for co := 0; co < cOut; co++ {
		row := make([]float64, L)
		bias := b[co]
		for t := 0; t < L; t++ {
			row[t] = bias
		}
		for ci, wci := range w[co] {
			inRow := in[ci]
			for ki := 0; ki < kSize; ki++ {
				wVal := wci[ki]
				offset := (ki - half) * dilation
				for t := 0; t < L; t++ {
					src := t + offset
					if src >= 0 && src < L {
						row[t] += wVal * inRow[src]
					}
				}
			}
		}
		out[co] = row
	}
	return out
}

func (m *tabFoldModelV3) evalBody(feat, segW []float64) (float64, []float64) {
	h := linearVec(feat, m.InpW, m.InpB, true)
	applyResBlock(h, m.B1W1, m.B1B1, m.B1W2, m.B1B2)
	applyResBlock(h, m.B2W1, m.B2B1, m.B2W2, m.B2B2)
	applyResBlock(h, m.B3W1, m.B3B1, m.B3W2, m.B3B2)
	return trajProbsFromHidden(h, m.HeadW, m.HeadB, m.TrajW1, m.TrajB1, m.TrajW2, m.TrajB2, segW)
}

func (m *tabFoldModelV3) eval(tab, segW []float64) (float64, []float64) {
	return m.evalBody(normalizeClipped(tab, m.Mean, m.Std), segW)
}

func (m *seqFoldModelV3) eval(tab []float64, seq [][]float64, segW []float64) (float64, []float64) {
	xn := normalizeClipped(tab, m.Mean, m.Std)
	s := conv1dSame(seq, m.C1W, m.C1B, 1)
	for c := range s {
		for t := range s[c] {
			s[c][t] = silu(s[c][t])
		}
	}
	for _, layer := range []struct {
		w [][][]float64
		b []float64
		d int
	}{{m.C2W, m.C2B, 2}, {m.C3W, m.C3B, 4}} {
		cOut := conv1dSame(s, layer.w, layer.b, layer.d)
		for c := range s {
			for t := range s[c] {
				s[c][t] = silu(s[c][t] + cOut[c][t])
			}
		}
	}

	cCh := len(s)
	L := len(s[0])
	feat := make([]float64, 0, len(xn)+cCh*3)
	feat = append(feat, xn...)
	for c := 0; c < cCh; c++ {
		var sum float64
		for _, v := range s[c] {
			sum += v
		}
		feat = append(feat, sum/float64(L))
	}
	for c := 0; c < cCh; c++ {
		mx := s[c][0]
		for _, v := range s[c][1:] {
			if v > mx {
				mx = v
			}
		}
		feat = append(feat, mx)
	}
	for c := 0; c < cCh; c++ {
		feat = append(feat, s[c][L-1])
	}
	return m.evalBody(feat, segW)
}

func (m *forecastModelV3) predict(pts []point, rank int, region, eventType string, startTS, endTS, t0 int64) (finalScore int64, future []map[string]int64, ok bool) {
	tab, seq, segW, curS, diurnalPred, ok := extractModelV3Features(pts, rank, region, eventType, startTS, endTS, t0, &m.Priors)
	if !ok {
		return 0, nil, false
	}

	var lgbSum float64
	for i := range m.LGBFolds {
		lgbSum += evalTreesWithMode(m.LGBFolds[i].Trees, tab, false)
	}
	lgbRes := lgbSum / float64(len(m.LGBFolds))

	var xgbSum float64
	for i := range m.XGBFolds {
		xgbSum += evalTreesWithMode(m.XGBFolds[i].Trees, tab, m.XGBFolds[i].Strict)
	}
	xgbRes := xgbSum / float64(len(m.XGBFolds))

	trajSum := make([]float64, modelV3TrajSegs)
	var seqSum float64
	for i := range m.SeqFolds {
		res, probs := m.SeqFolds[i].eval(tab, seq, segW)
		seqSum += res
		for k, p := range probs {
			trajSum[k] += 0.5 * p
		}
	}
	seqRes := seqSum / float64(len(m.SeqFolds))

	var mlpSum float64
	for i := range m.MLPFolds {
		res, probs := m.MLPFolds[i].eval(tab, segW)
		mlpSum += res
		for k, p := range probs {
			trajSum[k] += 0.5 * p
		}
	}
	mlpRes := mlpSum / float64(len(m.MLPFolds))

	rawRes := [4]float64{lgbRes, xgbRes, seqRes, mlpRes}
	prog := float64(t0-startTS) / float64(endTS-startTS)
	band := 0
	if prog >= 0.75 {
		band = 2
	} else if prog >= 0.35 {
		band = 1
	}
	w := []float64{0.25, 0.25, 0.25, 0.25}
	if band < len(m.BlendWeights) && len(m.BlendWeights[band]) == 4 {
		w = m.BlendWeights[band]
	}

	var logEns float64
	for k, rVal := range rawRes {
		pk := diurnalPred * math.Exp(rVal)
		if pk < curS {
			pk = curS
		}
		logEns += w[k] * math.Log(pk)
	}
	finalF := math.Exp(logEns)
	if finalF < curS {
		finalF = curS
	}
	finalScore = int64(math.Round(finalF))
	return finalScore, expandFutureTrajectory(curS, finalF, finalScore, t0, endTS, trajSum), true
}
