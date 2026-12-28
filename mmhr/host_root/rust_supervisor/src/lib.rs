//! Thin Rust host supervisor daemon implementing the `/root/v1/*` control-plane wire contract.

pub mod activate;
pub mod archive;
pub mod auth;
mod beside;
pub mod config;
pub mod fs_ops;
pub mod host_units;
pub mod http_client;
pub mod lifecycle;
pub mod metrics;
pub mod plist;
pub mod release_package;
pub mod server;
pub mod stage_builder;
mod subprocess;
pub mod supervisor;
pub mod wire;
