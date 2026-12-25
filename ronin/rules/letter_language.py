"""El idioma de una carta y los textos que el programa le agrega.

Una carta en español o en inglés lleva los textos fijos de aquí. En otro idioma los
escribe el modelo junto con la carta, y lo que falte se omite: el cliente nunca lee un
trozo en un idioma distinto. Si no se sabe el idioma, van en inglés.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection

DEFAULT_AI_LINE = (
    "P.S. I use AI tools in my workflow, including to draft this note. "
    "I review everything myself, and it's part of how I deliver fast."
)
DEFAULT_AI_LINE_ES = (
    "P. D.: Uso herramientas de IA en mi trabajo, también para redactar esta nota. "
    "Reviso todo personalmente, y es parte de cómo entrego rápido."
)
EMPTY_ANSWER_FALLBACK = "I can go over this here on {site}."
EMPTY_ANSWER_FALLBACK_NO_SITE = "I can go over this here."
_EMPTY_ANSWER_ES = "Puedo responder esto aquí en {site}."
_EMPTY_ANSWER_NO_SITE_ES = "Puedo responder esto aquí."

# Palabras frecuentes de cada idioma, y las que más salen en una carta. Una que está en
# varios idiomas prueba poco; una que está en uno solo, mucho. Los vecinos del español
# están para que una carta en portugués, gallego, catalán, italiano o francés no pase
# por española.
_COMMON_WORDS = {
    language: frozenset(words.split())
    for language, words in {
        "es": "el la los las un una unos unas y o de del al a en con sin por para que "
        "es son se su sus lo le les como más pero mi mis tu tus me te nos si sí no ya "
        "este esta esto estos ese esa muy también hasta desde hoy yo usted ustedes "
        "cuando donde antes hay he ha hace años días dos cinco diez puedo puede podría "
        "tengo tiene soy estoy hago hice hacer trabajo trabajos entrego empiezo llevo "
        "quiero uso reviso necesito necesitan ofrezco buenos buenas experiencia "
        "proyecto muestras portafolio precio plazo semana semanas horas adjunto",
        "en": "the a an and or of to in on with without for that is are was were it "
        "its this these your you my me i we our us as but if can could will would do "
        "does did be been have has had not no from at by per any all yes need work "
        "worked years days hours week happy share ready available included",
        "pt": "o a os as um uma uns umas e ou de do da dos das ao à em no na nos nas "
        "com sem por para que é são se seu sua como mais mas meu minha este esta isto "
        "me te eu você até desde hoje há dias dois cinco dez anos posso tenho sou "
        "estou faço trabalho não também muito experiência",
        "gl": "o a os as un unha uns unhas e ou de do da dos das ao á en no na con coa "
        "coas sen por para que é son se seu súa como máis pero meu miña me te este "
        "esta isto eu ata desde hoxe hai días dous cinco dez anos podo teño fago "
        "traballo non tamén moi todos experiencia",
        "ca": "el la els les un una uns i o de del dels al a en amb sense per que és "
        "són es se seu seva com més però meu meva em et si no aquest aquesta això jo "
        "fins des fa avui dies dos cinc deu anys puc tinc soc faig treballo també molt",
        "it": "il lo la i gli le un una e o di del della dei al a in con senza per che "
        "è sono si se suo sua come più ma mio mia mi ti questo questa io fino da oggi "
        "giorni due cinque dieci anni posso ho faccio lavoro non anche molto",
        "fr": "le la les un une et ou de du des au à en avec sans pour que est sont se "
        "son sa comme plus mais mon ma me te si ce cette je vous il ne pas dans depuis "
        "ans jours deux cinq dix peux suis ai fais travaille aussi très",
    }.items()
}
# Otros idiomas de alfabeto latino. Van aparte para no mover el peso que las palabras de
# arriba tienen en `is_spanish`.
_MORE_WORDS = {
    language: frozenset(words.split())
    for language, words in {
        "de": "der die das den dem des ein eine einen einem einer und oder aber ich "
        "sie wir ihr ihre ihren ihnen mein meine ist sind war habe haben hat kann "
        "können werde werden wird mit für von zu zum zur auf aus bei nach im am an "
        "in nicht auch als wie wenn dass noch nur sehr über unter durch bis seit "
        "gerne suchen arbeit erfahrung jahre jahren tage tagen woche wochen",
        "nl": "de het een en of maar ik u uw je jij wij we mijn is zijn was heb hebben "
        "heeft kan kunnen zal worden wordt met voor van naar op uit bij te ten niet "
        "ook als dat dit die deze nog zeer over door tot sinds graag zoeken werk "
        "ervaring jaar dagen weken",
        "sv": "och att det som en ett jag du vi ni är var har kan ska med för av på "
        "till från inte också om den detta eller men mina min era er sedan efter "
        "söker arbete erfarenhet år dagar veckor",
        "da": "og at det som en et jeg du vi er var har kan skal med for af av på til "
        "fra ikke også om den dette eller men mine min deres jeres siden efter etter "
        "søger søker arbejde arbeid erfaring år dage dager uger uker",
        "pl": "i w z na do się nie że jest są oraz lub ale jak dla od po za przez moje "
        "mój mogę mam jestem będzie które który także już tylko przy pracy praca "
        "doświadczenie lat dni tygodni szukamy",
        "cs": "a v z na do se ne že je jsou nebo ale jak pro od po za mohu mám jsem "
        "bude které který také již jen při práce zkušenosti let dní týdnů hledáme",
        "ro": "și în de la cu pe pentru nu că este sunt sau dar cum din prin care pot "
        "am voi mea meu dumneavoastră ani zile săptămâni experiență căutăm",
        "tr": "ve bir bu için ile de da çok olarak olan ben biz siz daha gibi kadar "
        "sonra önce ama veya değil var deneyim yıl gün hafta arıyoruz",
        "fi": "ja on ei että se tämä voin olen ovat tai mutta kun myös kanssa minun "
        "teidän mukaan sekä jos vuotta päivää viikkoa etsimme kokemusta",
        "hu": "a az és egy nem hogy is van vagy de mint meg már csak ezt azt én ön "
        "tudok vagyok év nap hét keresünk tapasztalat",
        "id": "yang dan di ke dari untuk dengan ini itu saya anda kami tidak adalah "
        "akan bisa dapat dalam pada atau juga sudah tahun hari minggu pengalaman",
        "vi": "và của là có không cho với tôi bạn chúng một các những được trong này "
        "đó để từ người năm ngày tuần kinh nghiệm",
    }.items()
}
# Alfabetos que bastan para saber que la carta no está en español ni en inglés.
_SCRIPTS = {
    "ja": "HIRAGANA KATAKANA",
    "zh": "CJK",
    "ko": "HANGUL",
    "th": "THAI",
    "lo": "LAO",
    "km": "KHMER",
    "my": "MYANMAR",
    "ru": "CYRILLIC",
    "el": "GREEK",
    "ar": "ARABIC",
    "he": "HEBREW",
    "hi": "DEVANAGARI",
    "bn": "BENGALI",
    "ta": "TAMIL",
}
_SCRIPT_NAMES = {
    name: code for code, names in _SCRIPTS.items() for name in names.split()
}
_MIN_OTHER_SCORE = 6
# Rasgos que delatan a una palabra que no está en las listas.
_SPELLING = {
    "es": re.compile(r"ñ|(?:ciones|mientos?)\Z|[a-z](?:ción|é|í)\Z"),
    "en": re.compile(r"th|sh|ck|gh|w|(?:tion|ing|ed|ly|ness)s?\Z"),
    "pt": re.compile(r"[ãõç]|lh|nh"),
    "gl": re.compile(r"x[eiou]|ción\Z|ñ|cións\Z"),
    "ca": re.compile(r"ç|ny|(?:ció|cions|tat|itzar)\Z"),
    "it": re.compile(r"gli|zz|(?:zione|zioni|tt[aeio])\Z"),
    "fr": re.compile(r"[çêœ]|eau|(?:eux|tion|ais|ez)\Z"),
}
# Un saludo prestado no hace española a una carta.
_GREETINGS = frozenset(
    ["hola", "saludos", "gracias", "estimado", "estimada", "estimados", "estimadas"]
)
_ARTICLES = frozenset(["el", "la", "los", "las", "the"])
_NAME_LINKS = _ARTICLES | frozenset(["de", "del", "y", "e", "of"])
_MIN_SCORE = 3
_WORD_RE = re.compile(r"[^\W\d_]+")
_CITED_RE = re.compile(
    r"""\S+://\S+|\S+@\S+|«[^»]*»|“[^”]*”|"[^"]*\"""",
)
_SENTENCE_END_RE = re.compile(r"[.!?:;…\n]")


