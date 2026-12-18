from telethon.errors import FloodPremiumWaitError, FloodWaitError

from src.domain.errors import TelegramUnavailable


def unavailable(error: Exception) -> TelegramUnavailable:
    if isinstance(error, (FloodWaitError, FloodPremiumWaitError)):
        return TelegramUnavailable(retry_after=max(1, error.seconds))
    return TelegramUnavailable()
