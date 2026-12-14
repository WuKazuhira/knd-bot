package pjsk

import (
	"context"
	"strings"
	"time"

	"github.com/kazuhira/go-pjsk-bot/internal/draw"
	"github.com/kazuhira/go-pjsk-bot/internal/masterdata"
	"github.com/kazuhira/go-pjsk-bot/internal/notifysub"
	"github.com/kazuhira/go-pjsk-bot/internal/onebot"
	"github.com/kazuhira/go-pjsk-bot/internal/router"
)

var serverNameCN = map[int]string{0: "日服", 1: "台服", 2: "国服"}

var kindLabel = map[string]string{
	notifysub.KindMusic:   "新曲通知",
	notifysub.KindVLive:   "虚拟Live通知",
	notifysub.KindNewCard: "新卡速递",
	notifysub.KindCostume: "新服装速报",
}

type SubscribeModule struct {
	md      *masterdata.Loader
	draw    *draw.Client
	subs    *notifysub.Store
	super   map[int64]bool
	newCard *NewCardSubscriptionSource
}

func NewSubscribeModule(md *masterdata.Loader, d *draw.Client, subs *notifysub.Store, supers []int64, newCards ...*NewCardSubscriptionSource) *SubscribeModule {
	set := make(map[int64]bool, len(supers))
	for _, s := range supers {
		set[s] = true
	}
	var newCard *NewCardSubscriptionSource
	if len(newCards) > 0 {
		newCard = newCards[0]
	}
	return &SubscribeModule{md: md, draw: d, subs: subs, super: set, newCard: newCard}
}

func (m *SubscribeModule) Register(r *router.Router) {
	r.Register("虚拟live", []string{"vlive", "pjsklive列表"}, m.handleVlive)
	r.Register("新卡速报", []string{"新卡速递", "pjsk新卡速报", "pjsk新卡速递", "新卡情报", "pjsk新卡情报", "新卡", "pjsk新卡", "leak", "pjskleak"}, m.handleNewCard)
	r.Register("新服装速报", []string{
		"新服装速递", "pjsk新服装速报", "pjsk新服装速递",
		"新服装情报", "pjsk新服装情报", "新服装", "pjsk新服装",
		"新衣服速报", "新衣服速递", "pjsk新衣服速报", "pjsk新衣服速递",
		"新衣服情报", "pjsk新衣服情报", "新衣服", "pjsk新衣服",
		"服装速报", "服装速递", "服装情报",
		"pjsk服装速报", "pjsk服装速递", "pjsk服装情报",
	}, m.handleCostume)
	r.Register("查服装", []string{"pjsk查服装"}, m.handleCardCostume)
	if m.subs == nil {
		return
	}
	r.Register("pjsk开启新曲通知", []string{"pjsk新曲通知开启"}, m.groupSubHandler(notifysub.KindMusic, true))
	r.Register("pjsk关闭新曲通知", []string{"pjsk新曲通知关闭"}, m.groupSubHandler(notifysub.KindMusic, false))
	r.Register("pjsk开启live通知", []string{"pjsk开启Live通知"}, m.groupSubHandler(notifysub.KindVLive, true))
	r.Register("pjsk关闭live通知", []string{"pjsk关闭Live通知"}, m.groupSubHandler(notifysub.KindVLive, false))
	r.Register("pjsk开启新卡通知", []string{"pjsk新卡通知开启"}, m.newCardGroupHandler(true))
	r.Register("pjsk关闭新卡通知", []string{"pjsk新卡通知关闭"}, m.newCardGroupHandler(false))
	r.Register("pjsk开启新服装通知", []string{"pjsk新服装通知开启"}, m.costumeGroupHandler(true))
	r.Register("pjsk关闭新服装通知", []string{"pjsk新服装通知关闭"}, m.costumeGroupHandler(false))
	r.Register("pjsk新曲提醒", nil, m.userSubHandler(notifysub.KindMusic, true))
	r.Register("pjsk取消新曲提醒", nil, m.userSubHandler(notifysub.KindMusic, false))
	r.Register("pjsklive提醒", nil, m.userSubHandler(notifysub.KindVLive, true))
	r.Register("pjsk取消live提醒", nil, m.userSubHandler(notifysub.KindVLive, false))
	r.Register("pjsk订阅状态", nil, m.handleStatus)
}

func serverShort(serverType int) string {
	switch serverType {
	case 1:
		return "tw"
	case 2:
		return "cn"
	default:
		return "jp"
	}
}