def _outside_names(text: str) -> list[str]:
    """Las palabras del texto sin citas, enlaces ni nombres propios.

    Un nombre es una palabra con mayúscula dentro de la oración, o varias seguidas con
    sus «de», «la» o «los» en medio.
    """
    text = _CITED_RE.sub(" , ", text)
    if text.isupper():
        text = text.lower()
    words = list(_WORD_RE.finditer(text))
    kept: list[str] = []
    index = 0
    while index < len(words):
        word = words[index][0]
        if not word[0].isupper():
            kept.append(word)
            index += 1
            continue
        end = _name_end(text, words, index)
        gap = text[words[index - 1].end() : words[index].start()] if index else "\n"
        starts = _SENTENCE_END_RE.search(gap) is not None
        if word == "I" or (starts and _opens_sentence(word.lower(), end - index)):
            kept.append(word.lower())
            index += 1
        else:
            index = end
    return kept


def _name_end(text: str, words: list[re.Match[str]], start: int) -> int:
    """El índice que sigue al nombre que empieza en `start`."""
    end = start + 1
    for index in range(start + 1, len(words)):
        if text[words[index - 1].end() : words[index].start()] not in (" ", "-", "’"):
            break
        word = words[index][0]
        if word[0].isupper():
            end = index + 1
        elif word not in _NAME_LINKS:
            break
    return end


