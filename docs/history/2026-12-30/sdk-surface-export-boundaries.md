# SDK surface export boundaries

The SDK implementation used a shared directory for process state, lifecycle,
introspection and cross-namespace operations. Its eighteen exports exceeded the
four-export budget. Splitting by responsibility lets the checker enforce the
same budget at each boundary. The agent-visible allowlist is still owned by the
public SDK.

The dependency that drove the split was load failure propagation. Identity and
settings need to re-raise the failure stored on the installation. Giving that
read to the slot-owning package lets the installer depend on the call counter
and its process context in one direction. Grouping the existing imports
without moving the read would have made those dependencies cyclic.
