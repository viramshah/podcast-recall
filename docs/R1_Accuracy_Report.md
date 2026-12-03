# R1 accuracy and citation-gate report (2026-12-03)

## What R1 changed in the answer path

Nothing. R1 adds the app shell, Google connect, sources, the background library build and
the page. `answers.py`, `answering.py`, `verifier.py`, `retrieval.py`, `prompting.py`, `llm.py`,
`indexer.py` and `evalrun.py` are byte-identical to `main` (e20d522). `prompting.py` still has the
frozen version 2 sha256 `607953cd…d09f58`. In the app, `appconfig.apply_app_settings` applies
the frozen v2 settings (`evals/frozen_config.env`; a test keeps the two in step) and picks the
answer model by memory:

| Mac memory | Answer model | Evidence |
|---|---|---|
| 16 GB or more | `qwen2.5:14b-instruct` (frozen v2) | dev E12, held-out look 1, gate run 3 |
| less than 16 GB | `qwen2.5:7b-instruct` | Week 3 baseline and E6 (older prompt, see below) |

So the frozen v2 measurements below hold for the app without a rerun.

## Gate: 0 citations outside the library (pass/fail)

`python -m podcast_recall.citation_gate` (new in R1, tested in `tests/test_citation_gate.py`)
re-checks every citation in an `eval answer` answers file against the database:

1. the cited episode is in the library the question was asked against,
2. the cited YouTube video is matched to that same episode,
3. the quoted words appear in that episode's transcript (ignoring case, punctuation, spacing).

Run on 2026-12-03 against a read-only copy of the owner's database, with the evaluation library
every eval run used (`data/golden/eval_library.csv`, 11 videos, `eval answer`'s default
`--library`):

```sh
python -m podcast_recall.citation_gate --library data/golden/eval_library.csv evals/scorecards/*.answers.jsonl
```

| Run | Model | Answered | Citations | Failures |
|---|---|---|---|---|
| `dev_e12_20261125` (frozen v2, 80 q) | 14B | 43/80 | 160 | **0** |
| `heldout_look1_20261126` (frozen v2, 40 q) | 14B | 23/40 | 81 | **0** |
| `gate3_fresh20_20261126` (frozen v2, 20 fresh q) | 14B | 14/20 | 62 | **0** |
| `dev_baseline_v1_20261125` (frozen v1, 80 q) | 14B | 46/80 | 156 | **0** |
| `answers_dev_20261124-0613` (40 q) | 14B | 27/40 | 89 | **0** |
| `answers_dev_20261122-1949` (Week 3 baseline, 40 q) | 7B | 19/40 | 57 | **0** |
| `answers_dev_20261123-0319` (E6, 40 q) | 7B | 20/40 | 68 | **0** |

**Gate: PASSED.** 0 of 673 citations point outside the library, at a wrong video, or at words
that are not in the transcript.

Two notes so nobody misreads this:

- The evaluation library is not Viram's YouTube library: none of its 11 videos is in the owner's
  synced library (150 liked videos and 13 playlist items, 11 matched episodes). Checked against
  the synced library instead, every eval citation "fails", because the golden questions were
  written about the evaluation library's episodes. That is the expected result, not a defect.
  In the app there is no evaluation library: retrieval only ever searches
  `retrieval.library_episode_ids(user)`. `tests/test_answers.py` (the "Not mine" episode) and
  `tests/test_citation_gate.py` check that.
- The structural guarantee still holds at answer time: the verifier (R1/R2) drops any claim
  whose quote is not in a passage that was shown, and only library passages are shown.

## Grounded accuracy (reported, not a gate)

From `specs/features/week4-hillclimb/results.md`. "Code rules" is the deterministic scorecard;
"model-graded" is the blind-agent grading of claim support (R3/R4), with no human check (D23).

### 16 GB or more: `qwen2.5:14b-instruct`, frozen v2

| Set | Grounded, code rules | Grounded, model-graded | Critical (code) | Answerable refused | Median time |
|---|---|---|---|---|---|
| dev, 80 q (E12) | 79% | 35% | 2% | 6/47 | 86 s |
| held-out look 1, 40 q | 78% | 40% | 5% | 3/24 | 79 s |
| gate run 3, 20 fresh q | 85% | 20% | 0% | 1/15 | 130 s |

Release gate (D22) met on all three: 0 R1/R2 failures, 0 unanswerable or not-in-library
questions answered.

### Under 16 GB: `qwen2.5:7b-instruct`

There is **no frozen v2 run with the 7B model** yet. The closest measurements are older:

| Run | Settings | Grounded, code rules | Critical | R1/R2 failures |
|---|---|---|---|---|
| `answers_dev_20261122-1949`, 40 q | Week 3 prompt, intro weight 1 | 27/40 = 68% | 0 | 0 |
| `answers_dev_20261123-0319` (E6), 40 q | Week 3 prompt, intro weight 0.5 | 28/40 = 70% | 0 | 0 |
| E8 comparison, 20 q | same 20 as the 14B E8 run | 14/20 at best (14B: 17/20) | 0 | 0 |

These runs predate the E12 not-in-library rule. Treat them as an estimate, not a measurement of
what the app ships. **To measure it** (needs Ollama with `qwen2.5:7b-instruct`, about 1 to 2
hours; the sandbox used for this report cannot run Ollama):

```sh
( source evals/frozen_config.env && export PODCAST_RECALL_ANSWER_MODEL=qwen2.5:7b-instruct \
  && .venv/bin/podcast-recall eval answer --golden data/golden/golden_v1.csv --split dev \
       --out evals/scorecards/r1_7b_dev_$(date +%Y%m%d).csv )
.venv/bin/python -m podcast_recall.citation_gate --library data/golden/eval_library.csv \
  evals/scorecards/r1_7b_dev_*.answers.jsonl
```

This is the frozen v2 dev command from `specs/features/week4-hillclimb/gate-runbook.md` with only
the answer model changed.

## What could not be checked here

- No fresh model run (Ollama cannot listen on a port in this sandbox), so the 7B row above is
  the older evidence, and the 14B rows are re-used because the answer path did not change.
- No end-to-end run of the packaged app; see the PR for what CI builds and checks.
