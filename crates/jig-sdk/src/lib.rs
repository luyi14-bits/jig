//! Host-owned policy and execution for custom tools. No provider, workflow or UI required.
//!
//! Register trusted callbacks, grant exact resources, then give each caller only a
//! role-bound [Agent]. Keep the [Firewall] on the operator side. An in-process Rust
//! interface cannot isolate arbitrary native code. Use the optional sandbox feature
//! when launching an untrusted Windows executable.
#![forbid(unsafe_code)]
mod error;
mod policy;
mod receipts;
#[cfg(feature = "sandbox")]
pub mod sandbox;

pub use error::Error;
pub use policy::{Access, Policy};
use policy::{valid_name, valid_resource};
use receipts::Receipts;
pub use serde_json::Value;
use std::{
    collections::{BTreeMap, BTreeSet},
    panic::{AssertUnwindSafe, catch_unwind},
    path::Path,
    sync::{
        Arc, Mutex, MutexGuard,
        atomic::{AtomicBool, Ordering},
    },
    time::{Duration, Instant},
};
use uuid::Uuid;

const MAX_ARGS: usize = 256 * 1024;
const MAX_PENDING_BYTES: usize = 8 * 1024 * 1024;
const TICKET_TTL: Duration = Duration::from_secs(3600);

/// Logical target and tool arguments. Only the trusted host chooses the role.
#[derive(Clone, Debug, PartialEq)]
pub struct Action {
    pub tool: String,
    pub resource: String,
    pub args: Value,
}
impl Action {
    pub fn new(tool: &str, resource: &str, args: Value) -> Self {
        Self {
            tool: tool.into(),
            resource: resource.into(),
            args,
        }
    }
    fn size(&self) -> Result<usize, Error> {
        if !valid_name(&self.tool) {
            return Err(Error::InvalidName);
        }
        if !valid_resource(&self.resource) {
            return Err(Error::InvalidResource);
        }
        let size = serde_json::to_vec(&self.args)
            .map_err(|_| Error::InvalidArguments)?
            .len();
        if size > MAX_ARGS {
            return Err(Error::TooLarge);
        }
        Ok(size)
    }
}

#[derive(Clone, Debug, PartialEq)]
pub enum Outcome {
    Pending(String),
    Executed(Value),
    Rejected,
    Cancelled,
}

/// A copy for review. Edits to this copy never change the action held for dispatch.
#[derive(Clone, Debug, PartialEq)]
pub struct Review {
    pub ticket: String,
    pub role: String,
    pub request_id: String,
    pub revision: u64,
    pub action: Action,
}

#[non_exhaustive]
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Status {
    Validating,
    Pending,
    Executing,
    Executed,
    Rejected,
    Cancelled,
    Revoked,
    Expired,
    Failed,
}

impl Status {
    /// Stable state names shared with the language bindings.
    pub const fn code(&self) -> &'static str {
        match self {
            Self::Validating => "validating",
            Self::Pending => "pending",
            Self::Executing => "executing",
            Self::Executed => "executed",
            Self::Rejected => "rejected",
            Self::Cancelled => "cancelled",
            Self::Revoked => "revoked",
            Self::Expired => "expired",
            Self::Failed => "failed",
        }
    }
}

type Validate = dyn Fn(&Action) -> Result<(), String> + Send + Sync;
type Execute = dyn Fn(&Action) -> Result<Value, String> + Send + Sync;
struct Tool {
    validate: Box<Validate>,
    execute: Box<Execute>,
}