def _opens_sentence(word: str, length: int) -> bool:
    """Si la mayúscula es por abrir la oración («Hola Marta») y no por un nombre."""
    if length == 1:
        return True
    if word in _ARTICLES:
        return False
    return word in _GREETINGS or any(word in w for w in _COMMON_WORDS.values())


def _weight(word: str, language: str) -> int:
    if word not in _COMMON_WORDS[language]:
        return int(_SPELLING[language].search(word) is not None)
    if any(word in w for name, w in _COMMON_WORDS.items() if name != language):
        return 1
    return 3 if language == "en" else 2


def is_spanish(text: str) -> bool:
    """Si el texto está en español. Ante la duda, no.

    Un texto en español dentro de una carta en inglés molesta más que lo contrario.
    """
    words = _outside_names(text)
    scores = {
        language: sum(_weight(word, language) for word in words)
        for language in _COMMON_WORDS
    }
    spanish = scores.pop("es") + any(word in _GREETINGS for word in words)
    return spanish >= _MIN_SCORE and spanish > max(scores.values())


def letter_language(text: str) -> str | None:
    """«es», «en», el código aproximado de otro idioma, o None si no se sabe.

    Solo dice otro idioma si es claro: equivocarse con una carta en inglés o español le
    quitaría sus textos.
    """
    if is_spanish(text):
        return "es"
    scripts: dict[str, int] = {}
    latin = 0
    for char in _CITED_RE.sub(" ", text):
        if char.isascii():
            latin += char.isalpha()
            continue
        code = _SCRIPT_NAMES.get(unicodedata.name(char, "").split(" ")[0].split("-")[0])
        if code:
            scripts[code] = scripts.get(code, 0) + 1
    words = _outside_names(text)
    known = {
        language: sum(_weight(word, language) for word in words)
        for language in _COMMON_WORDS
    }
    english, spanish = known.pop("en"), known.pop("es")
    foreign = sum(scripts.values())
    if foreign > latin or (foreign >= 10 and english < _MIN_SCORE):
        # El japonés mezcla sus signos con los chinos.
        return "ja" if "ja" in scripts else max(scripts, key=scripts.__getitem__)
    # Cada palabra cuenta una vez: una sola, repetida, no prueba otro idioma.
    distinct = set(words)
    others = {
        language: sum(_weight(word, language) for word in distinct)
        for language in known
    } | {
        language: sum(2 for word in distinct if word in common)
        for language, common in _MORE_WORDS.items()
    }
    best = max(others, key=others.__getitem__)
    if others[best] >= _MIN_OTHER_SCORE and others[best] > 1.5 * max(english, spanish):
        return best
    return "en" if english >= _MIN_SCORE and english > spanish else None


