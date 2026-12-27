class LaneError(Exception):
    """Only use a fixed, public message; never pass through provider exceptions."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message
