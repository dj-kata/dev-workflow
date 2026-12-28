"""Fixed public-safe exit classifications for the trusted update wrapper.

The category must not reveal an absent or present item, fields, operation
phase, counts, or whether a mutation actually happened. Local CLI and the
request worker retain their existing exit/protocol semantics.
"""
from enum import IntEnum


class UpdateDiagnostic(IntEnum):
    INPUT_OR_CONFIGURATION_INVALID = 2
    PUBLIC_REVISION_RECHECK = 11
    STATE_OR_UNCERTAIN_RECHECK = 12
    API_OR_ACCESS_RECHECK = 13
    UNKNOWN_RECHECK = 14


PUBLIC_UPDATE_DIAGNOSTICS = {
    int(code): code.name for code in UpdateDiagnostic
}
