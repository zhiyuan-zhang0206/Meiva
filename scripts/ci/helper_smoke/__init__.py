"""The macOS permissions-helper signing smoke: the script of the `helper-signing-smoke` CI job.

`python -m scripts.ci.helper_smoke.signing_smoke run|label` builds the real helper from this
checkout, signs it ad-hoc, reads the designated requirement and the AppleEvents entitlement back
through `codesign`, then bootstraps and pings it. The job runs on a hosted macOS runner and by hand
on a dev host.
"""
