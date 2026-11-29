import asyncio
import time

from ._store import LiveState


class DynamicPushService:
    def __init__(
        self,
        store,
        client,
        send,
        enabled,
        logger,
        max_per_round=3,
        send_live=None,
        live_enabled=lambda: True,
        live_off_enabled=lambda: False,
    ):
        self.store = store
        self.client = client
        self.send = send
        self.enabled = enabled
        self.logger = logger
        self.max_per_round = max_per_round
        self.send_live = send_live
        self.live_enabled = live_enabled
        self.live_off_enabled = live_off_enabled
        self._poll_lock = asyncio.Lock()
        self._subscription_lock = asyncio.Lock()
        self._retry = {}
        self._stopping = False

    async def subscribe(self, bot_id, group_id, uid, limit=20):
        async with self._subscription_lock:
            if self._stopping:
                raise RuntimeError('动态订阅服务正在关闭')
            existing = await self.store.list_subscriptions(bot_id, group_id)
            if any(sub.uid == uid for sub in existing):
                return 'exists'
            if len(existing) >= limit:
                return 'limit'
            created_at = int(time.time())
            dynamics = await self.client.fetch(uid)
            if self._stopping:
                raise RuntimeError('动态订阅服务正在关闭')
            baseline = getattr(dynamics, 'high_watermark', max((item.id for item in dynamics), default=0))
            name = dynamics[-1].name if dynamics else f'UID {uid}'

            # 同步建立直播基线，避免首次关注就把已经在直播的状态误当成新开播推送
            room = None
            try:
                rooms = await self.client.fetch_live_statuses([uid])
                room = rooms.get(uid)
                if room and room.uname and name == f'UID {uid}':
                    name = room.uname
            except Exception:
                pass

            res = await self.store.add(bot_id, group_id, uid, name, baseline, created_at, limit)
            if res == 'added' and room is not None:
                existing_state = await self.store.get_live_state(uid)
                if existing_state is None:
                    await self.store.upsert_live_state(
                        LiveState(
                            uid=uid,
                            live_status=room.live_status,
                            live_time=room.live_time,
                            room_id=room.room_id,
                            short_id=room.short_id,
                            title=room.title,
                            area=room.area,
                            cover=room.cover,
                            face=room.face,
                            uname=name,
                            updated_at=created_at,
                        )
                    )
            return res

    async def unsubscribe(self, bot_id, group_id, uid):
        # 和发送前检查共用锁，取消后不再投递
        async with self._subscription_lock:
            if self._stopping:
                raise RuntimeError('动态订阅服务正在关闭')
            return await self.store.remove(bot_id, group_id, uid)

    async def poll(self, online_bot_ids):
        if self._stopping or self._poll_lock.locked():
            return
        async with self._poll_lock:
            subscriptions = await self.store.list_subscriptions()
            active_uids = {sub.uid for sub in subscriptions}
            self._retry = {uid: retry for uid, retry in self._retry.items() if uid in active_uids}

            by_uid_all = {}
            by_uid_live = {}
            for sub in subscriptions:
                if sub.bot_id in online_bot_ids and self.enabled(sub):
                    by_uid_all.setdefault(sub.uid, []).append(sub)
                    if sub.enable_live:
                        by_uid_live.setdefault(sub.uid, []).append(sub)

            semaphore = asyncio.Semaphore(2)

            async def run(uid, subscribers):
                async with semaphore:
                    try:
                        await self._process_uid(uid, subscribers)
                    except Exception as error:
                        # 不打异常详情，免得带出 Cookie 或代理
                        self.logger.warning(f'[B站动态订阅] UID {uid} 处理失败：{type(error).__name__}')

            await asyncio.gather(*(run(uid, subs) for uid, subs in by_uid_all.items()))
            if self.send_live is not None and self.live_enabled() and by_uid_live and not self._stopping:
                await self._poll_live(by_uid_live)
            await self.store.prune()

    async def _process_uid(self, uid, subscriptions):
        failures, retry_at = self._retry.get(uid, (0, 0))
        if time.monotonic() >= retry_at:
            try:
                head = await self.store.head(uid)
                dynamics = await self.client.fetch(uid, after_id=head)
                await self.store.save_dynamics(uid, dynamics)
                self._retry.pop(uid, None)
            except Exception as error:
                failures += 1
                delay = min(60 * 2 ** min(failures, 6), 3600)
                self._retry[uid] = (failures, time.monotonic() + delay)
                code = getattr(error, 'code', 'network')
                self.logger.warning(f'[B站动态订阅] UID {uid} 抓取失败（{code}），{delay}秒后重试')

        # 抓取失败也继续投递已缓存的动态
        for snapshot in subscriptions:
            if self._stopping:
                return
            subscription = await self.store.get(snapshot.id)
            if subscription is None or subscription.retry_at > int(time.time()):
                continue
            pending = await self.store.pending(subscription, limit=self.max_per_round)
            for item in pending:
                async with self._subscription_lock:
                    current = await self.store.get(snapshot.id)
                    if current is None or not self.enabled(current) or self._stopping:
                        break
                    if item.id <= current.cursor:
                        continue
                    # 关闭动态推送时仍推进游标，避免之后重新打开时积压补发旧动态
                    if not current.enable_dynamic:
                        await self.store.mark_sent(current.id, item.id)
                        continue
                    try:
                        await self.send(current.bot_id, current.group_id, item)
                    except Exception as error:
                        await self.store.mark_failed(current.id)
                        self.logger.warning(
                            f'[B站动态订阅] 群 {current.group_id} 动态 {item.id} 发送失败：{type(error).__name__}'
                        )
                        break
                    await self.store.mark_sent(current.id, item.id)

    async def _poll_live(self, by_uid_live: dict[str, list]):
        uids = list(by_uid_live.keys())
        try:
            rooms = await self.client.fetch_live_statuses(uids)
        except Exception as error:
            self.logger.warning(f'[B站直播推送] 批量获取直播状态失败：{type(error).__name__}')
            return
        if not rooms or self._stopping:
            return

        now = int(time.time())
        prev_states = await self.store.list_live_states(uids)
        for uid, room in rooms.items():
            if self._stopping:
                return
            subscribers = by_uid_live.get(uid, [])
            fallback_name = next((sub.name for sub in subscribers if sub.name and not sub.name.startswith('UID ')), '')
            prev = prev_states.get(uid)
            display_name = room.uname or (prev.uname if prev else '') or fallback_name or f'UID {uid}'
            face = room.face or (prev.face if prev else '')

            if prev is None:
                await self.store.upsert_live_state(
                    LiveState(
                        uid=uid,
                        live_status=room.live_status,
                        live_time=room.live_time,
                        room_id=room.room_id,
                        short_id=room.short_id,
                        title=room.title,
                        area=room.area,
                        cover=room.cover,
                        face=face,
                        uname=display_name,
                        updated_at=now,
                    )
                )
                continue

            if room.live_status == prev.live_status:
                if room.live_status == 1 and (
                    room.title != prev.title or room.cover != prev.cover or room.area != prev.area
                ):
                    await self.store.upsert_live_state(
                        LiveState(
                            uid=uid,
                            live_status=1,
                            live_time=room.live_time or prev.live_time,
                            room_id=room.room_id,
                            short_id=room.short_id,
                            title=room.title,
                            area=room.area,
                            cover=room.cover or prev.cover,
                            face=face,
                            uname=display_name,
                            updated_at=now,
                        )
                    )
                continue

            if room.live_status == 1 and (not room.uname or not face):
                anchor_name, anchor_face = await self.client.fetch_room_anchor(room.room_id)
                if anchor_name:
                    display_name = anchor_name
                if anchor_face:
                    face = anchor_face

            room.uname = display_name
            room.face = face
            duration_sec = max(0, now - prev.live_time) if (room.live_status == 0 and prev.live_time > 0) else 0
            await self.store.upsert_live_state(
                LiveState(
                    uid=uid,
                    live_status=room.live_status,
                    live_time=room.live_time if room.live_status == 1 else prev.live_time,
                    room_id=room.room_id,
                    short_id=room.short_id,
                    title=room.title,
                    area=room.area,
                    cover=room.cover,
                    face=face,
                    uname=display_name,
                    updated_at=now,
                )
            )

            if room.live_status == 0 and not self.live_off_enabled():
                continue

            self.logger.info(
                f"[B站直播推送] {display_name}（{uid}）{'开播' if room.live_status == 1 else '下播'}"
            )
            for snapshot in subscribers:
                async with self._subscription_lock:
                    current = await self.store.get(snapshot.id)
                    if (
                        current is None
                        or not current.enable_live
                        or not self.enabled(current)
                        or self._stopping
                    ):
                        continue
                    try:
                        await self.send_live(
                            current.bot_id,
                            current.group_id,
                            room,
                            room.live_status == 1,
                            duration_sec,
                            bool(current.live_at_all) if room.live_status == 1 else False,
                        )
                    except Exception as error:
                        self.logger.warning(
                            f'[B站直播推送] 群 {current.group_id} 主播 {uid} 通知失败：{type(error).__name__}'
                        )

    async def get_group_live_rooms(self, bot_id: str, group_id: int) -> list[tuple]:
        subs = await self.store.list_subscriptions(bot_id, group_id)
        if not subs:
            return []
        states = await self.store.list_live_states([sub.uid for sub in subs])
        return [
            (sub, states[sub.uid])
            for sub in subs
            if sub.uid in states and states[sub.uid].live_status == 1
        ]

    async def close(self):
        self._stopping = True
        async with self._poll_lock:
            async with self._subscription_lock:
                await self.client.close()
                await self.store.close()
