from __future__ import annotations

import asyncio
import random
import re
from dataclasses import dataclass
from typing import Any, Iterable

import aiohttp
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.message_type import MessageType
from astrbot.api import logger


def _normalize_ids(raw: Any) -> set[str]:
    if raw is None:
        return set()
    if isinstance(raw, str):
        items = (part.strip() for part in raw.split(","))
    elif isinstance(raw, Iterable):
        items = (str(part).strip() for part in raw)
    else:
        items = []
    return {item for item in items if item}


def _normalize_entries(raw: Any) -> list[dict[str, Any]]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    return []


class WeightedMessageSet:
    def __init__(self, entries: list[dict[str, Any]]):
        self.entries: list[tuple[str, int]] = []
        for entry in entries:
            if isinstance(entry, str):
                self.entries.append((entry, 1))
            elif isinstance(entry, dict):
                text = entry.get("text")
                weight = int(entry.get("weight", 1))
                if text:
                    self.entries.append((text, max(1, weight)))
        if not self.entries:
            self.entries.append(("早上好！又是充满希望的一天喵~ Lolipic", 1))
        self._total = sum(weight for _, weight in self.entries)

    def pick(self) -> str:
        threshold = random.uniform(0, self._total)
        cursor = 0.0
        for text, weight in self.entries:
            cursor += weight
            if threshold <= cursor:
                return text
        return self.entries[-1][0]


class LoliconClient:
    def __init__(self, api_base: str, timeout: int = 10):
        self.api_base = api_base.rstrip("?")
        self.timeout = timeout
        self._session: aiohttp.ClientSession | None = None
        self._lock = asyncio.Lock()

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session and not self._session.closed:
            return self._session
        async with self._lock:
            if self._session and not self._session.closed:
                return self._session
            timeout = aiohttp.ClientTimeout(total=self.timeout)
            self._session = aiohttp.ClientSession(timeout=timeout)
            return self._session

    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()

    async def fetch(self, tags: list[str]) -> str | None:
        logger.warning(f"lolipic fetching, tags:{tags}")
        session = await self._get_session()
        params: list[tuple[str, str]] = [
            ("size", "regular"),
            ("r18", "0"),
        ]
        for tag in tags:
            params.append(("tag", tag))
        async with session.get(self.api_base, params=params) as resp:
            resp.raise_for_status()
            payload = await resp.json()
        data = payload.get("data") or []
        if not data:
            return None
        urls = data[0].get("urls") or {}
        return urls.get("regular")


TAG_OR_SPLIT = re.compile(r"(?i)or")
TAG_AND_SPLIT = re.compile(r"(?i)&")


def parse_tags(expr: str | None) -> list[str]:
    if not expr:
        return []
    cleaned = expr
    replacements = {
        "and": "&",
        "or": "|",
        "＆": "&",
        "｜": "|",
        "\\|": "%7C",
        "（": "(",
        "）": ")",
    }
    for src, dst in replacements.items():
        cleaned = cleaned.replace(src, dst)
    cleaned = cleaned.strip()
    if not cleaned:
        return []
    parts = TAG_AND_SPLIT.split(cleaned)
    tags: list[str] = []
    for part in parts:
        choices = [token for token in TAG_OR_SPLIT.split(part) if token.strip()]
        if not choices:
            continue
        tags.append("|".join(token.strip() for token in choices))
    return tags


PIC_PATTERN = re.compile(r"Pic\((https?://[^\s)]+)\)", re.IGNORECASE)
LOLI_PATTERN = re.compile(r"Loli(?:pic)?(?:\(([^()]*)\))?", re.IGNORECASE)