/// Configuration is host-only. After build, tool implementations and roles are immutable.
pub struct Builder {
    roles: BTreeSet<String>,
    tools: BTreeMap<String, Tool>,
    capacity: usize,
    receipts: Option<Receipts>,
}
impl Builder {
    pub fn register_role(&mut self, role: &str) -> Result<(), Error> {
        if !valid_name(role) {
            return Err(Error::InvalidName);
        }
        if !self.roles.insert(role.into()) {
            return Err(Error::DuplicateRole);
        }
        Ok(())
    }
    /// Validation must be side-effect free. It runs on submission and again
    /// immediately before an approved execution. Execute only the authorized resource.
    pub fn register_tool<V, F>(&mut self, name: &str, validate: V, execute: F) -> Result<(), Error>
    where
        V: Fn(&Action) -> Result<(), String> + Send + Sync + 'static,
        F: Fn(&Action) -> Result<Value, String> + Send + Sync + 'static,
    {
        if !valid_name(name) {
            return Err(Error::InvalidName);
        }
        if self.tools.contains_key(name) {
            return Err(Error::DuplicateTool);
        }
        self.tools.insert(
            name.into(),
            Tool {
                validate: Box::new(validate),
                execute: Box::new(execute),
            },
        );
        Ok(())
    }
    /// Maximum distinct claimed IDs retained in this host. Full ledgers fail closed.
    pub fn capacity(&mut self, limit: usize) -> Result<(), Error> {
        if limit == 0 {
            return Err(Error::InvalidCapacity);
        }
        self.capacity = limit;
        Ok(())
    }
    /// Use an existing, private host directory for cross-process (role, request ID)
    /// reservations. Claims are never removed automatically. Actions are not persisted.
    pub fn receipt_dir(&mut self, dir: impl AsRef<Path>) -> Result<(), Error> {
        self.receipts = Some(Receipts::open(dir.as_ref())?);
        Ok(())
    }
    pub fn build(self, policy: Policy) -> Result<Firewall, Error> {
        policy.validate(|r| self.roles.contains(r), |t| self.tools.contains_key(t))?;
        Ok(Firewall(Arc::new(Inner {
            registry: self,
            state: Mutex::new(State {
                policy,
                revision: 1,
                entries: BTreeMap::new(),
                queue: BTreeMap::new(),
                pending_bytes: 0,
            }),
        })))
    }
}

type Key = (String, String);
struct Ticket {
    review: Review,
    issued: Instant,
    bytes: usize,
}
impl Ticket {
    fn key(&self) -> Key {
        (self.review.role.clone(), self.review.request_id.clone())
    }
}
struct State {
    policy: Policy,
    revision: u64,
    entries: BTreeMap<Key, Status>,
    queue: BTreeMap<String, Ticket>,
    pending_bytes: usize,
}
impl State {
    fn take(&mut self, ticket: &str) -> Result<Ticket, Error> {
        let item = self.queue.remove(ticket).ok_or(Error::NotPending)?;
        self.pending_bytes -= item.bytes;
        if item.issued.elapsed() >= TICKET_TTL {
            self.entries.insert(item.key(), Status::Expired);
            return Err(Error::Expired);
        }
        Ok(item)
    }
    fn expire(&mut self) {
        self.queue.retain(|_, item| {
            if item.issued.elapsed() < TICKET_TTL {
                return true;
            }
            self.pending_bytes -= item.bytes;
            self.entries.insert(item.key(), Status::Expired);
            false
        })
    }
}

struct Inner {
    registry: Builder,
    state: Mutex<State>,
}

#[derive(Clone)]
pub struct Firewall(Arc<Inner>);

/// A role-scoped submit/cancel capability. It exposes no approval or policy API.
#[derive(Clone)]
pub struct Agent {
    host: Firewall,
    role: String,
}

