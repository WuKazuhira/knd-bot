package pjsk

import (
	"context"
	"encoding/base64"
	"fmt"
	"log"
	"strconv"
	"strings"

	"github.com/kazuhira/go-pjsk-bot/internal/cards"
	"github.com/kazuhira/go-pjsk-bot/internal/draw"
	"github.com/kazuhira/go-pjsk-bot/internal/masterdata"
	"github.com/kazuhira/go-pjsk-bot/internal/onebot"
	"github.com/kazuhira/go-pjsk-bot/internal/profile"
	"github.com/kazuhira/go-pjsk-bot/internal/router"
	"github.com/kazuhira/go-pjsk-bot/internal/store"
)

var worldBloomFrameColorTop100 = map[string]bool{
	"100": true, "tb": true,
	"1000": false, "tk": false,
}

type worldBloomFrameArgs struct {
	Help         bool
	FrameID      int
	CharacterIDs []int
	CardID       int
	Trained      *bool
	PlayerName   string
}

type WorldBloomFrameModule struct {
	md      *masterdata.Loader
	aliases *cards.CharaAliasResolver
	draw    *draw.Client
	binds   *store.Store
	profile *profile.Fetcher
	// Python 全局帮助会响应时委托出去，避免双回复
	helpDelegate func(router.Request) bool
}

func NewWorldBloomFrameModule(md *masterdata.Loader, d *draw.Client, binds *store.Store, fetcher *profile.Fetcher, aliases *cards.CharaAliasResolver) *WorldBloomFrameModule {
	if aliases == nil {
		aliases = cards.NewCharaAliasResolver("")
	}
	return &WorldBloomFrameModule{md: md, aliases: aliases, draw: d, binds: binds, profile: fetcher}
}

func (m *WorldBloomFrameModule) Register(r *router.Router) {
	r.Register("wl边框", nil, m.handle)
}

const worldBloomFrameUsage = "用法：wl边框 <wl2/wl3> <100/tb 或 1000/tk> <角色缩写> [卡牌ID] [花前/花后] [名=玩家名]\nwl2 单角色边框仅传 1 个角色缩写；wl3 六部件边框支持 1 个或 6 个角色缩写（1个会重复6次）。\n玩家名支持 名=、名字=、name=、昵称=、id=；含空格时加引号，如 名=\"小明 同学\"。\n未指定卡牌时优先使用绑定账号的队长卡、称号和昵称，否则随机。\n国服 cnwl边框，台服 twwl边框；help/帮助/说明/用法 查看本说明。"

func (m *WorldBloomFrameModule) SetHelpDelegate(delegate func(router.Request) bool) {
	m.helpDelegate = delegate
}

func isWorldBloomHelpRequest(raw string) bool {
	switch strings.ToLower(strings.TrimSpace(raw)) {
	case "help", "帮助", "说明", "用法":
		return true
	default:
		return false
	}
}

