"""Stemmer en español basado en Snowball (Martin Porter) con sinónimos periodísticos de Yucatán."""

from __future__ import annotations

import functools
import re

SPANISH_JOURNALISTIC_SYNONYMS: dict[str, str] = {
    "guiador": "conductor",
    "automovilista": "conductor",
    "chofer": "conductor",
    "choferes": "conductores",
    "motociclista": "moto",
    "motociclistas": "motos",
    "motocicleta": "moto",
    "arrolla": "atropella",
    "arrollan": "atropellan",
    "arrollado": "atropellado",
    "arrollaron": "atropellaron",
    "arrollar": "atropellar",
    "comuna": "ayuntamiento",
    "alcaldia": "ayuntamiento",
    "edil": "alcalde",
    "ediles": "regidores",
    "nosocomio": "hospital",
    "clinica": "hospital",
    "percance": "accidente",
    "colision": "accidente",
    "vital": "agua",
    "liquido": "agua",
    "luminarias": "alumbrado",
    "iluminacion": "alumbrado",
    "camion": "autobus",
    "camiones": "autobuses",
    "fallecio": "murio",
    "fallece": "muere",
    "perecio": "murio",
}

_VOWELS = frozenset("aeiou")


def normalize_synonym(token: str) -> str:
    """Normaliza un token según el diccionario de sinónimos periodísticos comunes en Yucatán."""
    return SPANISH_JOURNALISTIC_SYNONYMS.get(token, token)


def _get_regions(word: str) -> tuple[int, int, int]:
    """Calcula las regiones R1, R2 y RV para el algoritmo Snowball en español.

    - R1: región tras la primera vocal seguida de consonante (o al inicio tras consonante).
    - R2: región tras la primera vocal seguida de consonante en R1.
    - RV: región tras la primera vocal (si la palabra empieza por dos consonantes), o tras la tercera letra (si empieza por vocal), o tras la primera vocal (en otros casos).
    """
    length = len(word)
    vowels = _VOWELS

    # R1
    r1 = length
    i = 0
    while i < length - 1:
        if word[i] in vowels and word[i + 1] not in vowels:
            r1 = i + 2
            break
        i += 1

    # R2
    r2 = length
    i = r1
    while i < length - 1:
        if word[i] in vowels and word[i + 1] not in vowels:
            r2 = i + 2
            break
        i += 1

    # RV
    rv = length
    if length >= 3:
        if word[0] in vowels and word[1] in vowels:
            # Si las dos primeras letras son vocales, RV es la posición tras la tercera letra
            rv = 3
        elif word[0] not in vowels and word[1] not in vowels:
            # Si las dos primeras letras son consonantes, RV es tras la primera vocal
            i = 2
            while i < length:
                if word[i] in vowels:
                    rv = i + 1
                    break
                i += 1
        else:
            # Tras la primera vocal
            i = 1
            while i < length:
                if word[i] in vowels:
                    rv = i + 1
                    break
                i += 1

    return r1, r2, rv


def _ends_with(word: str, suffix: str) -> bool:
    return word.endswith(suffix)


