package pjsk

import (
	"context"
	"regexp"
	"strconv"
	"strings"

	"github.com/kazuhira/go-pjsk-bot/internal/draw"
	"github.com/kazuhira/go-pjsk-bot/internal/masterdata"
	"github.com/kazuhira/go-pjsk-bot/internal/onebot"
	"github.com/kazuhira/go-pjsk-bot/internal/router"
)

type CardInfoModule struct {
	md      *masterdata.Loader
	draw    *draw.Client
	refresh *QueryRefresher
}

func NewCardInfoModule(md *masterdata.Loader, d *draw.Client, refreshers ...*QueryRefresher) *CardInfoModule {
	var refresh *QueryRefresher
	if len(refreshers) > 0 {
		refresh = refreshers[0]
	}
	return &CardInfoModule{md: md, draw: d, refresh: refresh}
}

func (m *CardInfoModule) Register(r *router.Router) {
	r.RegisterNumericSuffix("cardinfo", []string{"cn_cardinfo", "tw_cardinfo"}, m.handle)
}

var paramTypeMap = map[string]string{
	"performance": "param1",
	"vocal":       "param2",
	"technical":   "param2", "technique": "param2",
	"visual": "param3", "stamina": "param3",
}

func (m *CardInfoModule) handle(ctx context.Context, req router.Request) *onebot.ActionRequest {
	opts := parseQueryOptions(req.Arg)
	return m.handleArg(ctx, req, opts.Arg, opts.Refresh)
}

func (m *CardInfoModule) handleArg(ctx context.Context, req router.Request, arg string, refresh bool) *onebot.ActionRequest {
	cardID, ok := parseIntToken(strings.TrimSpace(arg))
	if !ok {
		return nil
	}
	server := int(req.Server)
	if refresh && m.refresh != nil {
		if err := m.refresh.Refresh(ctx, server, QueryRefreshCards); err != nil {
			return onebot.ReplyText(req.Event, "刷新卡面数据失败："+err.Error(), false)
		}
	}
	allcards, err := m.md.Load("cards.json", server)
	if err != nil {
		return onebot.ReplyText(req.Event, errBug, false)
	}

	card, found := orderedMasterItem(allcards, cardID, "releaseAt")
	if !found {
		return onebot.ReplyText(req.Event, "没有此id的卡面", false)
	}

	payload := m.buildPayload(card, server)
	img, err := m.draw.Render(ctx, "cardinfo", payload)
	if err != nil {
		return onebot.ReplyText(req.Event, errBug, false)
	}
	return onebot.ReplyImage(req.Event, base64Encode(img))
}