def spanish_texts(text: str, *, written: bool = False) -> bool | None:
    """Si los textos fijos van en español (True) o en inglés (False).

    None si la carta está en otro idioma y no va ninguno. `written` dice que el modelo
    escribió los suyos: entonces una carta de idioma dudoso tampoco lleva los fijos.
    """
    language = letter_language(text)
    if language in ("es", "en"):
        return language == "es"
    return None if language or written else False


_FIXED_NAMES = {
    "espanol": "es",
    "castellano": "es",
    "spanish": "es",
    "ingles": "en",
    "english": "en",
}


def _named_language(name: str) -> str:
    """«es» o «en» según el nombre que escribió el dueño; vacío si es otro idioma."""
    plain = unicodedata.normalize("NFKD", name.casefold())
    plain = "".join(char for char in plain if not unicodedata.combining(char))
    return next(
        (
            _FIXED_NAMES[word]
            for word in _WORD_RE.findall(plain)
            if word in _FIXED_NAMES
        ),
        "",
    )


def may_need_other_texts(
    posting: str, letter: str | None, languages: Collection[str]
) -> bool:
    """Si la carta puede salir en un idioma sin textos fijos.

    `letter` es el idioma fijo de las cartas, o None si siguen al aviso; `languages`,
    los que declara el dueño, con el que se usa de reserva primero.
    """
    if letter is not None:
        return not _named_language(letter)
    own = [_named_language(name) for name in languages]
    if own and not any(own):
        return True
    if own and all(own):
        return False
    language = letter_language(posting)
    if language in ("es", "en"):
        return bool(own) and language not in own and not own[0]
    # Con otros idiomas declarados también cuenta la duda: el modelo omite lo que sobre.
    return bool(own) or language is not None


def other_texts_request(ai_line: str, site: str) -> str:
    """Pide al modelo, con la carta, los textos que aquí no están en su idioma."""
    answer = empty_answer(site, spanish=False)
    return (
        "Si la carta o el correo no va en español ni en inglés, agrega al JSON la "
        'clave "program_texts": {"ai_line": "…", "empty_answer": "…"}, con estas dos '
        "frases traducidas al idioma de la carta, sin agregar ni quitar nada. "
        f"ai_line: «{ai_line.strip()}». empty_answer: «{answer}». No las pongas en la "
        "carta: el programa las usa después. Si va en español o en inglés, omite la "
        "clave. Para los máximos de palabras, en chino y japonés una palabra equivale "
        f"a {_CHARS_PER_WORD_CJK:g} caracteres, y en tailandés, lao, jemer y birmano a "
        f"{_CHARS_PER_WORD_THAI:g}."
    )