func parseWorldBloomFrameArgs(raw string, aliases *cards.CharaAliasResolver) (worldBloomFrameArgs, error) {
	var parsed worldBloomFrameArgs
	tokens, err := splitWorldBloomArgs(strings.TrimSpace(raw))
	if err != nil {
		return parsed, err
	}
	if len(tokens) == 1 {
		switch strings.ToLower(tokens[0]) {
		case "help", "帮助", "说明", "用法":
			parsed.Help = true
			return parsed, nil
		}
	}
	if len(tokens) < 3 {
		return parsed, fmt.Errorf("参数不足：格式为 wl边框 <wl2/wl3> <100/tb 或 1000/tk> <角色缩写> [卡牌ID] [花前/花后]")
	}
	mode := strings.ToLower(tokens[0])
	if mode != "wl2" && mode != "wl3" {
		return parsed, fmt.Errorf("暂不支持该边框类型，目前仅支持 wl2 和 wl3")
	}
	isTop100, ok := worldBloomFrameColorTop100[strings.ToLower(tokens[1])]
	if !ok {
		return parsed, fmt.Errorf("边框颜色仅支持 100/tb 或 1000/tk")
	}

	rest, optional := tokens[2:], []string{}
	if mode == "wl2" {
		optional = rest[1:]
		if len(optional) > 0 && aliases != nil {
			if _, isNum := parseIntToken(optional[0]); !isNum && aliases.Resolve(strings.ToLower(optional[0])) > 0 {
				return parsed, fmt.Errorf("wl2 单角色边框仅支持提供 1 个角色缩写")
			}
		}
		roleTokens := rest[:1]
		if len(optional) > 3 {
			return parsed, fmt.Errorf("参数过多：角色缩写后最多再写卡牌ID、花前/花后和玩家名")
		}
		if aliases == nil {
			return parsed, fmt.Errorf("角色缩写解析暂不可用")
		}
		characterID := resolveCharacterAliasOrID(roleTokens[0], aliases)
		if characterID < 1 || characterID > 26 {
			return parsed, fmt.Errorf("无法识别角色缩写「%s」，请检查缩写后重试", roleTokens[0])
		}
		if isTop100 {
			parsed.FrameID = 10000 + characterID
		} else {
			parsed.FrameID = 10026 + characterID
		}
		parsed.CharacterIDs = []int{characterID}
	} else {
		var roleTokens []string
		if len(rest) >= 6 {
			optional = rest[6:]
			roleTokens = rest[:6]
		} else {
			secondIsNumeric := false
			if len(rest) >= 2 {
				_, secondIsNumeric = parseIntToken(rest[1])
			}
			if len(rest) >= 2 && !secondIsNumeric && aliases != nil && aliases.Resolve(strings.ToLower(rest[1])) > 0 {
				return parsed, fmt.Errorf("角色缩写需要正好提供 1 个或 6 个")
			}
			if len(rest) > 4 {
				return parsed, fmt.Errorf("参数过多：最多再写卡牌ID、花前/花后和玩家名")
			}
			optional = rest[1:]
			roleTokens = rest[:1]
		}
		if len(optional) > 3 {
			return parsed, fmt.Errorf("角色缩写需要正好提供 1 个或 6 个，后面最多再写卡牌ID、花前/花后和玩家名")
		}
		if aliases == nil {
			return parsed, fmt.Errorf("角色缩写解析暂不可用")
		}
		for _, alias := range roleTokens {
			characterID := resolveCharacterAliasOrID(alias, aliases)
			if characterID < 1 || characterID > 26 {
				return parsed, fmt.Errorf("无法识别角色缩写「%s」，请检查缩写后重试", alias)
			}
			parsed.CharacterIDs = append(parsed.CharacterIDs, characterID)
		}
		if len(parsed.CharacterIDs) == 1 {
			parsed.CharacterIDs = []int{parsed.CharacterIDs[0], parsed.CharacterIDs[0], parsed.CharacterIDs[0], parsed.CharacterIDs[0], parsed.CharacterIDs[0], parsed.CharacterIDs[0]}
		} else if len(parsed.CharacterIDs) != 6 {
			return parsed, fmt.Errorf("角色缩写需要正好提供 1 个或 6 个")
		}
		if isTop100 {
			parsed.FrameID = 20001
		} else {
			parsed.FrameID = 20002
		}
	}
	for _, token := range optional {
		lower := strings.ToLower(token)
		namePrefix := ""
		for _, prefix := range []string{"名字=", "名=", "name=", "昵称=", "id="} {
			if strings.HasPrefix(lower, prefix) {
				namePrefix = prefix
				break
			}
		}
		if namePrefix != "" {
			if parsed.PlayerName != "" {
				return parsed, fmt.Errorf("玩家名只能指定一次")
			}
			parsed.PlayerName = strings.TrimSpace(token[len(namePrefix):])
			if parsed.PlayerName == "" {
				return parsed, fmt.Errorf("玩家名不能为空，示例：名=小明")
			}
			continue
		}
		switch lower {
		case "花前", "normal":
			if parsed.Trained != nil {
				return parsed, fmt.Errorf("花前/花后参数只能指定一次")
			}
			value := false
			parsed.Trained = &value
		case "花后", "after_training":
			if parsed.Trained != nil {
				return parsed, fmt.Errorf("花前/花后参数只能指定一次")
			}
			value := true
			parsed.Trained = &value
		default:
			if parsed.CardID != 0 {
				return parsed, fmt.Errorf("无法识别参数「%s」，卡牌ID后可选花前或花后", token)
			}
			cardID, err := strconv.Atoi(token)
			if err != nil || cardID <= 0 {
				return parsed, fmt.Errorf("卡牌ID必须是大于 0 的数字，花前/花后仅支持这两个选项")
			}
			parsed.CardID = cardID
		}
	}
	return parsed, nil
}