func (m *CardInfoModule) buildPayload(card map[string]any, server int) map[string]any {
	cardID := intField(card, "id")
	characterID := intField(card, "characterId")
	skillID := intField(card, "skillId")

	unit := "none"
	if su := strField(card, "supportUnit"); su != "none" && su != "" {
		unit = su
	}

	cardParameters := parseCardParameters(card["cardParameters"])

	releaseAt := ""
	if ts := intField(card, "releaseAt"); ts > 0 {
		releaseAt = fmtEventTime(int64(ts))
	}

	charaName := ""
	if chars, err := m.md.Load("gameCharacters.json", server); err == nil {
		for _, c := range chars {
			if intField(c, "id") == characterID {
				charaName = strings.TrimSpace(strField(c, "firstName") + " " + strField(c, "givenName"))
				if unit == "none" {
					if u := strField(c, "unit"); u != "" {
						unit = u
					}
				}
				break
			}
		}
	}

	srcLang := serverLangCode(server)
	gachaPhrase := map[string]any{}
	if gp := strField(card, "gachaPhrase"); gp != "-" && gp != "" {
		gachaPhrase[srcLang] = gp
	}
	cardSkillName := map[string]any{srcLang: strField(card, "cardSkillName")}

	// 非国服顺便带一份国服中文技能描述，数值仍按当前服算
	cardSkillDes := map[string]any{}
	var targetSkill map[string]any
	if skills, err := m.md.Load("skills.json", server); err == nil {
		targetSkill = findByIntID(skills, skillID)
		if targetSkill != nil {
			if desc := formatSkillDescription(targetSkill, strField(targetSkill, "description"), charaName); desc != "" {
				cardSkillDes[srcLang] = desc
			}
		}
	}
	if server != 2 && targetSkill != nil {
		if cnSkills, err := m.md.Load("skills.json", 2); err == nil {
			if cnSkill := findByIntID(cnSkills, skillID); cnSkill != nil {
				if cnDesc := formatSkillDescription(targetSkill, strField(cnSkill, "description"), charaName); cnDesc != "" {
					cardSkillDes["CN"] = cnDesc
				}
			}
		}
	}

	isLimited := cachedCardIndex(m.md, server).IsLimited(cardID)
	eventPayload := m.buildCardEventPayload(cardID, int64(intField(card, "releaseAt")), server)
	gachaPayload := m.buildCardGachaPayload(cardID, int64(intField(card, "releaseAt")), server)

	return map[string]any{
		"config": map[string]any{
			"event": len(eventPayload) > 0,
			"music": false,
			"gacha": len(gachaPayload) > 0,
		},
		"pjsk_type":      server,
		"id":             cardID,
		"characterId":    characterID,
		"costume3dId":    0,
		"skillId":        skillID,
		"unit":           unit,
		"cardRarityType": strField(card, "cardRarityType"),
		"attr":           strField(card, "attr"),
		"isLimited":      isLimited,
		"cardParameters": cardParameters,
		"releaseAt":      releaseAt,
		"charaName":      charaName,
		"prefix":         strField(card, "prefix"),
		"gachaPhrase":    gachaPhrase,
		"cardSkillName":  cardSkillName,
		"cardSkillDes":   cardSkillDes,
		"assets":         map[string]any{"card": strField(card, "assetbundleName"), "costume": map[string]any{}},
		"event":          eventPayload,
		"music":          map[string]any{},
		"gacha":          gachaPayload,
	}
}

type cardGachaEntry struct {
	ID          int
	Name        string
	StartAt     int64
	EndAt       int64
	RateGroupID int
}

type cardGachaIndex struct {
	pickups     map[int][]cardGachaEntry
	firstDetail map[int]cardGachaEntry
}

func (m *CardInfoModule) buildCardGachaPayload(cardID int, releaseTS int64, server int) map[string]any {
	val, err := m.md.Derived("card_gacha_index", server, []string{"gachas.json"}, func() (any, error) {
		gachas, err := m.md.Load("gachas.json", server)
		if err != nil {
			return nil, err
		}
		idx := &cardGachaIndex{
			pickups:     make(map[int][]cardGachaEntry),
			firstDetail: make(map[int]cardGachaEntry),
		}
		for _, g := range gachas {
			entry := cardGachaEntry{
				ID:          intField(g, "id"),
				Name:        strField(g, "name"),
				StartAt:     int64(intField(g, "startAt")),
				EndAt:       int64(intField(g, "endAt")),
				RateGroupID: intField(g, "gachaCardRarityRateGroupId"),
			}
			for _, p := range sliceOfMap(g["gachaPickups"]) {
				cid := intField(p, "cardId")
				if cid == 0 {
					continue
				}
				idx.pickups[cid] = append(idx.pickups[cid], entry)
			}
			for _, d := range sliceOfMap(g["gachaDetails"]) {
				cid := intField(d, "cardId")
				if cid == 0 {
					continue
				}
				cur, exists := idx.firstDetail[cid]
				if !exists || entry.StartAt < cur.StartAt || (entry.StartAt == cur.StartAt && entry.ID < cur.ID) {
					idx.firstDetail[cid] = entry
				}
			}
		}
		return idx, nil
	})
	if err != nil || val == nil {
		return map[string]any{}
	}
	idx, ok := val.(*cardGachaIndex)
	if !ok {
		return map[string]any{}
	}

	var chosen cardGachaEntry
	hasChosen := false
	if pickups := idx.pickups[cardID]; len(pickups) > 0 {
		for _, g := range pickups {
			// 优先匹配与卡牌实装时间一致的首发ピックアップ卡池
			if g.StartAt == releaseTS {
				if !hasChosen || g.ID < chosen.ID {
					chosen = g
					hasChosen = true
				}
				continue
			}
			if !hasChosen || (chosen.StartAt != releaseTS && (g.StartAt < chosen.StartAt || (g.StartAt == chosen.StartAt && g.ID < chosen.ID))) {
				chosen = g
				hasChosen = true
			}
		}
	} else if detail, exists := idx.firstDetail[cardID]; exists {
		chosen = detail
		hasChosen = true
	}
	if !hasChosen || chosen.ID == 0 {
		return map[string]any{}
	}
	return map[string]any{
		"id":                         chosen.ID,
		"name":                       chosen.Name,
		"startAt":                    fmtEventTime(chosen.StartAt),
		"endAt":                      fmtEventTime(chosen.EndAt),
		"gachaCardRarityRateGroupId": chosen.RateGroupID,
	}
}