@functools.lru_cache(maxsize=16384)
def snowball_spanish_stem(word: str) -> str:
    """Stemmer en español basado en Snowball con soporte de sinónimos periodísticos.

    Esperá un token en minúsculas y sin acentos (fold_spanish_text).
    """
    if len(word) <= 3 or word.isnumeric():
        return word

    word = normalize_synonym(word)
    if len(word) <= 3:
        return word

    r1, r2, rv = _get_regions(word)
    original_word = word

    # Step 0: Enclitic pronouns
    # Pronouns: me, se, sela, selo, selas, selos, la, le, lo, las, les, los, nos
    # Attached to gerunds (iendo, ando, yendo), infinitives (ar, er, ir)
    # Must be within RV.
    enclitics = (
        "selas",
        "selos",
        "sela",
        "selo",
        "iendome",
        "iandosi",
        "andome",
        "andote",
        "andose",
        "nos",
        "las",
        "les",
        "los",
        "las",
        "me",
        "se",
        "la",
        "le",
        "lo",
    )
    # Standard Snowball step 0 enclitics attachment check:
    # attached to gerunds (iendo, ando, yendo) or infinitives (ar, er, ir)
    gerund_infinitive_suffixes = ("ando", "iendo", "yendo", "ar", "er", "ir")

    # Simplified rigorous Spanish step 0:
    for ger_inf in gerund_infinitive_suffixes:
        if word.endswith(ger_inf):
            base_part = word[: -len(ger_inf)]
            for pron in ("me", "se", "sela", "selo", "selas", "selos", "la", "le", "lo", "las", "les", "los", "nos"):
                if base_part.endswith(pron):
                    candidate_stem = base_part[: -len(pron)] + ger_inf
                    if len(candidate_stem) >= 3 and rv <= len(word) - len(pron):
                        word = candidate_stem
                        r1, r2, rv = _get_regions(word)
                        break
            break

    # Step 1: Standard nominal/adjectival suffixes
    step1_suffixes = [
        "amientos", "imientos", "amiento", "imiento",
        "aciones", "uciones", "acion", "ucion",
        "adoras", "adores", "adora", "ador",
        "ancias", "ancia", "encias", "encia",
        "logias", "logia",
        "amente", "mente",
        "idades", "idad",
        "anzas", "anza",
        "ismos", "ismo",
        "ables", "able",
        "ibles", "ible",
        "istas", "ista",
        "osos", "osas", "oso", "osa",
        "icos", "icas", "ico", "ica",
        "ivos", "ivas", "ivo", "iva",
        "ciones", "cion",
        "siones", "sion",
    ]

    stripped_step1 = False
    for suf in step1_suffixes:
        if word.endswith(suf):
            # Check if suffix is in r2 (or r1 depending on suffix type, usually r2 for step 1)
            idx = len(word) - len(suf)
            if idx >= r2:
                word = word[:idx]
                stripped_step1 = True
                r1, r2, rv = _get_regions(word)
                break
            elif suf in ("amente", "mente", "idad", "idades", "ista", "istas") and idx >= r1:
                # some can be in r1
                word = word[:idx]
                stripped_step1 = True
                r1, r2, rv = _get_regions(word)
                break

    # Step 2a & 2b: Verbal suffixes in RV
    step2_suffixes = [
        "arían", "arías", "arán", "arás", "aría",
        "erían", "erías", "erán", "erás", "ería",
        "irían", "irías", "irán", "irás", "iría",
        "ábamos", "áramos", "ásemos", "isteis", "asteis",
        "abais", "arais", "aseis", "ieseis", "ierais",
        "ieron", "iendo", "aban", "aran", "asen", "aron", "ando",
        "abas", "adas", "idas", "aras", "ases", "íais", "ados", "idos",
        "amos", "imos", "emos",
        "aba", "ada", "ida", "ara", "ase", "ían", "ado", "ido",
        "ías", "áis", "éis", "ían", "ía",
        "ad", "ed", "id", "an", "ió", "ar", "er", "ir", "as", "es", "ís", "os",
    ]

    stripped_step2 = False
    if not stripped_step1:
        for suf in step2_suffixes:
            if word.endswith(suf):
                idx = len(word) - len(suf)
                if idx >= rv:
                    # check gu -> g rule if preceded by g
                    if word.startswith("gu", idx - 2) and word[idx - 3] == "g":
                        # e.g., if stem ends in gu before e/i suffix removal, drop u when preceded by g
                        # or similar
                        pass
                    word = word[:idx]
                    stripped_step2 = True
                    r1, r2, rv = _get_regions(word)
                    break

    # Step 3: Residual suffixes in RV
    if not stripped_step1 and not stripped_step2:
        step3_suffixes = ["os", "a", "o", "i", "e"]
        for suf in step3_suffixes:
            if word.endswith(suf):
                idx = len(word) - len(suf)
                if idx >= rv:
                    word = word[:idx]
                    break
    elif stripped_step1 or stripped_step2:
        # Additional step to strip os, a, o, i, e if in rv
        step3_suffixes = ["os", "a", "o", "i", "e"]
        for suf in step3_suffixes:
            if word.endswith(suf):
                idx = len(word) - len(suf)
                if idx >= rv:
                    word = word[:idx]
                    break

    if len(word) < 3:
        return original_word[:3] if len(original_word) >= 3 else original_word

    return word


def stem_tokens(tokens: list[str]) -> list[str]:
    """Aplica snowball_spanish_stem a una lista de tokens."""
    return [snowball_spanish_stem(t) for t in tokens]