impl Firewall {
    pub fn builder() -> Builder {
        Builder {
            roles: BTreeSet::new(),
            tools: BTreeMap::new(),
            capacity: 4096,
            receipts: None,
        }
    }
    fn state(&self) -> Result<MutexGuard<'_, State>, Error> {
        self.0.state.lock().map_err(|_| Error::Unavailable)
    }
    pub fn bind(&self, role: &str) -> Result<Agent, Error> {
        if !self.0.registry.roles.contains(role) {
            return Err(Error::UnknownRole);
        }
        Ok(Agent {
            host: self.clone(),
            role: role.into(),
        })
    }

    /// Replace grants atomically. Every previously queued or validating request
    /// is revoked, even if a later policy restores its original permission.
    pub fn replace_policy(&self, policy: Policy) -> Result<(), Error> {
        let registry = &self.0.registry;
        policy.validate(
            |r| registry.roles.contains(r),
            |t| registry.tools.contains_key(t),
        )?;
        let mut state = self.state()?;
        state.revision = state.revision.checked_add(1).ok_or(Error::Unavailable)?;
        state.policy = policy;
        state.queue.clear();
        state.pending_bytes = 0;
        for status in state.entries.values_mut() {
            if matches!(*status, Status::Pending | Status::Validating) {
                *status = Status::Revoked
            }
        }
        Ok(())
    }
    pub fn pending(&self) -> Result<Vec<Review>, Error> {
        let mut state = self.state()?;
        state.expire();
        Ok(state.queue.values().map(|t| t.review.clone()).collect())
    }
    pub fn review(&self, ticket: &str) -> Result<Review, Error> {
        let mut state = self.state()?;
        state.expire();
        state
            .queue
            .get(ticket)
            .map(|t| t.review.clone())
            .ok_or(Error::NotPending)
    }
    pub fn status(&self, role: &str, request_id: &str) -> Result<Status, Error> {
        let mut state = self.state()?;
        state.expire();
        state
            .entries
            .get(&(role.into(), request_id.into()))
            .copied()
            .ok_or(Error::NoSuchRequest)
    }
    pub fn reject(&self, ticket: &str) -> Result<Outcome, Error> {
        let mut state = self.state()?;
        let stored = state.take(ticket)?;
        state.entries.insert(stored.key(), Status::Rejected);
        Ok(Outcome::Rejected)
    }
    pub fn approve(&self, ticket: &str) -> Result<Outcome, Error> {
        let stored = {
            let mut state = self.state()?;
            let stored = state.take(ticket)?;
            state.entries.insert(stored.key(), Status::Validating);
            stored
        };
        self.checked(stored, false, None)
    }

    // Host callbacks never run under the state mutex. Both sides of validation
    // check the same reservation. The transition to Executing is the commit point.
    fn checked(
        &self,
        ticket: Ticket,
        queue: bool,
        cancel: Option<&AtomicBool>,
    ) -> Result<Outcome, Error> {
        let item = &ticket.review;
        let key = ticket.key();
        let tool = self
            .0
            .registry
            .tools
            .get(&item.action.tool)
            .ok_or(Error::UnknownTool)?;
        let valid = matches!(
            catch_unwind(AssertUnwindSafe(|| (tool.validate)(&item.action))),
            Ok(Ok(()))
        );
        {
            let mut state = self.state()?;
            if state.entries.get(&key) == Some(&Status::Cancelled) {
                return Err(Error::Cancelled);
            }
            if item.revision != state.revision
                || state.entries.get(&key) != Some(&Status::Validating)
            {
                return Err(Error::PolicyChanged);
            }
            if cancel.is_some_and(|c| c.load(Ordering::Acquire)) {
                state.entries.insert(key, Status::Cancelled);
                return Err(Error::Cancelled);
            }
            if !valid {
                state.entries.insert(key, Status::Failed);
                return Err(Error::InvalidArguments);
            }
            if ticket.issued.elapsed() >= TICKET_TTL {
                state.entries.insert(key, Status::Expired);
                return Err(Error::Expired);
            }
            if state
                .policy
                .access(&item.role, &item.action.tool, &item.action.resource)
                .is_none()
            {
                state.entries.insert(key, Status::Revoked);
                return Err(Error::Denied);
            }
            if queue {
                state.expire();
                if state.pending_bytes + ticket.bytes > MAX_PENDING_BYTES
                    || state.queue.contains_key(&item.ticket)
                {
                    state.entries.insert(key, Status::Failed);
                    return Err(Error::CapacityExceeded);
                }
                let id = item.ticket.clone();
                state.pending_bytes += ticket.bytes;
                state.entries.insert(key, Status::Pending);
                state.queue.insert(id.clone(), ticket);
                return Ok(Outcome::Pending(id));
            }
            state.entries.insert(key.clone(), Status::Executing);
        }
        let result = match catch_unwind(AssertUnwindSafe(|| (tool.execute)(&item.action))) {
            Ok(Ok(value)) => Ok(Outcome::Executed(value)),
            _ => Err(Error::ToolFailed),
        };
        self.state()?.entries.insert(
            key,
            if result.is_ok() {
                Status::Executed
            } else {
                Status::Failed
            },
        );
        result
    }
}