var cardInfoCharaIconNames = map[int]string{
	1: "ick", 2: "saki", 3: "hnm", 4: "shiho",
	5: "mnr", 6: "hrk", 7: "airi", 8: "szk",
	9: "khn", 10: "an", 11: "akt", 12: "toya",
	13: "tks", 14: "emu", 15: "nene", 16: "rui",
	17: "knd", 18: "mfy", 19: "ena", 20: "mzk",
	21: "miku", 22: "rin", 23: "len", 24: "luka",
	25: "meiko", 26: "kaito",
}

func (m *CardInfoModule) buildCardEventPayload(cardID int, releaseTS int64, server int) map[string]any {
	eventCards, err := m.md.Load("eventCards.json", server)
	if err != nil {
		return map[string]any{}
	}
	events, err := m.md.Load("events.json", server)
	if err != nil {
		return map[string]any{}
	}
	eventByID := make(map[int]map[string]any, len(events))
	for _, e := range events {
		eventByID[intField(e, "id")] = e
	}

	var matchedEvent map[string]any
	matchedID := 0
	for _, ec := range eventCards {
		if intField(ec, "cardId") != cardID {
			continue
		}
		evID := intField(ec, "eventId")
		ev := eventByID[evID]
		if ev == nil {
			continue
		}
		if matchedEvent == nil || evID < matchedID {
			matchedEvent = ev
			matchedID = evID
		}
		if releaseTS > 0 && int64(intField(ev, "startAt")) == releaseTS {
			break
		}
	}
	if matchedEvent == nil {
		return map[string]any{}
	}

	bonusAttr := ""
	bonusChara := buildCardEventBonusCharacters(m.md, server, matchedID, strField(matchedEvent, "unit"), &bonusAttr)
	aggregateMS := int64(intField(matchedEvent, "aggregateAt"))
	return map[string]any{
		"id":              matchedID,
		"eventType":       strField(matchedEvent, "eventType"),
		"name":            strField(matchedEvent, "name"),
		"assetbundleName": strField(matchedEvent, "assetbundleName"),
		"startAt":         fmtEventTime(int64(intField(matchedEvent, "startAt"))),
		"aggregateAt":     fmtEventTime(aggregateMS + 1000),
		"bonuseattr":      bonusAttr,
		"bonusechara":     bonusChara,
	}
}

