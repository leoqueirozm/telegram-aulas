import unicodedata


def search_key(value: str) -> str:
    return ''.join(char for char in unicodedata.normalize('NFD', value.casefold()) if not unicodedata.combining(char))
