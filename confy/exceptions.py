# confy/exceptions.py
"""
confy.exceptions
----------------

Custom exceptions for confy.
"""


class MissingMandatoryConfig(Exception):
    """
    Raised when one or more mandatory config keys are missing.
    """

    def __init__(self, keys):
        super().__init__(f"Missing mandatory configuration keys: {', '.join(keys)}")
        self.missing_keys = keys


class RequiredConfigFileError(ValueError):
    """A selected configuration layer could not be loaded."""

    def __init__(self, path: str, *, missing: bool):
        self.path = path
        self.missing = missing
        super().__init__("A required configuration file is missing." if missing else
                         "A required configuration file could not be loaded.")
