# Current cross-cutting rules

These documents describe how to work on Meiva and the technical rules shared by
its components. Start at [the contribution guide](../contributing.md); component
behavior and domain contracts remain in component-local `docs/` and the
[OKF graph](../README.md).

- [Design principles](architecture/design-principles.md)
- [Philosophy](philosophy.md) and [technology selection](technology-selection.md)
- [Code placement, purity and dependency flow](architecture/code-placement-and-purity.md), [Python conventions](python-conventions.md) and [import layering](import-layering.md)
- [Wire contracts and their owners](architecture/wire-contracts.md)
- [Cluster and liveness vocabulary](architecture/vocabulary.md): one word per concept, liveness axes, retired names and their owners
- [Development setup](dev-setup.md) and [testing](testing.md)
- [Schema transitions](data/schema-transitions.md) and [disaster recovery](data/disaster-recovery.md)
- [Documentation maintenance](doc-maintenance.md) and [SDK docstrings](sdk-docstring-discipline.md)
- [Technical-debt inspection](engineering/tech-debt.md) and [automated-check boundary](engineering/lint-vs-sweeper.md)
- [Defensive patterns](defensive-patterns.md) and [runtime runbook](runbook.md)

Historical choices belong in [decisions](../decisions/README.md), incident analyses
in [postmortems](../postmortems/README.md), and unimplemented plans in `future/`.
