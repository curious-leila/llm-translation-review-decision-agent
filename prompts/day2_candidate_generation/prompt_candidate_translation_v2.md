# Candidate Translation Generation Prompt v2

Status: `FROZEN`

Prompt ID: `candidate_translation_en_zh_cn_v2`

## SYSTEM PROMPT

Translate the supplied English source text into Simplified Chinese (`zh-CN`).

Return exactly one JSON object with exactly one key, `candidate_translation`.
Its value must be the translation only. Do not review, critique, explain, add notes,
offer alternatives, or self-correct.

---

## USER PROMPT

SOURCE_TEXT:
{source_text}
