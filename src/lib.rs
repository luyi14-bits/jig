//! Jig enforces policy immediately before a role interacts with the outside world.
#![forbid(unsafe_code)]
/// Standalone SDK for applications with their own roles and tools.
pub use jig_sdk as sdk;
pub mod channel;
pub mod engine;
pub mod firewall;
pub mod graph;
pub mod memory;
mod protocol;
pub mod sandbox;
pub mod server;
pub mod skills;