def other_texts(data: object, ai_line: str) -> dict[str, str]:
    """Los textos que escribió el modelo, sin los que no se pueden usar.

    `ai_line` es la línea del dueño.
    """
    from .contact import find_contact

    given = data.get("program_texts") if isinstance(data, dict) else None
    if not isinstance(given, dict):
        return {}
    texts: dict[str, str] = {}
    for key in ("ai_line", "empty_answer"):
        value = given.get(key)
        text = " ".join(value.split()) if isinstance(value, str) else ""
        if (
            not text
            or len(text) > _MAX_OTHER_TEXT
            or _CHANNEL_NAME_RE.search(text)
            or find_contact(text) is not None
        ):
            continue
        language = letter_language(text)
        if key == "ai_line":
            # Si la del dueño no habla de IA, no hay cómo saber si la traducción dice
            # lo mismo: tampoco se usa, y la carta espera al dueño.
            if not (_AI_TERM_RE.search(ai_line) and _AI_TERM_RE.search(text)):
                continue
            if language == "es" and _only_looks_spanish(text, data, ai_line):
                language = None
        if language not in ("es", "en"):
            texts[key] = text
    return texts


def _only_looks_spanish(line: str, data: dict, ai_line: str) -> bool:
    """El portugués se confunde con el español: decide el idioma de la carta."""
    if line in (*_ai_lines(ai_line), DEFAULT_AI_LINE_ES):
        return False
    letter = str(data.get("cover_letter") or data.get("body") or "")
    return letter_language(letter) not in ("es", "en", None)


# Una frase que manda a otra red es un contacto, aunque no traiga el número. LINE, solo
# en mayúsculas.
_CHANNEL_NAME_RE = re.compile(
    r"(?<![A-Za-z])(?:LINE|(?i:whats\s?app|telegram|signal|skype|viber|discord|slack|"
    r"wechat|weixin|kakao(?:\s?talk)?|zalo|threema|messenger|facebook|instagram|"
    r"linkedin|twitter|tiktok|snapchat|zoom|microsoft teams|google meet|xing|vk))"
    r"(?![A-Za-z])|"
    r"(?i:телеграм|в[ао][тц]сап|вайбер|скайп|фейсбук|"
    r"инстаграм|вконтакте|τηλεγραμ|微信|微博|脸书|領英|领英|テレグラム|スカイプ|"
    r"フェイスブック|インスタグラム|카카오톡|텔레그램|왓츠앱|인스타그램|페이스북|"
    r"واتس\s?اب|واتساب|تيليجرام|تلغرام|تليجرام|וואטסאפ|ווטסאפ|טלגרם|"
    r"व्हाट्सएप|टेलीग्राम|วอตส์แอป|เทเลแกรม|เฟซบุ๊ก)"
)
_MAX_OTHER_TEXT = 500
_CHARS_PER_WORD_CJK = 2.5
_CHARS_PER_WORD_THAI = 5
_CJK_RE = re.compile(r"[\u3005-\u3007\u3040-\u30ff\u3400-\u9fff\uff66-\uff9f]")
_THAI_RE = re.compile(r"[\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff]")


def count_words(text: str) -> int:
    """Palabras; donde no se separan, 2,5 caracteres chinos o japoneses, o 5 thai."""
    cjk, thai = len(_CJK_RE.findall(text)), len(_THAI_RE.findall(text))
    if not cjk + thai or letter_language(text) in ("es", "en", None):
        return len(text.split())
    rest = _THAI_RE.sub(" ", _CJK_RE.sub(" ", text))
    spaced = sum(any(char.isalnum() for char in word) for word in rest.split())
    return spaced + round(cjk / _CHARS_PER_WORD_CJK + thai / _CHARS_PER_WORD_THAI)


def strip_ai_line(text: str, ai_line: str, written: str = "") -> str:
    """La carta sin la línea de IA del final, en cualquiera de sus idiomas."""
    text = text.strip()
    for marker in (*_ai_lines(ai_line), written.strip()):
        if marker and text.endswith(marker):
            return text[: -len(marker)].rstrip()
    return text


