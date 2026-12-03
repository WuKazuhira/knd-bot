import base64
import re
from dataclasses import dataclass, field
from http.cookies import SimpleCookie
from urllib.parse import urlsplit

import httpx

_ENDPOINT = 'https://api.bilibili.com/x/polymer/web-dynamic/v1/feed/space'
_DETAIL_ENDPOINT = 'https://api.bilibili.com/x/polymer/web-dynamic/v1/detail'
_LIVE_BATCH_ENDPOINT = 'https://api.live.bilibili.com/room/v1/Room/get_status_info_by_uids'
_LIVE_ROOM_INFO_ENDPOINT = 'https://api.live.bilibili.com/xlive/web-room/v1/index/getInfoByRoom'
_KINDS = {
    'DYNAMIC_TYPE_WORD',
    'DYNAMIC_TYPE_DRAW',
    'DYNAMIC_TYPE_AV',
    'DYNAMIC_TYPE_ARTICLE',
    'DYNAMIC_TYPE_FORWARD',
}
_SKIP_KINDS = {
    'DYNAMIC_TYPE_LIVE_RCMD',
    'DYNAMIC_TYPE_LIVE',
    'DYNAMIC_TYPE_AD',
    'DYNAMIC_TYPE_BANNER',
    'DYNAMIC_TYPE_NONE',
}
_MAX_TEXT = 3000
_MAX_TITLE = 300
_MAX_IMAGES = 9
_MAX_IMAGE_BYTES = 8 * 1024 * 1024
_ALLOWED_IMAGE_MIME = {'image/jpeg', 'image/png', 'image/webp', 'image/gif'}


@dataclass
class Dynamic:
    id: int
    uid: str
    name: str
    published_at: int
    kind: str
    text: str
    images: tuple[str, ...] = ()
    avatar: str = ''
    pendant: str = ''
    official_type: int = -1
    pub_action: str = ''
    desc: str = ''
    title: str = ''
    summary: str = ''
    cover: str = ''
    duration_text: str = ''
    archive_play: str = ''
    archive_danmaku: str = ''
    topic: str = ''
    orig: dict | None = None

    @property
    def url(self) -> str:
        return f'https://t.bilibili.com/{self.id}'


@dataclass
class LiveRoom:
    uid: str
    uname: str
    face: str
    room_id: int
    short_id: int
    live_status: int
    live_time: int
    title: str
    cover: str
    area_parent: str = ''
    area_name: str = ''

    @property
    def display_room_id(self) -> int:
        return self.short_id or self.room_id

    @property
    def url(self) -> str:
        return f'https://live.bilibili.com/{self.display_room_id}'

    @property
    def area(self) -> str:
        parts = [part for part in (self.area_parent, self.area_name) if part]
        return ' / '.join(parts)


class DynamicBatch(list):
    def __init__(self, items, high_watermark=0):
        super().__init__(items)
        self.high_watermark = high_watermark