impl Agent {
    pub fn submit(&self, id: &str, action: Action) -> Result<Outcome, Error> {
        self.reserve(id, action, false, None)
    }
    /// Always require separate operator approval, even for a normally allowed action.
    pub fn request_review(&self, id: &str, action: Action) -> Result<Outcome, Error> {
        self.reserve(id, action, true, None)
    }
    #[cfg(all(feature = "sandbox", windows))]
    pub(crate) fn request_review_until(
        &self,
        id: &str,
        action: Action,
        cancelled: &AtomicBool,
    ) -> Result<Outcome, Error> {
        self.reserve(id, action, true, Some(cancelled))
    }
    fn reserve(
        &self,
        id: &str,
        action: Action,
        force: bool,
        cancel: Option<&AtomicBool>,
    ) -> Result<Outcome, Error> {
        if !valid_name(id) {
            return Err(Error::InvalidName);
        }
        let bytes = action.size()?;
        let registry = &self.host.0.registry;
        if !registry.tools.contains_key(&action.tool) {
            return Err(Error::UnknownTool);
        }
        let key = (self.role.clone(), id.into());
        let (revision, queue) = {
            let mut state = self.host.state()?;
            let grant = state
                .policy
                .access(&self.role, &action.tool, &action.resource)
                .ok_or(Error::Denied)?;
            if state.entries.contains_key(&key) {
                return Err(Error::DuplicateRequest);
            }
            if state.entries.len() >= registry.capacity {
                return Err(Error::CapacityExceeded);
            }
            if cancel.is_some_and(|c| c.load(Ordering::Acquire)) {
                return Err(Error::Cancelled);
            }
            if let Some(receipts) = &registry.receipts {
                receipts.claim(&self.role, id)?;
            }
            state.entries.insert(key, Status::Validating);
            (state.revision, force || grant == Access::Review)
        };
        let ticket = Ticket {
            review: Review {
                ticket: Uuid::new_v4().to_string(),
                role: self.role.clone(),
                request_id: id.into(),
                revision,
                action,
            },
            issued: Instant::now(),
            bytes,
        };
        self.host.checked(ticket, queue, cancel)
    }
    /// Cancel a validating or queued request. A dispatched action cannot be undone.
    pub fn cancel(&self, id: &str) -> Result<Outcome, Error> {
        if !valid_name(id) {
            return Err(Error::InvalidName);
        }
        let mut state = self.host.state()?;
        let key = (self.role.clone(), id.into());
        match state.entries.get(&key) {
            Some(Status::Pending) => {
                let ticket = state
                    .queue
                    .iter()
                    .find(|(_, t)| t.review.role == self.role && t.review.request_id == id)
                    .map(|(k, _)| k.clone())
                    .ok_or(Error::NotPending)?;
                state.take(&ticket)?;
            }
            Some(Status::Validating) => {}
            Some(_) => return Err(Error::NotPending),
            None => return Err(Error::NoSuchRequest),
        }
        state.entries.insert(key, Status::Cancelled);
        Ok(Outcome::Cancelled)
    }
}