func (m *SubscribeModule) isAdmin(e onebot.MessageEvent) bool {
	if m.super[e.UserID] {
		return true
	}
	return e.Sender.Role == "admin" || e.Sender.Role == "owner"
}

func (m *SubscribeModule) groupSubHandler(kind string, on bool) router.Handler {
	return func(ctx context.Context, req router.Request) *onebot.ActionRequest {
		if !req.Event.IsGroup() {
			return nil
		}
		if !m.isAdmin(req.Event) {
			return nil
		}
		server := serverShort(int(req.Server))
		name := serverNameCN[int(req.Server)]
		groupID := itoa64(req.Event.GroupID)
		label := kindLabel[kind]
		if on {
			added, err := m.subs.Add(ctx, groupID, "", server, kind)
			if err != nil {
				return onebot.ReplyText(req.Event, errBug, false)
			}
			if added {
				return onebot.ReplyText(req.Event, "✅ 已开启本群"+label+"（"+name+"）", false)
			}
			return onebot.ReplyText(req.Event, "本群已开启"+label+"（"+name+"），无需重复操作", false)
		}
		removed, err := m.subs.RemoveGroup(ctx, groupID, server, kind)
		if err != nil {
			return onebot.ReplyText(req.Event, errBug, false)
		}
		if removed > 0 {
			if removed > 1 {
				return onebot.ReplyText(req.Event,
					"✅ 已关闭本群"+label+"（"+name+"），并清理了 "+itoa64(int64(removed-1))+" 条个人提醒", false)
			}
			return onebot.ReplyText(req.Event, "✅ 已关闭本群"+label+"（"+name+"）", false)
		}
		return onebot.ReplyText(req.Event, "本群没有开启"+label+"（"+name+"）", false)
	}
}

func (m *SubscribeModule) newCardGroupHandler(on bool) router.Handler {
	return func(ctx context.Context, req router.Request) *onebot.ActionRequest {
		if int(req.Server) != 0 {
			return onebot.ReplyText(req.Event, "新卡速递订阅仅支持日服", false)
		}
		if !req.Event.IsGroup() || !m.isAdmin(req.Event) {
			return nil
		}
		groupID := itoa64(req.Event.GroupID)
		if on {
			added, err := m.subs.Add(ctx, groupID, "", "jp", notifysub.KindNewCard)
			if err != nil {
				return onebot.ReplyText(req.Event, errBug, false)
			}
			if added {
				return onebot.ReplyText(req.Event, "✅ 已开启本群新卡速递（日服）", false)
			}
			return onebot.ReplyText(req.Event, "本群已开启新卡速递（日服），无需重复操作", false)
		}
		removed, err := m.subs.RemoveGroup(ctx, groupID, "jp", notifysub.KindNewCard)
		if err != nil {
			return onebot.ReplyText(req.Event, errBug, false)
		}
		if removed > 0 {
			return onebot.ReplyText(req.Event, "✅ 已关闭本群新卡速递（日服）", false)
		}
		return onebot.ReplyText(req.Event, "本群没有开启新卡速递（日服）", false)
	}
}

func (m *SubscribeModule) handleNewCard(ctx context.Context, req router.Request) *onebot.ActionRequest {
	if int(req.Server) != 0 {
		return onebot.ReplyText(req.Event, "新卡速递仅支持日服", false)
	}
	if m.newCard == nil {
		return onebot.ReplyText(req.Event, "新卡速递暂不可用，请稍后再试", false)
	}
	item, ok, err := m.newCard.BuildLatest(ctx, true)
	if err != nil {
		return onebot.ReplyText(req.Event, "获取新卡情报失败："+err.Error(), false)
	}
	if !ok || len(item.ForwardNodes) == 0 {
		return onebot.ReplyText(req.Event, "当前没有可用新卡情报", false)
	}
	return onebot.SendForwardAction(req.Event, item.ForwardNodes)
}

