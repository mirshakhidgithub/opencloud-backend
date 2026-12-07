"""Errors from talking to Paylov, carrying Paylov's own error code."""


class PaylovError(Exception):
    def __init__(self, code: str, message: str = '', status_code: int | None = None):
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.status_code = status_code
