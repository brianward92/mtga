"""Which sets/formats the draft assistant tracks, and 17Lands endpoints.

Edit TRACKED_SETS as new sets release. Bulk data files are CC BY 4.0 and the
sanctioned bulk path; the site JSON endpoints may be hit at most once per day
per (set, format) and must be cached (see mtga/lands/download.py guards).
Attribution requirement: anything user-facing shows "Data from 17Lands.com".
"""

# Serving list: sets currently draftable on Arena (ratings refresh + nightly
# retrain). NOT the training corpus (see corpus.CORPUS, 31 sets) and not a
# constructed format. MSH stays here because it is draftable and needs live
# ratings; it is corpus.EVAL_ONLY, so training is gated in corpus.corpus_jobs
# and scripts/train_pick_model.py. HOB is listed ahead of its 2026-08-14
# release so ratings and retrain start the moment data exists (both stages
# no-op safely while 17Lands has nothing). Reviewed 2026-08-08.
TRACKED_SETS = ["MSH", "SOS", "ECL", "TMT", "HOB"]

FORMATS = ["PremierDraft", "TradDraft"]

DATA_TYPES = ["draft", "game"]  # replay excluded: 300+MB/set, unused in v1

# Serving-time fallbacks: which trained model a format may borrow.
# QuickDraft has essentially no public draft data (one VOW dump ever), and
# TradDraft data is small; both are served by the Premier-trained model.
FORMAT_FALLBACKS = {
    "PremierDraft": [],
    "TradDraft": ["PremierDraft"],
    "QuickDraft": ["PremierDraft"],
    "Sealed": [],
    "TradSealed": [],
}

# 17Lands moved its public files here from the 17lands-public S3 bucket in
# November 2026 (paths unchanged). The catalog of published files is
# SITE_BASE + "/api/public_datasets".
DATA_BASE = "https://data.17landscapes.com/analysis_data"
SITE_BASE = "https://www.17lands.com"

USER_AGENT = "mtga/0.2 (brian.ward.92@gmail.com)"
REQUEST_TIMEOUT = 60

ATTRIBUTION = "Data from 17Lands.com (CC BY 4.0)"
