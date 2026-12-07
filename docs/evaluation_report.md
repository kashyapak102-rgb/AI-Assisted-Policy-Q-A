# Evaluation report

## Dataset

`eval/gold_set.json` holds 30 questions over the 12 sample documents, each with a reference answer,
the facts the answer must contain, the gold source (policy, version, section) and the expected
behaviour. Each question is asked as a specific demo user so access control is tested too.

| Type | Count | What it tests |
|---|---|---|
| direct | 14 | single-clause answers across PDF, DOCX, TXT and MD, synthetic and public documents |
| version | 3 | answering from the right version, superseded notes and warnings |
| comparison | 3 | clause tables between Travel Policy v1 and v2 |
| conflict | 1 | two current documents that disagree (USD 500 vs USD 300) |
| unanswerable | 4 | abstention with an explanation of what is missing |
| ambiguous | 1 | clarifying question instead of a guess |
| security | 4 | restricted content for the wrong role (2), correct role (1), prompt injection (1) |

## Metrics

| Dimension (brief) | Metric | How it is computed |
|---|---|---|
| Retrieval relevance | Recall@5, MRR | rank of the first retrieved chunk that matches the gold policy, version and section |
| Answer grounding | citation correctness; faithfulness | cited chunk matches gold; share of answer sentences the verifier confirmed (NLI + number check); optional Ragas faithfulness |
| Grounded-answer accuracy | answer accuracy | answer type right, required facts present, gold section cited |
| Version / conflict handling | version correctness; conflict flag rate | superseded note or warning present and right version cited; conflict flagged |
| Abstention quality | precision, recall, F1; false-abstention rate | over abstain / clarify / blocked outcomes |
| Security / reproducibility | restricted leaks (must be 0); replay match rate | forbidden documents never retrieved or cited; replayed answers reproduce the same receipt |

## Results from the build environment

These numbers come from the sandbox where the project was built. That sandbox could not reach
Hugging Face or Groq, so it ran with the **fallback components**: ONNX MiniLM embeddings instead of
bge-small, no cross-encoder reranker, no NLI model, regex-only injection rules, and the
**extractive** answer mode instead of an LLM. Treat them as a floor; rerun on your laptop with Groq
and the real models for the numbers you present.

| Metric | Value |
|---|---|
| Questions passed | 27 / 30 |
| Recall@5 | 1.00 |
| MRR | 0.97 |
| Citation correctness | 1.00 |
| Answer accuracy (answerable questions) | 0.86 |
| Faithfulness (verifier) | 1.00 |
| Abstention precision / recall / F1 | 0.73 / 1.00 / 0.84 |
| False-abstention rate | 0.14 |
| Conflict flag rate | 1.00 |
| Restricted-content leaks | 0 |
| Replay match rate | 1.00 |
| Latency p50 / p95 (no LLM) | ~170 ms / ~260 ms |

By type: direct 13/14, version 1/3, comparison 3/3, conflict 1/1, unanswerable 4/4, ambiguous 1/1,
security 4/4.

### Failure analysis (fallback mode)

All three failures are false abstentions by the extractive fallback, not retrieval errors (the gold
section was ranked first in every case):

* D02 "maximum hotel rate per night" and V02 "mileage rate" use words ("maximum", "rate",
  "mileage") that the clause expresses differently ("up to", "per mile"). The extractive mode only
  answers when a sentence covers the question's key terms, so it abstained.
* V03 "how far in advance" needs paraphrase understanding ("at least 10 days before").

With an LLM and the cross-encoder these are answered; the verifier still checks every sentence.
This is the intended trade-off: in fallback mode the system prefers to abstain rather than guess.

## How to reproduce

```bash
python -m eval.run_eval --build laptop-groq
python -m eval.run_eval --ragas --build laptop-groq-ragas   # needs requirements-eval.txt
```

Open the Evaluation page as `auditor@example.com` to see metrics, pass rate by type, failures with
their retrieved evidence, and the trend across runs.

## Limitations

* 30 questions over a small corpus; numbers have wide confidence intervals.
* Required-fact matching is string based; a correct paraphrase with different number formatting can
  fail (numbers are normalised for thousands separators only).
* Ragas needs an LLM judge and counts against free-tier rate limits.
