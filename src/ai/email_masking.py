import re
import secrets

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")


def _map_text(value, transform):
    if isinstance(value, str):
        return transform(value) if "@" in value else value
    if isinstance(value, dict):
        return {key: _map_text(item, transform) for key, item in value.items()}
    if isinstance(value, list):
        return [_map_text(item, transform) for item in value]
    return value


class EmailMask:
    def __init__(self):
        self._aliases: dict[str, str] = {}

    def _alias(self, match: re.Match[str]) -> str:
        address = match[0]
        if address not in self._aliases:
            self._aliases[address] = f"{secrets.token_hex(6)}@example.invalid"
        return self._aliases[address]

    def text(self, value: str) -> str:
        return _EMAIL.sub(self._alias, value) if "@" in value else value

    def mask(self, value):
        return _map_text(value, self.text)

    def restore(self, value):
        if not self._aliases:
            return value
        originals = {alias: address for address, alias in self._aliases.items()}
        return _map_text(
            value, lambda text: _EMAIL.sub(lambda m: originals.get(m[0], m[0]), text)
        )
