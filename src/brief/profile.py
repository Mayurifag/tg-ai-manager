import unicodedata

PROFILE_FIELDS = {
    "name": "Name",
    "age": "Age",
    "city": "City",
    "education": "Place of education",
    "steam": "Steam nickname",
    "met": "Where we met",
}


def matches_profile_value(manual: str | int, chat: str) -> bool:
    if isinstance(manual, int):
        return manual == int(chat)

    def normalize(value: str) -> list[str]:
        return unicodedata.normalize("NFKC", value).casefold().split()

    return normalize(manual) == normalize(chat)
