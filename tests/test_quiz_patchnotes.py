import changelog
import quiz
from cogs.patchnotes import build_embed
from cogs.quiz import in_hours


def test_answer_matches_the_whole_term_or_an_explicit_alias():
    assert quiz.is_correct("  ЭФФЕКТ   ДОПЛЕРА?!  ", "Эффект Доплера", ("Doppler effect",))
    assert quiz.is_correct("Doppler effect", "Эффект Доплера", ("Doppler effect",))
    assert not quiz.is_correct("Мы вчера обсуждали эффект Доплера, помнишь?", "Эффект Доплера")
    assert not quiz.is_correct("точно не эффект Доплера", "Эффект Доплера")
    assert not quiz.is_correct("гипотония", "гипертония")
    assert not quiz.is_correct("митоз", "мейоз")
    assert not quiz.is_correct("экзотермическая", "эндотермическая")
    assert not quiz.is_correct("анафаза II", "анафаза I")
    assert not quiz.is_correct("абсорбция", "адсорбция")
    assert not quiz.is_correct("не экзотермическая", "экзотермическая")
    assert not quiz.is_correct("C", "C++")
    assert not quiz.is_correct("−20", "20")
    assert not quiz.is_correct("слово " * 100 + "осмос", "осмос")


def test_only_one_clear_typo_in_a_long_word_is_allowed():
    assert quiz.is_correct("гравтиационное линзирование", "гравитационное линзирование")
    assert quiz.is_correct("граавитационное линзирование", "гравитационное линзирование")
    assert not quiz.is_correct("граавитационное лиинзирование", "гравитационное линзирование")
    assert not quiz.is_correct("осмос II", "осмос I")
    assert not quiz.is_correct("12345687", "12345678")
    assert quiz.is_correct("«Гамма излучение»", "гамма‑излучение")
    assert not quiz.is_correct("a b", "a-b")


def test_quiz_hours():
    assert in_hours(12, "12-24") and in_hours(23, "12-24") and not in_hours(3, "12-24")
    assert in_hours(1, "20-3") and in_hours(21, "20-3") and not in_hours(10, "20-3")
    assert in_hours(5, "кривое")


def test_changelog_and_embed():
    latest = changelog.latest_version()
    assert latest >= 1 and changelog.entries_after(latest) == []
    entries = changelog.entries_after(latest - 1)
    embed = build_embed(entries, "Я обновилась~")
    assert f"v{latest}" in embed.title and "Я обновилась~" in embed.description and "•" in embed.description
    versions = [version for version, _date, _items in changelog.CHANGELOG]
    assert versions == sorted(versions, reverse=True) and len(set(versions)) == len(versions)
