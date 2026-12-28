"""Fixed public-safe exit classifications for the trusted update wrapper.

The category must not reveal an absent or present item, fields, operation
phase, counts, or whether a mutation actually happened. The update wrapper and
request worker keep separate fixed classifications and exit semantics.
"""
from enum import Enum, IntEnum


class UpdateDiagnostic(IntEnum):
    INPUT_OR_CONFIGURATION_INVALID = 2
    PUBLIC_REVISION_RECHECK = 11
    STATE_OR_UNCERTAIN_RECHECK = 12
    API_OR_ACCESS_RECHECK = 13
    UNKNOWN_RECHECK = 14


PUBLIC_UPDATE_DIAGNOSTICS = {
    int(code): code.name for code in UpdateDiagnostic
}


class RequestDiagnostic(Enum):
    """P9 startup stages only; never expose a receipt or mutation result."""

    WORKFLOW_CONTEXT_INVALID = "WORKFLOW_CONTEXT_INVALID"
    CONFIGURATION_INVALID = "CONFIGURATION_INVALID"
    CREDENTIAL_SEPARATION_RECHECK = "CREDENTIAL_SEPARATION_RECHECK"
    AUTOMATIC_TOKEN_SCOPE_RECHECK = "AUTOMATIC_TOKEN_SCOPE_RECHECK"
    AUTOMATIC_TOKEN_AUTHENTICATION_RECHECK = "AUTOMATIC_TOKEN_AUTHENTICATION_RECHECK"
    AUTOMATIC_TOKEN_FORBIDDEN_RECHECK = "AUTOMATIC_TOKEN_FORBIDDEN_RECHECK"
    AUTOMATIC_TOKEN_TRANSPORT_RECHECK = "AUTOMATIC_TOKEN_TRANSPORT_RECHECK"
    PRIVATE_STORAGE_ACCESS_RECHECK = "PRIVATE_STORAGE_ACCESS_RECHECK"
    PRIVATE_STORAGE_VALIDATION_RECHECK = "PRIVATE_STORAGE_VALIDATION_RECHECK"
    PUBLIC_INGRESS_RECHECK = "PUBLIC_INGRESS_RECHECK"
    UNKNOWN_RECHECK = "UNKNOWN_RECHECK"
