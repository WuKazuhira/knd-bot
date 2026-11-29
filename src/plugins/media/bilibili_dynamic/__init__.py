import asyncio
from collections import OrderedDict
from datetime import datetime

from nonebot import get_bots, get_driver, on_command, on_notice
from nonebot.adapters.onebot.v11 import (
    ActionFailed,
    Bot,
    GroupDecreaseNoticeEvent,
    GroupMessageEvent,
    Message,
    MessageEvent,
    MessageSegment,
)
from nonebot.internal.matcher import Matcher
from nonebot.params import CommandArg

from config.path_config import DATA_PATH
from manager import Config, group_manager, plugins2settings_manager, plugins_manager
from services import logger
from utils.utils import scheduler

from ._api import BilibiliError, Dynamic, DynamicClient, LiveRoom, parse_uid
from ._notify import DynamicPushService
from ._render import render_dynamic_card, render_live_card
from ._store import SubscriptionStore

__plugin_name__ = 'B站动态订阅'
__plugin_type__ = '实用工具'
__plugin_version__ = 0.2
__plugin_usage__ = """
    帮助：knd B站动态订阅 help

usage：
    订阅Bilibili用户后，将他的新动态卡片与开播提醒自动推送到本群。
    指令：
        订阅B站动态 <UID>                 添加本群订阅（群主/管理员/超级用户）
        取消B站动态 <UID>                 取消本群订阅（群主/管理员/超级用户）
        B站动态订阅列表                   查看本群订阅及动态/直播/全体状态
        已开播                            查看本群已关注主播当前谁正在直播
        开启直播 <UID> / 关闭直播 <UID>   开关本群某主播开播提醒
        开启动态 <UID> / 关闭动态 <UID>   开关本群某主播动态推送
        开启B站全体 <UID> / 关闭B站全体 <UID>  开播时是否@全体成员（默认关）
    支持bilibili别名（如 订阅bilibili动态 123 / 订阅B站 123）。
    UID是用户空间地址中的数字，不支持昵称搜索，首次订阅不补发历史。
""".strip()
__plugin_settings__ = {
    'default_status': True,
    'cmd': [
        'B站动态订阅',
        '订阅B站动态',
        '取消B站动态',
        'B站动态订阅列表',
        '订阅b站动态',
        '取消b站动态',
        'b站动态订阅列表',
        'b站动态订阅',
        'bilibili动态订阅',
        '订阅bilibili动态',
        '取消bilibili动态',
        'bilibili动态订阅列表',
        '订阅B站',
        '订阅b站',
        '关注B站',
        '关注b站',
        '取消B站',
        '取消b站',
        '取关B站',
        '取关b站',
        '已开播',
        'B站直播列表',
        'b站直播列表',
        '谁在直播',
        '开启直播',
        '关闭直播',
        '开启动态',
        '关闭动态',
        '开启B站全体',
        '开启b站全体',
        '关闭B站全体',
        '关闭b站全体',
    ],
}
__plugin_cd_limit__ = {'cd': 5, 'limit_type': 'user', 'rst': '别急，[cd]秒后再用！'}
__plugin_configs__ = {
    'COOKIE': {'value': '', 'help': '部署者提供的B站Cookie，仅用于请求B站，修改后重启。', 'default_value': ''},
    'PROXY': {'value': '', 'help': '可选HTTP代理地址，修改后重启。', 'default_value': ''},
    'POLL_INTERVAL': {'value': 60, 'help': '动态与直播检查间隔（秒），最低30秒。', 'default_value': 60},
    'REQUEST_TIMEOUT': {'value': 20, 'help': 'B站请求超时（秒），修改后重启。', 'default_value': 20},
    'MAX_SUBSCRIPTIONS': {'value': 20, 'help': '每个Bot在每个群允许的最大订阅数量。', 'default_value': 20},
    'DYNAMIC_CARD': {'value': True, 'help': '是否把动态渲染为B站卡片图片推送。', 'default_value': True},
    'LIVE_NOTIFY': {'value': True, 'help': '是否启用B站开播通知推送。', 'default_value': True},
    'LIVE_OFF_NOTIFY': {'value': False, 'help': '是否推送下播提醒与直播时长。', 'default_value': False},
    'LIVE_AT_ALL': {'value': True, 'help': '是否允许开启了全体开关的主播开播时@全体成员。', 'default_value': True},
}

