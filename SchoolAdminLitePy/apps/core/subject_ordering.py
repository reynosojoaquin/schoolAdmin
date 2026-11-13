import unicodedata


REPORT_SUBJECT_ORDER = (
    "lenguaespanola",
    "ingles",
    "frances",
    "matematicas",
    "cienciassociales",
    "cienciasnaturales",
    "educacionfisica",
    "educacionartistica",
    "fihr",
)


def report_subject_order_key(name, subject_id=0):
    normalized = unicodedata.normalize("NFKD", name.casefold())
    normalized = "".join(
        character
        for character in normalized
        if character.isalnum() and not unicodedata.combining(character)
    )
    try:
        priority = REPORT_SUBJECT_ORDER.index(normalized)
    except ValueError:
        if normalized.startswith("salida"):
            return 2, 0, normalized, subject_id
        return 1, 0, normalized, subject_id
    return 0, priority, normalized, subject_id
