use std::fmt;

/// Stable machine-readable failures. No untrusted arguments or handler text are reflected.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
#[non_exhaustive]
pub enum Error {
    InvalidName,
    InvalidResource,
    InvalidCapacity,
    DuplicateGrant,
    DuplicateRole,
    DuplicateTool,
    UnknownRole,
    UnknownTool,
    Denied,
    InvalidArguments,
    TooLarge,
    DuplicateRequest,
    CapacityExceeded,
    NoSuchRequest,
    NotPending,
    PolicyChanged,
    Cancelled,
    Expired,
    ToolFailed,
    StorageUnavailable,
    Unavailable,
    IsolationFailed,
}

impl Error {
    pub const fn code(&self) -> &'static str {
        match self {
            Self::InvalidName => "invalid_name",
            Self::InvalidResource => "invalid_resource",
            Self::InvalidCapacity => "invalid_capacity",
            Self::DuplicateGrant => "duplicate_grant",
            Self::DuplicateRole => "duplicate_role",
            Self::DuplicateTool => "duplicate_tool",
            Self::UnknownRole => "unknown_role",
            Self::UnknownTool => "unknown_tool",
            Self::Denied => "denied",
            Self::InvalidArguments => "invalid_arguments",
            Self::TooLarge => "too_large",
            Self::DuplicateRequest => "duplicate_request",
            Self::CapacityExceeded => "capacity_exceeded",
            Self::NoSuchRequest => "no_such_request",
            Self::NotPending => "not_pending",
            Self::PolicyChanged => "policy_changed",
            Self::Cancelled => "cancelled",
            Self::Expired => "expired",
            Self::ToolFailed => "tool_failed",
            Self::StorageUnavailable => "storage_unavailable",
            Self::Unavailable => "unavailable",
            Self::IsolationFailed => "isolation_failed",
        }
    }
}
impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.code())
    }
}
impl std::error::Error for Error {}