subscribe = on_command(
    '订阅B站动态',
    aliases={'订阅b站动态', '订阅bilibili动态', '订阅B站', '订阅b站', '关注B站', '关注b站'},
    priority=5,
    block=True,
)
unsubscribe = on_command(
    '取消B站动态',
    aliases={'取消b站动态', '取消bilibili动态', '取消B站', '取消b站', '取关B站', '取关b站'},
    priority=5,
    block=True,
)
subscription_list = on_command(
    'B站动态订阅列表',
    aliases={'b站动态订阅列表', 'bilibili动态订阅列表', 'B站订阅列表', 'b站订阅列表'},
    priority=5,
    block=True,
)
live_now_cmd = on_command('已开播', aliases={'B站直播列表', 'b站直播列表', '谁在直播'}, priority=5, block=True)
live_on_cmd = on_command('开启直播', priority=5, block=True)
live_off_cmd = on_command('关闭直播', priority=5, block=True)
dynamic_on_cmd = on_command('开启动态', priority=5, block=True)
dynamic_off_cmd = on_command('关闭动态', priority=5, block=True)
at_on_cmd = on_command('开启B站全体', aliases={'开启b站全体', '开启直播全体'}, priority=5, block=True)
at_off_cmd = on_command('关闭B站全体', aliases={'关闭b站全体', '关闭直播全体'}, priority=5, block=True)
group_leave = on_notice(priority=5, block=False)

_service = None
_group_ids = {}
_stopping = False
_scheduled_interval = None
_card_cache: OrderedDict[tuple[str, int], bytes] = OrderedDict()
_MAX_CARD_CACHE = 16


def _int_config(key, default, minimum, maximum):
    try:
        value = int(Config.get_config('bilibili_dynamic', key, default))
    except (ValueError, TypeError):
        value = default
    return max(minimum, min(maximum, value))


def _bool_config(key, default: bool) -> bool:
    raw = Config.get_config('bilibili_dynamic', key, default)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        lowered = raw.strip().lower()
        if lowered in {'1', 'true', 'yes', 'on'}:
            return True
        if lowered in {'0', 'false', 'no', 'off'}:
            return False
    return bool(raw) if raw is not None else default


def _is_admin(bot, event):
    return event.sender.role in {'owner', 'admin'} or str(event.user_id) in bot.config.superusers


def _enabled(subscription):
    group_id = subscription.group_id
    level = group_manager.get_group_level(group_id)
    required = plugins2settings_manager.get_plugin_data('bilibili_dynamic').get('level', 5)
    return (
        level >= 0
        and level >= required
        and group_id in _group_ids.get(subscription.bot_id, set())
        and group_manager.check_group_bot_status(group_id)
        and group_manager.get_plugin_status('bilibili_dynamic', group_id)
        and group_manager.get_plugin_status('bilibili_dynamic', group_id, True)
        and plugins_manager.get_plugin_status('bilibili_dynamic', 'all')
        and plugins_manager.get_plugin_status('bilibili_dynamic', 'group')
    )


def _kind_label(kind: str) -> str:
    return {
        'DYNAMIC_TYPE_WORD': '发布了文字动态',
        'DYNAMIC_TYPE_DRAW': '发布了图文动态',
        'DYNAMIC_TYPE_AV': '发布了新投稿',
        'DYNAMIC_TYPE_ARTICLE': '发布了专栏',
        'DYNAMIC_TYPE_FORWARD': '转发了动态',
    }.get(kind, '发布了新动态')


def _message(item: Dynamic, include_images=True):
    timestamp = datetime.fromtimestamp(item.published_at).strftime('%Y-%m-%d %H:%M') if item.published_at else ''
    text = f'{item.name}（UID:{item.uid}）{_kind_label(item.kind)}\n{timestamp}\n{item.text}'
    # 动态正文走 text 段，避免里面的 CQ 码被解析
    message = Message(MessageSegment.text(text.strip()))
    if include_images:
        for url in item.images[:3]:
            message += MessageSegment.image(url)
    message += MessageSegment.text(f'\n{item.url}')
    return message


