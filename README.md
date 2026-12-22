# Voyce for Paws — ACS at-risk refresh

Pulls the City of San Antonio Animal Care Services "Shelter Capacity List"
(the public euthanasia-risk PDF), parses each animal's entry, and writes the
result into the Voyce for Paws database so the at-risk board stays current.

This repository is public **only** so that GitHub Actions standard runners
remain free, which keeps the euthanasia watch running without a billing
dependency. It contains no credentials: the database URL and service key are
supplied at run time from repository secrets (`SUPABASE_URL`,
`SUPABASE_SERVICE_ROLE_KEY`).

Source data: https://www.sanantonio.gov/acs/ACS_website_euth_capacity.pdf

- `acs-pull/pull_acs.py` — download, parse, classify, reconcile
- `acs-pull/make_crops.py` — per-dog crop of the PDF entry (non-blocking)
- `.github/workflows/acs-refresh.yml` — runs every 15 min during shelter hours