func buildCardEventBonusCharacters(md *masterdata.Loader, server, eventID int, eventUnit string, bonusAttr *string) []map[string]any {
	bonuses, err := md.Load("eventDeckBonuses.json", server)
	if err != nil {
		return nil
	}
	gcuRows, err := md.Load("gameCharacterUnits.json", server)
	if err != nil {
		return nil
	}
	gcuMap := make(map[int]map[string]any, len(gcuRows))
	for _, row := range gcuRows {
		gcuMap[intField(row, "id")] = row
	}

	type bonusEntry struct {
		charID int
		unit   string
	}
	var entries []bonusEntry
	seen := make(map[bonusEntry]bool)
	var fallbackEntries []bonusEntry
	fallbackSeen := make(map[bonusEntry]bool)

	for _, b := range bonuses {
		if intField(b, "eventId") != eventID {
			continue
		}
		if a := strField(b, "cardAttr"); a != "" && *bonusAttr == "" {
			*bonusAttr = a
		}
		gcuid := intField(b, "gameCharacterUnitId")
		if gcuid == 0 {
			continue
		}
		gcu := gcuMap[gcuid]
		if gcu == nil {
			continue
		}
		item := bonusEntry{
			charID: intField(gcu, "gameCharacterId"),
			unit:   strField(gcu, "unit"),
		}
		if floatField(b, "bonusRate") == 50 {
			if !seen[item] {
				seen[item] = true
				entries = append(entries, item)
			}
		} else if eventUnit != "" && eventUnit != "none" && item.unit == eventUnit {
			if !fallbackSeen[item] {
				fallbackSeen[item] = true
				fallbackEntries = append(fallbackEntries, item)
			}
		}
	}
	if len(entries) == 0 {
		entries = fallbackEntries
	}
	if len(entries) == 0 {
		return nil
	}

	// 将 6 名同团虚拟歌手合并为对应的团队 Miku 图标，避免活动页脚头像行溢出
	mergedVSUnit := ""
	if eventID >= 37 {
		vsCounts := map[string]int{}
		for _, e := range entries {
			if e.charID > 20 && e.unit != "" && e.unit != "piapro" {
				vsCounts[e.unit]++
			}
		}
		for u, cnt := range vsCounts {
			if cnt >= 6 {
				mergedVSUnit = u
				break
			}
		}
	}

	out := make([]map[string]any, 0, 6)
	addedMergedVS := false
	for _, e := range entries {
		if mergedVSUnit != "" && e.charID > 20 && e.unit == mergedVSUnit {
			if !addedMergedVS {
				addedMergedVS = true
				out = append(out, map[string]any{
					"asset": "chara_icon/miku_" + mergedVSUnit + ".png",
					"unit":  mergedVSUnit,
				})
			}
			continue
		}
		icon := cardInfoCharaIconNames[e.charID]
		if icon == "" {
			continue
		}
		out = append(out, map[string]any{
			"asset": "chara_icon/" + icon + ".png",
			"unit":  e.unit,
		})
	}
	return out
}

func parseCardParameters(raw any) map[string]any {
	out := map[string]any{}
	switch v := raw.(type) {
	case map[string]any:
		for ptype, powers := range v {
			out[ptype] = maxOfAny(powers)
		}
	case []any:
		for _, item := range v {
			im, ok := item.(map[string]any)
			if !ok {
				continue
			}
			ptype := strings.ToLower(strField(im, "cardParameterType"))
			if ptype == "" {
				continue
			}
			norm := ptype
			if mapped, ok := paramTypeMap[ptype]; ok {
				norm = mapped
			}
			power := intField(im, "power")
			if cur, ok := out[norm].(int); !ok || power > cur {
				out[norm] = power
			}
		}
	}
	return out
}

func maxOfAny(v any) int {
	switch p := v.(type) {
	case []any:
		best := 0
		for _, x := range p {
			if f, ok := x.(float64); ok && int(f) > best {
				best = int(f)
			}
		}
		return best
	case float64:
		return int(p)
	}
	return 0
}

var skillPlaceholderRe = regexp.MustCompile(`\{\{([^}]+)\}\}`)

func serverLangCode(server int) string {
	switch server {
	case 1:
		return "TW"
	case 2:
		return "CN"
	default:
		return "JP"
	}
}

func findByIntID(items []map[string]any, targetID int) map[string]any {
	for _, it := range items {
		if intField(it, "id") == targetID {
			return it
		}
	}
	return nil
}

func formatSkillNum(v float64) string {
	return strconv.FormatFloat(v, 'f', -1, 64)
}

func collapseLevels(vals []string) string {
	if len(vals) == 0 {
		return ""
	}
	first := vals[0]
	for _, v := range vals[1:] {
		if v != first {
			return strings.Join(vals, "/")
		}
	}
	return first
}

func skillDetails(effect map[string]any) []map[string]any {
	if effect == nil {
		return nil
	}
	return sliceOfMap(effect["skillEffectDetails"])
}

func skillEnhanceValue(effect map[string]any) float64 {
	if effect == nil {
		return 0
	}
	enh, _ := effect["skillEnhance"].(map[string]any)
	return floatField(enh, "activateEffectValue")
}