def _format_duration(seconds: int) -> str:
    seconds = max(0, int(seconds))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f'{days}天')
    if hours:
        parts.append(f'{hours}小时')
    if minutes:
        parts.append(f'{minutes}分钟')
    if not parts:
        parts.append(f'{secs}秒')
    return ''.join(parts)


def _put_card_cache(cache_key: tuple[str, int], data: bytes) -> None:
    _card_cache[cache_key] = data
    _card_cache.move_to_end(cache_key)
    while len(_card_cache) > _MAX_CARD_CACHE:
        _card_cache.popitem(last=False)


async def _get_dynamic_card(client: DynamicClient, item: Dynamic) -> bytes | None:
    if not _bool_config('DYNAMIC_CARD', True):
        return None
    cache_key = ('dyn', item.id)
    if cache_key in _card_cache:
        _card_cache.move_to_end(cache_key)
        return _card_cache[cache_key]
    try:
        pic = await render_dynamic_card(client, item)
        if pic:
            _put_card_cache(cache_key, pic)
        return pic
    except Exception as error:
        logger.warning(f'[B站动态订阅] 动态 {item.id} 卡片渲染失败，降级文字发送：{type(error).__name__}')
        return None


async def _get_live_card(client: DynamicClient, room: LiveRoom) -> bytes | None:
    if not _bool_config('DYNAMIC_CARD', True):
        return None
    cache_key = ('live', hash((room.uid, room.live_time, room.title)) & 0x7FFFFFFF)
    if cache_key in _card_cache:
        _card_cache.move_to_end(cache_key)
        return _card_cache[cache_key]
    try:
        pic = await render_live_card(client, room)
        if pic:
            _put_card_cache(cache_key, pic)
        return pic
    except Exception as error:
        logger.warning(f'[B站直播推送] 主播 {room.uid} 直播卡片渲染失败，降级文本发送：{type(error).__name__}')
        return None


async def _send(bot_id, group_id, item: Dynamic):
    bot = get_bots().get(bot_id)
    if not isinstance(bot, Bot):
        raise RuntimeError('机器人已离线')
    service = _get_service()
    card_bytes = await _get_dynamic_card(service.client, item)
    if card_bytes:
        card_msg = (
            Message(MessageSegment.text(f'{item.name} {_kind_label(item.kind)}\n'))
            + MessageSegment.image(card_bytes)
            + MessageSegment.text(f'\n{item.url}')
        )
        try:
            await bot.send_group_msg(group_id=group_id, message=card_msg)
            return
        except ActionFailed:
            pass
    try:
        await bot.send_group_msg(group_id=group_id, message=_message(item))
    except ActionFailed:
        if not item.images:
            raise
        await bot.send_group_msg(group_id=group_id, message=_message(item, include_images=False))


async def _send_live(bot_id: str, group_id: int, room: LiveRoom, is_live: bool, duration_sec: int, at_all: bool):
    bot = get_bots().get(bot_id)
    if not isinstance(bot, Bot):
        raise RuntimeError('机器人已离线')
    name = room.uname or f'UID {room.uid}'
    if not is_live:
        duration_text = f'，本次直播时长 {_format_duration(duration_sec)}' if duration_sec > 0 else ''
        await bot.send_group_msg(group_id=group_id, message=Message(MessageSegment.text(f'{name} 下播了{duration_text}。')))
        return

    service = _get_service()
    card_bytes = await _get_live_card(service.client, room)
    prefix = MessageSegment.at('all') + MessageSegment.text(' ') if (at_all and _bool_config('LIVE_AT_ALL', True)) else Message()

    if card_bytes:
        msg = prefix + MessageSegment.text(f'{name} 开播啦！\n') + MessageSegment.image(card_bytes) + MessageSegment.text(f'\n{room.url}')
    else:
        area_line = f'分区：{room.area}\n' if room.area else ''
        msg = prefix + MessageSegment.text(f'{name} 开播啦！\n{area_line}标题：{room.title}\n')
        if room.cover:
            msg += MessageSegment.image(room.cover)
        msg += MessageSegment.text(f'\n{room.url}')

    try:
        await bot.send_group_msg(group_id=group_id, message=msg)
    except ActionFailed:
        if at_all and _bool_config('LIVE_AT_ALL', True):
            # 非群管理或全体次数用尽时，去掉 @all 重试一次
            fallback = Message(msg[2:]) if len(msg) > 2 else msg
            await bot.send_group_msg(group_id=group_id, message=fallback)
        elif card_bytes:
            area_line = f'分区：{room.area}\n' if room.area else ''
            text_only = Message(MessageSegment.text(f'{name} 开播啦！\n{area_line}标题：{room.title}\n{room.url}'))
            await bot.send_group_msg(group_id=group_id, message=text_only)
        else:
            raise


