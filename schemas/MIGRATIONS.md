# Schema migrations

| Schema | Version | Change |
| --- | --- | --- |
| run, case, profile, experiment | 0.1.0 | Initial version, written from Implementation Spec v0.1 p.5 and p.11. The skill's original starter `run.schema.json` was not in the supplied skill bundle (v0.2 contains SKILL.md and templates/review.md only), so these were written fresh. Reconcile with that starter if it turns up. |

Rules: any change that affects scores or outputs bumps major/minor and the result is marked as not directly comparable with earlier versions. Migrate with an explicit script; never rewrite existing attempt records in place.
