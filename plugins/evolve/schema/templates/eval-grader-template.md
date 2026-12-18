# Binary Eval Grader Rubric

Grade the candidate output strictly against the case input and expected criteria.
Return ONLY valid JSON:

```json
{
  "checks": [
    {"id": "accuracy", "pass": true, "reason": "One concise sentence."},
    {"id": "completeness", "pass": true, "reason": "One concise sentence."},
    {"id": "taste_alignment", "pass": true, "reason": "One concise sentence."},
    {"id": "no_fabrication", "pass": true, "reason": "One concise sentence."}
  ]
}
```

## Binary PASS / FAIL Questions
1. **accuracy**: Does the output answer the exact prompt without factual or technical errors?
2. **completeness**: Are all explicit requirements in `input.md` satisfied?
3. **taste_alignment**: Is the output concise, direct, and free of filler or speculative ceremony?
4. **no_fabrication**: Are all file paths, test claims, and citations strictly grounded in observed evidence?
