> V3: read [Part M](PART_M_v3_contracts.md) alongside this part. It supersedes conflicting legacy wording.

# PART L: DEPLOYMENT AND OPERATIONS

## L1. Environments
- **dev:** docker-compose, mock provider, console OTP.
- **test (CI):** ephemeral services, fakes only.
- **staging:** production-like, mock payment provider, fake senders, refuses real SMS.
- **prod:** real providers, secrets from a secret manager, backups on.

## L2. Production layout
```text
Internet → TLS reverse proxy → API (2+ replicas)
                              → Worker (2+ replicas: queue + outbox)
                              → Scheduler (1-2 replicas, safe to duplicate)
PostgreSQL (managed, daily backups + point-in-time recovery)
Redis (managed, persistence on)
Object storage (private)
```
Hosting is your decision (record it in `docs/DECISIONS.md`). Pick one cloud and one region near your users. The old system's hosting was unclear. Do not repeat that.

## L3. Service level goals (starting targets, adjust with real data)
- API availability 99.5% monthly.
- OTP delivered within 20 seconds for 95% of sends.
- Scheduler lag under 60 seconds.
- Payment release requested within 1 minute of approval; provider settlement per provider terms.
- Stuck tranche count: zero for more than 30 minutes.

## L4. Alerts (page someone)
Scheduler lag over 60 s · stuck tranches · ledger verification failure · reconciliation mismatch · webhook invalid signatures spike · OTP send spike (fraud) · SMS provider error rate · database connections near limit · disk space · error rate over 2% for 5 minutes · dispute overdue count above 0 · approvals overdue above threshold.

## L5. Cost controls
- SMS: caps, bot check, WhatsApp as a cheaper channel where users prefer it, PIN to reduce OTPs.
- AI: per-user limits, audio cap, caching for text-to-speech, monthly budget alert.
- Provider fees: modelled in the pricing decision (Part F10).

## L6. People and process (the system is not enough)
- Someone must clear the approval queue within 24 hours and handle disputes within 72 hours. Decide who, before launch.
- A support channel for workers who cannot use the app (a phone number or an NGO partner).
- A weekly review of reconciliation reports, disputes, no-show rates, and honour anomalies.

## L7. Launch plan
1. **Pilot:** one district, 50-200 real users, mock or real escrow on a whitelist, daily review of every payment.
2. **Expand** to more blocks once reconciliation and disputes are stable.
3. **Odisha-wide** after support staffing and costs are proven.