func resolveCharacterAliasOrID(alias string, aliases *cards.CharaAliasResolver) int {
	characterID := aliases.Resolve(strings.ToLower(alias))
	if characterID == 0 {
		characterID, _ = strconv.Atoi(alias)
	}
	return characterID
}

type boundProfileInfo struct {
	leaderCardID     int
	leaderTrained    *bool
	leaderMasterRank *int
	profileName      string
	honors           any
}

func (m *WorldBloomFrameModule) boundProfileInfo(ctx context.Context, req router.Request) boundProfileInfo {
	var info boundProfileInfo
	if m.binds == nil || m.profile == nil {
		return info
	}
	uid, _, exists, err := m.binds.GetUserBind(ctx, req.Event.UserID, int(req.Server))
	if err != nil || !exists {
		return info
	}
	p, err := m.profile.GetProfile(ctx, strconv.FormatInt(uid, 10), int(req.Server))
	if err != nil || p == nil || len(p.UserDecks) == 0 || p.UserDecks[0] <= 0 {
		return info
	}
	info.leaderCardID = int(p.UserDecks[0])
	if len(p.SpecialTraining) > 0 {
		trained := p.SpecialTraining[0]
		info.leaderTrained = &trained
	}
	if len(p.DeckMasterRanks) > 0 {
		mr := p.DeckMasterRanks[0]
		info.leaderMasterRank = &mr
	}
	info.profileName = p.Name
	info.honors = p.Honors
	return info
}

func (m *WorldBloomFrameModule) handle(ctx context.Context, req router.Request) *onebot.ActionRequest {
	if isWorldBloomHelpRequest(req.Arg) {
		if m.helpDelegate != nil && m.helpDelegate(req) {
			return nil
		}
		return onebot.ReplyText(req.Event, worldBloomFrameUsage, false)
	}
	parsed, err := parseWorldBloomFrameArgs(req.Arg, m.aliases)
	if err != nil {
		return onebot.ReplyText(req.Event, err.Error(), true)
	}
	if parsed.CardID > 0 {
		if m.md == nil {
			return onebot.ReplyText(req.Event, "读取卡牌数据失败，请稍后重试", false)
		}
		cards, loadErr := m.md.Load("cards.json", int(req.Server))
		if loadErr != nil {
			return onebot.ReplyText(req.Event, "读取卡牌数据失败，请稍后重试", false)
		}
		found := false
		for _, card := range cards {
			if intField(card, "id") == parsed.CardID {
				found = true
				break
			}
		}
		if !found {
			return onebot.ReplyText(req.Event, fmt.Sprintf("没有卡牌 ID %d", parsed.CardID), true)
		}
	}

	if parsed.Help {
		if m.helpDelegate != nil && m.helpDelegate(req) {
			return nil
		}
		return onebot.ReplyText(req.Event, worldBloomFrameUsage, false)
	}
	if m.draw == nil {
		return onebot.ReplyText(req.Event, "pjsk-draw 客户端未配置，无法生成边框", false)
	}
	payload := map[string]any{"pjsk_type": int(req.Server), "help": parsed.Help}
	if !parsed.Help {
		payload["frame_id"] = parsed.FrameID
		payload["character_ids"] = parsed.CharacterIDs
		payload["card_id"] = parsed.CardID
		payload["trained"] = parsed.Trained
		payload["player_name"] = parsed.PlayerName
		if parsed.CardID == 0 {
			info := m.boundProfileInfo(ctx, req)
			payload["leader_card_id"] = info.leaderCardID
			payload["leader_trained"] = info.leaderTrained
			if info.leaderMasterRank != nil {
				payload["leader_master_rank"] = *info.leaderMasterRank
			}
			if info.profileName != "" {
				payload["profile_name"] = info.profileName
			}
			if info.honors != nil {
				payload["honors"] = info.honors
			}
		}
	}
	imageBytes, err := m.draw.Render(ctx, "world_bloom_frame", payload)
	if err != nil {
		log.Printf("[wl边框] renderer failed: %v", err)
		return onebot.ReplyText(req.Event, "World Bloom 边框或卡牌素材加载失败，请确认资源可用后重试", false)
	}
	return onebot.ReplyImage(req.Event, base64.StdEncoding.EncodeToString(imageBytes))
}