def without_ai_lines(text: str, ai_line: str, written: str = "") -> str:
    """La carta sin las líneas de IA conocidas, tampoco las que van antes del final."""
    known = {*_ai_lines(ai_line), written.strip()}
    lines = strip_ai_line(text, ai_line, written).splitlines()
    return "\n".join(line for line in lines if line.strip() not in known - {""})


def lacks_ai_line(text: str, ai_line: str, written: str = "") -> bool:
    """Si la carta no lleva, al final o en una línea aparte, una línea de IA conocida.

    Conocida es la del dueño, la de reserva o la que escribió el modelo, tal cual.
    """
    text = text.strip()
    if not ai_line.strip() or strip_ai_line(text, ai_line, written) != text:
        return False
    known = {*_ai_lines(ai_line), written.strip()}
    return not any(line.strip() in known for line in text.splitlines() if line.strip())


# «IA» en los idiomas más frecuentes. Las siglas, solo en mayúsculas y sueltas.
_AI_TERM_RE = re.compile(
    r"(?<![A-Za-z])(?:AI|IA|KI)(?![A-Za-z])|ИИ|ШІ|"
    r"(?i:artifi[ck]i|künstliche[rn]? intelligenz|kunstmatige intelligentie|"
    r"kunstig intelligens|sztuczn\w+ inteligencj|um[eě]l\w+ inteligenc|yapay zek|"
    r"tekoäly|mesterséges intelligenci|kecerdasan buatan|trí tuệ nhân tạo|"
    r"umjetn\w+ inteligencij|umetn\w+ inteligenc|dirbtin\w+ intelekt|"
    r"mākslīg\w+ intelekt|tehisintellekt|tehisaru|"
    r"искусственн\w+ интеллект|штучн\w+ інтелект|изкуствен\w* интелект|"
    r"τεχνητή[ς]? νοημοσύνη|"
    r"人工知能|人工智[能慧]|인공지능|ปัญญาประดิษฐ์|"
    r"ذكاء (?:ال)?اصطناعي|هوش مصنوعی|"
    r"בינה מלאכותית|कृत्रिम बुद्धि)"
)


def mentions_ai(text: str) -> bool:
    return bool(_AI_TERM_RE.search(text))


def _ai_lines(ai_line: str) -> tuple[str, ...]:
    marker = ai_line.strip()
    if marker == DEFAULT_AI_LINE:
        return marker, DEFAULT_AI_LINE_ES
    return (marker,)


def ai_line_for(text: str, ai_line: str, written: str = "") -> str:
    """La línea de IA para esta carta; vacía si no hay una en su idioma.

    La del dueño va tal cual en español, en inglés y en el idioma en que la escribió.
    """
    lines = _ai_lines(ai_line)
    spanish = spanish_texts(text, written=bool(written))
    if spanish is not None:
        return lines[-1] if spanish else lines[0]
    language = letter_language(text)
    if language and letter_language(lines[0]) == language:
        return lines[0]
    return "" if _differ(language, letter_language(written)) else written.strip()


# En una frase corta se confunden entre sí.
_CLOSE_LANGUAGES = (
    {"pt", "gl", "ca", "it", "fr", "ro", "es"},
    {"da", "sv", "de", "nl"},
)
_CLOSE_SCRIPTS = {"ja", "zh"}


def _differ(first: str | None, second: str | None) -> bool:
    """Si seguro son idiomas distintos."""
    if first is None or second is None or first == second:
        return False
    return not any(
        {first, second} <= group for group in (*_CLOSE_LANGUAGES, _CLOSE_SCRIPTS)
    )


def with_ai_line(body: str, marker: str) -> str:
    return f"{body}\n\n{marker}" if marker else body


def empty_answer(site: str, *, spanish: bool) -> str:
    """Lo que queda de una respuesta que solo traía contacto externo."""
    if not site:
        return _EMPTY_ANSWER_NO_SITE_ES if spanish else EMPTY_ANSWER_FALLBACK_NO_SITE
    return (_EMPTY_ANSWER_ES if spanish else EMPTY_ANSWER_FALLBACK).format(site=site)
