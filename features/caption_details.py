"""Read labels from normalized text, retaining the original display lines."""
import re
import unicodedata

from features.ongoing_format import _SMALL, _IPA

_LABELS = {
    "title": "title name anime animename animetitle seriesname movietitle",
    "season": "season seasonnumber seasonno seasonnum sn s",
    "episodes": "episode episodes eps ep totalep totaleps totalepisodes totalepisode episodecount episodescount episodenumber episodeno noofepisodes numberofepisodes",
    "movie": "movie movieno movienumber film",
    "duration": "duration runtime length",
    "synopsis": "synopsis summary description plot story",
    "detail": "language audio audiotrack quality genre genres status rating score type year released release studio source format",
}
_KEYS = {name: key for key, names in _LABELS.items() for name in names.split()}
_SEPARATOR = re.compile(r"[:：﹕︰꞉=→➜➝➟»➤➥┃│|#~–—\-]+")
_BULLET = " \t>‣▸▶➤•➥➜➝➟◉▪►»●✓◆◇★✦❖┃│"
_DIGITS = re.compile(r"^[^\w]*([0-9]+(?:\s*[&+,\-]\s*[0-9]+)*)")
_CORE = {"title", "season", "episodes", "movie"}


def _fold(value):
    value = unicodedata.normalize("NFKD", value).casefold().translate(_SMALL).translate(_IPA)
    return "".join(str(unicodedata.decimal(c)) if c.isdecimal() else c
                   for c in value if unicodedata.category(c) not in {"Cf", "Mn", "Me"})


def _key(value):
    return _KEYS.get("".join(c for c in _fold(value) if c.isalpha()))


def field(line):
    clean = line.lstrip(_BULLET).strip("*_ \x60")
    for sep in _SEPARATOR.finditer(clean[:55]):
        prefix = clean[:sep.start()]
        if any(c.isdigit() for c in prefix):
            break
        key = _key(prefix)
        if key:
            return key, clean[sep.end():].strip("*_ \x60")
    match = re.match(r"^([^\d]{1,48}?)([0-9].*)$", _fold(clean))
    if match:
        key = _key(match[1])
        if key in {"season", "episodes"} and re.fullmatch(
                r"[\d\s,+&\[\]()–—-]+(?:complete(?: series)?|ongoing|episodes?|eps)?", match[2]):
            return key, match[2]
        if key in {"movie", "duration"}:
            return key, match[2]
    return None, clean


def _number(value, season):
    normalized = _fold(value).replace("–", "-").replace("—", "-")
    if season:
        roman = normalized.strip(" []()")
        if re.fullmatch(r"x{0,3}(?:ix|iv|v?i{0,3})", roman) and roman:
            digits = [{"x": 10, "v": 5, "i": 1}[c] for c in roman] + [0]
            return str(sum(-a if a < b else a for a, b in zip(digits, digits[1:])))
    match = _DIGITS.match(normalized)
    if not match or len(match[1]) > 60:
        return None
    number = re.sub(r"\s+", "", match[1])
    if season:
        return number
    if number.count("-") == 1:
        start, end = number.split("-")
        if start.isdigit() and end.isdigit() and int(start) == 1:
            return end
    return number if number.isdigit() else None


def _divider(line):
    return not any(c.isalnum() for c in line) and (
        re.search(r"[\u2500-\u259f]|([^\s])\1+", line) or re.fullmatch(r"[\s\-_=~.―—]+", line))


def parse(raw):
    lines = str(raw or "").splitlines()
    if not any(line.strip() for line in lines):
        return None, "Please send the caption text."
    values, details, intro, synopsis = {}, [], [], []
    pending = None
    separated = False
    for raw_line in lines:
        line = raw_line.strip()
        if synopsis:
            synopsis.append(raw_line)
            continue
        if not line:
            continue
        if _divider(line):
            separated = bool(details)
            continue
        key, value = field(line)
        if key in {"season", "episodes"}:
            pieces = re.split(r"\s*[|┃│•;/]\s*", line)
            # Keep a combined source line intact in the displayed details.
            parts = [field(piece) for piece in pieces]
            if len(parts) == 2 and {item[0] for item in parts} == {"season", "episodes"}:
                for label, part in parts:
                    number = _number(part, label == "season")
                    if not number or values.get(label, number) != number:
                        return None, f"Check the {label} value."
                    values[label] = number
                details.append(line)
                separated = False
                continue
        if key == "synopsis" and details:
            synopsis.append(line)
            continue
        if pending:
            if key:
                return None, f"Missing value for {pending}. Please check the details."
            key, value = pending, line.lstrip(_BULLET)
            pending = None
        elif key in _CORE and not value:
            pending = key
            if key != "title":
                details.append(line)
            continue
        if key is None:
            if not details and "title" not in values:
                intro.append(line)
                continue
            if separated or (details and not _SEPARATOR.search(line[:48])):
                synopsis.append(raw_line)
                continue
        separated = False
        if key != "title":
            details.append(line)
        if key in {"season", "episodes"}:
            value = _number(value, key == "season")
            if not value:
                return None, f"Could not read {key}. Please use a clear number."
        if key in _CORE:
            if key in values and values[key] != value:
                return None, f"Conflicting {key} values. Please send one set of details."
            values[key] = value
    if pending:
        return None, f"Missing value for {pending}. Please check the details."
    title = values.get("title") or "\n".join(intro).lstrip(_BULLET).strip()
    if not title:
        return None, "Please include the anime title or a Title field."
    if "season" in values and "movie" in values:
        return None, "Both Season and Movie were found. Please send one at a time."
    movie = "movie" in values
    season = values.get("movie") or values.get("season")
    if not season:
        return None, "Please include a Season or Movie field."
    if not movie and not values.get("episodes"):
        return None, "Episode count was not found. Please include Episodes: 12."
    return dict(title=title, fields=details, synopsis="\n".join(synopsis).strip(),
                season=season, season_display=season, episodes="01" if movie else values["episodes"],
                is_movie=movie, label="Movie" if movie else "Season"), None