def _get_service():
    global _service
    if _stopping:
        raise RuntimeError('动态订阅服务正在关闭')
    if _service is None:
        client = DynamicClient(
            cookie=str(Config.get_config('bilibili_dynamic', 'COOKIE', '') or ''),
            proxy=str(Config.get_config('bilibili_dynamic', 'PROXY', '') or ''),
            timeout=_int_config('REQUEST_TIMEOUT', 20, 5, 120),
        )
        store = SubscriptionStore(DATA_PATH / 'bilibili_dynamic' / 'subscription.db')
        _service = DynamicPushService(
            store,
            client,
            _send,
            _enabled,
            logger,
            send_live=_send_live,
            live_enabled=lambda: _bool_config('LIVE_NOTIFY', True),
            live_off_enabled=lambda: _bool_config('LIVE_OFF_NOTIFY', False),
        )
    return _service


async def _check_group(matcher, event):
    if not isinstance(event, GroupMessageEvent):
        await matcher.finish('这个功能只能在群里使用哦。')


async def _handle_flag(bot: Bot, matcher: Matcher, event: MessageEvent, msg: Message, field: str, value: bool, label: str, usage: str):
    await _check_group(matcher, event)
    if not _is_admin(bot, event):
        await matcher.finish('请让群主、管理员或超级用户来修改B站订阅设置哦。')
    uid = parse_uid(msg.extract_plain_text().strip())
    if uid is None:
        await matcher.finish(f'使用方法：{usage} <UID>')
    try:
        sub = await _get_service().store.set_flag(bot.self_id, event.group_id, uid, field, value)
    except Exception as error:
        logger.warning(f'[B站动态订阅] 更新开关失败：{type(error).__name__}')
        await matcher.finish('设置失败，请稍后重试。')
    if sub is None:
        await matcher.finish(f'本群还没有订阅 UID {uid}，请先发送：订阅B站动态 {uid}')
    action = '开启' if value else '关闭'
    await matcher.finish(f'已为 {sub.name}（UID:{uid}）{action}{label}。')


@subscribe.handle()
async def _(bot: Bot, matcher: Matcher, event: MessageEvent, msg: Message = CommandArg()):
    await _check_group(matcher, event)
    if not _is_admin(bot, event):
        await matcher.finish('请让群主、管理员或超级用户来添加动态订阅哦。')
    uid = parse_uid(msg.extract_plain_text().strip())
    if uid is None:
        await matcher.finish('使用方法：订阅B站动态 <UID>，UID需要是用户空间地址中的正整数。')
    limit = _int_config('MAX_SUBSCRIPTIONS', 20, 1, 100)
    try:
        result = await _get_service().subscribe(bot.self_id, event.group_id, uid, limit)
    except BilibiliError as error:
        await matcher.finish(f'订阅未保存：{error.message}（错误码：{error.code}）')
    except Exception as error:
        logger.warning(f'[B站动态订阅] 添加订阅失败：{type(error).__name__}')
        await matcher.finish('订阅失败，请稍后重试或联系部署者检查存储和网络配置。')
    if result == 'exists':
        await matcher.finish(f'本群已经订阅 UID {uid} 了哦。')
    if result == 'limit':
        await matcher.finish(f'本群最多订阅 {limit} 个B站用户，请先取消不需要的订阅。')
    logger.info(f'[B站动态订阅] 群 {event.group_id} 订阅 UID {uid}')
    await matcher.finish(f'已订阅 UID {uid}（默认开启动态与开播提醒），之后有新动态或开播会自动推送到本群。')


