# NFRs — T3742-req

- NFR-P1 kind: perf target: p50<1.00 and p95<1.00 on 1-min load verified_by: A08.load
- NFR-S1 kind: security target: 0 credential findings in merge diff verified_by: A10.scan
- NFR-A1 kind: a11y target: 100 percent of templates meet WCAG 2.2 AA verified_by: A08.check
- NFR-I1 kind: i18n target: 100 percent of user-facing strings in en-US locale verified_by: A08.check
- NFR-C1 kind: compliance target: 0 secrets in spec artifacts verified_by: A10.scan
- NFR-P2 kind: perf target: p95<300ms for 1 orch_status call at 4 parallel workers verified_by: A08.load
- NFR-S2 kind: security target: 0 secret-span leaks across 100 parity cases verified_by: A10.scan

# NFRs — T74c2-req

- NFR-P3 kind: perf target: p95 < 100ms for 1 ready-order call with 30 agents verified_by: A08.load
- NFR-S3 kind: security target: 0 secret-span leaks across 376 entries verified_by: A10.scan

# NFRs — Tb26b-req

- NFR-P4 kind: perf target: 0 divergences on 1 ready-order call with 30 agents with wall-clock parity or better across 1 paired run verified_by: A08.load
- NFR-S4 kind: security target: 0 credential findings in 1 merge diff with 0 secret-span leaks across 1 parity run verified_by: A10.scan
- NFR-A2 kind: a11y target: 100 percent of new templates meet WCAG 2.2 AA with 0 violations verified_by: A08.check
- NFR-I2 kind: i18n target: 100 percent of user-facing strings in en-US locale with 0 missing locales verified_by: A08.check
- NFR-C2 kind: compliance target: 0 secrets in spec artifacts across 1 publish scan verified_by: A10.scan

# NFRs — T6dc4-req

- NFR-P5 kind: perf target: 0 divergences on 1 creator run with 30 session records with wall-clock parity or better across 1 paired run verified_by: A08.load
- NFR-S5 kind: security target: 0 credential findings in 1 merge diff with 0 secret-span leaks across 1 creator-run parity check verified_by: A10.scan
- NFR-A3 kind: a11y target: 100 percent of new templates meet WCAG 2.2 AA with 0 violations verified_by: A08.check
- NFR-I3 kind: i18n target: 100 percent of user-facing strings in en-US locale with 0 missing locales verified_by: A08.check
- NFR-C3 kind: compliance target: 0 secrets in spec artifacts across 1 publish scan verified_by: A10.scan
# NFRs — T5059-req

- NFR-P6 kind: perf target: p95<100ms for 1 ready-order call with 30 agents verified_by: A08.load
- NFR-S6 kind: security target: 0 credential findings in 1 merge diff with 0 secret-span leaks across 1 creator-run parity check verified_by: A10.scan
- NFR-A4 kind: a11y target: 100 percent of new templates meet WCAG 2.2 AA with 0 violations verified_by: A08.check
- NFR-I4 kind: i18n target: 100 percent of user-facing strings in en-US locale with 0 missing locales verified_by: A08.check
- NFR-C4 kind: compliance target: 0 secrets in spec artifacts across 1 publish scan verified_by: A10.scan
