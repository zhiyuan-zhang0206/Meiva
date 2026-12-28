//! The steps of a start or an activation that are beside the Host's core.
//!
//! Mirrors `meiva_meta_harness/host_deploy/beside_core.py`: only a Host whose core does not serve
//! fails such an operation. Whatever else goes wrong is collected here, one line each.

use std::path::Path;

use crate::lifecycle::{answering_host, wait_until, web_serves_release, RootRuntime};
use crate::supervisor::{ServiceRef, ServiceState};

/// What is wrong with one service now, one line each; nothing when all is well.
type Check<'a> = Box<dyn Fn() -> Vec<String> + 'a>;

pub(crate) struct BesideCore<'a> {
    rt: &'a RootRuntime,
    failed: Vec<String>,
    checks: Vec<Check<'a>>,
}

impl<'a> BesideCore<'a> {
    pub fn new(rt: &'a RootRuntime) -> Self {
        Self {
            rt,
            failed: Vec::new(),
            checks: Vec::new(),
        }
    }

    /// Record the error of one step for the service `name`; true when there is none.
    pub fn step<T>(&mut self, name: &str, result: Result<T, String>) -> bool {
        match result {
            Ok(_) => true,
            Err(err) => {
                self.failed.push(format!("{name}: {err}"));
                false
            }
        }
    }

    pub fn expect_host_services(&mut self, host: &'a ServiceRef) {
        let rt = self.rt;
        self.checks.push(Box::new(move || {
            answering_host(rt, host).map_or_else(
                || vec!["host: it does not answer".to_owned()],
                |(_, health)| health.services_down(),
            )
        }));
    }

    pub fn expect_running(&mut self, name: String, service: ServiceRef) {
        let rt = self.rt;
        self.checks.push(Box::new(move || {
            if rt.supervisor.status(&service).state == ServiceState::Running {
                Vec::new()
            } else {
                vec![format!("{name}: it is not running")]
            }
        }));
    }

    pub fn expect_web(&mut self, service: ServiceRef, port: u16, release: &'a Path) {
        let rt = self.rt;
        self.checks.push(Box::new(move || {
            if web_serves_release(rt, &service, port, release) {
                return Vec::new();
            }
            let name = release.file_name().unwrap_or_default().to_string_lossy();
            vec![format!(
                "web: it does not serve /login from {name} on port {port}"
            )]
        }));
    }

    /// Wait for all expected services together, under one deadline, and tell what is wrong once
    /// everything works or the time is up.
    pub fn settle(self, timeout_s: f64) -> Vec<String> {
        let mut found = Vec::new();
        let _ = wait_until(self.rt.clock.as_ref(), timeout_s, || {
            found = self.checks.iter().flat_map(|check| check()).collect();
            found.is_empty()
        });
        let mut lines = self.failed;
        lines.extend(found);
        lines
    }
}