func (m *SubscribeModule) userSubHandler(kind string, on bool) router.Handler {
	return func(ctx context.Context, req router.Request) *onebot.ActionRequest {
		if !req.Event.IsGroup() {
			return nil
		}
		server := serverShort(int(req.Server))
		name := serverNameCN[int(req.Server)]
		groupID := itoa64(req.Event.GroupID)
		userID := itoa64(req.Event.UserID)
		label := kindLabel[kind]
		if on {
			subbed, err := m.subs.IsGroupSubbed(ctx, kind, server, groupID)
			if err != nil {
				return onebot.ReplyText(req.Event, errBug, false)
			}
			if !subbed {
				which := "新曲"
				if kind == notifysub.KindVLive {
					which = "live"
				}
				return onebot.ReplyText(req.Event,
					"本群还没有开启"+label+"（"+name+"），请先让管理员发送 pjsk开启"+which+"通知", true)
			}
			added, err := m.subs.Add(ctx, groupID, userID, server, kind)
			if err != nil {
				return onebot.ReplyText(req.Event, errBug, false)
			}
			if added {
				return onebot.ReplyText(req.Event, "✅ 已订阅"+label+"（"+name+"）的@提醒", true)
			}
			return onebot.ReplyText(req.Event, "你已经订阅过了哦", true)
		}
		removed, err := m.subs.Remove(ctx, groupID, userID, server, kind)
		if err != nil {
			return onebot.ReplyText(req.Event, errBug, false)
		}
		if removed {
			return onebot.ReplyText(req.Event, "✅ 已取消"+label+"（"+name+"）的@提醒", true)
		}
		return onebot.ReplyText(req.Event, "你没有订阅过这个提醒哦", true)
	}
}

func (m *SubscribeModule) handleStatus(ctx context.Context, req router.Request) *onebot.ActionRequest {
	if !req.Event.IsGroup() {
		return nil
	}
	subs, err := m.subs.GroupStatus(ctx, itoa64(req.Event.GroupID))
	if err != nil {
		return onebot.ReplyText(req.Event, errBug, false)
	}
	if len(subs) == 0 {
		return onebot.ReplyText(req.Event, "本群没有开启通知订阅（SK/MSR 订阅请查看各自功能帮助）。可用：pjsk开启新曲通知 / pjsk开启live通知 / pjsk开启新卡通知 / pjsk开启新服装通知", false)
	}
	nameByShort := map[string]string{"jp": "日服", "cn": "国服", "tw": "台服"}
	lines := []string{"本群 PJSK 通知订阅（新曲/Live/新卡/服装）：", "SK/MSR 订阅由各自功能管理，可用 knd sk help / knd msr help 查看。"}
	for _, s := range subs {
		name := nameByShort[s.Server]
		if name == "" {
			name = s.Server
		}
		label := kindLabel[s.Kind]
		if label == "" {
			label = s.Kind
		}
		if s.QQID == "" {
			lines = append(lines, "· "+label+"（"+name+"）：群推送已开启")
		} else {
			lines = append(lines, "  - @提醒："+s.QQID+"（"+label+"/"+name+"）")
		}
	}
	return onebot.ReplyText(req.Event, strings.Join(lines, "\n"), false)
}

func isNotifiableVlive(v map[string]any, nowMS int64) bool {
	if strField(v, "virtualLiveType") == "beginner" {
		return false
	}
	start := int64(intField(v, "startAt"))
	end := int64(intField(v, "endAt"))
	if end <= nowMS {
		return false
	}
	return end-start < int64(30*24*3600*1000)
}

func (m *SubscribeModule) handleVlive(ctx context.Context, req router.Request) *onebot.ActionRequest {
	server := int(req.Server)
	name := serverNameCN[server]
	vlives, err := loadCompactVLives(m.md, server)
	if err != nil {
		return onebot.ReplyText(req.Event, "当前"+name+"没有7天内的虚拟Live", false)
	}
	nowMS := time.Now().UnixMilli()
	withinMS := int64(7 * 24 * 3600 * 1000)
	var recent []map[string]any
	for _, v := range vlives {
		if !isNotifiableVlive(v, nowMS) {
			continue
		}
		start := int64(intField(v, "startAt"))
		if start-nowMS < withinMS {
			recent = append(recent, v)
		}
	}
	if len(recent) == 0 {
		return onebot.ReplyText(req.Event, "当前"+name+"没有7天内的虚拟Live", false)
	}
	img, err := m.draw.Render(ctx, "vlive_cards", map[string]any{
		"title":     "近期虚拟Live（" + name + "）",
		"vlives":    recent,
		"footer":    "KNDBOT · 虚拟Live",
		"pjsk_type": server,
	})
	if err != nil {
		return onebot.ReplyText(req.Event, errBug, false)
	}
	return onebot.ReplyImage(req.Event, base64Encode(img))
}
