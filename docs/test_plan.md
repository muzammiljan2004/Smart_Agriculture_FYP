# Test plan

Most of the testing is automated: see [How to run](#how-to-run) at the end. This
document lists the checks that a person has to do, because they depend on real
devices, real people, judgement, or a deployment that does not exist yet.

Fill in the **Result** column with **Pass**, **Fail** or **Blocked**, and the
date and tester's initials. A Fail needs a one-line note of what was seen.

## 1. Browsers

Use a farmer account with at least one farm that has imagery, a government
super admin, and a researcher with both flags.

| ID | Steps | Expected result | Result |
|---|---|---|---|
| B-1 | Chrome (latest): log in to the farmer portal, open every sidebar page, download the PDF, log out | Every page renders; PDF downloads and opens; no red errors in DevTools console | |
| B-2 | Repeat B-1 in Edge | Same as B-1 | |
| B-3 | Repeat B-1 in Firefox | Same as B-1; the date picker on "Sowing date" works | |
| B-4 | Repeat B-1 in Safari (macOS or iPad) | Same as B-1; the map pans and zooms; the date input works | |
| B-5 | In each browser, open the government portal and click every screen in the sidebar | No screen shows "This screen failed to render"; the district map draws all 34 districts | |
| B-6 | In each browser, open the researcher portal, upload a small CSV on Dataset Versioning | Upload validates and appears in the dataset list | |

## 2. Real phones

| ID | Steps | Expected result | Result |
|---|---|---|---|
| P-1 | Android phone, Chrome: sign up, register a farm by tapping the map | Pin lands where tapped; coordinates update; farm saves | |
| P-2 | iPhone, Safari: same as P-1 | Same as P-1 | |
| P-3 | On both phones, draw a field boundary with your finger, then edit one corner and save | Outline draws, edits and saves; reopening shows the same shape | |
| P-4 | On both phones, open Yield Prediction and download the PDF | PDF opens in the phone's viewer | |
| P-5 | Rotate the phone on the dashboard | Layout reflows; nothing is cut off; no sideways scroll | |
| P-6 | On a slow connection (Chrome DevTools "Slow 4G" on the phone, or a weak signal) open the dashboard | Loading states show; no blank screen; a readable message if a request fails | |

## 3. Accessibility basics

| ID | Steps | Expected result | Result |
|---|---|---|---|
| A-1 | Unplug the mouse. Log in, register a farm and reach Yield Prediction with only Tab, Shift+Tab, Enter and Space | Every control is reachable; focus is always visible; nothing traps focus | |
| A-2 | Open the add-farm form with a screen reader (NVDA on Windows, VoiceOver on Mac/iPhone) | Every input announces its label ("Farmer name", "District", ...) | |
| A-3 | Check text contrast on the dashboard, caveats box and alert badges in light and dark theme (WebAIM contrast checker or DevTools) | Body text at least 4.5:1; large text at least 3:1 | |
| A-4 | Zoom the browser to 200% on the farmer dashboard and the government dashboard | All content is readable without sideways scrolling of the page; no overlapping text | |
| A-5 | Check that information is not carried by colour alone (alerts, suitability classes, trust badges) | Each has a text label as well as a colour | |

## 4. Usability walkthrough with a new farmer

Recruit one person who has not seen the app. Give them only: "Register your
farm and find out what yield to expect." Do not help. Note where they hesitate.

| ID | Steps | Expected result | Result |
|---|---|---|---|
| U-1 | They sign up and register a farm | Done in under 5 minutes without asking for help | |
| U-2 | They find the predicted yield | Found without help; they can say the number and its unit | |
| U-3 | Ask: "How sure is the app about this number?" | They point to the range or the caveats, not just the big number | |
| U-4 | Ask them to get a PDF they could show someone | Done without help | |
| U-5 | Ask what the crop-check card is telling them | They can explain it in their own words | |

## 5. Plain-language review

Read each message aloud as if to a farmer with no technical background.

| ID | Steps | Expected result | Result |
|---|---|---|---|
| L-1 | Read every caveat the prediction can show (main.py `assess`, mask caveats, the Landsat caveat) | Each says what it means for the farmer, without jargon like "R2", "one-hot", "held-out" left unexplained | |
| L-2 | Read every refusal: no imagery, out of season, pre-sowing, no crop vegetation, crop not modelled | Each says what happened and what to do next | |
| L-3 | Read the crop-check headlines (match, mismatch, not cropland, weak, unclear, too early) | Each is understandable and says it is a warning, not a verdict | |
| L-4 | Read the alert emails (trigger a low-yield alert on a test account with mail configured) | Plain, polite, says what to do | |

## 6. Units, typos and stale text

| ID | Steps | Expected result | Result |
|---|---|---|---|
| T-1 | Check every number shown with a unit: yield, area, rainfall, temperature, NDVI | t/ha for yield, ha (and acres where shown) for area, mm, °C; NDVI has no unit | |
| T-2 | Spell-check the landing page, the three login screens and the PDF | No typos | |
| T-3 | Search the UI, README and emails for "Sheikhupura" / "wheat" as if they were the only district/crop | None left: the app covers 34 districts and 11 crops (the farmer login still says "Wheat yield, forecast from orbit") | |
| T-4 | Search the README for "170 rows" and "4.7 MB" | Replaced by the real figures (2,378 training rows; model file about 77 MB) | |
| T-5 | Read the alert email body | Says the model is trained on PBS yields and Sentinel-2 imagery (audit finding 19, fixed and covered by an automated test) | |
| T-6 | Check footers and "about" text for placeholder names | Real team names and university | |

## 7. Operations (needs a deployment)

| ID | Steps | Expected result | Result |
|---|---|---|---|
| O-1 | Back up the production database (Supabase dashboard → Database → Backups, or `pg_dump`) | Backup file exists with today's date | |
| O-2 | Restore that backup into a NEW project or branch, point a local frontend at it, log in as a farmer | Farms, predictions and alerts are all there | |
| O-3 | Open the deployed frontend URL with `http://` | Redirects to `https://` | |
| O-4 | Check response headers of the deployed frontend (securityheaders.com or `curl -I`) | `Strict-Transport-Security`, `X-Content-Type-Options: nosniff`, `Referrer-Policy`, a `Content-Security-Policy` or a written reason for not having one | |
| O-5 | Check the deployed ml-service CORS | Only the deployed frontend origin is allowed (audit finding 2) | |
| O-6 | Restart the deployed ml-service while a researcher training job is running | The job shows "failed: service restarted"; the farmer portal recovers after the restart | |
| O-7 | Revoke a farmer's session in Supabase (Auth → Users → sign out), then use the app | Next ml-service call returns 401 and the app returns to login | |

## How to run

Automated suites, from the repo root. Python commands assume the ml-service
virtualenv is active (`ml-service/.venv`).

| Command | What it runs | Needs |
|---|---|---|
| `npm run test:offline` | 5 frontend self-checks, Vitest, then pytest without db/e2e | nothing: no network, no database |
| `npm run test:db` | `ml-service/tests/db`: RLS, constraints, migrations | a local Supabase or a dedicated branch (below) |
| `npm run test:e2e` | Playwright, desktop Chromium + 360 px mobile, Supabase and ml-service mocked in the browser | `npx playwright install chromium` once |
| `npm run test:load` | 20 concurrent users on `/farms/{id}/predict`, Earth Engine mocked | nothing |
| `npm run test:all` | all of the above except load | as above |

Database tests read these variables and **skip** without them. They never fall
back to `SUPABASE_URL`, and they refuse to run if the URL is the live project:

| Variable | Local value after `supabase start` |
|---|---|
| `TEST_SUPABASE_URL` | `http://127.0.0.1:54321` |
| `TEST_SUPABASE_ANON_KEY` | printed by `supabase start` |
| `TEST_SUPABASE_SERVICE_KEY` | printed by `supabase start` |
| `TEST_DATABASE_URL` (SQL-level checks) | `postgresql://postgres:postgres@127.0.0.1:54322/postgres` |

The three scripts in `ml-service/tests/quarantine/` used to write to the live
project (`test_ownership`, `test_pipeline`) or call real Earth Engine
(`test_field_extraction`). They now refuse to run unless pointed at a local
stack (`SUPABASE_URL=http://127.0.0.1...`) or opted in with `RUN_GEE_TESTS=1`.
Their coverage lives in `tests/db/` and `tests/test_api_*.py`.