class BilibiliError(RuntimeError):
    def __init__(self, code: int, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


def parse_uid(text: str) -> str | None:
    if not isinstance(text, str) or not re.fullmatch(r'[0-9]{1,20}', text):
        return None
    value = text.lstrip('0')
    return value or None


def _invalid() -> BilibiliError:
    return BilibiliError(-1, 'B站返回的数据格式异常，请稍后重试。')


def _object(value) -> dict:
    if not isinstance(value, dict):
        raise _invalid()
    return value


def _text(value, limit: int = _MAX_TEXT) -> str:
    if not isinstance(value, str):
        raise _invalid()
    return value[:limit]


def _opt_str(value, limit: int = _MAX_TITLE) -> str:
    if isinstance(value, str):
        return value.strip()[:limit]
    return ''


def _opt_int(value, default: int = 0) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and re.fullmatch(r'-?[0-9]{1,12}', value):
        return int(value)
    return default


def _image(value) -> str | None:
    if not isinstance(value, str):
        raise _invalid()
    try:
        parts = urlsplit(value)
        host = parts.hostname or ''
        if (
            parts.scheme in ('http', 'https')
            and not parts.username
            and not parts.password
            and (host == 'hdslb.com' or host.endswith('.hdslb.com'))
            and parts.port in (None, 443)
        ):
            # 旧封面可能是 http，统一转 https
            return parts._replace(scheme='https').geturl()
    except ValueError:
        pass
    return None


def _opt_image(value) -> str:
    if not isinstance(value, str) or not value:
        return ''
    return _image(value) or ''


@dataclass
class _ParsedBody:
    text: str
    images: tuple[str, ...]
    desc: str = ''
    title: str = ''
    summary: str = ''
    cover: str = ''
    duration_text: str = ''
    archive_play: str = ''
    archive_danmaku: str = ''
    topic: str = ''
    orig: dict | None = None


def _content(item: dict, depth: int = 0) -> _ParsedBody:
    modules = _object(item.get('modules'))
    dynamic = _object(modules.get('module_dynamic'))
    fragments = []
    images = []
    desc_text = ''
    title = ''
    summary_text = ''
    cover = ''
    duration_text = ''
    archive_play = ''
    archive_danmaku = ''
    topic_name = ''

    topic = dynamic.get('topic')
    if isinstance(topic, dict):
        topic_name = _opt_str(topic.get('name'), 100)

    desc = dynamic.get('desc')
    if desc is not None:
        desc_text = _text(_object(desc).get('text'))
        fragments.append(desc_text)
    elif item['type'] == 'DYNAMIC_TYPE_WORD':
        raise _invalid()

    major = dynamic.get('major')
    if major is None and item['type'] in {
        'DYNAMIC_TYPE_DRAW',
        'DYNAMIC_TYPE_AV',
        'DYNAMIC_TYPE_ARTICLE',
    }:
        raise _invalid()
    if major is not None:
        major = _object(major)
        kind = item['type']
        field_name = {'DYNAMIC_TYPE_AV': 'archive', 'DYNAMIC_TYPE_ARTICLE': 'article', 'DYNAMIC_TYPE_DRAW': 'draw'}.get(
            kind
        )
        if major.get('opus') is not None:
            # 新版图文/专栏走 opus 字段
            body = _object(major['opus'])
            if body.get('title') is not None:
                title = _text(body['title'], _MAX_TITLE)
                fragments.append(title)
            if body.get('summary') is not None:
                summary_text = _text(_object(body['summary']).get('text'))
                fragments.append(summary_text)
            pictures = body.get('pics', [])
            if not isinstance(pictures, list):
                raise _invalid()
            for picture in pictures[:_MAX_IMAGES]:
                url = _image(_object(picture).get('url'))
                if url:
                    images.append(url)
            if kind == 'DYNAMIC_TYPE_ARTICLE' and images:
                cover = images[0]
        elif field_name:
            body = _object(major.get(field_name))
            if field_name == 'draw':
                pictures = body.get('items')
                if not isinstance(pictures, list):
                    raise _invalid()
                for picture in pictures[:_MAX_IMAGES]:
                    url = _image(_object(picture).get('src'))
                    if url:
                        images.append(url)
            else:
                title = _text(body.get('title'), _MAX_TITLE)
                fragments.append(title)
                summary = body.get('desc')
                if summary is not None and isinstance(summary, str):
                    summary_text = _text(summary)
                    fragments.append(summary_text)
                if field_name == 'archive':
                    duration_text = _opt_str(body.get('duration_text'), 32)
                    stat = body.get('stat')
                    if isinstance(stat, dict):
                        archive_play = _opt_str(stat.get('play'), 32)
                        archive_danmaku = _opt_str(stat.get('danmaku'), 32)
                covers = body.get('covers', []) if field_name == 'article' else [body.get('cover')]
                if not isinstance(covers, list):
                    raise _invalid()
                for item_cover in covers[:_MAX_IMAGES]:
                    if item_cover is not None:
                        url = _image(item_cover)
                        if url:
                            if not cover:
                                cover = url
                            images.append(url)

    orig_payload = None
    if item['type'] == 'DYNAMIC_TYPE_FORWARD' and depth < 2:
        original = item.get('orig')
        if original is not None:
            original = _object(original)
            original_kind = original.get('type')
            if not isinstance(original_kind, str):
                raise _invalid()
            if original_kind in _KINDS:
                orig_body = _content(original, depth + 1)
                orig_author = _object(_object(original.get('modules')).get('module_author'))
                orig_name = _opt_str(orig_author.get('name'), 100)
                orig_avatar = _opt_image(orig_author.get('face'))
                orig_official = -1
                if isinstance(orig_author.get('official_verify'), dict):
                    orig_official = _opt_int(orig_author['official_verify'].get('type'), -1)
                fragments.append('转发：' + orig_body.text)
                images.extend(orig_body.images)
                if depth == 0:
                    orig_payload = {
                        'name': orig_name,
                        'avatar': orig_avatar,
                        'official_type': orig_official,
                        'kind': original_kind,
                        'text': orig_body.text,
                        'desc': orig_body.desc,
                        'images': list(orig_body.images),
                        'title': orig_body.title,
                        'summary': orig_body.summary,
                        'cover': orig_body.cover,
                        'duration_text': orig_body.duration_text,
                        'archive_play': orig_body.archive_play,
                        'archive_danmaku': orig_body.archive_danmaku,
                        'topic': orig_body.topic,
                    }
    return _ParsedBody(
        text='\n'.join(filter(None, fragments))[:_MAX_TEXT],
        images=tuple(dict.fromkeys(images))[:_MAX_IMAGES],
        desc=desc_text,
        title=title,
        summary=summary_text,
        cover=cover,
        duration_text=duration_text,
        archive_play=archive_play,
        archive_danmaku=archive_danmaku,
        topic=topic_name,
        orig=orig_payload,
    )


def _parse(item: dict, uid: str) -> Dynamic | None:
    kind = item.get('type')
    if not isinstance(kind, str):
        raise _invalid()
    if kind in _SKIP_KINDS:
        return None
    author = _object(_object(item.get('modules')).get('module_author'))
    mid = author.get('mid')
    if isinstance(mid, bool) or not isinstance(mid, (int, str)):
        raise _invalid()
    author_uid = parse_uid(str(mid))
    timestamp = author.get('pub_ts')
    # pub_ts 偶尔会返回数字字符串
    if isinstance(timestamp, str) and re.fullmatch(r'[0-9]{1,12}', timestamp):
        timestamp = int(timestamp)
    if author_uid != uid or type(timestamp) is not int or not 0 <= timestamp <= 253402300799:
        raise _invalid()
    name = _text(author.get('name'))
    avatar = _opt_image(author.get('face'))
    pendant = ''
    if isinstance(author.get('pendant'), dict):
        pendant = _opt_image(author['pendant'].get('image'))
    official_type = -1
    if isinstance(author.get('official_verify'), dict):
        official_type = _opt_int(author['official_verify'].get('type'), -1)
    pub_action = _opt_str(author.get('pub_action'), 64)

    if kind in _KINDS:
        parsed = _content(item)
        return Dynamic(
            id=int(item['id_str']),
            uid=uid,
            name=name,
            published_at=timestamp,
            kind=kind,
            text=parsed.text,
            images=parsed.images,
            avatar=avatar,
            pendant=pendant,
            official_type=official_type,
            pub_action=pub_action,
            desc=parsed.desc,
            title=parsed.title,
            summary=parsed.summary,
            cover=parsed.cover,
            duration_text=parsed.duration_text,
            archive_play=parsed.archive_play,
            archive_danmaku=parsed.archive_danmaku,
            topic=parsed.topic,
            orig=parsed.orig,
        )

    # 未知类型只发摘要和链接
    content = _object(item['modules'].get('module_dynamic') or {})
    desc = content.get('desc')
    text = _text(_object(desc).get('text')) if desc is not None else '该动态类型暂不支持预览，请打开原文查看。'
    return Dynamic(
        id=int(item['id_str']),
        uid=uid,
        name=name,
        published_at=timestamp,
        kind=kind,
        text=text,
        images=(),
        avatar=avatar,
        pendant=pendant,
        official_type=official_type,
        pub_action=pub_action,
        desc=text,
    )


def _needs_opus_detail(dynamic: Dynamic) -> bool:
    """判断动态是否被列表接口降级成无正文的旧版图文，需要补拉 detail。"""
    if dynamic.kind in ('DYNAMIC_TYPE_DRAW', 'DYNAMIC_TYPE_WORD'):
        return not dynamic.desc and not dynamic.summary
    if dynamic.kind == 'DYNAMIC_TYPE_FORWARD' and isinstance(dynamic.orig, dict):
        orig_kind = dynamic.orig.get('kind') or ''
        if orig_kind in ('DYNAMIC_TYPE_DRAW', 'DYNAMIC_TYPE_WORD'):
            return not dynamic.orig.get('desc') and not dynamic.orig.get('summary')
    return False


def _pinned(item: dict) -> bool:
    tag = _object(item.get('modules')).get('module_tag')
    if tag is None:
        return False
    return _object(tag).get('text') == '置顶'


def _detect_image_mime(data: bytes, content_type: str = '') -> str | None:
    ct = content_type.split(';', 1)[0].strip().lower()
    if ct in _ALLOWED_IMAGE_MIME:
        return ct
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if data.startswith(b'RIFF') and data[8:12] == b'WEBP':
        return 'image/webp'
    if data.startswith((b'GIF87a', b'GIF89a')):
        return 'image/gif'
    return None


class DynamicClient:
    def __init__(self, cookie: str = '', proxy: str = '', timeout: int = 20):
        self._cookie = cookie
        self._proxy = proxy
        self._timeout = timeout
        self._client: httpx.AsyncClient | None = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            try:
                cookies = SimpleCookie()
                cookies.load(self._cookie)
                jar = httpx.Cookies()
                for key, value in cookies.items():
                    jar.set(key, value.value, domain='.bilibili.com', path='/')
                self._client = httpx.AsyncClient(
                    cookies=jar,
                    proxy=self._proxy or None,
                    timeout=self._timeout,
                    trust_env=False,
                    headers={'User-Agent': 'Mozilla/5.0', 'Referer': 'https://space.bilibili.com/'},
                )
            except Exception:
                raise BilibiliError(-1, 'B站请求配置无效，请检查网络配置。') from None
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def fetch_image_data_uri(self, url: str) -> str | None:
        safe_url = _opt_image(url)
        if not safe_url:
            return None
        try:
            resp = await self._get_client().get(safe_url, headers={'Referer': 'https://www.bilibili.com/'})
            if resp.status_code != 200 or not resp.content or len(resp.content) > _MAX_IMAGE_BYTES:
                return None
            mime = _detect_image_mime(resp.content, resp.headers.get('content-type', ''))
            if mime is None:
                return None
            encoded = base64.b64encode(resp.content).decode('ascii')
            return f'data:{mime};base64,{encoded}'
        except Exception:
            return None

    async def fetch_live_statuses(self, uids: list[str]) -> dict[str, LiveRoom]:
        valid_uids = []
        for raw in uids:
            parsed = parse_uid(str(raw))
            if parsed:
                valid_uids.append(parsed)
        valid_uids = list(dict.fromkeys(valid_uids))
        if not valid_uids:
            return {}

        result: dict[str, LiveRoom] = {}
        client = self._get_client()
        for start in range(0, len(valid_uids), 50):
            batch = [int(u) for u in valid_uids[start:start + 50]]
            response = await client.post(
                _LIVE_BATCH_ENDPOINT,
                json={'uids': batch},
                headers={'Referer': 'https://live.bilibili.com/'},
            )
            response.raise_for_status()
            payload = _object(response.json())
            if payload.get('code') != 0:
                raise BilibiliError(_opt_int(payload.get('code'), -1), 'B站直播状态接口返回异常')
            data = payload.get('data') or {}
            if not isinstance(data, dict):
                raise _invalid()
            for uid_key, info in data.items():
                if not isinstance(info, dict):
                    continue
                uid_norm = parse_uid(str(info.get('uid') or uid_key))
                if not uid_norm:
                    continue
                raw_status = _opt_int(info.get('live_status'), 0)
                live_status = 1 if raw_status == 1 else 0
                cover = _opt_image(info.get('cover_from_user')) or _opt_image(info.get('keyframe'))
                result[uid_norm] = LiveRoom(
                    uid=uid_norm,
                    uname=_opt_str(info.get('uname'), 100),
                    face=_opt_image(info.get('face')),
                    room_id=_opt_int(info.get('room_id'), 0),
                    short_id=_opt_int(info.get('short_id'), 0),
                    live_status=live_status,
                    live_time=_opt_int(info.get('live_time'), 0),
                    title=_opt_str(info.get('title'), _MAX_TITLE) or '未命名直播间',
                    cover=cover,
                    area_parent=_opt_str(info.get('area_v2_parent_name'), 64),
                    area_name=_opt_str(info.get('area_v2_name'), 64),
                )
        return result

    async def fetch_room_anchor(self, room_id: int) -> tuple[str, str]:
        if room_id <= 0:
            return '', ''
        try:
            response = await self._get_client().get(
                _LIVE_ROOM_INFO_ENDPOINT,
                params={'room_id': room_id},
                headers={'Referer': 'https://live.bilibili.com/'},
            )
            if response.status_code != 200:
                return '', ''
            payload = response.json()
            if not isinstance(payload, dict) or payload.get('code') != 0:
                return '', ''
            anchor = ((payload.get('data') or {}).get('anchor_info') or {}).get('base_info') or {}
            if not isinstance(anchor, dict):
                return '', ''
            return _opt_str(anchor.get('uname'), 100), _opt_image(anchor.get('face'))
        except Exception:
            return '', ''

    async def _fetch_opus_detail(self, dynamic: Dynamic, uid: str) -> Dynamic:
        try:
            response = await self._get_client().get(
                _DETAIL_ENDPOINT,
                params={'id': str(dynamic.id), 'features': 'itemOpusStyle'},
                headers={'Referer': dynamic.url},
            )
            if response.status_code != 200:
                return dynamic
            payload = response.json()
            if not isinstance(payload, dict) or payload.get('code') != 0:
                return dynamic
            raw_item = (payload.get('data') or {}).get('item')
            if not isinstance(raw_item, dict):
                return dynamic
            hydrated = _parse(raw_item, uid)
            if hydrated is None:
                return dynamic
            if not hydrated.images and dynamic.images:
                hydrated.images = dynamic.images
            if not hydrated.topic and dynamic.topic:
                hydrated.topic = dynamic.topic
            if not hydrated.pub_action and dynamic.pub_action:
                hydrated.pub_action = dynamic.pub_action
            return hydrated
        except Exception:
            return dynamic

    async def fetch(self, uid: str, after_id: int | None = None) -> list[Dynamic]:
        uid = parse_uid(uid)
        if uid is None:
            raise BilibiliError(-1, '请输入有效的B站UID。')
        if after_id is not None and (type(after_id) is not int or after_id < 0):
            raise BilibiliError(-1, '动态游标无效。')
        found: dict[int, Dynamic] = {}
        high_watermark = after_id or 0
        offset = ''
        seen_offsets = set()
        for _ in range(5):
            try:
                response = await self._get_client().get(
                    _ENDPOINT,
                    params={'host_mid': uid, 'offset': offset},
                )
                response.raise_for_status()
            except httpx.HTTPStatusError as error:
                status = error.response.status_code
                message = 'B站请求过于频繁，请稍后重试。' if status == 429 else 'B站请求失败，请稍后重试。'
                raise BilibiliError(status, message) from None
            except httpx.HTTPError:
                raise BilibiliError(-1, '连接B站失败，请检查网络后重试。') from None
            try:
                payload = _object(response.json())
            except (ValueError, UnicodeError):
                raise _invalid() from None
            code = payload.get('code')
            if type(code) is not int:
                raise _invalid()
            if code != 0:
                messages = {
                    -101: 'B站需要登录，请联系部署者配置有效Cookie后重启。',
                    -404: '没有找到该B站用户，请检查UID。',
                    -400: 'B站UID或请求参数无效，请检查UID。',
                }
                message = messages.get(code, 'B站接口请求失败，请稍后重试。')
                if code in (-412, -352, 429):
                    message = 'B站暂时限制访问，请稍后重试；持续失败请联系部署者检查Cookie。'
                raise BilibiliError(code, message)
            data = _object(payload.get('data'))
            items = data.get('items')
            has_more = data.get('has_more')
            if not isinstance(items, list) or type(has_more) not in (int, bool) or has_more not in (0, 1):
                raise _invalid()
            covered = False
            for raw in items:
                item = _object(raw)
                identifier = item.get('id_str')
                if (
                    not isinstance(identifier, str)
                    or not re.fullmatch(r'[0-9]{1,30}', identifier)
                    or int(identifier) == 0
                ):
                    raise _invalid()
                high_watermark = max(high_watermark, int(identifier))
                dynamic = _parse(item, uid)
                if after_id and int(identifier) <= after_id and not _pinned(item):
                    covered = True
                if dynamic is not None and (after_id is None or dynamic.id > after_id):
                    found[dynamic.id] = dynamic
            if after_id in (None, 0) or covered or not has_more:
                ordered = sorted(found.values(), key=lambda dynamic: dynamic.id)
                if after_id:
                    for idx, dyn in enumerate(ordered):
                        if _needs_opus_detail(dyn):
                            ordered[idx] = await self._fetch_opus_detail(dyn, uid)
                return DynamicBatch(ordered, high_watermark)
            next_offset = data.get('offset')
            if not isinstance(next_offset, str) or not next_offset or next_offset in seen_offsets:
                raise _invalid()
            seen_offsets.add(next_offset)
            offset = next_offset
        raise BilibiliError(-1, 'B站动态积压超过查询上限，请稍后重试或重新订阅。')
