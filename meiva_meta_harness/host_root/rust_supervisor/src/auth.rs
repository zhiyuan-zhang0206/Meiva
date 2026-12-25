//! Constant-time HTTP Bearer token verification.

use sha2::{Digest, Sha256};
use subtle::ConstantTimeEq;

const BEARER_PREFIX: &str = "Bearer ";

/// Return true iff `authorization` carries `Bearer <expected>`.
///
/// Both values are hashed with SHA-256 before constant-time comparison so neither token bytes
/// nor token length leak via timing. An empty expected secret always fails closed.
pub fn verify_bearer(authorization: Option<&str>, expected: &str) -> bool {
    if expected.is_empty() {
        return false;
    }
    let Some(header) = authorization else {
        return false;
    };
    let Some(presented) = header.strip_prefix(BEARER_PREFIX) else {
        return false;
    };
    let presented_digest = Sha256::digest(presented.as_bytes());
    let expected_digest = Sha256::digest(expected.as_bytes());
    bool::from(presented_digest.ct_eq(&expected_digest))
}