func formatSkillDescription(skill map[string]any, rawDesc, charaName string) string {
	if rawDesc == "" {
		return ""
	}
	effects := map[int]map[string]any{}
	for _, ef := range sliceOfMap(skill["skillEffects"]) {
		effects[intField(ef, "id")] = ef
	}
	out := skillPlaceholderRe.ReplaceAllStringFunc(rawDesc, func(match string) string {
		inner := match[2 : len(match)-2]
		parts := strings.SplitN(inner, ";", 2)
		if len(parts) < 2 {
			return ""
		}
		var ids []int
		for _, rawID := range strings.Split(parts[0], ",") {
			if id, ok := parseIntToken(strings.TrimSpace(rawID)); ok {
				ids = append(ids, id)
			}
		}
		if len(ids) == 0 {
			return ""
		}
		kind := strings.TrimSpace(parts[1])
		return resolveSkillPlaceholder(effects, ids, kind, charaName)
	})
	return strings.ReplaceAll(out, "  ", " ")
}

func resolveSkillPlaceholder(effects map[int]map[string]any, ids []int, kind, charaName string) string {
	switch kind {
	case "c":
		if charaName != "" {
			return charaName
		}
		return "?"
	case "e":
		for _, id := range ids {
			if ef := effects[id]; ef != nil {
				return formatSkillNum(skillEnhanceValue(ef))
			}
		}
		return "0"
	case "r":
		if len(ids) >= 2 && effects[ids[0]] != nil && effects[ids[1]] != nil {
			d0 := skillDetails(effects[ids[0]])
			d1 := skillDetails(effects[ids[1]])
			if len(d0) > 0 && len(d1) > 0 {
				v0 := formatSkillNum(floatField(d0[0], "activateEffectValue"))
				v1 := formatSkillNum(floatField(d1[len(d1)-1], "activateEffectValue"))
				if v0 == v1 {
					return v0
				}
				return v0 + "~" + v1
			}
		}
	case "o":
		if len(ids) >= 2 && effects[ids[0]] != nil && effects[ids[1]] != nil {
			d0 := skillDetails(effects[ids[0]])
			d1 := skillDetails(effects[ids[1]])
			vals := make([]string, 0, len(d0))
			for i := 0; i < len(d0) && i < len(d1); i++ {
				v2 := floatField(d1[i], "activateEffectValue2")
				if v2 == 0 {
					v2 = floatField(d1[i], "activateEffectValue")
				}
				vals = append(vals, formatSkillNum(floatField(d0[i], "activateEffectValue")+v2))
			}
			return collapseLevels(vals)
		}
	case "u":
		if len(ids) >= 2 && effects[ids[0]] != nil && effects[ids[1]] != nil {
			d0 := skillDetails(effects[ids[0]])
			d1 := skillDetails(effects[ids[1]])
			vals := make([]string, 0, len(d0))
			for i := 0; i < len(d0) && i < len(d1); i++ {
				vals = append(vals, formatSkillNum(floatField(d0[i], "activateEffectValue")+floatField(d1[i], "activateEffectValue")))
			}
			return collapseLevels(vals)
		}
	case "v":
		if len(ids) == 2 && effects[ids[0]] != nil && effects[ids[1]] != nil {
			d0 := skillDetails(effects[ids[0]])
			d1 := skillDetails(effects[ids[1]])
			if len(d0) == len(d1) && len(d0) > 0 {
				vals := make([]string, 0, len(d0))
				for i := range d0 {
					vals = append(vals, formatSkillNum(floatField(d0[i], "activateEffectValue")+floatField(d1[i], "activateEffectValue")))
				}
				return collapseLevels(vals)
			}
		}
	}

	var vals []string
	for _, id := range ids {
		ef := effects[id]
		if ef == nil {
			continue
		}
		enh := skillEnhanceValue(ef)
		for _, item := range skillDetails(ef) {
			switch kind {
			case "d":
				vals = append(vals, formatSkillNum(floatField(item, "activateEffectDuration")))
			case "m":
				vals = append(vals, formatSkillNum(floatField(item, "activateEffectValue")+5*enh))
			default:
				vals = append(vals, formatSkillNum(floatField(item, "activateEffectValue")))
			}
		}
		if kind == "s" && len(vals) > 0 {
			break
		}
	}
	return collapseLevels(vals)
}
