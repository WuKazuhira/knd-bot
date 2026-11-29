import asyncio
from datetime import datetime
from pathlib import Path

import jinja2
from nonebot_plugin_htmlrender import html_to_pic

from ._api import Dynamic, DynamicClient, LiveRoom

_TEMPLATE_DIR = Path(__file__).parent / 'templates'
_CARD_CSS = (_TEMPLATE_DIR / 'card.css').read_text(encoding='utf-8')
_ENV = jinja2.Environment(
    loader=jinja2.FileSystemLoader(str(_TEMPLATE_DIR)),
    autoescape=jinja2.select_autoescape(['html']),
    enable_async=True,
)

_KIND_LABELS = {
    'DYNAMIC_TYPE_WORD': '文字动态',
    'DYNAMIC_TYPE_DRAW': '图文动态',
    'DYNAMIC_TYPE_AV': '视频投稿',
    'DYNAMIC_TYPE_ARTICLE': '专栏文章',
    'DYNAMIC_TYPE_FORWARD': '转发动态',
}
_MAX_CARD_TEXT = 1400
_IMAGE_CONCURRENCY = 4


def _trim_text(text: str, limit: int = _MAX_CARD_TEXT) -> str:
    text = (text or '').strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + '\n……（内容较长，点击链接查看全文）'


async def _fetch_data_uris(client: DynamicClient, urls: list[str]) -> dict[str, str]:
    unique = [u for u in dict.fromkeys(urls) if u]
    if not unique:
        return {}
    sem = asyncio.Semaphore(_IMAGE_CONCURRENCY)

    async def _one(url: str) -> tuple[str, str | None]:
        async with sem:
            return url, await client.fetch_image_data_uri(url)

    pairs = await asyncio.gather(*(_one(u) for u in unique))
    return {url: uri for url, uri in pairs if uri}


def _collect_node_urls(node: dict) -> list[str]:
    urls = [node.get('avatar') or '', node.get('cover') or '']
    urls.extend(node.get('images') or ())
    return urls


def _format_archive_stat(play: str, danmaku: str) -> str:
    parts = []
    if play:
        parts.append(f'▶ {play}')
    if danmaku:
        parts.append(f'弹幕 {danmaku}')
    return '  ·  '.join(parts)


def _build_node_ctx(node: dict, uri_map: dict[str, str]) -> dict:
    kind = node.get('kind') or ''
    cover = node.get('cover') or ''
    cover_src = uri_map.get(cover, '')
    raw_images = list(node.get('images') or ())
    if kind in ('DYNAMIC_TYPE_AV', 'DYNAMIC_TYPE_ARTICLE') and cover:
        raw_images = [url for url in raw_images if url != cover]
    gallery_srcs = [uri_map[url] for url in raw_images if url in uri_map][:9]

    raw_desc = node.get('desc') or ''
    raw_summary = node.get('summary') or ''
    promoted_summary = False
    if raw_desc:
        body_text = _trim_text(raw_desc)
    elif kind not in ('DYNAMIC_TYPE_AV', 'DYNAMIC_TYPE_ARTICLE') and raw_summary:
        # 新版图文/opus 动态正文往往位于 summary 且没有 desc/title，直接展示作正文
        body_text = _trim_text(raw_summary)
        promoted_summary = True
    elif kind in ('DYNAMIC_TYPE_AV', 'DYNAMIC_TYPE_ARTICLE') and node.get('title'):
        body_text = ''
    elif node.get('orig'):
        body_text = ''
    else:
        body_text = _trim_text(node.get('text') or '')

    return {
        'name': node.get('name') or '',
        'avatar_src': uri_map.get(node.get('avatar') or '', ''),
        'official_type': node.get('official_type', -1),
        'action_text': node.get('pub_action') or '',
        'kind': kind,
        'topic': node.get('topic') or '',
        'body_text': body_text,
        'title': node.get('title') or '',
        'summary': '' if promoted_summary else _trim_text(raw_summary, 220),
        'cover_src': cover_src,
        'duration_text': node.get('duration_text') or '',
        'archive_stat': _format_archive_stat(node.get('archive_play') or '', node.get('archive_danmaku') or ''),
        'gallery_srcs': gallery_srcs,
    }


async def build_dynamic_card_html(client: DynamicClient, item: Dynamic) -> str:
    main_raw = {
        'name': item.name,
        'avatar': item.avatar,
        'official_type': item.official_type,
        'pub_action': item.pub_action,
        'kind': item.kind,
        'topic': item.topic,
        'text': item.text,
        'desc': item.desc,
        'title': item.title,
        'summary': item.summary,
        'cover': item.cover,
        'duration_text': item.duration_text,
        'archive_play': item.archive_play,
        'archive_danmaku': item.archive_danmaku,
        'images': list(item.images),
        'orig': item.orig,
    }
    urls = _collect_node_urls(main_raw)
    if item.orig:
        urls.extend(_collect_node_urls(item.orig))
    uri_map = await _fetch_data_uris(client, urls)

    published_text = (
        datetime.fromtimestamp(item.published_at).strftime('%Y-%m-%d %H:%M') if item.published_at else '刚刚'
    )
    main_ctx = _build_node_ctx(main_raw, uri_map)
    orig_ctx = _build_node_ctx(item.orig, uri_map) if item.orig else None

    template = _ENV.get_template('dynamic_card.html')
    return await template.render_async(
        card_css=_CARD_CSS,
        main=main_ctx,
        orig=orig_ctx,
        kind_label=_KIND_LABELS.get(item.kind, 'B站动态'),
        published_text=published_text,
        uid=item.uid,
        url=item.url,
    )


async def render_dynamic_card(client: DynamicClient, item: Dynamic) -> bytes:
    html = await build_dynamic_card_html(client, item)
    return await html_to_pic(
        html=html,
        template_path=f'file://{_TEMPLATE_DIR}/dynamic_card.html',
        viewport={'width': 560, 'height': 10},
        type='jpeg',
        quality=92,
        device_scale_factor=2,
        screenshot_timeout=30_000,
    )


async def build_live_card_html(client: DynamicClient, room: LiveRoom) -> str:
    uri_map = await _fetch_data_uris(client, [room.face, room.cover])
    start_text = datetime.fromtimestamp(room.live_time).strftime('%H:%M') if room.live_time > 0 else ''
    template = _ENV.get_template('live_card.html')
    return await template.render_async(
        card_css=_CARD_CSS,
        name=room.uname or f'UID {room.uid}',
        uid=room.uid,
        room_id=room.display_room_id,
        face_src=uri_map.get(room.face, ''),
        cover_src=uri_map.get(room.cover, ''),
        title=room.title,
        area_text=room.area.replace(' / ', ' · '),
        start_text=start_text,
        url=room.url,
    )


async def render_live_card(client: DynamicClient, room: LiveRoom) -> bytes:
    html = await build_live_card_html(client, room)
    return await html_to_pic(
        html=html,
        template_path=f'file://{_TEMPLATE_DIR}/live_card.html',
        viewport={'width': 560, 'height': 10},
        type='jpeg',
        quality=92,
        device_scale_factor=2,
        screenshot_timeout=30_000,
    )