@unsubscribe.handle()
async def _(bot: Bot, matcher: Matcher, event: MessageEvent, msg: Message = CommandArg()):
    await _check_group(matcher, event)
    if not _is_admin(bot, event):
        await matcher.finish('请让群主、管理员或超级用户来取消动态订阅哦。')
    uid = parse_uid(msg.extract_plain_text().strip())
    if uid is None:
        await matcher.finish('使用方法：取消B站动态 <UID>')
    try:
        removed = await _get_service().unsubscribe(bot.self_id, event.group_id, uid)
    except Exception as error:
        logger.warning(f'[B站动态订阅] 取消订阅失败：{type(error).__name__}')
        await matcher.finish('取消失败，请稍后重试。')
    await matcher.finish(f'已取消本群对 UID {uid} 的B站订阅。' if removed else f'本群还没有订阅 UID {uid}。')


@subscription_list.handle()
async def _(bot: Bot, matcher: Matcher, event: MessageEvent):
    await _check_group(matcher, event)
    try:
        subscriptions = await _get_service().store.list_subscriptions(bot.self_id, event.group_id)
    except Exception as error:
        logger.warning(f'[B站动态订阅] 查询订阅失败：{type(error).__name__}')
        await matcher.finish('查询失败，请稍后重试。')
    if not subscriptions:
        await matcher.finish('本群还没有B站订阅，让管理员发送：订阅B站动态 <UID>')
    lines = ['本群B站订阅列表：']
    for sub in subscriptions:
        flags = (
            f"动态:{'开' if sub.enable_dynamic else '关'} "
            f"直播:{'开' if sub.enable_live else '关'} "
            f"@全体:{'开' if sub.live_at_all else '关'}"
        )
        status = '（投递失败等待重试）' if sub.failures else ''
        if sub.skipped:
            status += f'（{sub.skipped}条积压已过期跳过）'
        lines.append(f'· {sub.name}  UID:{sub.uid} [{flags}]{status}')
    await matcher.finish(MessageSegment.text('\n'.join(lines)))


@live_now_cmd.handle()
async def _(bot: Bot, matcher: Matcher, event: MessageEvent):
    await _check_group(matcher, event)
    try:
        rows = await _get_service().get_group_live_rooms(bot.self_id, event.group_id)
    except Exception as error:
        logger.warning(f'[B站直播推送] 查询已开播列表失败：{type(error).__name__}')
        await matcher.finish('查询开播状态失败，请稍后重试。')
    if not rows:
        await matcher.finish('本群当前没有正在直播的已订阅主播。')
    now = int(time_now())
    lines = [f'本群当前共有 {len(rows)} 位主播正在直播：']
    for sub, state in rows:
        room_id = state.short_id or state.room_id
        dur = f' · 已播 {_format_duration(now - state.live_time)}' if state.live_time > 0 else ''
        area = f' [{state.area}]' if state.area else ''
        lines.append(f'· {state.uname or sub.name}（UID:{sub.uid}）{area}{dur}\n  {state.title}\n  https://live.bilibili.com/{room_id}')
    await matcher.finish(MessageSegment.text('\n'.join(lines)))


def time_now() -> int:
    return int(datetime.now().timestamp())


@live_on_cmd.handle()
async def _(bot: Bot, matcher: Matcher, event: MessageEvent, msg: Message = CommandArg()):
    await _handle_flag(bot, matcher, event, msg, 'enable_live', True, '直播提醒', '开启直播')


@live_off_cmd.handle()
async def _(bot: Bot, matcher: Matcher, event: MessageEvent, msg: Message = CommandArg()):
    await _handle_flag(bot, matcher, event, msg, 'enable_live', False, '直播提醒', '关闭直播')


