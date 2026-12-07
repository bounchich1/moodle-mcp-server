from __future__ import annotations


class MoodleError(Exception):
    """Only locally authored messages may reach this exception's public fields."""

    def __init__(self, code: str, message: str, retryable: bool = False, next_action: str = ""):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.next_action = next_action

    def public(self) -> dict:
        return dict(
            code=self.code, message=self.message, retryable=self.retryable, next_action=self.next_action
        )
