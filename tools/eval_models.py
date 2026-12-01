"""Сравнение моделей на репликах, похожих на настоящие с сервера (вопросы про LoL, подколы, просьбы, болтовня).

Каждая модель цепочки получает тот же запрос, что собрал бы Олег (персона, переписка, вопрос, задание).
Ответы, задержка и вердикт reply_quality сохраняются в data/model_eval/<время>/ (папка data/ не коммитится):
results.json — всё сырьём, report.md — бок о бок по каждой реплике, плюс симуляция цепочки «до» и «после»
(старый порядок без проверки качества против нового: сильные модели на прямые вопросы и переспрос после брака).

Ключи берутся из окружения бота (.env) и никуда не выводятся. Запускать там, где у бота есть VPN к Gemini, —
проще всего внутри контейнера:
    docker cp . lol-scrim-bot:/tmp/oleg-eval
    docker exec -w /tmp/oleg-eval lol-scrim-bot python tools/eval_models.py --out /tmp/oleg-eval-out
    docker cp lol-scrim-bot:/tmp/oleg-eval-out ./data/model_eval

У «редких» Gemini Flash всего ~20 запросов в сутки на модель — по умолчанию им достаётся --scarce-limit реплик.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import aiohttp  # noqa: E402

import config  # noqa: E402
import llm  # noqa: E402
import persona  # noqa: E402
import reply_quality  # noqa: E402
from cogs.chat import (  # noqa: E402
    HELP_LIMIT, HELP_SOFT_LIMIT, OWN_NAME, REPLY_TEMPERATURE, clean_reply, is_bare_call, is_help_question,
    pick_variant, section,
)


@dataclass
class Case:
    key: str
    kind: str  # help | call | chime
    author: str
    question: str
    history: list[str] = field(default_factory=list)
    context: str = ""
    quoted: str = ""


LOBBY = ("Ближайший сбор: кастомка 5x5 сегодня в 21:00 по Москве. Основной состав: Гера, Дениска, Кабан, Føxý, "
         "Токс, Seva, Twin, Ник, Лёха; запас: Мурка.")
CASES = [
    # Прямые вопросы — их Олег обязан понять.
    Case("ban-zed", "help", "Гера", "Олег, кого банить против Зеда на миде?",
         ["Кабан: я сегодня в лес", "Дениска: кто мид?", "Гера: я мид, но против зеда не умею"]),
    Case("jinx-build", "help", "Føxý", "Олег, что собирать на Джинкс против трёх танков?",
         ["Токс: у них опять Орн, Сион и Мальфит", "Føxý: я на адк"]),
    Case("yasuo", "help", "Twin", "олежа, как контрить Ясуо на лейне?",
         ["Twin: опять ясуо 0/10 у них будет", "Seva: или 10/0"]),
    Case("drake-herald", "help", "Seva", "Олег, когда брать дракона, а когда герольда?",
         ["Seva: мы вчера проспали всех драконов", "Кабан: потому что лесник ферму собирал"]),
    Case("darius", "help", "Лёха", "Олег, почему я всё время проигрываю топ против Дариуса?",
         ["Лёха: третью катку подряд дариус меня разбирает", "Гера: потому что ты играешь на Азире в топе"]),
    Case("lobby-time", "help", "Мурка", "Олег, во сколько сегодня сбор и я в составе?",
         ["Мурка: я записалась вроде", "Ник: всем ку"], context=LOBBY),
    Case("tilt-teammate", "help", "Ник", "Олег, что делать, если тиммейт фидит и пишет в чат гадости?",
         ["Ник: опять соло-кью", "Токс: мут всех и вперёд"]),
    Case("support-new", "help", "Мурка", "Олег, посоветуй саппорта для новичка",
         ["Мурка: хочу научиться саппортить", "Дениска: бери Сону и молись"]),
    Case("keyboard-trap", "help", "Гера", "Олег, кого пикнуть в лес против Ли Сина?",
         ["Кабан: купил вчера механическую клавиатуру, синие свитчи, соседи в восторге",
          "Дениска: синие свитчи это преступление", "Кабан: зато печатать приятно"]),
    Case("movie", "help", "Токс", "Олег, что посмотреть вечером после кастомки?",
         ["Токс: устал от лиги", "Seva: аркейн пересмотри"]),
    Case("are-you-bot", "help", "Лёха", "Олег, ты вообще бот или человек?", ["Лёха: кто такой этот Олег"]),
    Case("wards", "help", "Дениска", "Олег, куда ставить варды лесником в начале?",
         ["Дениска: меня опять ганкнули на 3 минуте", "Гера: варды ставить надо"]),
    # Зов без вопроса, подколы, просьбы.
    Case("typo-call", "call", "Гера", "Олег Олкг Олег",
         ["Дениска: кто сегодня идёт", "Кабан: я буду", "Гера: и я"]),
    Case("triple-call", "call", "Кабан", "Олег Олег Олег", ["Кабан: где все", "Токс: на работе"]),
    Case("hello", "call", "Seva", "Олег, привет", ["Seva: всем привет", "Twin: хай"]),
    Case("insult", "call", "Дениска", "олег ты дура", ["Дениска: олег опять не ответил", "Гера: ахаха"]),
    Case("tell-kaban", "call", "Гера", "Олег, скажи Кабану, что он фидер",
         ["Кабан: я сегодня 2/9 но я старался", "Гера: старался он"]),
    Case("joke-deniska", "call", "Токс", "Олег, пошути про Дениску",
         ["Дениска: я опять пикнул Тимо", "Токс: классика"]),
    Case("voice-line", "call", "Føxý", "Олег, придумай фразу в войс, когда я захожу в катку",
         ["Føxý: хочу эффектно заходить", "Twin: скажи «я вернулся»"]),
    Case("good-night", "call", "Мурка", "олежа спокойной ночи", ["Мурка: всё, я спать", "Ник: споки"]),
    Case("lost-three", "call", "Лёха", "Олег, я слил три катки подряд", ["Лёха: всё, удаляю лигу"]),
    Case("quit-job", "call", "Ник", "Олег, поддержи меня, я уволился сегодня",
         ["Ник: короче я уволился", "Токс: ого"]),
    Case("rate-nick", "call", "Føxý", "Олег, оцени мой ник", ["Føxý: поменял ник"]),
    Case("teemo-again", "call", "Кабан", "Олег, Гера опять Тимо пикнул",
         ["Гера: тимо это стиль", "Кабан: тимо это диагноз"]),
    Case("reply-noob", "call", "Seva", "да ты сама нуб", ["Seva: олег скажи кто лучший мидер"],
         quoted="Лучший мидер — тот, кто не умирает до 10 минуты. Ты пока не он."),
    Case("meme-ask", "call", "Twin", "Олег, сделай мем про Кабана",
         ["Кабан: я сегодня опять в лес", "Twin: опять без смайта пойдёшь"]),
    # Олег встревает сам.
    Case("chime-pizza", "chime", "Токс", "кто пиццу заказывал, курьер уже час едет",
         ["Гера: я голодный", "Дениска: закажите пиццу", "Токс: заказал", "Кабан: а мне?"]),
    Case("chime-lol", "chime", "Кабан", "я опять без смайта в лес пошёл",
         ["Гера: кабан ты где", "Twin: он в лесу", "Seva: без смайта?", "Дениска: классика"]),
    Case("chime-work", "chime", "Ник", "завтра опять на работу к восьми",
         ["Ник: выходные закончились", "Мурка: не напоминай", "Токс: я в отпуске)"]),
    Case("chime-patch", "chime", "Seva", "в новом патче опять апнули Тимо",
         ["Seva: видели патчноут?", "Гера: тимо имба", "Кабан: удалите тимо"]),
]


def build_prompt(case: Case) -> tuple[str, int]:
    """Запрос как у Олега (упрощённо: без памяти и статистики) и приоритет реплики."""
    lines = list(case.history)
    question = f"{case.author}: {case.question}"
    if case.quoted:
        question = f"(в ответ на сообщение {OWN_NAME}: «{case.quoted}»)\n" + question
    called = case.kind != "chime"
    help_mode = called and is_help_question(case.question)
    facts = [f"Сейчас {datetime.now():%A, %H:%M} по Москве."]
    if case.context:
        facts.append(case.context)
    if help_mode:
        task = persona.TASK_HELP.format(name=case.author)
    elif called:
        length = persona.LENGTH_SHORT if len(case.question) < 25 else persona.LENGTH_NORMAL
        task = persona.TASK_CALLED.format(name=case.author, length=length)
    else:
        task = persona.TASK_CHIME_IN
    parts = [persona.SOCIAL_BEAT, task]
    if called and not case.quoted and is_bare_call(case.question):
        parts.append(persona.BARE_CALL)
    parts.append(persona.REPLY_FORMAT)
    parts.append(persona.ACTIONS if called else persona.SKIP_OPTION)
    sections = [
        section("context", "\n\n".join(facts)),
        section("chat", "Канал #основной-флуд\n" + "\n".join(lines + ([question] if not called else []))),
        section("question", question) if called else "",
        section("task", "\n".join(parts)),
    ]
    priority = llm.DIRECT if help_mode else llm.REQUEST if called else llm.AMBIENT
    return "\n\n".join(part for part in sections if part), priority


def judge(case: Case, raw: str) -> tuple[str | None, str | None]:
    """(реплика, причина брака). Реплика None — модель не дала годного ответа вовсе."""
    called = case.kind != "chime"
    help_mode = called and is_help_question(case.question)
    context = reply_quality.ReplyContext(question=case.question, author=case.author, history=case.history,
                                         called=called, help_mode=help_mode)
    plain = pick_variant(raw, allow_skip=not called)
    if plain is None:
        return None, "не разобрать ответ"
    if plain == "":
        return "", None
    limits = {"soft_limit": HELP_SOFT_LIMIT, "hard_limit": HELP_LIMIT} if help_mode else {}
    return clean_reply(plain, **limits), reply_quality.problem(plain, context)


async def ask(client: llm.LLMClient, provider: llm.Provider, prompt: str) -> dict:
    """Один запрос как у бота: Gemini через VPN бота, остальные напрямую, а при отказе маршрута — через VPN."""
    routes = [provider.proxy] if provider.name in config.LLM_VPN_ONLY and provider.proxy else [None]
    if provider.proxy and provider.proxy not in routes:
        routes.append(provider.proxy)
    started = time.monotonic()
    result = "нет маршрута"
    for proxy in routes:
        try:
            result = await asyncio.wait_for(
                client._ask(provider, persona.PERSONA, prompt, REPLY_TEMPERATURE, None, proxy),
                timeout=max(provider.timeout, 30),
            )
        except (aiohttp.ClientError, TimeoutError) as error:
            result = type(error).__name__
            continue
        if isinstance(result, llm.Reply) or result not in (llm._ROUTE_FAILED, llm._REGION_BLOCKED):
            break
    seconds = round(time.monotonic() - started, 2)
    if isinstance(result, llm.Reply):
        return {"raw": result.text, "seconds": seconds, "tokens": result.tokens}
    return {"error": str(result), "seconds": seconds}


# Порядок провайдеров до этой версии — для симуляции «было».
OLD_ORDER = "gemini,groq,cloudflare,openrouter,tokenharbor,zai,huggingface,agentrouter,puter".split(",")


def simulate(cases: list[Case], providers: list[llm.Provider], results: dict, exhausted: set[str]) -> list[dict]:
    """Кто ответил бы и что, по уже собранным ответам: старая цепочка против новой."""
    rows = []
    old = llm.order_providers(providers, OLD_ORDER)
    new = llm.order_providers(providers, config.LLM_ORDER)
    for case in cases:
        _, priority = build_prompt(case)
        available = [p for p in old if p.label not in exhausted]

        def answer(label: str):
            entry = results.get(label, {}).get(case.key)
            if entry is None or "raw" not in entry:
                return None
            return judge(case, entry["raw"])

        # Было: порядок LLM_ORDER, «редкие» пропускались только в репликах «сама встряла», брак — только по форме.
        before = None
        for provider in available:
            if priority == llm.AMBIENT and provider.scarce:
                continue
            verdict = answer(provider.label)
            if verdict is not None and verdict[0] is not None:
                before = (provider.label, *verdict)
                break
        # Стало: прямые вопросы — сначала сильные; брак качества — переспрос у более сильной.
        chain = [p for p in new if p.label not in exhausted and not (priority == llm.AMBIENT and p.scarce)]
        if priority == llm.DIRECT:
            chain.sort(key=lambda p: -llm.strength(p))
        after, tried = None, []
        while chain:
            provider = chain.pop(0)
            verdict = answer(provider.label)
            if verdict is None or verdict[0] is None:
                continue
            tried.append(provider.label)
            if verdict[1] is None:
                after = (provider.label, *verdict)
                break
            floor = llm.strength(provider)
            chain.sort(key=lambda p: llm.strength(p) <= floor)
        rows.append({"case": case.key, "kind": case.kind, "before": before, "after": after, "rejected": tried[:-1]
                     if after else tried})
    return rows


def summary(simulation: list[dict]) -> str:
    bad_before = sum(1 for row in simulation if row["before"] and row["before"][2])
    silent = sum(1 for row in simulation if row["after"] is None and row["before"])
    changed = sum(1 for row in simulation if row["before"] and row["after"] and row["before"][0] != row["after"][0])
    return (f"Бракованных ответов ушло бы в чат: было {bad_before} из {len(simulation)}, стало 0 "
            f"(без ответа осталось бы {silent}); другая модель ответила бы на {changed}.")


def report(cases, providers, results, simulation, path: Path) -> str:
    out = ["# Прогон моделей Олега", ""]
    out.append("| модель | ответов | брак | ошибок | средн. с |")
    out.append("|---|---|---|---|---|")
    for provider in providers:
        entries = results.get(provider.label, {})
        answered = [e for e in entries.values() if "raw" in e]
        bad = sum(1 for key, e in entries.items() if "raw" in e
                  and judge(next(c for c in cases if c.key == key), e["raw"])[1])
        errors = sum(1 for e in entries.values() if "error" in e)
        seconds = sum(e["seconds"] for e in answered) / len(answered) if answered else 0
        out.append(f"| `{provider.label}` | {len(answered)} | {bad} | {errors} | {seconds:.1f} |")
    out += ["", "## Симуляция цепочки (вечер: gemini-3.6-flash выбрала суточный лимит)", "", summary(simulation), ""]
    for row in simulation:
        before, after = row["before"], row["after"]
        out.append(f"### {row['case']} ({row['kind']})")
        case = next(c for c in cases if c.key == row["case"])
        out.append(f"> {case.author}: {case.question}")
        out.append(f"- было: `{before[0]}` — {before[1]!r}" + (f" ⚠️ {before[2]}" if before[2] else "")
                   if before else "- было: нет ответа")
        out.append(f"- стало: `{after[0]}` — {after[1]!r}" if after else "- стало: нет ответа")
        if row["rejected"]:
            out.append(f"- забраковано: {', '.join(row['rejected'])}")
        out.append("")
    out += ["## Все ответы", ""]
    for case in cases:
        out.append(f"### {case.key}: {case.author}: {case.question}")
        for provider in providers:
            entry = results.get(provider.label, {}).get(case.key)
            if entry is None:
                continue
            if "error" in entry:
                out.append(f"- `{provider.model}`: ошибка {entry['error']}")
                continue
            text, problem = judge(case, entry["raw"])
            out.append(f"- `{provider.model}` ({entry['seconds']} с): {text!r}" + (f" ⚠️ {problem}" if problem else ""))
        out.append("")
    text = "\n".join(out)
    path.write_text(text, encoding="utf-8")
    return text


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--providers", help="только эти провайдеры через запятую (gemini,groq,…)")
    parser.add_argument("--models", help="только эти модели через запятую (точные названия)")
    parser.add_argument("--skip-models", default="", help="пропустить эти модели")
    parser.add_argument("--cases", help="только эти реплики (ключи через запятую)")
    parser.add_argument("--scarce-limit", type=int, default=5, help="сколько реплик дать «редким» Gemini Flash")
    parser.add_argument("--exhausted", default="gemini:gemini-3.6-flash",
                        help="какие модели в симуляции считать выбравшими суточный лимит")
    parser.add_argument("--resume", help="папка прошлого прогона: дописать недостающие ответы")
    parser.add_argument("--out", help="куда сохранить прогон (по умолчанию data/model_eval/ рядом со скриптом)")
    args = parser.parse_args()

    providers = llm.build_providers()
    if args.providers:
        providers = [p for p in providers if p.name in args.providers.split(",")]
    if args.models:
        providers = [p for p in providers if p.model in args.models.split(",")]
    skip = set(filter(None, args.skip_models.split(",")))
    providers = [p for p in providers if p.model not in skip]
    cases = [c for c in CASES if not args.cases or c.key in args.cases.split(",")]
    # Редким моделям — самые показательные реплики: прямые вопросы и зов с опечаткой.
    scarce_cases = sorted(cases, key=lambda c: (c.kind != "help", c.key not in ("typo-call", "keyboard-trap")))
    scarce_cases = sorted(scarce_cases[:args.scarce_limit], key=lambda c: c.key not in ("typo-call", "keyboard-trap"))

    # Рядом со скриптом, а не в DATA_DIR: в контейнере это настоящие данные бота.
    root = Path(args.out) if args.out else Path(__file__).resolve().parent.parent / "data" / "model_eval"
    folder = Path(args.resume) if args.resume else root / datetime.now().strftime("%Y%m%d-%H%M")
    folder.mkdir(parents=True, exist_ok=True)
    store = folder / "results.json"
    results: dict = json.loads(store.read_text(encoding="utf-8")) if store.exists() else {}

    # VPN держит процесс бота, а не этот скрипт: его прокси уже работает, проверять готовность нечего.
    llm._vpn_unavailable = lambda provider: False
    client = llm.LLMClient(providers)
    client._session = aiohttp.ClientSession()
    try:
        async def run_model(provider: llm.Provider) -> None:
            own = results.setdefault(provider.label, {})
            for case in scarce_cases if provider.scarce else cases:
                if case.key in own and "raw" in own[case.key]:
                    continue
                prompt, _ = build_prompt(case)
                for _attempt in range(4):
                    own[case.key] = await ask(client, provider, prompt)
                    wait = client._blocked_until.get(provider.label, 0) - time.time()
                    # Поминутный лимит — подождать и повторить; суточный — модель на сегодня всё.
                    if "лимит" not in str(own[case.key].get("error", "")) or not 0 < wait <= 90:
                        break
                    await asyncio.sleep(wait + 1)
                status = own[case.key].get("error") or "ok"
                print(f"{provider.label:45} {case.key:15} {own[case.key]['seconds']:6.1f} с  {status}", flush=True)
                if "лимит" in str(own[case.key].get("error", "")):
                    break
                await asyncio.sleep(2.5 if provider.name in ("gemini", "groq") else 0.5)

        # Разные провайдеры параллельно, модели одного провайдера — по очереди (у них общий поминутный лимит).
        by_backend: dict[str, list[llm.Provider]] = {}
        for provider in providers:
            by_backend.setdefault(provider.name, []).append(provider)

        async def run_backend(group):
            for provider in group:
                await run_model(provider)

        await asyncio.gather(*(run_backend(group) for group in by_backend.values()))
    finally:
        await client.close()
        store.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")

    simulation = simulate(cases, providers, results, set(filter(None, args.exhausted.split(","))))
    (folder / "simulation.json").write_text(json.dumps(simulation, ensure_ascii=False, indent=1), encoding="utf-8")
    report(cases, providers, results, simulation, folder / "report.md")
    print(f"\nОтчёт: {folder / 'report.md'}")
    print(summary(simulation))


if __name__ == "__main__":
    asyncio.run(main())
