"""Банк экспертных вопросов. За каждую тему отвечает отдельный модуль."""
from quiz_cards import culture, games, geography, lol, science

CARDS = {
    "science": science.CARDS,
    "games": games.CARDS,
    "culture": culture.CARDS,
    "geography": geography.CARDS,
    "lol": lol.CARDS,
}
