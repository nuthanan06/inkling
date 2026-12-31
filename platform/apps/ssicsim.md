# SSICSIM admin portal

The app inkling watches, as its app name `ssicsim`. This file is what the agents know about it beyond its events (what inkling itself is lives in `../inkling.md`): what it's for, the flows that matter, the events each one sends, and what normal looks like. Keep it short and true; when the portal changes, change this.

Timezone: America/Toronto.

## What it's for

SSICSIM is a student-run conference with committees, much like Model UN. Delegates register, get assigned a character in a committee, and attend on the conference weekend. The admin portal is the secretariat's tool for running all of that: about 8 staff who sign in with their own accounts. Delegates never use it.

The portal's goals, in order:

1. **Every registered delegate gets a fitting assignment**, on time. Assignments are the busiest work from registration's close until a few weeks before the conference.
2. **Delegate records stay right**: statuses, delegations, payment and financial aid. Staff export them to the master Google Sheet, so a bad export spreads.
3. **Delegates hear from the secretariat** through the emailer: confirmations, assignments and logistics.
4. **Check-in is fast** on the conference weekend.

## Key flows

| Flow | Pages | What happens | Events |
| --- | --- | --- | --- |
| Sign in | `/sign-in`, then `/dashboard` | A staff member signs in; only allowlisted accounts get in | `login_succeeded`, `login_failed` (server) |
| Review delegates | `/delegates` | The table loads; staff filter, search and edit delegates, alone or in bulk | `query_completed`, `delegates_filtered`, `delegate_updated` |
| Export | `/delegates` | **Export CSV** has four options: delegates, delegations, assignments, financial | `csv_export_clicked` (client), `csv_exported` (server) |
| Assign | `/assignments` | A full-page flow: pick a delegate, pick a character in a committee, save | `assignment_saved` (server) |
| Set up committees | `/committees`, `/committees/<id>/edit` | Add committees and characters, with each character's priority and experience | `committee_updated` (server) |
| Email | `/emailer`, `/emailer/templates` | Pick a template and recipients, review, send | `email_send_started` (client), `email_send_completed` (server) |
| Check in | `/events/check-in` | On the conference weekend, mark delegates as arrived | `delegate_checked_in` (server) |

Every page sends `page_viewed`. A failed request from the browser to the portal's API sends `api_request_failed`.

## Events

`client` events come from the browser and have a `session_id`; `server` events don't. `user_id` is the staff member's ID, like `sec_03`. Targets are IDs only: a delegate is `delegate` / `d_<n>`, a committee is `committee` / `c_<n>`.

| Event | Source | Target | Properties |
| --- | --- | --- | --- |
| `page_viewed` | client | | none |
| `login_succeeded` | server | | `method`: `google` |
| `login_failed` | server | | `reason`: `not_allowlisted` or `oauth_error` |
| `query_completed` | client | | `query`: `delegates`, `committees`, `assignments` or `templates`; `duration_ms`; `row_count` |
| `api_request_failed` | client | | `endpoint`, e.g. `/api/delegates`; `status`, e.g. `500` |
| `delegates_filtered` | client | | `filter`: `status`, `committee`, `delegation` or `search`; `result_count` |
| `delegate_updated` | server | delegate | `fields_changed`; `bulk`: true when saved from the bulk-edit table |
| `csv_export_clicked` | client | | `export_type`: `delegates`, `delegations`, `assignments` or `financial` |
| `csv_exported` | server | | `export_type`; `row_count` |
| `assignment_saved` | server | delegate | `committee_id`; `character_priority`: 1 to 3 |
| `committee_updated` | server | committee | `character_count` |
| `email_send_started` | client | | `template_id`; `recipient_count` |
| `email_send_completed` | server | | `template_id`; `recipient_count`; `failed_count` |
| `delegate_checked_in` | server | delegate | `event_slug` |

## What's normal

Late December is assignment season: registration has closed and the conference is weeks away. Rough expectations for a normal week:

- **Sign-ins:** 4 to 12 a weekday, 0 to 5 a day at weekends. About 1 in 20 fails, nearly always `not_allowlisted` (someone using a personal account).
- **Usage:** most activity is on weekday evenings, 6 pm to 11 pm Toronto time. `/delegates` gets the most page views, then `/assignments` and `/dashboard`.
- **The delegates table:** `query_completed` for `delegates` takes about 300 to 900 ms, rarely over 2 s, and `row_count` is about the number of registered delegates: 230 to 260.
- **Failures:** `api_request_failed` is under 1 in 100 queries, spread across endpoints.
- **Exports:** a few `csv_exported` a day, mostly `delegates`. Every `csv_export_clicked` is followed by a `csv_exported` within seconds, and the delegates export's `row_count` matches the table's.
- **Assignments:** 10 to 40 `assignment_saved` a weekday, fewer at weekends.
- **Email:** 1 to 3 sends a week, to up to about 260 recipients. `failed_count` is almost always 0.
- **Check-in:** none until the conference weekend.

Not a problem on its own: one staff member doing most of a day's work, a quiet day, or a burst of bulk `delegate_updated` events after a cleanup.

## Targets

What the portal should manage, whatever is normal:

| What | Target | Measured by |
| --- | --- | --- |
| Delegates table load | 95% under 2 s | `query_completed` where `query` is `delegates`: `duration_ms` |
| API failures | Under 3% of queries over a week | `api_request_failed` / `query_completed` |
| Exports finish | 99% within 10 s | `csv_export_clicked`, then `csv_exported` with the same `user_id` and `export_type` |
| Emails delivered | Under 1% failed | `email_send_completed`: `failed_count` / `recipient_count` |
