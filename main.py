import asyncio
import contextlib
import datetime
import os
import traceback
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

import aiohttp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.star.filter.command import GreedyStr

# 保存新闻的目录
SAVED_NEWS_DIR = Path("data", "plugins_data", "astrbot_plugin_daily_60s_news", "news")
SAVED_NEWS_DIR.mkdir(parents=True, exist_ok=True)


def _parse_times(value: object) -> tuple[str, ...]:
    """
    解析推送时间，支持用逗号分隔多个时间，如 "08:00,18:00"
    :return: 规范化后的 "HH:MM" 元组，无效的时间会被忽略
    """
    times: list[str] = []
    for part in str(value).replace("，", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            parsed = datetime.datetime.strptime(part, "%H:%M")
        except ValueError:
            logger.warning(f"[每日新闻] 忽略无效的推送时间: {part}")
            continue
        times.append(parsed.strftime("%H:%M"))
    return tuple(times)


def _parse_target(
    entry: object, default_times: frozenset[str]
) -> tuple[str, frozenset[str]]:
    """
    解析 groups 中的一项。可在末尾用 "|时间" 单独指定该目标的推送时间，
    如 "aiocqhttp:FriendMessage:123456|10:00"；不写时使用全局 push_time。
    :return: (目标标识符, 推送时间集合)
    """
    entry = str(entry).strip()
    if "|" in entry:
        umo, times_text = entry.rsplit("|", 1)
        parsed = _parse_times(times_text)
        if parsed:
            return umo.strip(), frozenset(parsed)
        entry = umo.strip()
    return entry, default_times


@dataclass(frozen=True)
class Schedule:
    """插件启动时构建一次的不可变调度快照"""

    targets: tuple[str, ...]
    times_by_target: tuple[tuple[str, frozenset[str]], ...]
    slots: tuple[str, ...]
    by_slot: Mapping[str, tuple[str, ...]]

    def next_push(
        self, now: datetime.datetime
    ) -> tuple[datetime.datetime, str] | None:
        """计算 now 之后最近的一个推送时间点"""
        best: tuple[datetime.datetime, str] | None = None
        for slot in self.slots:
            hour, minute = map(int, slot.split(":"))
            next_push = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if next_push <= now:
                next_push += datetime.timedelta(days=1)
            if best is None or next_push < best[0]:
                best = (next_push, slot)
        return best

    def targets_at(self, slot: str) -> tuple[str, ...]:
        """指定时间点需要推送的目标"""
        return self.by_slot.get(slot, ())


def build_schedule(groups: Iterable[object], push_time: object) -> Schedule:
    """
    一次性解析配置，生成调度快照。
    重复的 UMO 会合并时间，保持首次出现的顺序。
    """
    default_times = frozenset(_parse_times(push_time))
    order: list[str] = []
    times_by_target: dict[str, set[str]] = {}

    for entry in groups or ():
        umo, times = _parse_target(entry, default_times)
        if umo not in times_by_target:
            order.append(umo)
            times_by_target[umo] = set()
        times_by_target[umo].update(times)

    by_slot: dict[str, list[str]] = {}
    for umo in order:
        for slot in times_by_target[umo]:
            by_slot.setdefault(slot, []).append(umo)

    return Schedule(
        targets=tuple(order),
        times_by_target=tuple(
            (umo, frozenset(times_by_target[umo])) for umo in order
        ),
        slots=tuple(sorted(by_slot)),
        by_slot=MappingProxyType(
            {slot: tuple(umos) for slot, umos in sorted(by_slot.items())}
        ),
    )


@register(
    "daily_60s_news",
    "CJSen",
    "这是 AstrBot 的一个每日60s新闻插件。支持定时发送和命令发送",
    "1.0.6",
)
class Daily60sNewsPlugin(Star):
    """
    AstrBot 每日60s新闻插件，支持定时推送和命令获取。
    """

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.news_type = self.config.news_type
        self.news_path = SAVED_NEWS_DIR
        self.news_api = self.config.news_api
        # AstrBot 保存配置时会重建插件实例，因此快照只需在启动时构建一次
        self._schedule = build_schedule(self.config.groups, self.config.push_time)
        self._last_fired: tuple[datetime.date, str] | None = None
        self._news_lock = asyncio.Lock()
        logger.info(f"插件配置: {self.config}")
        slots = self._schedule.slots
        targets = self._schedule.targets
        logger.info(
            f"[每日新闻] 生效推送时间({len(slots)}): {'、'.join(slots) or '无'}"
            f" | 推送目标({len(targets)}): {'、'.join(targets) or '无'}"
        )
        logger.info(f"[每日新闻] 调度时刻表:\n{self._format_schedule()}")
        # 启动定时任务
        self._monitoring_task = asyncio.create_task(self._daily_task())

    @filter.command_group("新闻")
    def mnews(self):
        """新闻命令分组"""

    @mnews.command("news", alias={"早报", "新闻"})
    async def daily_60s_news(self, event: AstrMessageEvent):
        """
        在当前聊天页面获取今日60s新闻（根据配置类型返回文本或图片）,
        别名：早报，新闻
        """
        if self.news_type == "text":
            news_content, _ = await self._get_text_news()
            yield event.plain_result(news_content)
        else:
            news_path, _ = await self._get_image_news()
            yield event.image_result(news_path)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mnews.command("status")
    async def check_status(self, event: AstrMessageEvent):
        """
        检查插件状态（仅管理员）
        """
        nxt = self._next_push()
        if nxt is None:
            next_text = "无有效推送时间，请检查配置"
        else:
            sleep_time = max((nxt[0] - datetime.datetime.now()).total_seconds(), 0)
            hours = int(sleep_time // 3600)
            minutes = int((sleep_time % 3600) // 60)
            next_text = f"{hours}小时{minutes}分钟后（{nxt[1]}）"

        slots = "、".join(self._schedule.slots) or "无"
        yield event.plain_result(
            f"每日60s新闻插件正在运行\n"
            f"生效推送时间: {slots}\n"
            f"推送目标数: {len(self._schedule.targets)}\n"
            f"默认新闻格式: {'文本' if self.news_type == 'text' else '图片'}\n"
            f"距离下次推送: {next_text}"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mnews.command("clean")
    async def clean_news(self, event: AstrMessageEvent):
        """
        清理过期新闻文件（仅管理员）
        """
        await self._delete_expired_news_files()
        yield event.plain_result(
            f"{event.get_sender_name()}: 过期({self.config.save_days}前)新闻文件已清理。"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mnews.command("push")
    async def push_news(self, event: AstrMessageEvent, content: GreedyStr):
        """
        手动向目标群组推送今日60s新闻（仅管理员）。
        若命令带有内容（如：/新闻 push 各位早上好），则把该内容原样推送到已配置的群组；
        不带内容时，推送今日60s新闻。
        """
        if content.strip():
            sent = await self._send_custom_message_to_groups(str(content))
            yield event.plain_result(
                f"{event.get_sender_name()}:已将内容推送到 {sent} 个群组"
            )
        else:
            await self._send_daily_news_to_groups()
            yield event.plain_result(f"{event.get_sender_name()}:已成功向群组推送新闻")

    @mnews.command("text")
    async def push_text_news(self, event: AstrMessageEvent):
        """
        在当前聊天页面获取今日60s新闻-文字
        """
        news_content, _ = await self._get_text_news()
        yield event.plain_result(news_content)

    @mnews.command("image")
    async def push_image_news(self, event: AstrMessageEvent):
        """
        在当前聊天页面获取今日60s新闻-图片
        """
        news_path, _ = await self._get_image_news()
        yield event.image_result(news_path)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mnews.command("update_news")
    async def update_news_files(self, event: AstrMessageEvent):
        """
        强制更新新闻文件（仅管理员）
        """
        text_content = await self._force_news_files()
        yield event.plain_result(
            f"{event.get_sender_name()}:今日新闻文件已更新,文字新闻简略内容:\n{text_content[:50]}..."
        )

    async def terminate(self):
        """插件卸载时调用"""
        task = self._monitoring_task
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        logger.info("每日60s新闻插件: 定时任务已停止")

    async def _ensure_news_files(self) -> None:
        """确保当天当前格式的新闻文件存在，已存在则直接复用"""
        path, _ = self._get_news_file_path(news_type=self.news_type)
        async with self._news_lock:
            if self._has_valid_file(path):
                logger.info(f"[每日新闻] 复用本地新闻文件: {path}")
                return
            await self._download_news(path=path, news_type=self.news_type)

    async def _force_news_files(self) -> str:
        """强制刷新文本和图片新闻文件（管理员命令使用）"""
        logger.info("开始强制更新新闻文件...")
        async with self._news_lock:
            text_path, _ = self._get_news_file_path(news_type="text")
            text_content, _ = await self._download_news(
                path=text_path, news_type="text"
            )
            image_path, _ = self._get_news_file_path(news_type="image")
            await self._download_news(path=image_path, news_type="image")
        return text_content

    def _has_valid_file(self, path: str) -> bool:
        """文件存在且非空才算有效"""
        try:
            return os.path.getsize(path) > 0
        except OSError:
            return False

    def _get_news_file_path(self, news_type: str) -> tuple[str, str]:
        """
        获取今日新闻文件的绝对路径和文件名
        :param news_type: 'text' 或 'image'
        :return: (文件绝对路径, 文件名)
        """
        current_date = datetime.datetime.now().strftime("%Y%m%d")
        name = f"{current_date}.txt" if news_type == "text" else f"{current_date}.jpeg"
        path = os.path.join(self.news_path, name)
        logger.info(f"mnews path: {path}")
        return path, name

    async def _get_text_news(self) -> tuple[str, bool]:
        """
        获取文本新闻内容，若本地无则下载
        :return: (新闻内容, 是否成功)
        """
        path, _ = self._get_news_file_path(news_type="text")
        if self._has_valid_file(path):
            with open(path, "r", encoding="utf-8") as f:
                data = f.read()
            return data, True
        else:
            return await self._download_news(path, news_type="text")

    async def _get_image_news(self) -> tuple[str, bool]:
        """
        获取图片新闻路径，若本地无则下载
        :return: (图片路径, 是否成功)
        """
        path, _ = self._get_news_file_path(news_type="image")
        if self._has_valid_file(path):
            return path, True
        else:
            return await self._download_news(path, news_type="image")

    async def _download_news(self, path: str, news_type: str) -> tuple[Any, bool]:
        """
        下载今日新闻（文本或图片），失败自动重试
        :param path: 保存路径
        :param news_type: 'text' 或 'image'
        :return: (内容或路径, 是否成功)
        """
        retries = 3
        timeout = 5
        url_type = "text" if news_type == "text" else "image-proxy"
        date = datetime.datetime.now().strftime("%Y-%m-%d")
        for attempt in range(retries):
            try:
                if self.news_api:
                    url = f"{self.news_api}?date={date}&encoding={url_type}"
                else:
                    url = f"https://60s-api-cf.viki.moe/v2/60s?date={date}&encoding={url_type}"
                logger.info(f"开始下载新闻文件:{url}...")
                async with aiohttp.ClientSession() as session:
                    async with session.get(url, timeout=timeout) as response:
                        if response.status == 200:
                            content = await response.read()
                            with open(path, "wb") as f:
                                f.write(content)
                            if news_type == "text":
                                return content.decode("utf-8"), True
                            else:
                                return path, True
                        else:
                            raise Exception(f"API返回错误代码: {response.status}")
            except Exception as e:
                logger.error(
                    f"[mnews] 请求失败，正在重试 {attempt + 1}/{retries} 次: {e}"
                )
                if attempt == retries - 1:
                    logger.error(f"[mnews] 请求新闻接口失败: {e}")
                    content = f"接口报错，请联系管理员:{e}"
                    return content, False
                await asyncio.sleep(1)

    def _all_targets(self) -> list[str]:
        """所有推送目标（不含时间后缀）"""
        return list(self._schedule.targets)

    def _targets_at(self, slot: str) -> list[str]:
        """在指定时间点需要推送的目标"""
        return list(self._schedule.targets_at(slot))

    def _format_schedule(self) -> str:
        """按时间升序生成多行时刻表，便于日志阅读"""
        if not self._schedule.slots:
            return "  （无有效推送时间）"
        lines = []
        for slot in self._schedule.slots:
            names = "、".join(self._schedule.targets_at(slot)) or "（无目标）"
            lines.append(f"  {slot}  {names}")
        return "\n".join(lines)

    def _next_push(self) -> tuple[datetime.datetime, str] | None:
        """计算下一个推送时间点，跳过本轮已经触发过的 slot"""
        nxt = self._schedule.next_push(datetime.datetime.now())
        while nxt is not None and self._last_fired == (nxt[0].date(), nxt[1]):
            nxt = self._schedule.next_push(nxt[0] + datetime.timedelta(seconds=1))
        return nxt

    async def _send_custom_message_to_groups(self, content: str) -> int:
        """
        把自定义文本内容推送到所有已配置的群组
        :param content: 要推送的文本内容
        :return: 成功推送的群组数量
        """
        success = 0
        for target in self._all_targets():
            try:
                message_chain = MessageChain().message(content)
                logger.info(f"[每日新闻] 推送自定义内容: {content[:50]}...")
                await self.context.send_message(target, message_chain)
                logger.info(f"[每日新闻] 已向{target}推送自定义内容。")
                success += 1
            except Exception as e:
                error_message = str(e) if str(e) else "未知错误"
                logger.error(f"[每日新闻] 推送自定义内容失败: {error_message}")
                logger.exception("详细错误信息：")
            await asyncio.sleep(2)  # 防止推送过快
        return success

    async def _send_daily_news_to_groups(self, targets: list[str] | None = None):
        """
        推送新闻到目标群组
        :param targets: 要推送的目标，默认为全部已配置的目标
        """
        for target in self._all_targets() if targets is None else targets:
            try:
                if self.news_type == "text":
                    news_content, _ = await self._get_text_news()
                    message_chain = MessageChain().message(news_content)
                    logger.info(f"[每日新闻] 推送文本新闻: {news_content[:50]}...")
                    await self.context.send_message(target, message_chain)
                else:
                    news_path, _ = await self._get_image_news()
                    message_chain = (
                        MessageChain().message("每日新闻播报：").file_image(news_path)
                    )
                    logger.info(f"[每日新闻] 推送图片新闻: {news_path}")
                    await self.context.send_message(target, message_chain)
                logger.info(f"[每日新闻] 已向{target}推送定时新闻。")
                await asyncio.sleep(2)  # 防止推送过快
            except Exception as e:
                error_message = str(e) if str(e) else "未知错误"
                logger.error(f"[每日新闻] 推送新闻失败: {error_message}")
                # 可选：记录堆栈跟踪信息
                logger.exception("详细错误信息：")
                await asyncio.sleep(2)  # 防止推送过快

    async def _delete_expired_news_files(self):
        """
        删除过期新闻文件
        """
        save_days = self.config.save_days
        if save_days <= 0:
            raise ValueError("保存天数不能小于0")
        for filename in os.listdir(self.news_path):
            try:
                file_date = datetime.datetime.strptime(filename[:8], "%Y%m%d").date()
                if (datetime.date.today() - file_date).days >= save_days:
                    file_path = os.path.join(self.news_path, filename)
                    os.remove(file_path)
            except Exception:
                continue

    async def _daily_task(self):
        """
        定时任务主循环，定时推送新闻
        """
        while True:
            try:
                nxt = self._next_push()
                if nxt is None:
                    logger.warning("[每日新闻] 没有有效的推送时间，请检查 push_time 配置")
                    await asyncio.sleep(3600)
                    continue

                push_at, slot = nxt
                sleep_time = max((push_at - datetime.datetime.now()).total_seconds(), 0)
                logger.info(
                    f"[每日新闻] 下次推送将在 {sleep_time / 3600:.2f} 小时后（{slot}）"
                )
                await asyncio.sleep(sleep_time)

                # asyncio.sleep 基于单调时钟，醒来后用 wall clock 再校验一次
                now = datetime.datetime.now()
                if now < push_at:
                    await asyncio.sleep((push_at - now).total_seconds())

                fired_key = (push_at.date(), slot)
                if self._last_fired == fired_key:
                    continue
                self._last_fired = fired_key

                await self._ensure_news_files()
                await self._delete_expired_news_files()
                await self._send_daily_news_to_groups(self._targets_at(slot))
            except Exception as e:
                logger.error(f"[每日新闻] 定时任务出错: {e}")
                traceback.print_exc()
                await asyncio.sleep(300)
