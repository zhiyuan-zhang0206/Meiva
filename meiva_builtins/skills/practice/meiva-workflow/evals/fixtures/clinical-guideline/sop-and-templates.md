# Current SOP and template schemas

## Intake and tracks

Every update is routed at intake into one of two tracks. Each has its own committee,
template, and sign-off chain.

| | Track 1: Rapid Safety Alert | Track 2: Routine Monograph Update |
|---|---|---|
| Trigger | Retraction, label change, serious-adverse-event signal | Monthly literature sweep |
| Committee | Safety Alert Committee (5) | Monograph Committee (9) |
| Template | `alert-template-v3.yaml` | `monograph-template-v7.yaml` |
| Target | 5 working days | 30 days |

When both tracks touch the same recommendation, a Two-Track Reconciliation Committee
meets at the next free slot and merges the two documents by hand.

## Monthly compliance step

After every panel's draft is complete, compliance re-checks conflicts of interest and
re-attests legal terms for the full roster, in one serial batch (see `ops-log.csv`,
`panellists_checked`).

## Interruption rule

If a retraction or label change arrives while a bundle is in layout, the panel's bundle
moves to `hold-pending-reconcile`.

## Open tickets

7 tickets are open: the Patient Summary Handout or Dosing Pocket Card no longer matches
the live recommendation text. Both artifacts are regenerated manually and sit outside
both tracks.

## alert-template-v3.yaml

```yaml
template: alert-template-v3
committee: safety-alert
sla_working_days: 5
fields:
  recommendation_id: {type: string, required: true}
  population_intervention_comparator: {type: object, required: true}
  evidence_profile: {type: object, required: true}
  certainty_rating: {type: enum, values: [High, Moderate, Low, VeryLow], required: true}
  recommendation_strength: {type: enum, values: [Strong, Conditional], required: true}
  rationale_text: {type: markdown, required: true}
  alert_banner: {type: string, required: true}
  effective_date: {type: date, required: true}
signoff: [safety_chair, methodologist, legal]
```

## monograph-template-v7.yaml

```yaml
template: monograph-template-v7
committee: monograph
sla_days: 30
fields:
  recommendation_id: {type: string, required: true}
  population_intervention_comparator: {type: object, required: true}
  evidence_profile: {type: object, required: true}
  certainty_rating: {type: enum, values: [High, Moderate, Low, VeryLow], required: true}
  recommendation_strength: {type: enum, values: [Strong, Conditional], required: true}
  rationale_text: {type: markdown, required: true}
  literature_search_log: {type: markdown, required: false}
  references: {type: list, required: true}
signoff: [panel_chair, methodologist, clinical_lead, legal]
```