@dynamic_on_cmd.handle()
async def _(bot: Bot, matcher: Matcher, event: MessageEvent, msg: Message = CommandArg()):
    await _handle_flag(bot, matcher, event, msg, 'enable_dynamic', True, '动态推送', '开启动态')


@dynamic_off_cmd.handle()
async def _(bot: Bot, matcher: Matcher, event: MessageEvent, msg: Message = CommandArg()):
    await _handle_flag(bot, matcher, event, msg, 'enable_dynamic', False, '动态推送', '关闭动态')


@at_on_cmd.handle()
async def _(bot: Bot, matcher: Matcher, event: MessageEvent, msg: Message = CommandArg()):
    await _handle_flag(bot, matcher, event, msg, 'live_at_all', True, '开播@全体成员', '开启B站全体')


@at_off_cmd.handle()
async def _(bot: Bot, matcher: Matcher, event: MessageEvent, msg: Message = CommandArg()):
    await _handle_flag(bot, matcher, event, msg, 'live_at_all', False, '开播@全体成员', '关闭B站全体')


@group_leave.handle()
async def _(bot: Bot, event: GroupDecreaseNoticeEvent):
    if str(event.user_id) == bot.self_id:
        _group_ids.get(bot.self_id, set()).discard(event.group_id)


def _schedule_poll(interval: int):
    global _scheduled_interval
    _scheduled_interval = interval
    scheduler.add_job(
        _poll,
        'interval',
        seconds=interval,
        id='bilibili_dynamic_poll',
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=30,
    )


async def _poll():
    global _scheduled_interval
    if _stopping:
        return
    interval = _int_config('POLL_INTERVAL', 60, 30, 3600)
    if (
        _scheduled_interval is not None
        and _scheduled_interval != interval
        and scheduler.get_job('bilibili_dynamic_poll')
    ):
        scheduler.reschedule_job('bilibili_dynamic_poll', trigger='interval', seconds=interval)
        _scheduled_interval = interval
    try:
        service = _get_service()
        subscriptions = await service.store.list_subscriptions()
    except Exception as error:
        logger.warning(f'[B站动态订阅] 读取订阅列表失败：{type(error).__name__}')
        return
    if not subscriptions or _stopping:
        return
    subscribed_bot_ids = {sub.bot_id for sub in subscriptions}
    targets = [
        (bot_id, bot)
        for bot_id, bot in list(get_bots().items())
        if isinstance(bot, Bot) and bot_id in subscribed_bot_ids
    ]
    if not targets:
        return
    online_bot_ids = set()

    async def _refresh_bot_groups(bot_id: str, bot: Bot):
        try:
            groups = await bot.get_group_list()
            _group_ids[bot_id] = {int(group['group_id']) for group in groups}
            online_bot_ids.add(bot_id)
        except Exception as error:
            logger.warning(f'[B站动态订阅] 获取Bot({bot_id})群列表失败：{type(error).__name__}')
            if bot_id not in _group_ids:
                cached = set(group_manager.get_group_list())
                if cached:
                    _group_ids[bot_id] = cached
            if _group_ids.get(bot_id):
                online_bot_ids.add(bot_id)

    await asyncio.gather(*(_refresh_bot_groups(bot_id, bot) for bot_id, bot in targets))
    if not online_bot_ids or _stopping:
        return
    try:
        await service.poll(online_bot_ids)
    except Exception as error:
        logger.warning(f'[B站动态订阅] 轮询失败：{type(error).__name__}')


@get_driver().on_startup
async def _startup():
    global _stopping
    _stopping = False
    _schedule_poll(_int_config('POLL_INTERVAL', 60, 30, 3600))


@get_driver().on_shutdown
async def _shutdown():
    global _service, _stopping, _scheduled_interval
    _stopping = True
    _scheduled_interval = None
    if scheduler.get_job('bilibili_dynamic_poll'):
        scheduler.remove_job('bilibili_dynamic_poll')
    if _service is not None:
        await _service.close()
        _service = None
