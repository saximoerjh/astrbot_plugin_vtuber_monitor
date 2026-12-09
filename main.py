from astrbot.api import AstrBotConfig, logger
import asyncio
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools
from astrbot.core.star.filter.command import GreedyStr

from .bili_client import BiliClient, BiliError
from .core.data_manager import DataManager
from .core.plugin_config import prepare_config, read_notification_flags
from .core.models import DynamicPost
from .core.schedule_models import china_today, parse_week_override
from .core.schedule_diff import schedule_diff, format_diff
from .services.adjustment_agent import AdjustmentAgent, DEFAULT_ADJUSTMENT_REGEX
from .services.subscription_service import SubscriptionService
from .services.dispatcher import Dispatcher
from .services.live_listener import LiveListener
from .services.live_schedule import LiveScheduleRecorder
from .services.dynamic_listener import DynamicListener
from .services.login_service import LoginService
from .services.schedule_parser import ScheduleParser
from .services.schedule_service import ScheduleService
from .services.schedule_discovery import ScheduleDiscovery, DEFAULT_KEYWORDS
from .services.schedule_watch import DEFAULT_SCAN_TIMES, ScheduleWatch
from .services.target_service import TargetService
from .services.pinned_screenshot import PinnedScreenshot
from .services.pinned_service import (
    PinnedService,
    forward_chain,
    image_then_text,
    message_parts,
)
from .services.profile_service import ProfileService
from .services.schedule_image_selector import ScheduleImageSelector
from .services.schedule_report import format_schedule_report
from .services.schedule_display import format_stream, format_live_summary
from .services.schedule_renderer import ScheduleRenderer, build_schedule_view

PLUGIN_NAME = "astrbot_plugin_vtuber_monitor"
NOTIFICATION_TASK_NAME = "vtuber-monitor-notifications"
LIVE_TASK_NAME = "vtuber-monitor-live"
CHINA = timezone(timedelta(hours=8))


def local_time(value):
    """ISO 时间戳 → 北京时间 月-日 时:分:秒；没有或解析不了就原样显示。"""
    if not value:
        return "无"
    try:
        return (
            datetime.fromisoformat(str(value))
            .astimezone(CHINA)
            .strftime("%m-%d %H:%M:%S")
        )
    except (TypeError, ValueError):
        return str(value)


def markdown_reply(event, text):
    """按 markdown 回复：支持这个标记的平台会渲染样式，其余平台照旧当纯文本发。"""
    result = event.plain_result(text)
    setter = getattr(result, "use_markdown", None)
    if callable(setter):
        setter(True)
    return result


class MyPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = prepare_config(config)
        self.config_path = getattr(config, "config_path", None)
        self.bili = None
        self.subscriptions = None
        self.live_listener = None
        self.live_listener_task = None
        self.dispatcher = None
        self.dynamic_listener = None
        self.dynamic_listener_task = None
        self.login = None
        self.schedules = None
        self.live_recorder = None
        self.discovery = None
        self.targets = None
        self.adjustment = None
        self.pinned = None
        self.profiles = None
        self.profile_task = None
        self.schedule_renderer = None
        self.schedule_watch_task = None
        self.schedule_watch = None
        self.notification_task = None
        self.live_reconciliation_task = None
        self.adjustment_task = None
        self.retention_task = None

    async def initialize(self):
        if self.live_listener is not None:
            return
        try:
            await self._stop_old_tasks()
            await self._initialize()
            # WebChat is added after AstrBot initializes its providers and platforms.
            # On hot reload the startup hook has already fired.
            if self.context.get_platform_inst("webchat") is not None:
                self._start_tasks()
        except BaseException:
            await self.terminate()
            raise

    async def _stop_old_tasks(self):
        """热重载时回收已失去实例引用的旧发送和直播轮询任务。"""
        runners = {
            NOTIFICATION_TASK_NAME: Dispatcher.run,
            LIVE_TASK_NAME: LiveListener.run,
        }
        stopped = dict.fromkeys(runners, 0)
        tasks = []
        for task in asyncio.all_tasks():
            name = task.get_name()
            runner = runners.get(name)
            if runner is None:
                continue
            coro = task.get_coro()
            code = getattr(coro, "cr_code", None)
            if code and (
                code.co_filename == runner.__code__.co_filename
                and coro.__qualname__ == runner.__qualname__
            ):
                task.cancel()
                tasks.append(task)
                stopped[name] += 1
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        logger.info(
            "VTuber startup stopped_old_notification_tasks=%s stopped_old_live_tasks=%s",
            stopped[NOTIFICATION_TASK_NAME],
            stopped[LIVE_TASK_NAME],
        )

    async def _initialize(self):
        data_dir = StarTools.get_data_dir(PLUGIN_NAME)
        data = DataManager(data_dir)
        await data.initialize()
        await data.expire_adjustments()
        self.targets = TargetService(data)
        screenshot = PinnedScreenshot(
            self.config.get("screenshot_browser_channel", "auto")
        )
        self.screenshot = screenshot
        self.schedule_renderer = ScheduleRenderer(
            data_dir, channel=self.config.get("screenshot_browser_channel", "auto")
        )
        if self.config_path is None:
            self.config_path = (
                Path(data_dir).parents[1] / "config" / f"{PLUGIN_NAME}_config.json"
            )
        self.dispatcher = Dispatcher(
            self.context,
            normal_start=self.config.get("normal_live_start_push", True),
            normal_end=self.config.get("normal_live_end_push", True),
            special_start=self.config.get("special_live_start_push", True),
            special_end=self.config.get("special_live_end_push", False),
            flags_provider=self._notification_flags,
            notice_image=self._adjustment_notice_image,
        )
        self.dispatcher.schedule_enabled = bool(
            self.config.get("enable_schedule_push", False)
        )
        self.dispatcher.adjustment_enabled = bool(
            self.config.get("enable_adjustment_push", False)
        )
        self.live_recorder = LiveScheduleRecorder(
            data,
            unfulfilled_after=timedelta(
                hours=float(self.config.get("unfulfilled_after_hours", 2))
            ),
            min_live_duration=timedelta(
                minutes=float(self.config.get("min_live_minutes", 10))
            ),
        )
        await self._repair_legacy_placements(data)
        self.schedules = ScheduleService(
            data,
            schedule_push=self.dispatcher.schedule_enabled,
            adjustment_push=self.dispatcher.adjustment_enabled,
            reconcile_week=self.live_recorder.reconcile_week,
        )
        # 本周还没有周表时，直播轮询会先建一张空白周表当容器（见 LiveScheduleRecorder）。
        self.live_recorder.placeholder = data.ensure_schedule_placeholder
        self.adjustment = AdjustmentAgent(
            self.context,
            self.schedules,
            self.config.get("multimodal_provider_id", ""),
            self.config.get("adjustment_regex", DEFAULT_ADJUSTMENT_REGEX),
        )
        self.bili = BiliClient(
            timeout=float(self.config.get("request_timeout", 10)),
            max_retry=self.config.get("max_retry", 2),
            get_cached_state=data.get_vtuber_state,
            live_rate_limit_cooldown=float(
                self.config.get("live_rate_limit_cooldown", 120)
            ),
        )
        saved_credentials = await data.get_credentials()
        if saved_credentials:
            self.bili.set_credentials(saved_credentials)
        parser = ScheduleParser(
            self.context, self.config.get("multimodal_provider_id", "")
        )
        self.discovery = ScheduleDiscovery(
            data,
            self.bili,
            parser,
            self.schedules,
            self.config.get("schedule_keywords", list(DEFAULT_KEYWORDS)),
        )
        self.schedule_watch = ScheduleWatch(
            data,
            self.bili,
            parser,
            self.schedules,
            bootstrap=self.discovery.scan,
            is_candidate=self.discovery.is_candidate,
            lock_for=self.discovery.lock_for,
            scan_times=self.config.get("schedule_scan_times", list(DEFAULT_SCAN_TIMES)),
            auto_parse_normal=bool(
                self.config.get("auto_parse_normal_schedule", False)
            ),
        )
        self.login = LoginService(data, self.bili, self.dispatcher.push_login_status)
        self.profiles = ProfileService(
            data,
            self.bili,
            channel=self.config.get("screenshot_browser_channel", "auto"),
        )
        self.pinned = PinnedService(
            self.bili, screenshot, ScheduleImageSelector(data, self.bili, parser)
        )
        self.subscriptions = SubscriptionService(data, self.bili, self.discovery)
        self.live_listener = LiveListener(
            data,
            self.bili,
            float(self.config.get("live_poll_interval", 120)),
            float(self.config.get("live_poll_jitter", 60)),
            special_only=not self.config.get("enable_live_polling", False),
            schedule_recorder=self.live_recorder,
        )
        self.dynamic_listener = DynamicListener(
            data,
            self.bili,
            float(self.config.get("dynamic_poll_interval", 300)),
            discovery=self.discovery,
            adjustment=self.adjustment
            if self.config.get("auto_adjustment_with_schedule", True)
            else None,
        )

    @filter.on_astrbot_loaded()
    async def on_astrbot_loaded(self):
        if self.live_listener is not None:
            self._start_tasks()

    async def _notification_flags(self):
        """给 Dispatcher 用：每次发送前重读配置文件，改完开关立刻生效。"""
        return await asyncio.to_thread(read_notification_flags, self.config_path)

    async def _notification_line(self):
        """状态里那一行：当前实际生效的通知开关，以及它是从哪来的。"""
        flags = await self.dispatcher.notification_flags()
        source = self.dispatcher.flags_source

        def word(value):
            return "开" if value else "关"

        return (
            f"**通知开关**（{source}）：特别关注 上播{word(flags['special_start'])}"
            f"／下播{word(flags['special_end'])}；普通关注 上播{word(flags['normal_start'])}"
            f"／下播{word(flags['normal_end'])}"
        )

    async def _repair_legacy_placements(self, data):
        """启动兜底：旧版本把同一场直播挂到多条周表条目上，这里收敛回一条。"""
        monday = china_today() - timedelta(days=china_today().weekday())
        weeks = [monday.isoformat(), (monday - timedelta(days=7)).isoformat()]
        for uid in await data.get_subscribed_uids():
            try:
                if await self.live_recorder.repair_placements(uid, weeks):
                    logger.info("Repaired duplicated live placements uid=%s", uid)
            except Exception:
                logger.warning("Unable to repair live placements uid=%s", uid)

    def _start_tasks(self):
        if (
            getattr(self, "dispatcher", None) is not None
            and self.notification_task is None
        ):
            self.notification_task = asyncio.create_task(
                self.dispatcher.run(self.targets.data),
                name=NOTIFICATION_TASK_NAME,
            )
        if getattr(self, "targets", None) is not None and self.retention_task is None:
            self.retention_task = asyncio.create_task(
                self._run_retention(), name="vtuber-monitor-retention"
            )
        if self.schedule_watch.scan_times and (
            self.schedule_watch_task is None or self.schedule_watch_task.done()
        ):
            self.schedule_watch_task = asyncio.create_task(
                self.schedule_watch.run(), name="vtuber-monitor-schedule-scan"
            )
        if (
            self.config.get("enable_live_polling", False)
            or self.config.get("auto_special_live", True)
        ) and (self.live_listener_task is None or self.live_listener_task.done()):
            self.live_listener_task = asyncio.create_task(
                self.live_listener.run(), name=LIVE_TASK_NAME
            )
            if self.live_reconciliation_task is None:
                self.live_reconciliation_task = asyncio.create_task(
                    self.live_listener.run_reconciliation(),
                    name="vtuber-monitor-live-reconciliation",
                )
        if self.config.get("auto_adjustment_with_schedule", True) and (
            self.dynamic_listener_task is None or self.dynamic_listener_task.done()
        ):
            self.dynamic_listener_task = asyncio.create_task(
                self.dynamic_listener.run(), name="vtuber-monitor-dynamic"
            )
            if self.adjustment_task is None:
                self.adjustment_task = asyncio.create_task(
                    self.dynamic_listener.run_adjustments(),
                    name="vtuber-monitor-adjustments",
                )
        if self.profile_task is None or self.profile_task.done():
            # 头像与空间头图每天零点刷新，供周表图片使用。
            self.profile_task = asyncio.create_task(
                self.profiles.run(), name="vtuber-monitor-profiles"
            )

    async def _run_retention(self):
        while True:
            try:
                await self.targets.data.prune_schedule_images(protect_recent=True)
            except Exception as exc:
                logger.warning(
                    "VTuber image retention failed type=%s", type(exc).__name__
                )
            try:
                await self.targets.data.expire_adjustments()
            except Exception as exc:
                logger.warning(
                    "VTuber adjustment expiration failed type=%s", type(exc).__name__
                )
            await asyncio.sleep(3600)

    @filter.command("vt_ping")
    async def vt_ping(self, event: AstrMessageEvent):
        """检查插件是否已加载。"""
        yield event.plain_result("VTuber Monitor OK")

    async def _resolve_target(self, event, target):
        return await self.targets.resolve(
            target, event.unified_msg_origin, event.get_sender_id()
        )

    @filter.command("vt_alias")
    async def vt_alias(
        self, event: AstrMessageEvent, target: str = "", alias: str = ""
    ):
        """为已订阅主播添加个人别名，保留已有别名。"""
        if not target or not alias:
            yield event.plain_result("用法：/vt_alias <UID或旧别名> <新别名>")
            return
        try:
            uid, display = await self.targets.set_alias(
                target, alias, event.unified_msg_origin, event.get_sender_id()
            )
            yield event.plain_result(
                f"已设置别名：{display} → {uid}（已有别名保留）。可使用 /vt_schedule {display}。"
            )
        except ValueError as exc:
            yield event.plain_result(str(exc))

    @filter.command("vt_alias_del")
    async def vt_alias_del(
        self, event: AstrMessageEvent, target: str = "", alias: str = ""
    ):
        """删除指定别名：/vt_alias_del <别名> 或 <UID> <别名>，不取消订阅。"""
        try:
            removed = await self.targets.remove_alias(
                target, event.unified_msg_origin, event.get_sender_id(), alias
            )
            yield event.plain_result(
                "指定别名已删除，其他别名和订阅保持不变。"
                if removed
                else "未找到对应别名。"
            )
        except ValueError as exc:
            yield event.plain_result(str(exc))

    @filter.command("bili_login")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def bili_login(self, event: AstrMessageEvent):
        """管理员私聊扫码登录 Bilibili；已有凭据在成功后替换。"""
        if not event.is_admin() or event.get_group_id():
            yield event.plain_result("请由 AstrBot 管理员在私聊中使用 /bili_login。")
            return
        try:

            async def send_image(path):
                await event.send(event.image_result(path))

            await self.login.start(event.unified_msg_origin, send_image)
            text = "请用 Bilibili App 扫描二维码并确认登录，二维码约 3 分钟内有效。"
        except BiliError as exc:
            text = str(exc)
        except Exception:
            logger.warning("Unable to start Bilibili QR login")
            text = "无法生成或发送登录二维码，请确认插件依赖已安装并稍后重试。"
        yield event.plain_result(text)

    @filter.command("vt_sub")
    async def vt_sub(
        self, event: AstrMessageEvent, uid: str = "", level: str = "normal"
    ):
        """订阅主播：/vt_sub <UID> [normal|special]。"""
        if not uid:
            yield event.plain_result("用法：/vt_sub <UID> [normal|special]")
            return
        try:
            uid = await self._resolve_target(event, uid)
            state = await self.subscriptions.subscribe(
                uid, event.unified_msg_origin, level, user_id=event.get_sender_id()
            )
            running = (
                self.live_listener_task is not None
                and not self.live_listener_task.done()
            )
            status = "直播监听运行中。" if running else "后台直播监听未启用。"
            text = f"已订阅 {state.name}（UID {state.uid}，{level}）。{status}"
            if level == "special":
                text += "特别关注已保存，动态与周表处理状态请查看 /vt_status。"
        except (ValueError, BiliError) as exc:
            text = str(exc)
        except Exception:
            logger.exception("VTuber subscription failed")
            text = "保存订阅失败，请检查插件日志。"
        yield event.plain_result(text)

    @filter.command("vt_unsub")
    async def vt_unsub(self, event: AstrMessageEvent, uid: str = ""):
        """取消当前会话的主播订阅。"""
        try:
            uid = await self._resolve_target(event, uid)
            removed = await self.subscriptions.unsubscribe(
                uid, event.unified_msg_origin
            )
            text = "已取消订阅。" if removed else "当前会话未订阅该主播。"
        except ValueError as exc:
            text = str(exc)
        except Exception:
            logger.exception("VTuber unsubscribe failed")
            text = "取消订阅失败，请检查插件日志。"
        yield event.plain_result(text)

    @filter.command("vt_follow_level")
    async def vt_follow_level(
        self, event: AstrMessageEvent, uid: str = "", level: str = ""
    ):
        """修改当前会话已有订阅的关注级别。"""
        try:
            uid = await self._resolve_target(event, uid)
            await self.subscriptions.change_level(
                uid, event.unified_msg_origin, level, user_id=event.get_sender_id()
            )
            text = f"关注级别已更新为 {level}。动态采集和调播状态请查看 /vt_status。"
        except (ValueError, BiliError) as exc:
            text = str(exc)
        except Exception:
            logger.exception("VTuber follow level update failed")
            text = "修改关注级别失败，请检查插件日志。"
        yield event.plain_result(text)

    @filter.command("vt_latest")
    async def vt_latest(self, event: AstrMessageEvent, uid: str = ""):
        """查询最新动态截图，不修改检查点。"""
        try:
            uid = await self._resolve_target(event, uid)
            posts = await self.bili.get_latest_dynamics(uid)
            if not posts:
                yield event.plain_result("未查询到动态。")
                return
            post = posts[-1]
            link = f"https://t.bilibili.com/{post.id}"
            try:
                raw = await self.screenshot.capture(post, self.bili.browser_cookies())
            except Exception:
                logger.warning("Latest dynamic screenshot failed uid=%s", uid)
                raw = None
            if raw:
                # 两条消息：第一条只有截图，第二条只有链接。
                yield event.chain_result(image_then_text(raw, ""))
                yield event.plain_result(link)
            else:
                text = f"{post.text[:1000] or '（无正文）'}\n{link}"
                yield event.plain_result(f"动态截图未生成，以下为正文：\n{text}")
        except (ValueError, BiliError) as exc:
            yield event.plain_result(str(exc))

    @filter.command("vt_pinned")
    async def vt_pinned(self, event: AstrMessageEvent, uid: str = ""):
        """合并转发动态完整截图及识别为周表的图片，不附带动态文字。"""
        try:
            uid = await self._resolve_target(event, uid)
            parts = await self.pinned.build(uid)
            if parts is None:
                yield event.plain_result("当前动态页未发现置顶动态。")
                return
            if event.get_platform_name() == "aiocqhttp":
                try:
                    await event.send(
                        event.chain_result(forward_chain(parts, event.get_self_id()))
                    )
                    return
                except Exception:
                    logger.warning(
                        "Pinned forward delivery failed; falling back to ordered messages"
                    )
                    yield event.plain_result("合并转发发送失败，改为按顺序发送。")
            for content in message_parts(parts):
                yield event.chain_result(content)
        except (ValueError, BiliError) as exc:
            yield event.plain_result(str(exc))
        except Exception:
            logger.warning("Pinned dynamic presentation failed")
            yield event.plain_result("置顶动态处理失败，请稍后重试或查看 /vt_latest。")

    @filter.command("vt_parse_schedule")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def vt_parse_schedule(
        self, event: AstrMessageEvent, uid: str = "", week_start: str = ""
    ):
        """管理员解析周表，可指定本周/上周/下周或 YYYY-MM-DD。"""
        target, resolved_uid = uid, None
        try:
            override = parse_week_override(week_start)
            uid = await self._resolve_target(event, uid)
            resolved_uid = uid
            options = {"force": True}
            if override:
                options["week_start"] = override.isoformat()
            records = await self.discovery.scan(uid, **options)
            yield markdown_reply(
                event,
                format_schedule_report(
                    records,
                    uid,
                    target=target,
                    week_start=override.isoformat() if override else "",
                ),
            )
        except (ValueError, BiliError) as exc:
            link = (
                f"\n查看动态页：https://space.bilibili.com/{resolved_uid}/dynamic"
                if resolved_uid
                else ""
            )
            yield event.plain_result(str(exc) + link)
        except Exception:
            logger.warning("Manual schedule scan failed")
            link = (
                f"\n查看动态页：https://space.bilibili.com/{resolved_uid}/dynamic"
                if resolved_uid
                else ""
            )
            yield event.plain_result("周表处理失败，请稍后重试。" + link)

    @filter.command("vt_schedule")
    async def vt_schedule(
        self, event: AstrMessageEvent, uid: str = "", week_start: str = ""
    ):
        """查看缓存周表：/vt_schedule <UID或别名> [本周|上周|下周|YYYY-MM-DD]。"""
        try:
            # 在异步解析目标之前先固定相对日期，避免跨零点漂移。
            week = parse_week_override(week_start, limit_range=False)
            week_start = week.isoformat() if week else ""
            uid = await self._resolve_target(event, uid)
            schedule = await self.schedules.get_weekly_schedule(uid, week_start)
            if self._schedule_blank(schedule) and await self._can_parse_on_view(
                uid, week_start, event
            ):
                # 主播常在定时扫描时间点之间就发了周表；用户主动查看时补一次解析，
                # 省得非要等到时间点。只在缓存确实为空、且本会话是特别关注时才做。
                yield event.plain_result("本周周表尚未解析，正在抓取置顶动态，请稍候…")
                try:
                    await self.discovery.scan(uid)
                except Exception:
                    # 解析失败不回滚已有内容，照旧展示当前缓存。
                    logger.warning("On-demand schedule parse failed uid=%s", uid)
                schedule = await self.schedules.get_weekly_schedule(uid, week_start)
            if schedule is None:
                text = (
                    f"未找到 {week_start} 起始的周表。"
                    if week_start
                    else "未找到本周周表。"
                )
                text += "可用 /vt_schedule_history <UID> 查看缓存周次，或由管理员运行 /vt_parse_schedule <UID>。"
                yield event.plain_result(text)
                return
            summary = await self._live_summary(uid, schedule["week_start"])
            if self.config.get("schedule_image_enabled", True):
                try:
                    view = build_schedule_view(
                        schedule,
                        uid=uid,
                        summary=summary,
                        display_name=await self._display_name(uid, event),
                        banner=await self.profiles.banner(uid),
                    )
                    path = await self.schedule_renderer.render(view)
                except Exception:
                    # 图片只是展示形式，任何渲染问题都不应让周表查询失败。
                    logger.exception("VTuber schedule image rendering failed")
                else:
                    yield event.image_result(path)
                    return
            by_day = {}
            for plan in schedule["streams"]:
                by_day.setdefault(plan["date"], []).append(plan)
            blocks = [
                f"## 周表 · {schedule['week_start']} 起（修订 {schedule.get('revision', 0)}）"
            ]
            for day in sorted(by_day):
                weekday = "一二三四五六日"[date.fromisoformat(day).weekday()]
                blocks.append(f"### 周{weekday} {day[5:]}")
                blocks += [format_stream(plan) for plan in by_day[day]]
            blocks += ["---", format_live_summary(summary)]
            yield markdown_reply(event, "\n\n".join(blocks))
        except ValueError as exc:
            yield event.plain_result(str(exc))

    @staticmethod
    def _schedule_blank(schedule):
        """没有任何可用排期：完全没有周表，或只有一张空的占位容器（还没排期）。"""
        if schedule is None:
            return True
        return not schedule.get("streams") and not str(
            schedule.get("source_dynamic_id") or ""
        )

    async def _can_parse_on_view(self, uid, week_start, event):
        """查看周表时能否顺手解析一次：本会话特别关注 + 查的是本周 + 有模型 + 没在扫。

        `/vt_schedule` 所有人可用，所以这里限制得比 `/vt_parse_schedule` 严：
        只有当前会话订阅且是特别关注的主播，才允许被动触发解析（查询纯数字 UID
        不会命中，避免任意 UID 都能烧模型 token）。
        """
        if self.discovery is None or not getattr(
            self.discovery.parser, "provider_id", ""
        ):
            return False
        today = china_today()
        if (
            week_start
            and week_start != (today - timedelta(days=today.weekday())).isoformat()
        ):
            return False
        is_scanning = getattr(self.discovery, "is_scanning", None)
        if (
            is_scanning(uid)
            if is_scanning
            else getattr(self.discovery, "scanning", False)
        ):
            return False
        try:
            rows = await self.targets.data.get_target_mappings(
                event.unified_msg_origin, event.get_sender_id()
            )
        except Exception:
            return False
        row = next((item for item in rows if item["uid"] == uid), None)
        return row is not None and str(row.get("level", "")).lower() == "special"

    async def _live_summary(self, uid, week_start):
        """已记录与缺失的观测统计；失败时返回 None，由展示层标注统计失败。"""
        try:
            return await self.live_recorder.week_summary(uid, week_start)
        except Exception:
            logger.exception("VTuber live summary failed")
            return None

    async def _display_name(self, uid, event):
        """图片标题用主播原名（订阅时记录的 B 站昵称），取不到时退化为 UID。

        别名是给命令用的，图上展示原名更好认人，所以这里不优先取别名。
        """
        try:
            rows = await self.targets.data.get_target_mappings(
                event.unified_msg_origin, event.get_sender_id()
            )
            row = next((item for item in rows if item["uid"] == uid), None)
        except Exception:
            return f"UID {uid}"
        if row is None:
            return f"UID {uid}"
        return (row.get("name") or "").strip() or f"UID {uid}"

    async def _adjustment_notice_image(self, uid, dynamic_id):
        """调播通知附带的图片：优先这条动态自己的配图（最多 3 张，不依赖浏览器），

        没有配图的纯文字动态才退回整页截图。取一次、所有会话复用；
        全都取不到就返回空列表，由调用方退回纯文字。
        """
        post = await self.bili.get_dynamic(uid, dynamic_id)
        paths = []
        for index, url in enumerate(post.images[:3], 1):
            try:
                raw = await self.bili.download_image(url)
            except Exception:
                logger.warning("Adjustment notice image download failed uid=%s", uid)
                continue
            paths.append(
                await self.discovery.data.save_notice_image(
                    uid, f"{dynamic_id}-{index}", raw
                )
            )
        if paths:
            return paths
        raw = await self.screenshot.capture(post, self.bili.browser_cookies())
        return [await self.discovery.data.save_notice_image(uid, dynamic_id, raw)]

    @filter.command("vt_schedule_history")
    async def vt_schedule_history(self, event: AstrMessageEvent, uid: str = ""):
        """列出缓存的周表；指定日期查询该周最新存档版本。"""
        try:
            uid = await self._resolve_target(event, uid)
            weeks = await self.schedules.get_schedule_history(uid)
            text = "\n".join(
                f"- {w['week_start']}（{w['versions']} 个存档版本）" for w in weeks
            )
            yield markdown_reply(
                event, f"**已缓存的周表**\n{text}" if text else "暂无历史周表缓存。"
            )
        except ValueError as exc:
            yield event.plain_result(str(exc))

    @filter.command("vt_adjust_test")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def vt_adjust_test(
        self, event: AstrMessageEvent, uid: str = "", *, text: GreedyStr
    ):
        """管理员调播预演：/vt_adjust_test <UID或别名> <动态正文>，不保存、不推送。"""
        if not event.is_admin():
            yield event.plain_result("仅管理员可以调用调播模型测试。")
            return
        if not uid or not text:
            yield event.plain_result(
                "用法：/vt_adjust_test <UID或别名> <动态正文>（仅预演，不修改周表）"
            )
            return
        try:
            uid = await self._resolve_target(event, uid)
            result = await self.adjustment.process(
                DynamicPost(uid, str(time.time_ns()), text, int(time.time())),
                dry_run=True,
            )
            yield markdown_reply(
                event,
                "**调播预演**（未保存、未推送）\n\n"
                + (format_diff(result["changes"]) or result["reason"]),
            )
        except ValueError as exc:
            yield event.plain_result(str(exc))
        except Exception:
            logger.warning("Adjustment preview failed")
            yield event.plain_result("调播预演失败，未修改周表，请检查模型配置。")

    @filter.command("vt_revisions")
    async def vt_revisions(self, event: AstrMessageEvent, uid: str = ""):
        """查看最近十次周表修订及变更前后。"""
        try:
            uid = await self._resolve_target(event, uid)
            rows = await self.schedules.data.get_schedule_revisions(uid)
            text = "\n\n".join(
                f"### #{r['id']} · {local_time(r['created_at'])}\n"
                f"**来源**：{'https://t.bilibili.com/' + r['source_dynamic_id'] if r['source_dynamic_id'] else '手动'}\n"
                f"**依据**：{(r['reason'] or '').strip()[:200]}\n\n"
                + format_diff(schedule_diff(r["old_value"], r["new_value"]))
                for r in rows
            )
            yield markdown_reply(event, text[:10000] or "暂无周表修订记录。")
        except ValueError as exc:
            yield event.plain_result(str(exc))

    @filter.command("vt_retry_adjust")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def vt_retry_adjust(
        self, event: AstrMessageEvent, uid: str = "", dynamic_id: str = ""
    ):
        """管理员修复模型/周表后，重试一条已失败的调播动态。"""
        if not event.is_admin():
            yield event.plain_result("仅管理员可以重试调播任务。")
            return
        if self.dynamic_listener.adjustment is None:
            yield event.plain_result("请先在插件设置中开启「有周表时自动调播」。")
            return
        try:
            uid = await self._resolve_target(event, uid)
            changed = await self.schedules.retry_adjustment(uid, dynamic_id)
            yield event.plain_result(
                "已排入重试队列，配置模型并拥有本周周表后会处理。"
                if changed
                else "未找到对应的失败任务。"
            )
        except ValueError as exc:
            yield event.plain_result(str(exc))

    @filter.command("vt_list")
    async def vt_list(self, event: AstrMessageEvent):
        """列出当前会话的订阅。"""
        try:
            text = await self.targets.format_list(
                event.unified_msg_origin, event.get_sender_id()
            )
        except Exception:
            logger.exception("VTuber list failed")
            text = "读取订阅失败，请检查插件日志。"
        yield markdown_reply(event, text)

    @filter.command("vt_live")
    async def vt_live(self, event: AstrMessageEvent, uid: str = ""):
        """查询直播状态，不修改监听状态、不触发通知。"""
        try:
            uid = await self._resolve_target(event, uid)
            state = await self.bili.get_live_room_info(uid)
            status = "直播中" if state.is_live else "未开播"
            text = f"{state.name}（UID {state.uid}）：{status}，房间 {state.room_id}。"
        except (ValueError, BiliError) as exc:
            text = str(exc)
        yield event.plain_result(text)

    @filter.command("vt_status")
    async def vt_status(self, event: AstrMessageEvent):
        """查看监听状态和本次运行的计数。"""
        listener = self.live_listener
        if self.bili is None:
            # 初始化没跑完时没有任何子系统可报告。
            yield event.plain_result(
                "插件尚未初始化完成，暂无状态可报；若持续如此请查看插件日志。"
            )
            return
        running = (
            listener is not None
            and self.live_listener_task is not None
            and not self.live_listener_task.done()
        )
        work = await self.targets.data.get_work_status()
        watch_errors = []
        for uid in await self.targets.data.get_subscribed_uids():
            tracked = await self.targets.data.get_schedule_tracking(uid)
            if tracked and tracked.get("error"):
                watch_errors.append(
                    f"UID {uid}：{tracked['error']}\nhttps://t.bilibili.com/{tracked['dynamic_id']}"
                )
        # 直播监听未启用时不再提前结束：其余子系统照常汇报，只有监听相关的行退化成一行。
        # 输出按 markdown 组织：QQ 官方机器人会渲染成带样式的卡片，其余平台读起来也是普通文本。
        metadata = self.context.get_registered_star(PLUGIN_NAME)
        version = f" {metadata.version}" if metadata and metadata.version else ""
        lines = [f"## VTuber Monitor{version}", ""]
        if listener is None:
            lines.append("**直播监听**：未启用")
        else:
            lines += [
                f"**直播监听**：{'运行中' if running else '已停止/未启用'}",
                f"- 轮询间隔：{listener.interval:g}–{listener.interval + listener.jitter:g} 秒；已完成 {listener.rounds} 轮",
                f"- 风控冷却剩余：{listener.cooldown_remaining:.0f} 秒",
                f"- 监听范围：{'特别关注' if listener.special_only else '全部订阅'}",
                f"- 最近轮询：{local_time(listener.last_poll_at)}"
                f"；最近成功：{local_time(listener.last_success_at)}",
            ]
        counts = [f"监听错误：{listener.failures}"] if listener is not None else []
        if self.dispatcher is not None:
            counts.append(
                f"发送成功：{self.dispatcher.sent}；发送失败：{self.dispatcher.failed}"
            )
        lines.append(("- " + "；".join(counts)) if counts else "- 发送计数：未初始化")
        lines.append("")
        if self.dispatcher is not None:
            lines.append(await self._notification_line())
        if self.bili is not None:
            lines.append(
                f"**登录凭据**：{'已保存扫码凭据' if self.bili.has_credentials else '未登录（管理员私聊执行 /bili_login 扫码）'}"
            )
        if self.dynamic_listener is None:
            lines.append("**动态监听**：未初始化")
        else:
            lines.append(
                f"**动态监听**：{'运行中' if self.dynamic_listener_task and not self.dynamic_listener_task.done() else '未运行'}"
                f"；完成 {self.dynamic_listener.rounds} 轮，采集 {self.dynamic_listener.received} 条，失败 {self.dynamic_listener.failures} 次"
                f"；最近成功 {local_time(self.dynamic_listener.last_success_at)}"
            )
            if self.dynamic_listener.last_error:
                lines.append(f"- 最近采集错误：{self.dynamic_listener.last_error}")
        if self.discovery is None:
            lines.append("**周表扫描**：未初始化")
        else:
            parser = self.discovery.parser
            lookup = getattr(self.context, "get_provider_by_id", None)
            if not parser.provider_id:
                model_state = "未选择"
            elif callable(lookup) and lookup(parser.provider_id) is None:
                model_state = "配置的模型未加载"
            elif parser.last_success_at:
                model_state = f"{parser.provider_id}；最近有效响应 {local_time(parser.last_success_at)}"
            else:
                model_state = f"{parser.provider_id}；本次运行尚无有效响应"
            lines.append(
                f"**周表扫描时间**：{'、'.join(item.strftime('%H:%M') for item in self.schedule_watch.scan_times) or '未设置（已关闭）'}"
                f"；普通关注自动解析：{'开启' if self.schedule_watch.auto_parse_normal else '关闭'}"
                f"；视觉模型：{model_state}"
            )
            if parser.last_error:
                lines.append(f"- 最近识别错误：{parser.last_error}")
        lines.append(
            f"**定时扫描**：{'运行中（特别关注自动解析）' if self.schedule_watch_task and not self.schedule_watch_task.done() else '关闭'}"
        )
        lines.append(
            f"**空间资料**：{'每天零点刷新' if self.profile_task and not self.profile_task.done() else '未运行'}"
        )
        if self.dynamic_listener is not None and self.adjustment is not None:
            lines.append(
                f"**自动调播**：{'有本周周表时自动处理' if self.dynamic_listener.adjustment else '关闭'}"
                f"；模型：{'已指定' if self.adjustment.provider_id else '未指定'}"
            )
        if self.dispatcher is not None:
            lines.append(
                f"**周表推送**：{'开启' if self.dispatcher.schedule_enabled else '关闭'}"
                f"；调播推送：{'开启' if self.dispatcher.adjustment_enabled else '关闭'}"
                f"；发送任务：{'运行中' if self.notification_task and not self.notification_task.done() else '未运行'}"
                f"；最近平台发送成功：{local_time(self.dispatcher.last_success_at)}"
            )
            if self.dispatcher.last_error:
                lines.append(f"- 最近队列错误：{self.dispatcher.last_error}")
        for name, table in (
            ("调播任务", "adjustment_jobs"),
            ("通知任务", "schedule_outbox"),
        ):
            counts = work[table]
            oldest = work["oldest_pending"][table]
            value = (
                f"待处理 {counts.get('pending', 0)}、已完成 {counts.get('done', 0)}、"
                f"失败 {counts.get('failed', 0)}"
            )
            if table == "schedule_outbox":
                value += (
                    f"、发送中 {counts.get('sending', 0)}、送达未知 {counts.get('uncertain', 0)}"
                    f"、部分发送 {counts.get('partial', 0)}、已跳过 {counts.get('skipped', 0)}"
                )
            value += f"、已过期 {counts.get('expired', 0)}"
            if counts.get("pending"):
                value += (
                    f"；最早入队 {local_time(oldest) if oldest else '旧记录未留时间'}"
                )
            lines.append(f"- {name}：{value}")
            if error := work["latest_errors"][table]:
                lines.append(f"  最近错误：{error}")
        lines.append(
            f"**实际直播**：待落位 {work['live_sessions']['pending']} 场"
            f"；未记录 {work['live_sessions']['skipped']} 场（起点未知）"
            f"；已记录 {work['live_sessions']['recorded']} 场"
            f"；无效 {work['live_sessions']['invalid']} 场（短于 {self.live_recorder.min_live_duration.total_seconds() / 60:g} 分钟）"
        )
        if watch_errors:
            lines += ["", "**周表检查待处理**"]
            for item in watch_errors[:5]:
                head, _, link = item.partition("\n")
                lines.append(f"- {head}")
                if link:
                    lines.append(f"  {link}")
        yield markdown_reply(event, "\n".join(lines))

    async def terminate(self):
        """先停后台任务、再关服务。

        顺序很重要：以前是先关服务再取消任务，中间任何一步抛错都会让监听任务活下来，
        继续用旧配置发通知（重载后"旧实例还在发下播"就是这么来的）。现在每一步都
        各自兜住异常，保证任务一定被取消。
        """
        tasks = [
            task
            for task in (
                self.live_listener_task,
                self.dynamic_listener_task,
                self.schedule_watch_task,
                self.profile_task,
                self.notification_task,
                self.live_reconciliation_task,
                self.adjustment_task,
                self.retention_task,
            )
            if task is not None
        ]
        for task in tasks:
            task.cancel()
        self.live_listener_task = None
        self.dynamic_listener_task = None
        self.schedule_watch_task = None
        self.profile_task = None
        self.notification_task = None
        self.live_reconciliation_task = None
        self.adjustment_task = None
        self.retention_task = None
        if tasks:
            try:
                await asyncio.gather(*tasks, return_exceptions=True)
            except Exception:
                logger.warning("VTuber monitor background tasks did not stop cleanly")
        for label, service in (
            ("subscriptions", self.subscriptions),
            ("pinned", self.pinned),
            ("login", self.login),
        ):
            if service is None:
                continue
            try:
                await service.close()
            except Exception:
                logger.warning("VTuber %s service did not close cleanly", label)
        bili, self.bili = self.bili, None
        if bili is not None:
            try:
                await bili.close()
            except Exception:
                logger.warning("Unable to close Bilibili client cleanly")
        self.live_listener = None
        self.dynamic_listener = None
        self.subscriptions = None
        self.pinned = None
        self.login = None