class MessageRenderer:
    def __init__(self, client: LoliconClient, fetch_retry: int):
        self.client = client
        self.fetch_retry = max(0, fetch_retry)

    async def render(self, template: str) -> MessageChain:
        working_text = template
        images: list[str] = []

        for match in PIC_PATTERN.finditer(template):
            working_text = working_text.replace(match.group(0), "")
            images.append(match.group(1))

        for match in LOLI_PATTERN.finditer(template):
            working_text = working_text.replace(match.group(0), "")
            tags = parse_tags(match.group(1))
            pic_url = await self._fetch_with_retry(tags)
            if pic_url:
                images.append(pic_url)

        stripped = working_text.strip()
        chain = MessageChain()
        if stripped:
            chain.message(stripped)
        for url in images:
            chain.url_image(url)
        return chain

    async def _fetch_with_retry(self, tags: list[str]) -> str | None:
        attempts = self.fetch_retry + 1
        last_error: Exception | None = None
        for _ in range(attempts):
            try:
                return await self.client.fetch(tags)
            except Exception as exc:
                last_error = exc
        if last_error:
            logger.warning("Ohayo 插件获取图片失败：%s", last_error)
        return None


@dataclass
class Target:
    session: str
    message_set: str


@register(
    "astrbot_plugin_ohayo",
    "AyaBot Migration",
    "早安问候（Ohayo）插件，支持定时推送、自定义消息集合与 Lolipic 占位符。",
    "0.1.0",
)
class OhayoPlugin(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self.config = config or {}
        api_base = self.config.get("api_base", "https://api.lolicon.app/setu/v2")
        timeout = int(self.config.get("request_timeout", 10))
        self.client = LoliconClient(api_base, timeout)
        self.fetch_retry = int(self.config.get("fetch_retry_count", 2))
        self.send_retry = int(self.config.get("send_retry_count", 2))
        self.renderer = MessageRenderer(self.client, self.fetch_retry)
        self.scheduler: AsyncIOScheduler | None = None
        self.manual_whitelist = _normalize_ids(
            self.config.get("manual_trigger_whitelist", ["171413094","283742306"]),
        )
        self._base_set_names: set[str] = set()
        self.message_sets = self._build_message_sets()
        self.targets = self._load_targets()
        self.cron_expression = self.config.get("cron_expression", "0 0 7 * * *")

    async def initialize(self):
        if self.targets:
            trigger = self._build_trigger(self.cron_expression)
            self.scheduler = AsyncIOScheduler()
            self.scheduler.add_job(self._dispatch_ohayo, trigger)
            self.scheduler.start()

    async def terminate(self):
        if self.scheduler:
            self.scheduler.shutdown(wait=False)
        await self.client.close()

    def _build_message_sets(self) -> dict[str, WeightedMessageSet]:
        default_sets = self._default_sets()
        self._base_set_names = set(default_sets.keys())
        overrides_cfg = self.config.get("message_sets", {})
        merged = {**default_sets}
        if isinstance(overrides_cfg, list):
            for item in overrides_cfg:
                if not isinstance(item, dict):
                    continue
                name = item.get("name")
                if not name:
                    continue
                normalized = self._normalize_message_entries(item.get("entries"))
                if normalized:
                    merged[name] = WeightedMessageSet(normalized)
        elif isinstance(overrides_cfg, dict):
            for key, entries in overrides_cfg.items():
                normalized = self._normalize_message_entries(entries)
                if normalized:
                    merged[key] = WeightedMessageSet(normalized)
        return merged

    def _normalize_message_entries(self, entries: Any) -> list[dict[str, Any]]:
        normalized: list[dict[str, Any]] = []
        if isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, str):
                    normalized.append({"text": entry, "weight": 1})
                elif isinstance(entry, dict):
                    text = entry.get("text")
                    if text:
                        normalized.append(
                            {
                                "text": text,
                                "weight": int(entry.get("weight", 1)),
                            },
                        )
        return normalized

    def _load_targets(self) -> list[Target]:
        cfg = self.config.get("targets", [])
        if isinstance(cfg, list):
            return self._parse_target_list(cfg)
        return []

    def _parse_target_list(self, entries: list[Any]) -> list[Target]:
        targets: list[Target] = []
        for entry in entries:
            if isinstance(entry, str):
                parsed = self._parse_target_string(entry)
                if parsed:
                    targets.append(parsed)
            elif isinstance(entry, dict):
                message_set = entry.get("message_set", "default")
                session = entry.get("session")
                if not session:
                    message_type = entry.get("message_type", "GroupMessage")
                    session = self._resolve_session(entry, message_type)
                if session:
                    targets.append(Target(session=session, message_set=message_set))
        return targets

    def _parse_target_string(self, raw: str) -> Target | None:
        unified = raw.strip()
        if not unified:
            return None
        message_set = "default"
        parts = unified.split(":")
        if len(parts) >= 4:
            message_set = self._normalize_dataset_type(parts[-1])
            unified = ":".join(parts[:-1])
        return Target(session=unified, message_set=message_set)

    def _normalize_dataset_type(self, value: str | None) -> str:
        if value and value in self._base_set_names:
            return value
        return "default"


    def _resolve_session(self, entry: dict[str, Any], default_type: str) -> str | None:
        if "session" in entry and entry["session"]:
            return entry["session"]
        platform = entry.get("platform_id")
        session_id = entry.get("session_id")
        message_type = entry.get("message_type", default_type)
        if platform and session_id:
            return f"{platform}:{message_type}:{session_id}"
        return None

    def _build_trigger(self, cron_expression: str) -> CronTrigger:
        fields = cron_expression.split()
        if len(fields) == 6:
            second, minute, hour, day, month, dow = fields
            return CronTrigger(
                second=second,
                minute=minute,
                hour=hour,
                day=day,
                month=month,
                day_of_week=dow,
            )
        if len(fields) == 5:
            minute, hour, day, month, dow = fields
            return CronTrigger(
                minute=minute,
                hour=hour,
                day=day,
                month=month,
                day_of_week=dow,
            )
        raise ValueError("cron_expression 必须包含 5 或 6 个字段")

    async def _dispatch_ohayo(self):
        for target in self.targets:
            await self._send_to_target(target)

    async def _send_to_target(self, target: Target):
        template = self._pick_message(target.message_set)
        chain = await self.renderer.render(template)
        attempts = self.send_retry + 1
        last_error: Exception | None = None
        for attempt in range(attempts):
            try:
                await self.context.send_message(target.session, chain)
                return
            except Exception as exc:
                last_error = exc
                logger.warning(
                    "Ohayo 插件发送失败（attempt %s/%s，session=%s）: %s",
                    attempt + 1,
                    attempts,
                    target.session,
                    exc,
                )
        if last_error:
            logger.error(
                "Ohayo 插件在所有重试后仍无法发送（session=%s）: %s",
                target.session,
                last_error,
            )

    def _pick_message(self, set_key: str) -> str:
        message_set = self.message_sets.get(set_key) or self.message_sets["default"]
        return message_set.pick()

    @filter.regex(r"(?i).*ohayo.*")
    async def manual_ohayo(self, event: AstrMessageEvent):
        if event.get_message_type() != MessageType.FRIEND_MESSAGE:
            return
        if str(event.get_sender_id()) not in self.manual_whitelist:
            return
        lower_msg = (event.get_message_str() or "").lower()
        forced_set: str | None = None
        if "kirisame" in lower_msg:
            forced_set = "kirisame"
        elif "pcr" in lower_msg:
            forced_set = "pcr"
        elif "default" in lower_msg:
            forced_set = "default"
        set_key = forced_set or self._get_target_message_set(event.unified_msg_origin) or "default"
        chain = await self.renderer.render(self._pick_message(set_key))
        yield event.chain_result(chain.chain)

    def _get_target_message_set(self, session: str) -> str | None:
        for target in self.targets:
            if target.session == session:
                return target.message_set
        return None

    def _default_sets(self) -> dict[str, WeightedMessageSet]:
        default_entries = [
            {"text": "早上好！又是充满希望的一天喵~ Lolipic", "weight": 10},
            {"text": "快快乐乐的一天又开始了喵~ Lolipic", "weight": 10},
            {"text": "快起来啦~欧尼酱~ Lolipic", "weight": 10},
            {"text": "喵喵喵！喵喵喵喵喵喵喵喵喵喵~ Lolipic", "weight": 3},
        ]
        kirisame_entries = [
            {
                "text": "おはようございます！今日も一日頑張りましょう！\n水もちゃんと飲んでね〜",
                "weight": 10,
            },
            {
                "text": "もう朝ですよ～早く起きてください～\n今日もたくさん水飲みましょう〜",
                "weight": 10,
            },
            {
                "text": "そろそろ起きないと素敵な一日が逃げてしまうよ～\n今日は水どのくらい飲みたい？",
                "weight": 10,
            },
            {
                "text": "都7点了，说实话，你是不是修仙了？别忘了你还需要喝水。",
                "weight": 4,
            },
        ]
        # 省略部分 pcr 文案，为保持篇幅这里只挑代表性语句
        pcr_entries = [
            {"weight": 10, "text": "もう朝ですの。プリンがないとプリンにしてやるの～Loli(ミヤコ&プリコネ)"},
            {"weight": 5, "text": "プリンはどこなの？はやく起きてプリンを作るの～Loli(ミヤコ&プリコネ)"},
            {"weight": 10, "text": "騎士くんが起きたら、わたしは…　うん、やはりなんでもないLoli(ユイ&プリコネ)"},
            {"weight": 5, "text": "起きて～騎士くん…でも気持ちよさそうに寝ている騎士くんの寝顔を眺めるのも悪くないかも。Loli(ユイ&プリコネ)"},
            {"weight": 10, "text": "もう朝だよ！はやく起き…ってなんでそんなに顔をついて…　ごめんユイ！Loli(マコト&プリコネ)"},
            {"weight": 10, "text": "弟くん、朝だよ～お姉ちゃんが起こしてあげる～Loli(シズル&プリコネ)"},
            {"weight": 5, "text": "弟くん、朝だよ～起きないと頭突きしちゃうわよ～Loli(シズル&プリコネ)"},
            {"weight": 10, "text": "主さま、もう朝ですよ。温かいごはんはもう用意しております。Loli(コッコロ&プリコネ)"},
            {"weight": 5, "text": "なんということでしょう。主さまが自分で起きられるとは、成長している証ですねLoli(コッコロ&プリコネ)"},
            {"weight": 10, "text": "なんであたしがあんたを起こさないといけないのよ！こっち見んな、ぶっ殺すわよ！Loli(キャル&プリコネ)"},
            {"weight": 5, "text": "起きて、あんた。それとも朝キスがほしい…やっぱりなんでもないわよLoli(キャル&プリコネ)"},
            {"weight": 10, "text": "おい、坊や、早く起きろ！宴の始まりだ！Loli(クリスティーナ&プリコネ)"},
            {"weight": 5, "text": "宴はもう始まっているぞう！早く起きないと両断してやろうか！Loli(クリスティーナ&プリコネ)"},
            {"weight": 10, "text": "おー、あんたの寝顔、結構かわいいんじゃない？どうでもいいけどLoli(クロエ&プリコネ)"},
            {"weight": 5, "text": "どうでもいいけどさあ、早く起きてくんない？Loli(クロエ&プリコネ)"},
            {"weight": 10, "text": "はぁ、はぁ、お兄ちゃん、早く起きて～こんなに激しくしても起きないなんて、私、もう限界ですLoli(アカリ&プリコネ)"},
            {"weight": 5, "text": "起きて、お兄ちゃん～ほら、こんなに硬くて、太くて、美味しそうなフランスパンはもう出来上がってるよ♪Loli(アカリ&プリコネ)"},
            {"weight": 10, "text": "貴方なら起きられると信じていますよ。ふふ、全てが私のお見通しです。Loli(ネネカ&プリコネ)"},
            {"weight": 5, "text": "すぐに起きなさい、貴方。今日は私との約束があるはずです。Loli(ネネカ&プリコネ)"},
            {"weight": 10, "text": "くぅ！盟友シグルドよ、はやく起きないと、我が封印されし力は収めそうにないぞ！Loli(アンナ&プリコネ)"},
            {"weight": 5, "text": "くっくっく、どうやらシグルトの体に眠りし猛獣を呼び覚ます時が来たようだ！Loli(アンナ&プリコネ)"},
            {"weight": 10, "text": "あなた様、もう朝ですよ。でもそのまま深く眠りについても悪くありませんね、クスクスLoli(エリコ&プリコネ)"},
            {"weight": 5, "text": "クスクス、もしあなた様はまだ寝たいのであれば私も添い寝しましょうか。Loli(エリコ&プリコネ)"},
            {"weight": 10, "text": "助手くん、はやく起きて！事件が迫っている！助手くんとなら、一発解決間違いなしだね！Loli(カスミ&プリコネ)"},
            {"weight": 5, "text": "こ、っこの感じは、まさか…！魔法探偵ミスティ★カスミ、魔法の力で捜査開始♪って寝ぼけてないではやく起きて！Loli(カスミ&プリコネ)"},
            {"weight": 10, "text": "ショーグン～おっはようデス！忍法・早起の術でもつかイマスカ～Loli(ニノン&プリコネ)"},
            {"weight": 5, "text": "ショウグンはもしかして、睡眠の術の修行デスか？ニノンもやるデス！Loli(ニノン&プリコネ)"},
            {"weight": 10, "text": "アイドルとは朝から練習するもんだよ～キミには、もっと輝いている私を見てほしいんだLoli(ノゾミ&プリコネ)"},
            {"weight": 10, "text": "騎士くん！やっほー朝だよ～えへへ、なんだか騎士くんの寝顔を見たら元気が出た～Loli(ヒヨリ&プリコネ)"},
            {"weight": 10, "text": "ちぇるん！世界一の美少女、チエルが起こしてやってますよ！早く起きて！Loli(チエル&プリコネ)"},
            {"weight": 5, "text": "ちぇっるん！ちぇるるりちぇぽぽぴ！Loli(チエル&プリコネ)"},
            {"weight": 10, "text": "朝は早く起きるおさあ！気持ちいい一日を迎えるさあ！Loli(カオリ&プリコネ)"},
            {"weight": 10, "text": "騎士さん、起きてください！　べ、っべつに騎士さんのために起こしてあげてるわけじゃないですからね！Loli(ツムギ&プリコネ)"},
            {"weight": 10, "text": "新しい一日を一緒に向かいましょう！オーホホホホホホ！Loli(アキノ&プリコネ)"},
            {"weight": 10, "text": "オイッス！朝ですよ～こんなに気持ちいい朝を迎えるなんて、やばいですね★Loli(ペコリーヌ&プリコネ)"},
            {"weight": 5, "text": "美味しいご飯はもう炊きましたよ！早く起きて食卓を囲みましょう！Loli(ペコリーヌ&プリコネ)"},
            {"weight": 10, "text": "休日といえど、早起きしない輩は、この刀で成敗！冗談だよ。本気にした？Loli(レイ&プリコネ)"},
            {"weight": 10, "text": "やあ少年、元気にしてる？朝にはやはり、美味しいクレープから始まるんだね～Loli(ラビリスタ&プリコネ)"},
            {"weight": 10, "text": "もう、あなたって、もっともふもふしたいからってまだ起きないのか。Loli(リマ&プリコネ)"},
            {"weight": 10, "text": "お兄ちゃん！起きてください！早起きはマナの徳ってやつですよLoli(リノ&プリコネ)"},
            {"weight": 5, "text": "起きてください、お兄ちゃん！妹にはお兄ちゃんを起こす権利があるんです！Loli(リノ&プリコネ)"},
            {"weight": 10, "text": "王子はんはいい寝顔どすなぁ～夢の中では、うちもいるどすかな～Loli(マホ&プリコネ)"},
            {"weight": 10, "text": "ドSさん、起きて～　これは、つまり放置プレイですね～さすがドSさん、じゅるりLoli(クウカ&プリコネ)"},
            {"weight": 10, "text": "起きるにゃん、あなた、一緒に稼ぎに行こうにゃんLoli(タマキ&プリコネ)"},
            {"weight": 10, "text": "私は、あなたの世話を、したいから。まずは、起こすことからかなLoli(ランファ&プリコネ)"},
        ]
        return {
            "default": WeightedMessageSet(default_entries),
            "kirisame": WeightedMessageSet(kirisame_entries),
            "pcr": WeightedMessageSet(pcr_entries),
        }
